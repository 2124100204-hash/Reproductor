import json
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Dict, Optional

from flask import Flask, Response, jsonify, render_template, request
from werkzeug.utils import secure_filename
from yt_dlp import YoutubeDL


BASE_DIR = Path(__file__).resolve().parent
MUSIC_DIR = BASE_DIR / "musica"
MUSIC_DIR.mkdir(parents=True, exist_ok=True)

CHUNK_SIZE = 32 * 1024
LISTEN_QUEUE_SIZE = 256
PREBUFFER_BLOCKS = 5

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024


class RadioState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.listeners: Dict[str, queue.Queue] = {}
        self.listener_counter = 0
        self.current: Optional[str] = None
        self.current_title: Optional[str] = None
        self.current_source = "local"
        self.current_thumbnail: Optional[str] = None
        self.current_youtube_url: Optional[str] = None
        self.current_duration: Optional[float] = None
        self.requested: Optional[dict] = None
        self.interrupt = threading.Event()
        self.recent_chunks = deque(maxlen=PREBUFFER_BLOCKS)


radio = RadioState()


def music_files() -> list[str]:
    try:
        return sorted(
            (p.name for p in MUSIC_DIR.iterdir()
             if p.is_file() and p.suffix.lower() == ".mp3"),
            key=str.lower,
        )
    except OSError:
        return []


def set_current(title: str, source: str, filename: Optional[str] = None,
                thumbnail: Optional[str] = None,
                duration: Optional[float] = None) -> None:
    with radio.lock:
        radio.current = filename
        radio.current_title = title
        radio.current_source = source
        radio.current_thumbnail = thumbnail
        radio.current_duration = duration


def broadcast(chunk: bytes) -> None:
    radio.recent_chunks.append(chunk)
    with radio.lock:
        listeners = list(radio.listeners.items())
    for _, listener_queue in listeners:
        try:
            listener_queue.put_nowait(chunk)
        except queue.Full:
            try:
                listener_queue.get_nowait()
                listener_queue.put_nowait(chunk)
            except (queue.Empty, queue.Full):
                pass


def mp3_duration(path: Path) -> float:
    try:
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            for candidate in (
                r"C:\ffmpeg\bin\ffprobe.exe",
                r"C:\Program Files\Gyan\ffmpeg\bin\ffprobe.exe",
                r"C:\Program Files\Synfig\bin\ffprobe.exe",
            ):
                if Path(candidate).is_file():
                    ffprobe = candidate
                    break
        if not ffprobe:
            return 0
        result = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=10, check=True,
        )
        duration = float(json.loads(result.stdout)["format"]["duration"])
        return duration if duration > 0 else 0
    except (OSError, subprocess.SubprocessError, ValueError,
            KeyError, json.JSONDecodeError):
        return 0


def play_local(path: Path, interrupt: threading.Event) -> None:
    ffmpeg = ffmpeg_executable()
    if ffmpeg is None:
        print("[local] FFmpeg no encontrado", file=sys.stderr)
        return

    proc = subprocess.Popen(
        [
            ffmpeg, "-v", "error", "-nostdin", "-fflags", "+nobuffer",
            "-flags", "low_delay", "-i", str(path),
            "-vn", "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame",
            "-b:a", "128k", "-f", "mp3", "-flush_packets", "1", "pipe:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )

    def stop_on_interrupt() -> None:
        interrupt.wait()
        terminate_process(proc)

    threading.Thread(target=stop_on_interrupt, daemon=True).start()

    try:
        assert proc.stdout is not None
        while not interrupt.is_set():
            chunk = proc.stdout.read(CHUNK_SIZE)
            if not chunk:
                break
            started = time.monotonic()
            broadcast(chunk)
            # FFmpeg no limita necesariamente el stdout a tiempo real.
            # 16 KiB a 128 kbps tarda aproximadamente 1 segundo.
            elapsed = time.monotonic() - started
            paced_delay = len(chunk) * 8 / 128000
            if paced_delay > elapsed:
                time.sleep(paced_delay - elapsed)
    finally:
        terminate_process(proc)


def yt_dlp_json(args: list[str], timeout: int = 60) -> dict:
    command = [sys.executable, "-m", "yt_dlp", "--no-playlist",
               "--skip-download", "-j", *args]
    result = subprocess.run(command, capture_output=True, text=True,
                            timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout)[-1500:])
    return json.loads(result.stdout)


def get_best_audio_url(video_url: str) -> str:
    command = [sys.executable, "-m", "yt_dlp", "--no-playlist",
               "-f", "bestaudio", "-g", video_url]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout)[-1500:])
    lines = [line for line in result.stdout.splitlines() if line.startswith("http")]
    if not lines:
        raise RuntimeError("yt-dlp no devolvio una URL de audio")
    return lines[-1]


