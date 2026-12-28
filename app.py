import os
import re
import uuid
import shutil
import tempfile
import time
import subprocess

import yt_dlp
from flask import Flask, request, jsonify, send_file, send_from_directory

app = Flask(__name__, static_folder="static")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOADS = os.path.join(BASE_DIR, "downloads")
COOKIES_FILE = os.path.join(BASE_DIR, "cookies.txt")
os.makedirs(DOWNLOADS, exist_ok=True)

JOBS = {}
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

YT_URL_RE = re.compile(
    r"^https?://(www\.|m\.|music\.)?(youtube\.com/(watch\?|shorts/|embed/|live/)|youtu\.be/)\S+",
    re.IGNORECASE,
)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "").strip()


def find_ffmpeg_exe():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        winget_pkg_dir = os.path.join(local_app_data, "Microsoft", "WinGet", "Packages")
        if os.path.isdir(winget_pkg_dir):
            for root, _dirs, files in os.walk(winget_pkg_dir):
                if "ffmpeg.exe" in files:
                    return os.path.join(root, "ffmpeg.exe")
                if "ffmpeg" in files and os.name != "nt":
                    return os.path.join(root, "ffmpeg")
    return None


def find_js_runtime():
    """Returns dict for yt-dlp js_runtimes if deno/node found."""
    runtimes = {}
    if shutil.which("deno"):
        runtimes["deno"] = {}
    if shutil.which("node"):
        runtimes["node"] = {}
    return runtimes


FFMPEG_EXE = find_ffmpeg_exe()
FFMPEG_DIR = os.path.dirname(FFMPEG_EXE) if FFMPEG_EXE else None

if FFMPEG_EXE:
    print(f"[OK] FFmpeg found at: {FFMPEG_EXE}")
else:
    print("[WARNING] FFmpeg not found. Install FFmpeg via winget.")

JS_RUNTIMES = find_js_runtime()
if JS_RUNTIMES:
    print(f"[OK] JS runtime found: {list(JS_RUNTIMES.keys())}")
else:
    print("[WARNING] No Deno/Node found. Install Deno: winget install DenoLand.Deno")


def safe_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip()
    return (name[:120] or "media")


def cleanup_old_files(max_age_hours: int = 24) -> None:
    now = time.time()
    for f in os.listdir(DOWNLOADS):
        p = os.path.join(DOWNLOADS, f)
        if os.path.isfile(p) and now - os.path.getmtime(p) > max_age_hours * 3600:
            try:
                os.remove(p)
            except OSError:
                pass


def base_ydl_opts(workdir: str, browser_cookie: str | None = None):
    opts = {
        "outtmpl": os.path.join(workdir, "%(title)s.%(ext)s"),
        "noplaylist": True,
        "restrictfilenames": True,
        "quiet": False,
        "no_warnings": False,
        "js_runtimes": JS_RUNTIMES if JS_RUNTIMES else {"deno": {}},
        "remote_components": ["ejs:github"],
    }
    if FFMPEG_DIR:
        opts["ffmpeg_location"] = FFMPEG_DIR
    if os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    elif browser_cookie:
        opts["cookiesfrombrowser"] = (browser_cookie,)
    return opts


def ensure_mp4(video_src: str) -> str:
    if video_src.lower().endswith(".mp4"):
        return video_src
    if not FFMPEG_EXE:
        raise RuntimeError("FFmpeg not found; cannot create MP4")

    dst = os.path.splitext(video_src)[0] + ".mp4"
    proc = subprocess.run(
        [FFMPEG_EXE, "-y", "-i", video_src, "-c:v", "copy", "-c:a", "aac",
         "-b:a", "192k", "-movflags", "+faststart", dst],
        capture_output=True, text=True,
    )
    if proc.returncode != 0 or not os.path.exists(dst):
        proc = subprocess.run(
            [FFMPEG_EXE, "-y", "-i", video_src, "-c:v", "libx264", "-preset",
             "veryfast", "-c:a", "aac", "-b:a", "192k", "-movflags",
             "+faststart", dst],
            capture_output=True, text=True,
        )
        if proc.returncode != 0 or not os.path.exists(dst):
            raise RuntimeError(f"FFmpeg MP4 conversion failed: {strip_ansi(proc.stderr[-300:])}")
    return dst


def download_mp3(url: str, workdir: str):
    ydl_opts = base_ydl_opts(workdir)
    ydl_opts.update({
        "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio",
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"},
            {"key": "FFmpegMetadata"},
        ],
    })
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title") or "audio"

    mp3s = [f for f in os.listdir(workdir) if f.lower().endswith(".mp3")]
    if not mp3s:
        raise RuntimeError("Conversion produced no MP3 file")
    return title, os.path.join(workdir, mp3s[0])


