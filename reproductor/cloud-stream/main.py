import sys
import asyncio

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import json
import os
import time
import shutil
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, UploadFile, File
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from yt_dlp import YoutubeDL

try:
    from ytmusicapi import YTMusic
except ImportError:
    YTMusic = None


BASE_DIR = Path(__file__).resolve().parent
MUSIC_DIR = BASE_DIR / "musica"
MUSIC_DIR.mkdir(exist_ok=True)
PLAYLISTS_FILE = BASE_DIR / "playlists.json"
COOKIES_FILE = "/tmp/cookies.txt"

PCM_RATE = 44100
PCM_CHANNELS = 2
PCM_BYTES_PER_SECOND = PCM_RATE * PCM_CHANNELS * 2
PCM_CHUNK = 32768
MASTER_CHUNK = 32768
PREBUFFER_BLOCKS = 5
MAX_QUEUE = 100
MAX_LISTENERS = 250

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def prepare_cookies():
    value = os.getenv("YOUTUBE_COOKIES", "").strip()
    if not value:
        return False
    try:
        Path(COOKIES_FILE).write_text(value + "\n", encoding="utf-8")
        os.chmod(COOKIES_FILE, 0o600)
        return True
    except OSError as exc:
        print(f"[cookies] {exc}", file=sys.stderr)
        return False


COOKIES_ACTIVE = prepare_cookies()


def resolve_ffmpeg():
    return (
        shutil.which("ffmpeg")
        or next((p for p in (
            r"C:\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files\Gyan\FFmpeg\bin\ffmpeg.exe",
            r"C:\Program Files\Synfig\bin\ffmpeg.exe",
        ) if Path(p).is_file()), None)
    )


class RadioState:
    def __init__(self):
        self.queue: deque[dict] = deque()
        self.listeners: dict[str, asyncio.Queue] = {}
        self.listener_counter = 0
        self.current: Optional[dict] = None
        self.status = "IDLE"
        self.notice = ""
        self.radio_enabled = False
        self.start_time = 0.0
        self.master: Optional[asyncio.subprocess.Process] = None
        self.master_reader_task: Optional[asyncio.Task] = None
        self.pcm_pump_task: Optional[asyncio.Task] = None
        self.recent_chunks = deque(maxlen=PREBUFFER_BLOCKS)
        self.stop_requested = False
        self.decoder: Optional[asyncio.subprocess.Process] = None
        self.seek_seconds: Optional[int] = None
        self.next_requested = False
        self.elapsed_seconds = 0.0
        self.started_at = 0.0
        self.seek_offset = 0
        self.play_now_generation = 0
        self.history = []


radio = RadioState()
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
search_cache: dict[str, tuple[float, list[dict]]] = {}
url_cache: dict[str, tuple[float, str]] = {}


def normalize_track(raw_item):
    raw_item = raw_item or {}
    video_id = str(
        raw_item.get("videoId")
        or raw_item.get("id")
        or raw_item.get("video_id")
        or ""
    ).strip()

    artists = raw_item.get("artists") or []
    if isinstance(artists, list):
        artist = ", ".join(
            str(a.get("name", "")).strip()
            for a in artists
            if isinstance(a, dict) and str(a.get("name", "")).strip()
        )
    else:
        artist = str(raw_item.get("artist") or "").strip()
    artist = artist or str(raw_item.get("artist") or "").strip() or "Artista desconocido"

    album_data = raw_item.get("album")
    if isinstance(album_data, dict):
        album = str(album_data.get("name") or "Sencillo").strip()
    else:
        album = str(raw_item.get("album") or "Sencillo").strip() or "Sencillo"

    duration_sec = raw_item.get("duration_sec")
    if duration_sec in (None, ""):
        duration_sec = raw_item.get("duration_seconds")
    if duration_sec in (None, ""):
        duration_sec = raw_item.get("duration")
    if isinstance(duration_sec, str):
        duration_sec = parse_duration_label(duration_sec)
    try:
        duration_sec = max(0, int(duration_sec or 0))
    except (TypeError, ValueError):
        duration_sec = 0

    thumbnails = raw_item.get("thumbnails") or []
    thumbnail = raw_item.get("thumbnail") or ""
    if not thumbnail and isinstance(thumbnails, list) and thumbnails:
        thumbnail = thumbnails[-1].get("url", "") if isinstance(thumbnails[-1], dict) else ""
    if not thumbnail:
        thumbnail = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

    title = str(raw_item.get("title") or "Sin título").strip()
    return {
        "videoId": video_id,
        "title": title,
        "artist": artist,
        "album": album,
        "duration_sec": duration_sec,
        "thumbnail": thumbnail,
    }


