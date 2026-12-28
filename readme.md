# YouTube to MP3 Converter (Localhost)

A simple audio converter tool that converts a YouTube video into a downloadable MP3 & MP4 files just by pasting the link. Everything runs locally on your own machine — no uploads, no external conversion servers.

## Prerequisites

### 1. Install FFmpeg (Required)
FFmpeg is a system binary and cannot be installed via `pip`. You must install it on your operating system first:

- **Windows:** `winget install --id Gyan.FFmpeg -e`
- **macOS:** `brew install ffmpeg`
- **Ubuntu/Debian:** `sudo apt update && sudo apt install -y ffmpeg`

Verify installation:

```bash
ffmpeg -version
pip install -r requirements.txt

### Run the app 
python app.py
### paste this in browser: http://127.0.0.1:5000