def download_mp4(url: str, workdir: str):
    ydl_opts = base_ydl_opts(workdir)
    ydl_opts.update({
        "format": "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b[ext=mp4]/b",
        "merge_output_format": "mp4",
    })
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title") or "video"

    video_exts = (".mp4", ".mkv", ".webm", ".mov", ".flv", ".avi")
    videos = [f for f in os.listdir(workdir) if f.lower().endswith(video_exts)]
    if not videos:
        raise RuntimeError("Download produced no video file")
    return title, ensure_mp4(os.path.join(workdir, videos[0]))


def convert_media(url: str, fmt: str):
    job_id = uuid.uuid4().hex
    workdir = tempfile.mkdtemp(prefix="yt_media_")
    try:
        if fmt == "mp3":
            title, out_src = download_mp3(url, workdir)
        else:
            title, out_src = download_mp4(url, workdir)
        dst = os.path.join(DOWNLOADS, f"{job_id}.{fmt}")
        shutil.move(out_src, dst)
        return job_id, title, fmt, dst
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/convert", methods=["POST"])
def convert():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    fmt = (data.get("format") or "mp3").strip().lower()

    if not url:
        return jsonify(error="No URL provided"), 400
    if not YT_URL_RE.match(url):
        return jsonify(error="That does not look like a YouTube URL"), 400
    if fmt not in ("mp3", "mp4"):
        return jsonify(error="Format must be mp3 or mp4"), 400

    last_error = None
    # Try with available cookie source; fallback across browsers if needed
    cookie_sources = [None] if os.path.exists(COOKIES_FILE) else ["chrome", "edge", "firefox"]

    for src in cookie_sources:
        workdir = tempfile.mkdtemp(prefix="yt_media_")
        try:
            if src is not None:
                print(f"[INFO] Trying cookies from: {src}")
            if fmt == "mp3":
                title, out_src = download_mp3_with_cookie(url, workdir, src)
            else:
                title, out_src = download_mp4_with_cookie(url, workdir, src)

            dst = os.path.join(DOWNLOADS, f"{uuid.uuid4().hex}.{fmt}")
            job_id = os.path.splitext(os.path.basename(dst))[0]
            shutil.move(out_src, dst)
            JOBS[job_id] = {"title": title, "fmt": fmt, "path": dst}
            return jsonify(
                job_id=job_id, title=title, format=fmt,
                download_url=f"/download/{job_id}/{fmt}",
            )
        except Exception as e:
            last_error = strip_ansi(str(e))
            print(f"[WARN] Failed with cookie source {src}: {last_error}")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    return jsonify(error=f"Download failed: {last_error}"), 502


def download_mp3_with_cookie(url: str, workdir: str, cookie_src):
    ydl_opts = base_ydl_opts(workdir, browser_cookie=cookie_src)
    ydl_opts.update({
        "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio",
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"},
            {"key": "FFmpegMetadata"},
        ],
    })
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title") or "audio"
    mp3s = [f for f in os.listdir(workdir) if f.lower().endswith(".mp3")]
    if not mp3s:
        raise RuntimeError("Conversion produced no MP3 file")
    return title, os.path.join(workdir, mp3s[0])


def download_mp4_with_cookie(url: str, workdir: str, cookie_src):
    ydl_opts = base_ydl_opts(workdir, browser_cookie=cookie_src)
    ydl_opts.update({
        "format": "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b[ext=mp4]/b",
        "merge_output_format": "mp4",
    })
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title") or "video"
    video_exts = (".mp4", ".mkv", ".webm", ".mov", ".flv", ".avi")
    videos = [f for f in os.listdir(workdir) if f.lower().endswith(video_exts)]
    if not videos:
        raise RuntimeError("Download produced no video file")
    return title, ensure_mp4(os.path.join(workdir, videos[0]))


@app.route("/download/<job_id>/<fmt>")
def download(job_id, fmt):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        return jsonify(error="Bad job id"), 400
    if fmt not in ("mp3", "mp4"):
        return jsonify(error="Invalid format"), 400
    job = JOBS.get(job_id)
    if not job or job["fmt"] != fmt or not os.path.exists(job["path"]):
        return jsonify(error="File not found"), 404
    mimetype = "audio/mpeg" if fmt == "mp3" else "video/mp4"
    return send_file(
        job["path"], as_attachment=True,
        download_name=f"{safe_filename(job['title'])}.{fmt}",
        mimetype=mimetype,
    )


if __name__ == "__main__":
    cleanup_old_files()
    app.run(host="127.0.0.1", port=8888, debug=True)