def push_history(track):
    if not track:
        return
    normalized = normalize_track(track)
    if not normalized.get("videoId"):
        return
    if radio.history and radio.history[-1].get("videoId") == normalized.get("videoId"):
        return
    radio.history.append(normalized)
    if len(radio.history) > 30:
        del radio.history[:-30]


def yt_options(extra=None):
    options = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 3,
        "socket_timeout": 30,
        "http_headers": {"User-Agent": USER_AGENT},
        "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
    }
    if COOKIES_ACTIVE:
        options["cookiefile"] = COOKIES_FILE
    if extra:
        options.update(extra)
    return options


def parse_duration_label(value):
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str):
        return 0
    parts = value.strip().split(":")
    try:
        numbers = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(numbers) == 2:
        return numbers[0] * 60 + numbers[1]
    if len(numbers) == 3:
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    return 0


def default_playlists():
    return [
        {
            "id": "favorites",
            "name": "Canciones Favoritas",
            "description": "Tus canciones guardadas con ♥",
            "dedication": "Tus canciones guardadas con ♥",
            "protected": True,
            "isFavorite": True,
            "tracks": [],
        },
        {
            "id": "gift",
            "name": "Mixtape de Regalo",
            "description": "Una mezcla hecha especialmente para ti.",
            "dedication": "Una mezcla hecha especialmente para ti.",
            "protected": False,
            "tracks": [],
        },
    ]


def load_playlists():
    if not PLAYLISTS_FILE.exists():
        save_playlists(default_playlists())
        return default_playlists()
    try:
        data = json.loads(PLAYLISTS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not data:
            data = default_playlists()
        defaults = {p["id"]: p for p in default_playlists()}
        for required_id in ("favorites", "gift"):
            if not any(p.get("id") == required_id for p in data):
                data.append(defaults[required_id])
        data.sort(key=lambda p: (p.get("id") != "favorites", p.get("id") != "gift"))
        save_playlists(data)
        return data
    except (OSError, json.JSONDecodeError):
        save_playlists(default_playlists())
        return default_playlists()


def save_playlists(playlists):
    PLAYLISTS_FILE.write_text(
        json.dumps(playlists, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


async def broadcast(chunk: bytes):
    radio.recent_chunks.append(chunk)
    for listener_queue in list(radio.listeners.values()):
        try:
            listener_queue.put_nowait(chunk)
        except asyncio.QueueFull:
            try:
                listener_queue.get_nowait()
                listener_queue.put_nowait(chunk)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass


async def master_reader():
    process = radio.master
    assert process and process.stdout
    try:
        while True:
            chunk = await process.stdout.read(MASTER_CHUNK)
            if not chunk:
                await asyncio.sleep(0)
                continue
            await broadcast(chunk)
    finally:
        pass


async def terminate_process(process: Optional[asyncio.subprocess.Process]):
    if process is None or process.returncode is not None:
        return
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), 3)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()


async def start_master():
    if radio.master and radio.master.returncode is None:
        return
    ffmpeg = resolve_ffmpeg()
    if not ffmpeg:
        radio.notice = "FFmpeg no encontrado; instálalo y agrega su carpeta bin a PATH"
        radio.status = "IDLE"
        return

    try:
        radio.master = await asyncio.create_subprocess_exec(
        ffmpeg,
        "-v", "error",
        "-nostdin",
        "-f", "s16le",
        "-ar", str(PCM_RATE),
        "-ac", str(PCM_CHANNELS),
        "-i", "pipe:0",
        "-b:a", "128k",
        "-ar", str(PCM_RATE),
        "-ac", str(PCM_CHANNELS),
        "-f", "mp3",
        "-flush_packets", "1",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        )
    except (FileNotFoundError, OSError) as exc:
        radio.notice = f"FFmpeg no pudo iniciarse: {exc}"
        radio.master = None
        return

    radio.master_reader_task = asyncio.create_task(master_reader())
    asyncio.create_task(drain_process_stderr(radio.master))


async def drain_process_stderr(process):
    if process.stderr:
        while await process.stderr.readline():
            pass


def extract_direct_url(video_id):
    key = video_id
    cached = url_cache.get(key)
    if cached and time.monotonic() - cached[0] < 480:
        return cached[1]

    url = video_id if video_id.startswith("http") else f"https://www.youtube.com/watch?v={video_id}"

    attempts = (
        {
            "format": "bestaudio/best",
            "extractor_args": {
                "youtube": {"player_client": ["android_music", "android"]}
            },
        },
        {
            "format": "bestaudio/best",
            "extractor_args": {
                "youtube": {"player_client": ["ios", "tv"]}
            },
        },
        {},
    )

    last_error = None
    for attempt in attempts:
        try:
            opts = yt_options({"skip_download": True})
            opts.update(attempt)
            if not attempt:
                opts.pop("extractor_args", None)
                opts.pop("format", None)
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)

            direct = info.get("url")
            if not direct:
                formats = [
                    fmt for fmt in (info.get("formats") or [])
                    if fmt.get("url") and fmt.get("acodec") not in (None, "none")
                ]
                if not formats:
                    raise RuntimeError("No se encontro una pista de audio")
                formats.sort(
                    key=lambda fmt: fmt.get("abr") or fmt.get("tbr") or 0,
                    reverse=True,
                )
                direct = formats[0]["url"]

            url_cache[key] = (time.monotonic(), direct)
            return direct
        except Exception as exc:
            last_error = exc

    raise RuntimeError(f"No fue posible extraer audio: {last_error}")


