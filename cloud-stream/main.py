import sys
import asyncio

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import json
import os
import time
import shutil
import socket
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request, UploadFile, File
from fastapi.responses import FileResponse, StreamingResponse, Response, JSONResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles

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


def normalize_track(raw_item):
    raw_item = raw_item or {}
    source = str(raw_item.get("source") or "").strip()
    if source == "apple":
        return {
            "source": "apple",
            "videoId": str(raw_item.get("videoId") or raw_item.get("trackId") or "").strip(),
            "appleUrl": str(raw_item.get("appleUrl") or "").strip(),
            "title": str(raw_item.get("title") or "Sin título").strip(),
            "artist": str(raw_item.get("artist") or "Artista desconocido").strip(),
            "album": str(raw_item.get("album") or "Apple Music").strip(),
            "duration_sec": 0,
            "thumbnail": str(raw_item.get("thumbnail") or "").strip(),
        }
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


async def master_reader(process: asyncio.subprocess.Process):
    assert process.stdout
    try:
        while True:
            chunk = await process.stdout.read(MASTER_CHUNK)
            if not chunk:
                break
            await broadcast(chunk)
    except asyncio.CancelledError:
        return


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

    radio.master_reader_task = asyncio.create_task(master_reader(radio.master))
    asyncio.create_task(drain_process_stderr(radio.master))


async def reset_transport():
    """Stop the active decode/master pipeline and start a clean transport."""
    reader_task = radio.master_reader_task
    radio.master_reader_task = None
    if reader_task and not reader_task.done():
        reader_task.cancel()
        try:
            await reader_task
        except asyncio.CancelledError:
            pass
    if radio.decoder:
        if radio.decoder.stdin:
            try:
                radio.decoder.stdin.close()
            except Exception:
                pass
        await terminate_process(radio.decoder)
        radio.decoder = None
    if radio.master:
        if radio.master.stdin:
            try:
                radio.master.stdin.close()
            except Exception:
                pass
        await terminate_process(radio.master)
        radio.master = None
    radio.recent_chunks.clear()
    await start_master()


async def drain_process_stderr(process):
    if process.stderr:
        while await process.stderr.readline():
            pass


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
        raise RuntimeError("Reproducción externa solo disponible en el reproductor web")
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
                if not radio.notice:
                    radio.notice = f"Fallback: {track.get('title', 'Pista')} ({exc})"
            finally:
                if decoder and radio.decoder is decoder:
                    await terminate_process(decoder)
                    radio.decoder = None
                if generation == radio.play_now_generation:
                    radio.current = None
                if generation == radio.play_now_generation:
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
        try:
            await radio.pcm_pump_task
        except asyncio.CancelledError:
            pass
    if radio.master_reader_task:
        radio.master_reader_task.cancel()
        try:
            await radio.master_reader_task
        except asyncio.CancelledError:
            pass
        radio.master_reader_task = None
    if radio.decoder:
        if radio.decoder.stdin:
            try:
                radio.decoder.stdin.close()
            except Exception:
                pass
        await terminate_process(radio.decoder)
        radio.decoder = None
    if radio.master:
        if radio.master.stdin:
            try:
                radio.master.stdin.close()
            except Exception:
                pass
        await terminate_process(radio.master)
        radio.master = None


app = FastAPI(title="Retro Mix Tape", lifespan=lifespan)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        '<rect width="64" height="64" rx="12" fill="#151515"/>'
        '<circle cx="32" cy="32" r="19" fill="#65de59"/>'
        '<circle cx="32" cy="32" r="5" fill="#151515"/>'
        "</svg>"
    )
    return Response(content=svg, media_type="image/svg+xml")


@app.get("/.well-known/appspecific/com.chrome.devtools.json", include_in_schema=False)
async def chrome_devtools_metadata():
    return {}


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
        try:
            results = await asyncio.to_thread(fallback_search, query)
        except Exception:
            results = []
        if not results:
            radio.notice = f"Busqueda temporalmente no disponible: {exc}"
    search_cache[key] = (time.monotonic(), results)
    return results


