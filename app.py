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
os.makedirs(DOWNLOADS, exist_ok=True)

# job_id -> {"title": str, "fmt": "mp3"|"mp4", "path": str}
JOBS = {}

YT_URL_RE = re.compile(
    r"^https?://(www\.|m\.|music\.)?(youtube\.com/(watch\?|shorts/|embed/|live/)|youtu\.be/)\S+",
    re.IGNORECASE,
)


def find_ffmpeg_exe():
    """Find ffmpeg executable via PATH or WinGet packages folder."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        winget_pkg_dir = os.path.join(
            local_app_data, "Microsoft", "WinGet", "Packages"
        )
        if os.path.isdir(winget_pkg_dir):
            for root, _dirs, files in os.walk(winget_pkg_dir):
                if "ffmpeg.exe" in files:
                    return os.path.join(root, "ffmpeg.exe")
                if "ffmpeg" in files and os.name != "nt":
                    return os.path.join(root, "ffmpeg")
    return None


FFMPEG_EXE = find_ffmpeg_exe()
FFMPEG_DIR = os.path.dirname(FFMPEG_EXE) if FFMPEG_EXE else None

if FFMPEG_EXE:
    print(f"[OK] FFmpeg found at: {FFMPEG_EXE}")
else:
    print("[WARNING] FFmpeg not found. Please install FFmpeg via winget.")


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


def ensure_mp4(video_src: str) -> str:
    """Convert/remux downloaded video into .mp4 if needed."""
    if video_src.lower().endswith(".mp4"):
        return video_src

    if not FFMPEG_EXE:
        raise RuntimeError("FFmpeg not found; cannot create MP4")

    dst = os.path.splitext(video_src)[0] + ".mp4"

    # Fast remux (no re-encoding video)
    proc = subprocess.run(
        [
            FFMPEG_EXE,
            "-y",
            "-i", video_src,
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-movflags", "+faststart",
            dst,
        ],
        capture_output=True,
        text=True,
    )

    # Fallback: full transcode if remux fails
    if proc.returncode != 0 or not os.path.exists(dst):
        proc = subprocess.run(
            [
                FFMPEG_EXE,
                "-y",
                "-i", video_src,
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-c:a", "aac",
                "-b:a", "192k",
                "-movflags", "+faststart",
                dst,
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0 or not os.path.exists(dst):
            raise RuntimeError(f"FFmpeg MP4 conversion failed: {proc.stderr[-300:]}")

    return dst


def download_mp3(url: str, workdir: str):
    """Download best audio and convert to MP3 only."""
    ydl_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio",
        "outtmpl": os.path.join(workdir, "%(title)s.%(ext)s"),
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            },
            {
                "key": "FFmpegMetadata",
            },
        ],
        "noplaylist": True,
        "restrictfilenames": True,
        "quiet": False,
        "no_warnings": False,
    }

    if FFMPEG_DIR:
        ydl_opts["ffmpeg_location"] = FFMPEG_DIR

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title") or "audio"

    mp3s = [f for f in os.listdir(workdir) if f.lower().endswith(".mp3")]
    if not mp3s:
        raise RuntimeError("Conversion produced no MP3 file")

    return title, os.path.join(workdir, mp3s[0])


def download_mp4(url: str, workdir: str):
    """Download best video+audio and merge/convert to MP4 only."""
    ydl_opts = {
        "format": "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b[ext=mp4]/b",
        "outtmpl": os.path.join(workdir, "%(title)s.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "restrictfilenames": True,
        "quiet": False,
        "no_warnings": False,
    }

    if FFMPEG_DIR:
        ydl_opts["ffmpeg_location"] = FFMPEG_DIR

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title") or "video"

    video_exts = (".mp4", ".mkv", ".webm", ".mov", ".flv", ".avi")
    videos = [f for f in os.listdir(workdir) if f.lower().endswith(video_exts)]
    if not videos:
        raise RuntimeError("Download produced no video file")

    video_src = os.path.join(workdir, videos[0])
    mp4_src = ensure_mp4(video_src)

    return title, mp4_src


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
        return jsonify(error="Format must be either mp3 or mp4"), 400

    try:
        job_id, title, fmt, path = convert_media(url, fmt)
    except yt_dlp.utils.DownloadError as e:
        return jsonify(error=f"Download failed: {e}"), 502
    except Exception as e:
        return jsonify(error=f"Conversion failed: {e}"), 500

    JOBS[job_id] = {"title": title, "fmt": fmt, "path": path}

    return jsonify(
        job_id=job_id,
        title=title,
        format=fmt,
        download_url=f"/download/{job_id}/{fmt}",
    )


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
        job["path"],
        as_attachment=True,
        download_name=f"{safe_filename(job['title'])}.{fmt}",
        mimetype=mimetype,
    )


if __name__ == "__main__":
    cleanup_old_files()
    app.run(host="127.0.0.1", port=8888, debug=True)