async def get_direct_url(video_id):
    return await asyncio.to_thread(extract_direct_url, video_id)


async def fill_radio(video_id):
    if not YTMusic or not video_id:
        return []

    def get():
        ytmusic = YTMusic()
        playlist = ytmusic.get_watch_playlist(videoId=video_id, limit=10)
        tracks = []
        for item in playlist.get("tracks", []) or []:
            vid = item.get("videoId")
            if vid:
                thumbnails = item.get("thumbnail") or item.get("thumbnails") or []
                thumbnail = ""
                if isinstance(thumbnails, list) and thumbnails:
                    thumbnail = thumbnails[-1].get("url", "") if isinstance(thumbnails[-1], dict) else ""
                elif isinstance(thumbnails, str):
                    thumbnail = thumbnails
                artists = item.get("artists") or []
                artist = ", ".join(
                    a.get("name", "") for a in artists if isinstance(a, dict)
                )
                duration_sec = parse_duration_label(item.get("length") or item.get("duration"))
                tracks.append(normalize_track({
                    "videoId": vid,
                    "title": item.get("title", "YouTube"),
                    "artists": item.get("artists") or ([{"name": artist}] if artist else []),
                    "album": item.get("album"),
                    "duration": item.get("length") or item.get("duration"),
                    "duration_sec": duration_sec,
                    "thumbnail": thumbnail,
                    "thumbnails": item.get("thumbnails") or [],
                }))
        return tracks[:10]

    return await asyncio.to_thread(get)


async def decoder_stdout(track, seek_seconds=0):
    ffmpeg = resolve_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("FFmpeg no encontrado")
    if track.get("source") == "local":
        path = (MUSIC_DIR / track["name"]).resolve()
        if MUSIC_DIR.resolve() not in path.parents or not path.is_file():
            raise RuntimeError("Archivo local no encontrado")
        args = [
            ffmpeg, "-v", "error", "-nostdin",
            *(["-ss", str(seek_seconds)] if seek_seconds > 0 else []),
            "-i", str(path),
            "-vn", "-ar", str(PCM_RATE), "-ac", str(PCM_CHANNELS),
            "-f", "s16le", "pipe:1",
        ]
    else:
        direct = await get_direct_url(track["videoId"])
        args = [
            ffmpeg, "-v", "error", "-nostdin",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
            *(["-ss", str(seek_seconds)] if seek_seconds > 0 else []),
            "-i", direct,
            "-vn", "-ar", str(PCM_RATE), "-ac", str(PCM_CHANNELS),
            "-f", "s16le", "pipe:1",
        ]
    return await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def write_pcm(chunk):
    process = radio.master
    if not process or not process.stdin:
        await start_master()
        process = radio.master
    if not process or not process.stdin:
        await asyncio.sleep(0)
        return
    try:
        process.stdin.write(chunk)
        await process.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        await terminate_process(process)
        radio.master = None
        await start_master()