def fallback_search(query):
    if not YTMusic:
        return []
    try:
        ytmusic = YTMusic()
        data = ytmusic.search(query, filter="videos", limit=8)
        results = []
        for item in data:
            vid = item.get("videoId")
            if not vid:
                continue
            artists = item.get("artists") or []
            artist = ", ".join(
                a.get("name", "") for a in artists if isinstance(a, dict)
            )
            thumbs = item.get("thumbnails") or []
            seconds = item.get("duration_seconds")
            if seconds is None and item.get("duration"):
                parts = str(item["duration"]).split(":")
                try:
                    seconds = sum(int(v) * (60 ** i) for i, v in enumerate(reversed(parts)))
                except ValueError:
                    seconds = None
            results.append(normalize_track({
                "videoId": vid,
                "title": item.get("title", "").strip() or "Sin titulo",
                "artists": item.get("artists") or ([{"name": artist}] if artist else []),
                "album": item.get("album"),
                "duration_seconds": seconds,
                "thumbnails": thumbs,
                "thumbnail": (thumbs[-1].get("url") if thumbs else ""),
            }))
        return results
    except Exception:
        return []


@app.get("/api/lyrics/{video_id}")
async def lyrics(video_id: str, q: str = ""):
    if not YTMusic:
        return {"available": False, "lyrics": "ytmusicapi no disponible"}

    def _extract_lid(watch):
        lid = watch.get("lyricsBrowseId")
        if lid:
            return lid
        lv = watch.get("lyrics")
        if isinstance(lv, dict):
            lid = lv.get("browseId") or lv.get("lyricsBrowseId")
        elif isinstance(lv, str) and lv:
            lid = lv
        if not lid and watch.get("tracks"):
            tv = watch["tracks"][0].get("lyrics") if watch["tracks"] else None
            if isinstance(tv, dict):
                lid = tv.get("browseId")
            elif isinstance(tv, str) and tv:
                lid = tv
        return lid

    def get():
        ytmusic = YTMusic()
        vids = [video_id]
        if q:
            try:
                sr = ytmusic.search(q, filter="songs", limit=3)
                for r in sr:
                    v = r.get("videoId")
                    if v and v not in vids:
                        vids.append(v)
            except Exception:
                pass
        for vid in vids:
            try:
                watch = ytmusic.get_watch_playlist(videoId=vid) or {}
            except Exception:
                continue
            lid = _extract_lid(watch)
            if not lid:
                continue
            try:
                data = ytmusic.get_lyrics(lid)
            except Exception:
                continue
            if not data:
                continue
            text = data.get("lyrics") if isinstance(data, dict) else data
            if text:
                return {"available": True, "lyrics": text}
        return {"available": False, "lyrics": "Letra no disponible para esta pista"}

    try:
        return await asyncio.to_thread(get)
    except Exception as exc:
        print(f"[lyrics] thread error: {exc}")
        return {"available": False, "lyrics": "Letra no disponible para esta pista"}


@app.get("/api/related/{video_id}")
async def related_tracks(video_id: str, q: str = ""):
    tracks = []
    try:
        tracks = await fill_radio(video_id)
        tracks = [t for t in tracks if t.get("videoId") != video_id]
    except Exception as e:
        print(f"[related] fill_radio failed for {video_id}: {e}")
    if not tracks and q and YTMusic:
        try:
            def search_related():
                ytmusic = YTMusic()
                results = ytmusic.search(q, filter="songs", limit=8)
                out = []
                for item in results:
                    vid = item.get("videoId")
                    if vid and vid != video_id:
                        artists = item.get("artists") or []
                        artist = ", ".join(a.get("name", "") for a in artists if isinstance(a, dict))
                        thumbs = item.get("thumbnails") or []
                        thumb = thumbs[-1].get("url", "") if thumbs else ""
                        out.append(normalize_track({
                            "videoId": vid,
                            "title": item.get("title", ""),
                            "artists": artists,
                            "album": item.get("album"),
                            "duration": item.get("duration"),
                            "duration_sec": parse_duration_label(item.get("duration")),
                            "thumbnail": thumb,
                        }))
                return out
            tracks = await asyncio.to_thread(search_related)
        except Exception:
            pass
    return tracks