def terminate_process(proc: Optional[subprocess.Popen]) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3)


def ffmpeg_executable() -> Optional[str]:
    for candidate in (
        shutil.which("ffmpeg"),
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\Gyan\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\Synfig\bin\ffmpeg.exe",
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def stream_youtube(video_url: str, interrupt: threading.Event) -> bool:
    proc = None
    yt_proc = None
    try:
        audio_url = get_best_audio_url(video_url)
        ffmpeg = ffmpeg_executable()
        if ffmpeg is None:
            raise OSError(
                "FFmpeg no encontrado en PATH; instale una compilacion actual "
                "y reinicie el servidor"
            )
        ffmpeg_command = [
            ffmpeg, "-v", "error", "-nostdin",
            "-reconnect", "1", "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5", "-fflags", "+nobuffer",
            "-flags", "low_delay", "-i", audio_url,
            "-vn", "-ar", "44100", "-ac", "2", "-c:a", "libmp3lame",
            "-b:a", "128k", "-f", "mp3", "-flush_packets", "1", "pipe:1",
        ]
        proc = subprocess.Popen(
            ffmpeg_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )

        # Termina FFmpeg rapidamente si el usuario cambia de pista.
        def stop_on_interrupt() -> None:
            interrupt.wait()
            terminate_process(proc)

        stopper = threading.Thread(target=stop_on_interrupt, daemon=True)
        stopper.start()

        assert proc.stdout is not None
        while not interrupt.is_set():
            chunk = proc.stdout.read(CHUNK_SIZE)
            if not chunk:
                break
            started = time.monotonic()
            broadcast(chunk)
            elapsed = time.monotonic() - started
            paced_delay = len(chunk) * 8 / 128000
            if paced_delay > elapsed:
                time.sleep(paced_delay - elapsed)
        return proc.wait(timeout=3) == 0
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"[stream_youtube] {exc}", file=sys.stderr)
        return False
    finally:
        terminate_process(proc)
        terminate_process(yt_proc)


def broadcaster() -> None:
    local_index = 0
    while True:
        with radio.lock:
            request = radio.requested
            radio.requested = None

        if request:
            radio.interrupt.clear()
            kind = request.get("kind")
            if kind == "youtube":
                title = request.get("title", "YouTube")
                set_current(
                    title, "youtube", thumbnail=request.get("thumbnail"),
                    duration=request.get("duration"),
                )
                stream_youtube(request["url"], radio.interrupt)
            else:
                name = request.get("name")
                files = music_files()
                if name in files:
                    path = MUSIC_DIR / name
                    set_current(
                        Path(name).stem, "local", name,
                        duration=mp3_duration(path),
                    )
                    radio.interrupt.clear()
                    play_local(path, radio.interrupt)
            radio.interrupt.clear()
            continue

        files = music_files()
        if not files:
            set_current("Sin canciones locales", "local")
            time.sleep(1)
            continue

        name = files[local_index % len(files)]
        local_index = (local_index + 1) % len(files)
        path = MUSIC_DIR / name
        set_current(
            Path(name).stem, "local", name,
            duration=mp3_duration(path),
        )
        radio.interrupt.clear()
        try:
            play_local(path, radio.interrupt)
        except (OSError, ZeroDivisionError):
            time.sleep(0.5)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/search")
def search():
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"error": "Consulta requerida"}), 400

    try:
        options = {
            "no_playlist": True,
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "in_playlist",
            "socket_timeout": 30,
        }
        with YoutubeDL(options) as ydl:
            data = ydl.extract_info(f"ytsearch20:{query}", download=False)
    except Exception as exc:
        print(f"[search] {exc}", file=sys.stderr, flush=True)
        return jsonify({"error": "No se pudo buscar en YouTube"}), 502

    print(f"[search] entries={len((data or {}).get('entries', []))}",
          file=sys.stderr, flush=True)

    output = []
    for entry in data.get("entries", [])[:20]:
        video_id = entry.get("id")
        output.append({
            "id": video_id,
            "title": entry.get("title"),
            "duration": entry.get("duration"),
            "thumbnail": entry.get("thumbnail")
                         or (f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                             if video_id else None),
            "url": (f"https://www.youtube.com/watch?v={video_id}"
                    if video_id else entry.get("url")),
        })
    return jsonify(output)