async def pcm_pump():
    silence = bytes(PCM_CHUNK)
    while True:
        if radio.stop_requested:
            radio.stop_requested = False
            radio.queue.clear()
            radio.current = None
            radio.status = "IDLE"

        track = radio.queue.popleft() if radio.queue else None
        if track:
            generation = radio.play_now_generation
            radio.current = track
            radio.status = "BUFFERING"
            radio.start_time = time.monotonic()
            decoder = None
            try:
                seek = radio.seek_seconds or 0
                radio.seek_seconds = None
                radio.elapsed_seconds = float(seek)
                radio.seek_offset = seek
                radio.started_at = time.time()
                while True:
                    decoder = await decoder_stdout(track, seek)
                    radio.decoder = decoder
                    radio.status = "LIVE"
                    assert decoder.stdout
                    while True:
                        pcm = await decoder.stdout.read(PCM_CHUNK)
                        if not pcm:
                            break
                        if generation != radio.play_now_generation:
                            break
                        radio.elapsed_seconds += len(pcm) / PCM_BYTES_PER_SECOND
                        started = time.monotonic()
                        await write_pcm(pcm)
                        elapsed = time.monotonic() - started
                        delay = len(pcm) / PCM_BYTES_PER_SECOND - elapsed
                        if delay > 0:
                            await asyncio.sleep(delay)
                    if radio.seek_seconds is not None:
                        seek = radio.seek_seconds
                        radio.seek_seconds = None
                        radio.elapsed_seconds = float(seek)
                        continue
                    if generation != radio.play_now_generation:
                        break
                    break
            except Exception as exc:
                radio.notice = f"Fallback: {track.get('title', 'Pista')} ({exc})"
            finally:
                if decoder:
                    await terminate_process(decoder)
                radio.decoder = None
                radio.current = None
                radio.status = "IDLE"
            if radio.radio_enabled:
                try:
                    for item in await fill_radio(track.get("videoId")):
                        radio.queue.append(item)
                except Exception as exc:
                    radio.notice = f"Radio: {exc}"
            continue

        if radio.radio_enabled and radio.current:
            pass
        radio.status = "IDLE"
        started = time.monotonic()
        await write_pcm(silence)
        elapsed = time.monotonic() - started
        delay = len(silence) / PCM_BYTES_PER_SECOND - elapsed
        if delay > 0:
            await asyncio.sleep(delay)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await start_master()
    radio.pcm_pump_task = asyncio.create_task(pcm_pump())
    yield
    if radio.pcm_pump_task:
        radio.pcm_pump_task.cancel()
    if radio.master:
        await terminate_process(radio.master)
    if radio.master_reader_task:
        radio.master_reader_task.cancel()


app = FastAPI(title="Retro Mix Tape", lifespan=lifespan)


@app.get("/")
async def index(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"request": request},
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


def format_duration(value):
    try:
        seconds = int(value or 0)
    except (TypeError, ValueError):
        return ""
    return f"{seconds // 60}:{seconds % 60:02d}"


@app.get("/api/search")
async def search(q: str = ""):
    query = q.strip()
    if not query:
        raise HTTPException(400, "Consulta requerida")
    key = query.casefold()
    cached = search_cache.get(key)
    if cached and time.monotonic() - cached[0] < 600:
        return cached[1]

    def ytmusic_search():
        if not YTMusic:
            raise RuntimeError("ytmusicapi no disponible")
        ytmusic = YTMusic()
        data = ytmusic.search(query, filter="songs", limit=8)
        results = []
        for item in data:
            vid = item.get("videoId")
            if not vid:
                continue
            artists = item.get("artists") or []
            artist = ", ".join(
                a.get("name", "") for a in artists if isinstance(a, dict)
            )
            album_data = item.get("album")
            album = album_data.get("name", "Sencillo") if isinstance(album_data, dict) else "Sencillo"
            thumbs = item.get("thumbnails") or []
            seconds = item.get("duration_seconds")
            if seconds is None and item.get("duration"):
                parts = str(item["duration"]).split(":")
                try:
                    seconds = sum(int(v) * (60 ** i) for i, v in enumerate(reversed(parts)))
                except ValueError:
                    seconds = None
            results.append({
                **normalize_track({
                    "videoId": vid,
                    "title": item.get("title", "").strip() or "Sin título",
                    "artists": item.get("artists") or ([{"name": artist}] if artist else []),
                    "album": item.get("album"),
                    "duration_seconds": seconds,
                    "thumbnails": thumbs,
                    "thumbnail": (thumbs[-1].get("url") if thumbs else ""),
                }),
            })
        return results

    try:
        results = await asyncio.to_thread(ytmusic_search)
    except Exception as exc:
        radio.notice = f"ytmusicapi fallo, usando respaldo: {exc}"
        results = await asyncio.to_thread(fallback_search, query)
    search_cache[key] = (time.monotonic(), results)
    return results