@app.get("/api/debug/ytmusic")
async def debug_ytmusic(vid: str = "dQw4w9WgXcQ"):
    result = {"ytmusicapi_available": YTMusic is not None, "video_id": vid}
    if not YTMusic:
        return result
    def test():
        ytmusic = YTMusic()
        out = {}
        try:
            watch = ytmusic.get_watch_playlist(videoId=vid, limit=3)
            out["watch_tracks"] = len(watch.get("tracks", []))
            out["has_lyrics_id"] = bool(watch.get("lyricsBrowseId"))
            lyrics_id = watch.get("lyricsBrowseId")
            if lyrics_id:
                try:
                    data = ytmusic.get_lyrics(lyrics_id)
                    out["lyrics_length"] = len(data.get("lyrics", "")) if data else 0
                except Exception as e:
                    out["lyrics_error"] = str(e)
        except Exception as e:
            out["watch_error"] = str(e)
        try:
            sr = ytmusic.search("test", filter="songs", limit=2)
            out["search_results"] = len(sr)
        except Exception as e:
            out["search_error"] = str(e)
        return out
    try:
        result.update(await asyncio.to_thread(test))
    except Exception as e:
        result["thread_error"] = str(e)
    return result


@app.post("/api/radio/{video_id}")
async def radio_mode(video_id: str):
    radio.radio_enabled = not radio.radio_enabled
    added = []
    if radio.radio_enabled and not radio.queue:
        try:
            tracks = await fill_radio(video_id)
            for t in tracks:
                if t.get("videoId") != video_id:
                    radio.queue.append(t)
                    added.append(t)
        except Exception as exc:
            radio.notice = f"Radio: {exc}"
    return {
        "ok": True,
        "radio": radio.radio_enabled,
        "added": len(added),
        "queue": list(radio.queue),
    }


def validate_track(track):
    source = track.get("source", "youtube")
    if source == "local":
        if not track.get("name"):
            raise HTTPException(400, "Nombre local requerido")
        return {"source": "local", "name": track["name"], "title": track.get("title", track["name"])}
    if source == "apple":
        apple_url = str(track.get("appleUrl") or "").strip()
        if not apple_url:
            raise HTTPException(400, "appleUrl requerido")
        return {
            "source": "apple",
            "videoId": str(track.get("videoId") or track.get("trackId") or "").strip(),
            "appleUrl": apple_url,
            "title": str(track.get("title") or "Apple Music").strip(),
            "artist": str(track.get("artist") or "").strip(),
            "album": str(track.get("album") or "Apple Music").strip(),
            "thumbnail": str(track.get("thumbnail") or "").strip(),
        }
    if not track.get("videoId"):
        raise HTTPException(400, "videoId requerido")
    return {
        "source": "youtube",
        **normalize_track(track),
    }


@app.post("/api/play")
async def play(track: dict):
    normalized = validate_track(track)
    source = normalized.get("source") or track.get("source", "")
    if source == "apple":
        return {
            "ok": True,
            "external": True,
            "message": "Reproducción Apple Music gestionada por el navegador.",
            "current_track": normalize_track(track),
        }
    if source == "youtube" and track.get("external_only"):
        return {
            "ok": True,
            "external": True,
            "message": "Reproducción YouTube gestionada por el navegador.",
            "current_track": normalize_track(track),
        }
    normalized_status = normalize_track(normalized)
    radio.notice = ""
    radio.play_now_generation += 1
    radio.queue.clear()
    radio.queue.append(normalized)
    radio.current = normalized
    radio.seek_seconds = 0
    radio.elapsed_seconds = 0.0
    radio.seek_offset = 0
    radio.started_at = time.time()
    push_history(normalized)
    return {
        "ok": True,
        "external": True,
        "current_track": normalized_status,
        "elapsed_sec": 0,
        "duration_sec": normalized_status.get("duration_sec", 0),
    }