@app.route("/stream")
def stream():
    with radio.lock:
        radio.listener_counter += 1
        listener_id = f"listener-{radio.listener_counter}"
        listener_queue: queue.Queue = queue.Queue(maxsize=LISTEN_QUEUE_SIZE)
        radio.listeners[listener_id] = listener_queue
        for chunk in radio.recent_chunks:
            listener_queue.put_nowait(chunk)
        # Cabecera de MP3 vacia: permite que algunos navegadores reconozcan
        # la fuente aunque el productor ya haya avanzado al medio de la pista.
        listener_queue.put(b"ID3\x04\x00\x00\x00\x00\x00\x00")

    def generate():
        try:
            while True:
                try:
                    yield listener_queue.get(timeout=20)
                except queue.Empty:
                    yield b""
        finally:
            with radio.lock:
                radio.listeners.pop(listener_id, None)

    return Response(generate(), headers={
        "Content-Type": "audio/mpeg",
        "Cache-Control": "no-cache, no-store",
        "Connection": "keep-alive",
        "Transfer-Encoding": "chunked",
        "X-Accel-Buffering": "no",
    })


@app.route("/api/state")
def api_state():
    with radio.lock:
        state = {
            "current": radio.current_title,
            "source": radio.current_source,
            "filename": radio.current,
            "thumbnail": radio.current_thumbnail,
            "duration": radio.current_duration,
        }
    return jsonify({**state, "songs": music_files()})


@app.route("/api/play", methods=["POST"])
def api_play():
    data = request.get_json(silent=True) or {}
    name = secure_filename(str(data.get("name", "")))
    if name not in music_files():
        return jsonify({"error": "Cancion no encontrada"}), 404
    with radio.lock:
        radio.requested = {"kind": "local", "name": name}
    radio.interrupt.set()
    return jsonify({"ok": True})


@app.route("/api/youtube/play", methods=["POST"])
def youtube_play():
    data = request.get_json(silent=True) or {}
    url = str(data.get("url", "")).strip()
    title = str(data.get("title", "YouTube")).strip()
    thumbnail = str(data.get("thumbnail", "")).strip() or None
    try:
        duration = float(data.get("duration")) if data.get("duration") is not None else None
    except (TypeError, ValueError):
        duration = None
    if not url:
        return jsonify({"error": "URL requerida"}), 400
    if not (url.startswith("http://") or url.startswith("https://")):
        return jsonify({"error": "URL de YouTube invalida"}), 400
    with radio.lock:
        radio.current_youtube_url = url
        radio.requested = {
            "kind": "youtube", "url": url, "title": title,
            "thumbnail": thumbnail, "duration": duration,
        }
    radio.interrupt.set()
    return jsonify({"ok": True})


@app.route("/api/next", methods=["POST"])
def next_track():
    files = music_files()
    if not files:
        return jsonify({"error": "No hay canciones locales"}), 404
    with radio.lock:
        try:
            index = files.index(radio.current) if radio.current in files else -1
        except (ValueError, TypeError):
            index = -1
    with radio.lock:
        radio.requested = {"kind": "local", "name": files[(index + 1) % len(files)]}
    radio.interrupt.set()
    return jsonify({"ok": True})


@app.route("/api/save", methods=["POST"])
def save_current():
    data = request.get_json(silent=True) or {}
    url = str(data.get("url", "")).strip()
    if not url:
        with radio.lock:
            url = radio.current_youtube_url or ""
    if not (url.startswith("http://") or url.startswith("https://")):
        return jsonify({"error": "URL de YouTube actual requerida"}), 400

    with radio.lock:
        title = radio.current_title or "YouTube"

    def download() -> None:
        command = [
            sys.executable, "-m", "yt_dlp", "--no-playlist",
            "--extract-audio", "--audio-format", "mp3",
            "--audio-quality", "0", "--restrict-filenames",
            "-o", str(MUSIC_DIR / "%(title)s [%(id)s].%(ext)s"), url,
        ]
        subprocess.run(command, capture_output=True, text=True, timeout=300)

    threading.Thread(target=download, daemon=True,
                     name="youtube-cache-download").start()
    return jsonify({"ok": True, "title": title})


@app.route("/api/upload", methods=["POST"])
def upload():
    uploaded = request.files.get("file")
    if uploaded is None or not uploaded.filename:
        return jsonify({"error": "Archivo requerido"}), 400
    filename = secure_filename(uploaded.filename)
    if not filename.lower().endswith(".mp3"):
        return jsonify({"error": "Solo se permiten MP3"}), 400
    uploaded.save(MUSIC_DIR / filename)
    return jsonify({"ok": True})


threading.Thread(target=broadcaster, daemon=True).start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, threaded=True, debug=False)