def fallback_search(query):
    with YoutubeDL(yt_options({"extract_flat": "in_playlist", "skip_download": True})) as ydl:
        data = ydl.extract_info(f"ytsearch20:{query}", download=False) or {}
    results = []
    for item in data.get("entries", []) or []:
        duration = item.get("duration")
        if not isinstance(duration, (int, float)) or not (45 <= duration <= 600):
            continue
        vid = item.get("id")
        if vid:
            results.append({
                "videoId": vid,
                "title": item.get("title", "YouTube"),
                "duration": format_duration(duration),
                "thumbnail": item.get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            })
            if len(results) >= 8:
                break
    return results


@app.get("/api/lyrics/{video_id}")
async def lyrics(video_id: str):
    if not YTMusic:
        raise HTTPException(503, "ytmusicapi no disponible")

    def get():
        ytmusic = YTMusic()
        watch = ytmusic.get_watch_playlist(videoId=video_id) or {}
        lyrics_id = watch.get("lyricsBrowseId")
        if not lyrics_id:
            lyrics_value = watch.get("lyrics")
            if isinstance(lyrics_value, dict):
                lyrics_id = lyrics_value.get("browseId") or lyrics_value.get("lyricsBrowseId")
            elif isinstance(lyrics_value, str):
                lyrics_id = lyrics_value
        if not lyrics_id and watch.get("tracks"):
            track_value = watch["tracks"][0].get("lyrics")
            lyrics_id = track_value.get("browseId") if isinstance(track_value, dict) else track_value
        if not lyrics_id:
            return {"available": False, "lyrics": "Letra no disponible para esta pista"}
        data = ytmusic.get_lyrics(lyrics_id)
        if not data:
            return {"available": False, "lyrics": "Letra no disponible para esta pista"}
        text = data.get("lyrics") if isinstance(data, dict) else data
        if not text:
            return {"available": False, "lyrics": "Letra no disponible para esta pista"}
        return {"available": True, "lyrics": text}

    try:
        return await asyncio.to_thread(get)
    except Exception as exc:
        raise HTTPException(502, f"No se pudo obtener la letra: {exc}")


@app.post("/api/radio/{video_id}")
async def radio_mode(video_id: str):
    radio.radio_enabled = True
    try:
        tracks = await fill_radio(video_id)
    except Exception as exc:
        radio.notice = f"Radio: {exc}"
        return {"ok": False, "queue": list(radio.queue)}
    for track in tracks:
        if track["videoId"] != video_id and len(radio.queue) < 100:
            radio.queue.append(track)
    return {"ok": True, "added": len(tracks), "queue": list(radio.queue)}


def validate_track(track):
    source = track.get("source", "youtube")
    if source == "local":
        if not track.get("name"):
            raise HTTPException(400, "Nombre local requerido")
        return {"source": "local", "name": track["name"], "title": track.get("title", track["name"])}
    if not track.get("videoId"):
        raise HTTPException(400, "videoId requerido")
    return {
        "source": "youtube",
        **normalize_track(track),
    }


@app.post("/api/play")
async def play(track: dict):
    if len(radio.queue) >= MAX_QUEUE:
        raise HTTPException(429, "Cola llena")

    normalized = validate_track(track)
    if radio.current:
        push_history(radio.current)

    radio.play_now_generation += 1
    radio.queue.clear()
    radio.queue.append(normalized)
    radio.recent_chunks.clear()
    for listener_queue in list(radio.listeners.values()):
        while True:
            try:
                listener_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    radio.seek_seconds = 0
    radio.elapsed_seconds = 0.0
    radio.seek_offset = 0
    radio.started_at = time.time()
    radio.current = normalized

    if radio.decoder:
        await terminate_process(radio.decoder)

    normalized_status = normalize_track(normalized)
    return {
        "ok": True,
        "current_track": normalized_status,
        "elapsed_sec": 0,
        "duration_sec": normalized_status.get("duration_sec", 0),
    }


@app.post("/api/next")
async def next_track():
    if radio.current:
        push_history(radio.current)
    radio.recent_chunks.clear()
    for listener_queue in list(radio.listeners.values()):
        while True:
            try:
                listener_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    if not radio.queue and radio.current and radio.radio_enabled:
        try:
            tracks = await fill_radio(radio.current.get("videoId"))
            if tracks:
                radio.queue.extend(
                    track for track in tracks
                    if track.get("videoId") != radio.current.get("videoId")
                )
        except Exception as exc:
            radio.notice = f"Radio: {exc}"

    radio.next_requested = True
    if radio.decoder:
        await terminate_process(radio.decoder)
    return {"ok": True, "queue": list(radio.queue)}