@app.post("/api/local/play")
async def play_local_browser(track: dict):
    normalized = validate_track(track)
    if normalized.get("source") != "local":
        raise HTTPException(400, "Solo se admite reproducción local")

    radio.notice = ""
    radio.play_now_generation += 1
    radio.queue.clear()
    radio.current = normalized
    radio.seek_seconds = 0
    radio.elapsed_seconds = 0.0
    radio.seek_offset = 0
    radio.started_at = time.time()
    if radio.decoder:
        await terminate_process(radio.decoder)
        radio.decoder = None

    normalized_status = normalize_track(normalized)
    return {"ok": True, "current_track": normalized_status}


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
    radio.play_now_generation += 1
    radio.seek_seconds = 0
    radio.elapsed_seconds = 0.0
    radio.seek_offset = 0
    radio.started_at = time.time()
    radio.current = None
    radio.status = "BUFFERING"
    await reset_transport()
    return {"ok": True, "queue": list(radio.queue)}


@app.post("/api/prev")
async def previous_track():
    elapsed = 0
    if radio.status == "LIVE" and radio.started_at:
        elapsed = int(round(radio.seek_offset + max(0, time.time() - radio.started_at)))
    else:
        elapsed = int(round(radio.elapsed_seconds))

    if elapsed > 4 or not radio.history:
        if radio.current:
            radio.queue.appendleft(normalize_track(radio.current))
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
        radio.play_now_generation += 1
        await reset_transport()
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
    radio.play_now_generation += 1
    radio.current = normalize_track(previous)
    await reset_transport()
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
    radio.status = "BUFFERING"
    await reset_transport()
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

    if radio.current:
        push_history(radio.current)
    selected = items[index]
    radio.queue = deque(items[index:])
    radio.current = normalize_track(selected)
    radio.play_now_generation += 1
    radio.recent_chunks.clear()
    radio.elapsed_seconds = 0.0
    radio.seek_seconds = 0
    radio.seek_offset = 0
    radio.started_at = time.time()
    radio.status = "BUFFERING"
    radio.seek_offset = 0
    radio.started_at = time.time()
    radio.status = "BUFFERING"

    for listener_queue in list(radio.listeners.values()):
        while True:
            try:
                listener_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    await reset_transport()

    return {"ok": True, "track": normalize_track(selected)}


@app.get("/api/status")
async def status():
    if radio.current:
        elapsed_real = radio.seek_offset
        if radio.started_at:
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
            entry = {
                "videoId": video_id,
                "source": track.get("source", "youtube"),
                "title": track.get("title", "Sin título"),
                "artist": track.get("artist", ""),
                "album": track.get("album", "Sencillo"),
                "duration": track.get("duration", ""),
                "thumbnail": track.get("thumbnail") or (
                    f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                    if track.get("source") != "apple" else ""
                ),
            }
            if track.get("appleUrl"):
                entry["appleUrl"] = track["appleUrl"]
            tracks.append(entry)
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

    entry = {
        "videoId": video_id,
        "source": track.get("source", "youtube"),
        "title": track.get("title") or "Sin título",
        "artist": track.get("artist") or "Artista desconocido",
        "album": track.get("album") or "Sencillo",
        "duration": track.get("duration") or "",
        "duration_sec": track.get("duration_sec") or 0,
        "thumbnail": track.get("thumbnail") or (
            f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
            if track.get("source") != "apple" else ""
        ),
    }
    if track.get("appleUrl"):
        entry["appleUrl"] = track["appleUrl"]
    tracks.append(entry)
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
    return FileResponse(
        path,
        headers={
            "Accept-Ranges": "bytes",
            "Cache-Control": "public, max-age=86400",
        },
    )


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
    raise HTTPException(
        501,
        "Descarga externa deshabilitada; usa el reproductor YouTube del navegador.",
    )


