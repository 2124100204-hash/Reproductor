# Retro Mix Tape Player

FastAPI + ytmusicapi + yt-dlp + FFmpeg music application.

## Structure

```text
Dockerfile
requirements.txt
main.py
templates/index.html
playlists.json
.gitignore
musica/
```

## Local

```bash
python -m pip install -r requirements.txt
python -m uvicorn main:app --host 0.0.0.0 --port 5000
```

Install FFmpeg and ensure `ffmpeg` is in `PATH`.

## Cookies

Set `YOUTUBE_COOKIES` to the full Netscape `cookies.txt` text. The server writes `/tmp/cookies.txt`. Treat cookies as secrets and never commit them.

## GitHub

```bash
git init
git add .
git commit -m "Add retro cloud radio"
git branch -M main
git remote add origin https://github.com/USER/REPO.git
git push -u origin main
```

## Render

Create a Docker Web Service, set root directory to `cloud-stream` if needed, and deploy. Render provides `PORT`.

## Railway

Deploy from GitHub using the Dockerfile, set root directory if needed, and generate a public domain. Railway provides `PORT`.

## Notes

The stream is best-effort gapless: the next direct URL is prefetched, but truly gap-free transitions require normalized, single-pipeline audio and known durations. The server maintains a continuous MP3 fallback and terminates FFmpeg on track changes.