@app.post("/api/prev")
async def previous_track():
    elapsed = 0
    if radio.status == "LIVE" and radio.started_at:
        elapsed = int(round(radio.seek_offset + max(0, time.time() - radio.started_at)))
    else:
        elapsed = int(round(radio.elapsed_seconds))

    if elapsed > 4 or not radio.history:
        radio.seek_seconds = 0
        radio.elapsed_seconds = 0.0
        radio.seek_offset = 0
        radio.started_at = time.time()
        radio.recent_chunks.clear()
        for listener_queue in list(radio.listeners.values()):
            while True:
                try:
                    listener_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
        if radio.decoder:
            await terminate_process(radio.decoder)
        return {"ok": True, "action": "restart", "queue": list(radio.queue)}

    previous = radio.history.pop()
    if radio.current:
        radio.queue.appendleft(normalize_track(radio.current))

    radio.recent_chunks.clear()
    for listener_queue in list(radio.listeners.values()):
        while True:
            try:
                listener_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    radio.queue.appendleft(normalize_track(previous))
    radio.seek_seconds = 0
    radio.elapsed_seconds = 0.0
    radio.seek_offset = 0
    radio.started_at = time.time()
    if radio.decoder:
        await terminate_process(radio.decoder)
    return {"ok": True, "action": "previous", "track": normalize_track(previous), "queue": list(radio.queue)}


@app.post("/api/seek")
async def seek_track(payload: dict):
    seconds = payload.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise HTTPException(400, "seconds requerido")
    seconds = max(0, int(seconds))
    if not radio.current:
        raise HTTPException(409, "No hay pista activa")

    radio.recent_chunks.clear()
    for listener_queue in list(radio.listeners.values()):
        while True:
            try:
                listener_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    radio.seek_seconds = seconds
    radio.elapsed_seconds = float(seconds)
    radio.seek_offset = seconds
    radio.started_at = time.time()
    if radio.decoder:
        await terminate_process(radio.decoder)
    return {"ok": True, "seconds": seconds}


@app.post("/api/stop")
async def stop():
    radio.stop_requested = True
    radio.queue.clear()
    radio.status = "IDLE"
    return {"ok": True}


@app.delete("/api/queue/{index}")
async def remove_queue(index: int):
    items = list(radio.queue)
    if index < 0 or index >= len(items):
        raise HTTPException(404, "Elemento no encontrado")
    items.pop(index)
    radio.queue = deque(items)
    return {"ok": True}


@app.post("/api/queue/jump/{index}")
async def jump_queue(index: int):
    items = list(radio.queue)
    if index < 0 or index >= len(items):
        raise HTTPException(404, "Canción no encontrada en la cola")

    # Play the selected item and discard anything before it. Anything after
    # it remains available for normal queue playback.
    selected = items[index]
    radio.queue = deque(items[index:])
    if radio.current:
        push_history(radio.current)
    radio.recent_chunks.clear()
    radio.elapsed_seconds = 0.0
    radio.seek_seconds = 0

    for listener_queue in list(radio.listeners.values()):
        while True:
            try:
                listener_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    if radio.decoder:
        await terminate_process(radio.decoder)

    return {"ok": True, "track": selected}


@app.get("/api/status")
async def status():
    if radio.current:
        elapsed_real = radio.seek_offset
        if radio.status == "LIVE" and radio.started_at:
            elapsed_real += max(0, time.time() - radio.started_at)
        elapsed_sec = int(round(elapsed_real))
    else:
        elapsed_sec = 0

    return {
        "esp32": "ONLINE" if radio.listeners else "OFFLINE",
        "listeners": len(radio.listeners),
        "cookies": COOKIES_ACTIVE,
        "notice": radio.notice,
        "current": normalize_track(radio.current) if radio.current else None,
        "current_track": normalize_track(radio.current) if radio.current else None,
        "status": radio.status,
        "elapsed": elapsed_sec,
        "elapsed_sec": elapsed_sec,
        "duration_sec": normalize_track(radio.current).get("duration_sec", 0) if radio.current else 0,
        "queue": list(radio.queue),
        "radio": radio.radio_enabled,
    }


@app.get("/api/state")
async def state():
    return await status()