@app.post("/api/apple/validate")
async def validate_apple_url(payload: dict):
    from urllib.parse import urlparse
    url = str(payload.get("url") or "").strip()
    if not url:
        raise HTTPException(400, "URL requerida")
    parsed = urlparse(url)
    if parsed.hostname not in ("music.apple.com", "embed.music.apple.com"):
        raise HTTPException(400, "Dominio no válido: solo se acepta music.apple.com")
    path = parsed.path.strip("/")
    parts = path.split("/")
    if len(parts) < 3 or not any(seg in parts for seg in ("album", "playlist", "station")):
        raise HTTPException(400, "URL de Apple Music no válida (debe contener /album/, /playlist/ o /station/)")
    embed_url = f"https://embed.music.apple.com/{path}"
    return {"ok": True, "embedUrl": embed_url, "originalUrl": url}


@app.get("/favicon.ico")
async def favicon():
    path = BASE_DIR / "favicon.ico"
    if path.is_file():
        return FileResponse(path, media_type="image/x-icon")
    raise HTTPException(404)


@app.get("/icon-192.png")
async def icon_192():
    return FileResponse(BASE_DIR / "icon-192.png", media_type="image/png")


@app.get("/icon-512.png")
async def icon_512():
    return FileResponse(BASE_DIR / "icon-512.png", media_type="image/png")


@app.get("/health")
async def health():
    return {"ok": True, "cookies": COOKIES_ACTIVE}


def _get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


@app.get("/api/info")
async def server_info():
    ip = _get_local_ip()
    port = int(os.environ.get("PORT", 5050))
    url = f"http://{ip}:{port}"
    return {
        "ip": ip,
        "port": port,
        "url": url,
        "listeners": len(radio.listeners),
        "status": radio.status,
    }


@app.get("/manifest.json")
async def pwa_manifest():
    return JSONResponse({
        "name": "MIX_TAPE PLAYER",
        "short_name": "MixTape",
        "description": "Reproductor de musica retro — sin fines de lucro, para todos.",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#121212",
        "theme_color": "#1db954",
        "orientation": "portrait-primary",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
        ],
    })


@app.get("/sw.js")
async def service_worker():
    sw_code = """
const CACHE='mixtape-v2';
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(
  caches.keys().then(ks=>{
    const hadOld=ks.some(k=>k!==CACHE);
    return Promise.all(ks.filter(k=>k!==CACHE).map(k=>caches.delete(k)))
    .then(()=>self.clients.claim())
    .then(()=>{if(hadOld)self.clients.matchAll({type:'window'}).then(cs=>cs.forEach(c=>{try{c.navigate(c.url)}catch(e){}}))});
  })
));
self.addEventListener('fetch', e => {
  if (e.request.url.includes('/stream') || e.request.url.includes('/api/')) return;
  if (e.request.mode === 'navigate') {
    e.respondWith(fetch(e.request).catch(() => caches.match(e.request)));
    return;
  }
  e.respondWith(
    caches.match(e.request).then(r => r || fetch(e.request).then(resp => {
      if (resp.status === 200) {
        const c = resp.clone();
        caches.open(CACHE).then(cache => cache.put(e.request, c));
      }
      return resp;
    })).catch(() => caches.match('/'))
  );
});
"""
    return Response(
        content=sw_code.strip(),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 5050))
    print(f"\n  MIX_TAPE PLAYER")
    print(f"  Local:   http://127.0.0.1:{port}")
    try:
        ip = _get_local_ip()
        print(f"  Red:     http://{ip}:{port}")
        print(f"\n  Comparte este enlace para que otros se unan desde su celular.")
    except Exception:
        pass
    print(f"  Sin fines de lucro. Hecho con amor.\n")
    uvicorn.run(app, host="0.0.0.0", port=port)