@app.get("/stream")
async def stream(request: Request):
    if len(radio.listeners) >= MAX_LISTENERS:
        raise HTTPException(503, "Demasiados oyentes")
    radio.listener_counter += 1
    listener_id = f"listener-{radio.listener_counter}"
    listener_queue: asyncio.Queue = asyncio.Queue(maxsize=128)
    radio.listeners[listener_id] = listener_queue
    for chunk in radio.recent_chunks:
        listener_queue.put_nowait(chunk)

    async def generate():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    yield await asyncio.wait_for(listener_queue.get(), timeout=20)
                except asyncio.TimeoutError:
                    yield b""
        finally:
            radio.listeners.pop(listener_id, None)

    return StreamingResponse(
        generate(),
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-cache, no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/playlists")
async def get_playlists():
    playlists = load_playlists()
    return [
        {
            **playlist,
            "tracks": [normalize_track(track) for track in (playlist.get("tracks") or [])],
            "count": len(playlist.get("tracks") or []),
        }
        for playlist in playlists
    ]


@app.post("/api/playlists/{playlist_id}/tracks")
async def add_playlist_track(playlist_id: str, track: dict):
    video_id = str(track.get("videoId") or "").strip()
    if not video_id:
        raise HTTPException(400, "videoId requerido")
    playlists = load_playlists()
    for playlist in playlists:
        if playlist["id"] == playlist_id:
            tracks = playlist.get("tracks") or []
            if any(t.get("videoId") == video_id for t in tracks):
                return playlist
            tracks.append({
                "videoId": video_id,
                "title": track.get("title", "Sin título"),
                "artist": track.get("artist", ""),
                "album": track.get("album", "Sencillo"),
                "duration": track.get("duration", ""),
                "thumbnail": track.get("thumbnail") or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            })
            playlist["tracks"] = tracks
            save_playlists(playlists)
            return playlist
    raise HTTPException(404, "Playlist no encontrada")


@app.delete("/api/playlists/{playlist_id}/tracks/{video_id}")
async def delete_playlist_track(playlist_id: str, video_id: str):
    playlists = load_playlists()
    for playlist in playlists:
        if playlist["id"] == playlist_id:
            tracks = playlist.get("tracks") or []
            new_tracks = [t for t in tracks if str(t.get("videoId")) != video_id]
            if len(new_tracks) == len(tracks):
                raise HTTPException(404, "Canción no encontrada")
            playlist["tracks"] = new_tracks
            save_playlists(playlists)
            return playlist
    raise HTTPException(404, "Playlist no encontrada")


@app.post("/api/playlists")
async def create_playlist(playlist: dict):
    playlists = load_playlists()
    if not str(playlist.get("name", "")).strip():
        raise HTTPException(400, "Nombre requerido")
    item = {
        "id": str(playlist.get("id") or f"pl-{int(time.time() * 1000)}"),
        "name": playlist["name"].strip(),
        "dedication": str(playlist.get("dedication") or ""),
        "tracks": playlist.get("tracks") or [],
    }
    playlists.append(item)
    save_playlists(playlists)
    return item


@app.put("/api/playlists/{playlist_id}")
async def update_playlist(playlist_id: str, playlist: dict):
    playlists = load_playlists()
    for i, item in enumerate(playlists):
        if item["id"] == playlist_id:
            playlists[i].update({k: playlist[k] for k in ("name", "dedication", "tracks") if k in playlist})
            save_playlists(playlists)
            return playlists[i]
    raise HTTPException(404, "Playlist no encontrada")


@app.post("/api/playlists/{playlist_id}/tracks/remove")
async def remove_playlist_track(playlist_id: str, payload: dict):
    index = payload.get("index")
    if isinstance(index, bool) or not isinstance(index, int):
        raise HTTPException(400, "index requerido")
    playlists = load_playlists()
    for playlist in playlists:
        if playlist["id"] == playlist_id:
            tracks = playlist.get("tracks") or []
            if index < 0 or index >= len(tracks):
                raise HTTPException(404, "Canción no encontrada")
            tracks.pop(index)
            playlist["tracks"] = tracks
            save_playlists(playlists)
            return playlist
    raise HTTPException(404, "Playlist no encontrada")


@app.post("/api/playlists/{playlist_id}/tracks/reorder")
async def reorder_playlist_tracks(playlist_id: str, payload: dict):
    tracks = payload.get("tracks")
    if not isinstance(tracks, list):
        raise HTTPException(400, "tracks requerido")
    playlists = load_playlists()
    for playlist in playlists:
        if playlist["id"] == playlist_id:
            playlist["tracks"] = tracks
            save_playlists(playlists)
            return playlist
    raise HTTPException(404, "Playlist no encontrada")


@app.delete("/api/playlists/{playlist_id}")
async def delete_playlist(playlist_id: str):
    if playlist_id == "favorites":
        raise HTTPException(400, "Canciones Favoritas está protegida")
    playlists = load_playlists()
    new = [p for p in playlists if p["id"] != playlist_id]
    if len(new) == len(playlists):
        raise HTTPException(404, "Playlist no encontrada")
    save_playlists(new)
    return {"ok": True}


@app.post("/api/favorites/toggle")
async def toggle_favorite(track: dict):
    video_id = str(track.get("videoId") or track.get("id") or "").strip()
    if not video_id:
        raise HTTPException(400, "videoId requerido")

    playlists = load_playlists()
    favorites = next((p for p in playlists if p.get("id") == "favorites"), None)
    if not favorites:
        favorites = default_playlists()[0]
        playlists.insert(0, favorites)

    tracks = favorites.get("tracks") or []
    existing = next((
        i for i, item in enumerate(tracks)
        if str(item.get("videoId") or item.get("id") or "") == video_id
    ), None)
    if existing is not None:
        tracks.pop(existing)
        favorites["tracks"] = tracks
        save_playlists(playlists)
        favorites_payload = [str(t.get("videoId") or t.get("id") or "") for t in tracks]
        favorites_payload = [favorite_id for favorite_id in favorites_payload if favorite_id]
        return {
            "ok": True,
            "added": False,
            "message": "Quitada de Favoritas",
            "favorited": False,
            "track": track,
            "favorites": favorites_payload,
        }

    tracks.append({
        "videoId": video_id,
        "title": track.get("title") or "Sin título",
        "artist": track.get("artist") or "Artista desconocido",
        "album": track.get("album") or "Sencillo",
        "duration": track.get("duration") or "",
        "duration_sec": track.get("duration_sec") or 0,
        "thumbnail": track.get("thumbnail") or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
    })
    favorites["tracks"] = tracks
    save_playlists(playlists)
    favorites_payload = [str(t.get("videoId") or t.get("id") or "") for t in tracks]
    favorites_payload = [favorite_id for favorite_id in favorites_payload if favorite_id]
    return {
        "ok": True,
        "added": True,
        "message": "Agregada a Canciones Favoritas",
        "favorited": True,
        "track": track,
        "favorites": favorites_payload,
    }


@app.post("/api/playlist/{playlist_id}/play")
async def play_playlist(playlist_id: str):
    for playlist in load_playlists():
        if playlist["id"] == playlist_id:
            for track in reversed(playlist.get("tracks", [])):
                radio.queue.appendleft(validate_track(track))
            return {"ok": True}
    raise HTTPException(404, "Playlist no encontrada")


@app.get("/api/local")
async def local_music():
    return sorted(p.name for p in MUSIC_DIR.iterdir() if p.is_file() and p.suffix.lower() in (".mp3", ".m4a", ".ogg"))


@app.get("/api/local/{filename}")
async def get_local(filename: str):
    path = (MUSIC_DIR / filename).resolve()
    if MUSIC_DIR.resolve() not in path.parents or not path.is_file():
        raise HTTPException(404, "Archivo no encontrado")
    return FileResponse(path)


@app.post("/api/local/upload")
async def upload_local(file: UploadFile = File(...)):
    if not file.filename or Path(file.filename).suffix.lower() not in (".mp3", ".m4a", ".ogg"):
        raise HTTPException(400, "Formato no permitido")
    destination = MUSIC_DIR / Path(file.filename).name
    with destination.open("wb") as output:
        while chunk := await file.read(1024 * 1024):
            output.write(chunk)
    return {"ok": True, "name": destination.name}


@app.post("/api/local/save/{video_id}")
async def save_local(video_id: str):
    def download():
        url = f"https://www.youtube.com/watch?v={video_id}"
        with YoutubeDL(yt_options({
            "format": "bestaudio/best",
            "outtmpl": str(MUSIC_DIR / "%(title)s [%(id)s].%(ext)s"),
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        })) as ydl:
            ydl.download([url])

    asyncio.create_task(asyncio.to_thread(download))
    return {"ok": True}


@app.get("/health")
async def health():
    return {"ok": True, "cookies": COOKIES_ACTIVE}
