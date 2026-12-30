"""SongsFetch - Flask web application for music search and download."""

import os

# Patch before anything loads ssl or requests, or HTTPS fails with RecursionError.
os.environ.setdefault("EVENTLET_NO_GREENDNS", "yes")  # same as in Docker
try:
    import eventlet
    eventlet.monkey_patch()
    from eventlet import tpool
    _async_mode = "eventlet"
    _run_off_main_thread = tpool.execute
except Exception:
    _async_mode = "threading"

    def _run_off_main_thread(function, *args):
        return function(*args)

import hmac
import hashlib
import json
import logging
import re
import time
import uuid
from datetime import datetime
from threading import Lock, Thread
from urllib.parse import urlsplit

from flask import Flask, render_template, request, jsonify, redirect, send_file
from flask_socketio import SocketIO, emit
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.wsgi import FileWrapper

import requests as http_requests

from backend.songlink import SongLinkClient, is_music_url, parse_music_url
from backend.lyrics import LyricsClient
from backend.search import classify_search_error
from backend.downloader import DownloadManager, check_options
from backend.musicbrainz import MusicBrainzClient
from backend.youtube import YouTubeDownloader
from backend.proxy_config import disable_unreachable_local_proxies
from backend.upstream_proxy_registry import refresh_registry, updated_at, REGISTRY_SOURCE_REPO
from backend import analysis, resample, filemanager, history, tidal

# If shell proxy variables point to an unavailable localhost proxy,
# clear them so requests can use direct connections.
disable_unreachable_local_proxies()

RELEASE_URL = "https://api.github.com/repos/Okami6997/MusicSearch/releases/latest"


def _version_numbers(text: str) -> tuple[int, ...] | None:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text)
    return tuple(map(int, match.groups())) if match else None


def _read_version() -> str:
    try:
        with open(os.path.join(os.path.dirname(__file__), "version.txt"), encoding="utf-8") as fh:
            version = fh.read().strip()
    except (OSError, UnicodeDecodeError):
        return "unknown"
    return version if _version_numbers(version) else "unknown"


VERSION = _read_version()

app = Flask(__name__)
app.config["SECRET_KEY"] = os.urandom(32).hex()
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
# Socket.IO runs outside ProxyFix, so it must read the forwarded headers itself.
socketio = SocketIO(app, cors_trust_forwarded_headers=True, async_mode=_async_mode, ping_timeout=60)

# ── Global state ─────────────────────────────────────────────

songlink_client = SongLinkClient()
lyrics_client = LyricsClient()
musicbrainz_client = MusicBrainzClient()
download_manager: DownloadManager | None = None

DEFAULT_DIR = os.environ.get("SONGSFETCH_OUTPUT_DIR") or os.path.join(os.path.expanduser("~"), "Music", "SongsFetch")
SETTINGS_FILE = os.path.join(
    os.environ.get("SONGSFETCH_DATA_DIR") or os.path.dirname(__file__), ".songsfetch-settings.json"
)
QUEUE_FILE = os.path.join(os.path.dirname(SETTINGS_FILE), ".songsfetch-queue.json")
QUEUE_SAVE_INTERVAL = 1  # seconds
DEFAULT_SETTINGS = {
    "output_dir": DEFAULT_DIR,
    "preferred_source": "tidal",
    "quality": "LOSSLESS",
    "embed_lyrics": True,
    "auto_resample": True,
}
settings = DEFAULT_SETTINGS.copy()
scheduler_jobs: dict[str, dict] = {}
scheduler_lock = Lock()
_scheduler_running = False
_scheduler_thread: Thread | None = None
# The text that the queue file has. No file is the same as an empty queue.
_queue_written = json.dumps({"downloads": [], "schedules": []})
_queue_error = ""


def _load_settings() -> dict:
    loaded = DEFAULT_SETTINGS.copy()
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            loaded.update({k: data[k] for k in DEFAULT_SETTINGS if k in data})
    except Exception:
        pass
    return loaded


def _save_settings() -> None:
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as fh:
            json.dump(settings, fh, indent=2, sort_keys=True)
    except Exception as e:
        app.logger.warning("Could not save settings to %s: %s", SETTINGS_FILE, e)


def _write_file(path: str, text: str) -> None:
    """Replace a file as a whole: a stop in the middle leaves the old one."""
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(temp, path)


def _save_queue() -> None:
    """Write the download queue and the schedules, if they changed."""
    global _queue_written, _queue_error
    try:
        with scheduler_lock:
            # A completed job is in the operations history.
            schedules = [dict(j) for j in scheduler_jobs.values() if j["status"] != "completed"]
        text = json.dumps({"downloads": download_manager.saved_tasks(), "schedules": schedules})
        if text != _queue_written:
            _run_off_main_thread(_write_file, QUEUE_FILE, text)
            _queue_written = text
        _queue_error = ""
    except Exception as e:
        if str(e) != _queue_error:
            _queue_error = str(e)
            app.logger.warning("Could not save the queue to %s: %s", QUEUE_FILE, e)


def _restore_queue() -> None:
    global _queue_written
    try:
        with open(QUEUE_FILE, "r", encoding="utf-8") as fh:
            text = fh.read()
        data = json.loads(text)
        downloads, schedules = data["downloads"], data["schedules"]
        if not (isinstance(downloads, list) and isinstance(schedules, list)):
            raise ValueError("not a queue file")
    except FileNotFoundError:
        return
    except Exception as e:
        app.logger.warning("Could not read the queue from %s: %s", QUEUE_FILE, e)
        return
    _queue_written = text
    for saved in schedules:
        try:
            job = dict(saved)
            # A job without these would stop the scheduler or the list of jobs.
            datetime.fromtimestamp(job["run_at"])
            job["name"], job["files"], job["sample_rate"], job["bit_depth"]
            # Not again: the conversion skips an output that exists, also a half one.
            if job["status"] in ("queued", "running"):
                job["status"] = "failed"
                job["error"] = "The app stopped during this conversion. The last converted files can be incomplete: delete them before you convert again."
            scheduler_jobs[job["id"]] = job
        except Exception as e:
            app.logger.warning("Skipped a saved schedule: %r", e)
    download_manager.restore_tasks(downloads)


def _queue_saver() -> None:
    while True:
        # First the save: a download that stops the app at once must count, or it runs at each start.
        _save_queue()
        time.sleep(QUEUE_SAVE_INTERVAL)


def _init_download_manager():
    global download_manager
    download_manager = DownloadManager(
        output_dir=settings["output_dir"],
        on_progress=_on_progress,
    )
    download_manager.preferred_source = settings["preferred_source"]
    download_manager.quality = settings["quality"]
    download_manager.embed_lyrics_flag = settings["embed_lyrics"]
    download_manager.auto_resample = settings["auto_resample"]


def _on_progress(task_data: dict):
    socketio.emit("download_progress", task_data)


def _parse_schedule_time(value: str) -> datetime:
    # Accepts ISO 8601 or HTML datetime-local values.
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def _execute_scheduled_resample(job_id: str):
    with scheduler_lock:
        job = scheduler_jobs.get(job_id)
        if not job:
            return
        job["status"] = "running"
        job["last_run"] = int(time.time())
        job["error"] = ""

    try:
        results = resample.resample_audio(
            job["files"],
            job["sample_rate"],
            job["bit_depth"],
        )
        success = sum(1 for r in results if r.get("success"))
        details = [f"Scheduled job: {job['name']}"]
        if job["sample_rate"]:
            details.append(f"Sample rate: {job['sample_rate']} Hz")
        if job["bit_depth"]:
            details.append(f"Bit depth: {job['bit_depth']}-bit")
        details.append(f"Success: {success}/{len(results)}")
        history.add_operation("resample_scheduled", job["files"], ", ".join(details))
        with scheduler_lock:
            if job_id in scheduler_jobs:
                scheduler_jobs[job_id]["status"] = "completed"
    except Exception as e:
        with scheduler_lock:
            if job_id in scheduler_jobs:
                scheduler_jobs[job_id]["status"] = "failed"
                scheduler_jobs[job_id]["error"] = str(e)


def _scheduler_worker():
    global _scheduler_running
    while True:
        due_ids = []
        now = datetime.now()
        with scheduler_lock:
            for job_id, job in scheduler_jobs.items():
                if job.get("status") != "scheduled":
                    continue
                run_at = datetime.fromtimestamp(job["run_at"])
                if run_at <= now:
                    due_ids.append(job_id)
                    job["status"] = "queued"

        for job_id in due_ids:
            Thread(target=_execute_scheduled_resample, args=(job_id,), daemon=True).start()

        time.sleep(10)


def _ensure_scheduler_running():
    global _scheduler_running, _scheduler_thread
    if _scheduler_running:
        return
    _scheduler_running = True
    _scheduler_thread = Thread(target=_scheduler_worker, daemon=True)
    _scheduler_thread.start()


_init_download_manager()
settings.update(_load_settings())
download_manager.output_dir = settings["output_dir"]
download_manager.preferred_source = settings["preferred_source"]
download_manager.quality = settings["quality"]
download_manager.embed_lyrics_flag = settings["embed_lyrics"]
download_manager.auto_resample = settings["auto_resample"]
history.init_db()
# In debug mode "python app.py" loads this file in two processes, and only the second one is the server.
if __name__ != "__main__" or not app.debug or os.environ.get("WERKZEUG_RUN_MAIN"):
    _restore_queue()
    # Only after the restore: before it, the loop would write an empty queue over the file.
    Thread(target=_queue_saver, daemon=True).start()
    Thread(target=_run_off_main_thread, args=(download_manager.remove_old_work_dirs,), daemon=True).start()
_ensure_scheduler_running()
youtube_client = YouTubeDownloader()


def _youtube_search(q: str, limit: int = 10) -> list[dict]:
    """Search YouTube Music and return tracks in the standard format."""
    yt_results = youtube_client.search_tracks(q, limit=limit)
    tracks = []
    for r in yt_results:
        tracks.append({
            "id": r.get("id", ""),
            "title": r.get("title", ""),
            "artist": r.get("artist", ""),
            "album": r.get("album", ""),
            "cover_url": r.get("cover_url", ""),
            "duration_ms": r.get("duration_ms", 0),
            "isrc": "",
            "hires": False,
            "bit_depth": 0,
            "sample_rate": 0,
            "url": r.get("url", ""),
            "preview_url": "",
            "source": "youtube",
            "service": "YouTube Music",
        })
    return tracks


def _origin_matches_host(origin: str) -> bool:
    try:
        source = urlsplit(origin)
        # request.host is empty for names with an underscore.
        target = urlsplit(f"//{request.environ.get('HTTP_HOST', '')}")
        default_port = {"http": 80, "https": 443}.get(source.scheme)
        return (
            source.hostname is not None
            and source.hostname == target.hostname
            and (source.port or default_port) == (target.port or default_port)
        )
    except ValueError:
        return False


@app.before_request
def reject_cross_origin_writes():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    origin = request.headers.get("Origin")
    if origin is not None and not _origin_matches_host(origin):
        return jsonify({"error": "Cross-origin request rejected"}), 403
    return None


def _deezer_json(url: str, **kwargs) -> dict:
    response = http_requests.get(url, **kwargs)
    response.raise_for_status()
    body = response.json() or {}
    # Deezer reports errors, quota limits included, with HTTP 200.
    if "error" in body:
        raise ValueError(f"Deezer error: {body['error'].get('message', body['error'])}")
    return body


def _deezer_album_tracks(album_id: str) -> list[dict]:
    album = _deezer_json(f"https://api.deezer.com/album/{album_id}", timeout=10)
    rows = _deezer_json(
        f"https://api.deezer.com/album/{album_id}/tracks", params={"limit": 500}, timeout=15,
    ).get("data", []) or []

    album_title = album.get("title", "")
    album_artist = album.get("artist", {}).get("name", "")
    cover_url = album.get("cover_big", "")
    album_year = (album.get("release_date") or "")[:4]
    total_tracks = int(album.get("nb_tracks", 0) or len(rows))

    return [{
        "id": t.get("id"),
        "title": t.get("title", ""),
        "artist": t.get("artist", {}).get("name", "") or album_artist,
        "duration_ms": int((t.get("duration", 0) or 0) * 1000),
        "track_number": int(t.get("track_position", 0) or 0),
        "disc_number": int(t.get("disk_number", 0) or 1),
        "total_tracks": total_tracks,
        "album": album_title,
        "album_artist": album_artist,
        "cover_url": cover_url,
        "year": album_year,
        "isrc": t.get("isrc", ""),
        "url": t.get("link", ""),
        "source": "deezer",
    } for t in rows]


def _collection(rows: list[dict]) -> dict:
    """The row of the album in an iTunes lookup. It has the album artist and the year of the album."""
    return next((r for r in rows if r.get("wrapperType") == "collection"), {})


# ── Routes ───────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


def _cannot_open(platform: str, kind: str) -> str:
    name = {"tidal": "Tidal", "spotify": "Spotify", "amazon": "Amazon Music", "qobuz": "Qobuz", "deezer": "Deezer",
            "youtube": "YouTube", "apple_music": "Apple Music", "soundcloud": "SoundCloud"}.get(platform)
    return " ".join(filter(None, ["Could not open this", name, f"{kind}."]))


@app.route("/api/resolve", methods=["GET"])
def resolve_url():
    """Resolve any music platform URL to cross-platform links."""
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    if not is_music_url(url):
        return jsonify({"error": "This link is not from a supported service."}), 400
    try:
        parsed = parse_music_url(url)
        links = songlink_client.check_availability(url)
        links["parsed"] = parsed
        # Save to fetch history
        try:
            history.add_fetch({
                "url": url, "type": parsed.get("type", "track"),
                "name": links.get("title") or url, "info": parsed.get("platform", ""),
            })
        except Exception:
            pass
        return jsonify(links)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/resolve/album", methods=["GET"])
def resolve_album():
    """Expand an album URL into individual tracks."""
    url = request.args.get("url", "").strip()
    app.logger.warning("[DEBUG] /api/resolve/album called with url=%s", url)
    if not url:
        return jsonify({"error": "URL required"}), 400
    parsed = parse_music_url(url)
    platform = parsed.get("platform", "")
    album_id = parsed.get("id", "")

    tracks: list[dict] = []
    try:
        if platform == "spotify":
            from backend.spotify import SpotifyDownloader
            tracks = SpotifyDownloader().expand_album(url)
        elif platform == "youtube":
            from backend.youtube import YouTubeDownloader
            tracks = YouTubeDownloader().expand_album(url)
        elif platform in ("apple_music",):
            from backend.applemusic import AppleMusicDownloader
            tracks = AppleMusicDownloader().expand_album(url)
        elif platform == "qobuz":
            from backend.qobuz import QobuzDownloader
            qobuz = QobuzDownloader()
            resp = qobuz.session.get(
                "https://www.qobuz.com/api.json/0.2/album/get",
                params={"album_id": album_id, "app_id": qobuz.APP_ID},
                timeout=20,
            )
            resp.raise_for_status()
            album = resp.json()
            album_title = album.get("title", "")
            album_artist = album.get("artist", {}).get("name", "")
            cover_url = album.get("image", {}).get("large", "")
            total_tracks = int(album.get("tracks_count", 0) or 0)
            album_year = (album.get("release_date_original") or "")[:4]
            for idx, t in enumerate(album.get("tracks", {}).get("items", [])):
                tracks.append({
                    "title": t.get("title", ""),
                    "artist": t.get("performer", {}).get("name", "") or album_artist,
                    "album": album_title, "cover_url": cover_url,
                    "album_artist": album_artist,
                    "duration_ms": int((t.get("duration", 0) or 0) * 1000),
                    "track_number": int(t.get("track_number", 0) or 0),
                    "total_tracks": total_tracks,
                    "disc_number": int(t.get("media_number", 0) or 1),
                    "year": album_year, "isrc": t.get("isrc", ""),
                    "url": "", "source": "qobuz",
                })
        elif platform == "deezer":
            tracks = [{k: v for k, v in t.items() if k != "id"} for t in _deezer_album_tracks(album_id)]
        elif platform == "tidal" and parsed.get("type") == "album":
            tracks = tidal.fetch_album_tracks(album_id)
        elif platform == "amazon":
            from backend.amazon import AmazonDownloader
            tracks = AmazonDownloader().expand_album(url)

        if not tracks:
            return jsonify({"error": _cannot_open(platform, "album")}), 404
        return jsonify({"tracks": tracks, "count": len(tracks), "platform": platform})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/resolve/playlist", methods=["GET"])
def resolve_playlist():
    """Expand a playlist URL into individual tracks."""
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    parsed = parse_music_url(url)
    platform = parsed.get("platform", "")

    tracks: list[dict] = []
    notice = ""
    try:
        if platform == "spotify":
            from backend.spotify import SpotifyDownloader
            spotify = SpotifyDownloader()
            tracks, notice = spotify.expand_playlist(url), spotify.notice
        elif platform == "youtube":
            from backend.youtube import YouTubeDownloader
            tracks = YouTubeDownloader().expand_playlist(url)
        elif platform in ("apple_music", "itunes", "apple"):
            from backend.applemusic import AppleMusicDownloader
            tracks = AppleMusicDownloader().expand_playlist(url)
        elif platform == "amazon":
            # Amazon playlists are not publicly expandable without auth
            return jsonify({"error": "Amazon Music playlists cannot be opened yet."}), 400
        elif platform == "soundcloud":
            from backend.soundcloud import SoundCloudClient
            tracks = SoundCloudClient().resolve_set(url)

        if not tracks:
            return jsonify({"error": _cannot_open(platform, "playlist")}), 404
        return jsonify({"tracks": tracks, "count": len(tracks), "platform": platform, "notice": notice})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/search", methods=["GET"])
def search():
    """Search for tracks by query or ISRC. Emits partial results via SocketIO as
    each service responds, then returns the final aggregated payload."""
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "Query required"}), 400

    # Advanced search: optional per-field parameters
    adv_track = request.args.get("track", "").strip()
    adv_artist = request.args.get("artist", "").strip()
    adv_album = request.args.get("album", "").strip()

    # If it looks like an ISRC, try the single-result lookups. Deezer is much faster than Qobuz.
    if re.fullmatch(r"[A-Za-z]{2}[A-Za-z0-9]{3}[0-9]{7}", q):
        try:
            from backend.deezer import DeezerClient
            track = DeezerClient.track_row(download_manager.deezer.fetch_track(f"isrc:{q.upper()}"))
            return jsonify({"tracks": [track], "source": "deezer"})
        except Exception:
            pass
        try:
            from backend.qobuz import QobuzDownloader
            qobuz = QobuzDownloader()
            track = qobuz.search_by_isrc(q)
            track.setdefault("cover_url", "")
            track["duration_ms"] = (track.pop("duration", 0) or 0) * 1000
            return jsonify({"tracks": [track], "source": "qobuz"})
        except Exception:
            pass

    # Search API is single-call and non-paginated: always resolve from offset 0.
    offset = 0
    sid = (request.args.get("sid", "") or "").strip()

    # Configurable limits (high defaults) to avoid restrictive result caps.
    # Clients can override per request: ?limit=...&artist_limit=...&album_limit=...&external_limit=...
    track_limit = max(1, min(request.args.get("limit", 100, type=int), 200))
    artist_limit = max(1, min(request.args.get("artist_limit", 25, type=int), 100))
    album_limit = max(1, min(request.args.get("album_limit", 25, type=int), 100))
    external_limit = max(1, min(request.args.get("external_limit", track_limit, type=int), 200))

    # ── Concurrent search helper ────────────────────────────────────────────
    def _run_concurrent(q: str, offset: int) -> dict:
        """Run all service searches concurrently; emit partial SocketIO events
        as each one completes, then return the final aggregated dict."""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from backend.qobuz import QobuzDownloader
        from backend.search import call_with_retries, classify_search_error

        # Per-source health status updated as each task completes
        source_status: dict[str, dict] = {}

        def _run_source(label, fn):
            t0 = time.monotonic()
            data, status, error = [], "healthy", ""
            try:
                # Tidal is not retried, because the next gateway is already the retry.
                data = fn() if label == "tidal_tracks" else call_with_retries(fn)
            except Exception as exc:
                status, error = classify_search_error(exc)
            latency_ms = int((time.monotonic() - t0) * 1000)
            source_status[label] = {"status": status, "error": error, "latency_ms": latency_ms}
            if status != "healthy":
                logging.getLogger("search").warning("%s failed: status=%s latency_ms=%d", label, status, latency_ms)
            return data

        def _do_qobuz_tracks():
            qobuz_dl = QobuzDownloader()
            r = qobuz_dl.session.get(
                "https://www.qobuz.com/api.json/0.2/track/search",
                params={"query": q, "limit": track_limit, "offset": offset, "app_id": qobuz_dl.APP_ID},
                timeout=15,
            )
            r.raise_for_status()
            payload = r.json()
            tracks_obj = payload.get("tracks") or {}
            out = []
            for t in tracks_obj.get("items") or []:
                album_data = t.get("album") or {}
                out.append({
                    "id": t.get("id"), "title": t.get("title", ""),
                    "artist": (t.get("performer") or {}).get("name", ""),
                    "album": album_data.get("title", ""),
                    "cover_url": (album_data.get("image") or {}).get("large", ""),
                    "duration_ms": (t.get("duration", 0) or 0) * 1000,
                    "isrc": t.get("isrc", ""),
                    "hires": t.get("hires_streamable", False),
                    "bit_depth": t.get("maximum_bit_depth", 0),
                    "sample_rate": t.get("maximum_sampling_rate", 0),
                    "track_number": t.get("track_number", 0),
                    "total_tracks": album_data.get("tracks_count", 0),
                    "disc_number": t.get("media_number", 0) or 1,
                    "year": (album_data.get("release_date_original") or "")[:4],
                    "preview_url": "",
                    "source": "qobuz", "service": "Qobuz",
                })
            return {"items": out, "has_more": False}

        def _do_qobuz_artists():
            qobuz_dl = QobuzDownloader()
            r = qobuz_dl.session.get(
                "https://www.qobuz.com/api.json/0.2/artist/search",
                params={"query": q, "limit": artist_limit, "app_id": qobuz_dl.APP_ID},
                timeout=15,
            )
            r.raise_for_status()
            out = []
            for a in (r.json().get("artists") or {}).get("items") or []:
                img = a.get("image") or {}
                out.append({
                    "id": a.get("id"), "name": a.get("name", ""),
                    "image_url": img.get("large", "") or img.get("medium", "") or img.get("small", ""),
                    "albums_count": a.get("albums_count", 0),
                    "source": "qobuz", "service": "Qobuz",
                })
            return out

        def _do_qobuz_albums():
            qobuz_dl = QobuzDownloader()
            r = qobuz_dl.session.get(
                "https://www.qobuz.com/api.json/0.2/album/search",
                params={"query": q, "limit": album_limit, "app_id": qobuz_dl.APP_ID},
                timeout=15,
            )
            r.raise_for_status()
            out = []
            for al in (r.json().get("albums") or {}).get("items") or []:
                out.append({
                    "id": al.get("id"), "title": al.get("title", ""),
                    "artist": (al.get("artist") or {}).get("name", ""),
                    "cover_url": (al.get("image") or {}).get("large", ""),
                    "tracks_count": al.get("tracks_count", 0),
                    "release_date": al.get("release_date_original", ""),
                    "year": (al.get("release_date_original") or "")[:4],
                    "hires": al.get("hires_streamable", False),
                    "source": "qobuz", "service": "Qobuz",
                })
            return out

        def _do_itunes_tracks():
            r = http_requests.get(
                "https://itunes.apple.com/search",
                params={"term": q, "media": "music", "entity": "song", "limit": track_limit, "offset": offset},
                timeout=15,
            )
            r.raise_for_status()
            out = []
            for t in r.json().get("results", []):
                artwork = t.get("artworkUrl100", "")
                if artwork:
                    artwork = artwork.replace("100x100bb", "600x600bb")
                out.append({
                    "id": t.get("trackId"), "title": t.get("trackName", ""),
                    "artist": t.get("artistName", ""), "album": t.get("collectionName", ""),
                    "cover_url": artwork,
                    "duration_ms": t.get("trackTimeMillis", 0) or 0,
                    "url": t.get("trackViewUrl", ""), "isrc": "",
                    "hires": False, "bit_depth": 0, "sample_rate": 0,
                    "year": (t.get("releaseDate") or "")[:4],
                    "preview_url": t.get("previewUrl", ""),
                    "source": "itunes", "service": "Apple Music",
                })
            return {"items": out, "has_more": False}

        def _do_itunes_artists():
            r = http_requests.get(
                "https://itunes.apple.com/search",
                params={"term": q, "media": "music", "entity": "musicArtist", "limit": artist_limit},
                timeout=15,
            )
            r.raise_for_status()
            out = []
            for a in r.json().get("results", []):
                out.append({
                    "id": a.get("artistId"), "name": a.get("artistName", ""),
                    "image_url": "", "albums_count": 0,
                    "source": "itunes", "service": "Apple Music",
                })
            return out

        def _do_itunes_albums():
            r = http_requests.get(
                "https://itunes.apple.com/search",
                params={"term": q, "media": "music", "entity": "album", "limit": album_limit},
                timeout=15,
            )
            r.raise_for_status()
            out = []
            for al in r.json().get("results", []):
                art = al.get("artworkUrl100", "")
                if art:
                    art = art.replace("100x100bb", "600x600bb")
                out.append({
                    "id": al.get("collectionId"), "title": al.get("collectionName", ""),
                    "artist": al.get("artistName", ""), "cover_url": art,
                    "tracks_count": al.get("trackCount", 0),
                    "release_date": al.get("releaseDate", ""),
                    "year": (al.get("releaseDate") or "")[:4],
                    "hires": False, "source": "itunes", "service": "Apple Music",
                })
            return out

        def _do_deezer_tracks():
            from backend.deezer import DeezerClient
            return DeezerClient().search_tracks(q, limit=external_limit)

        def _do_deezer_albums():
            from backend.deezer import DeezerClient
            return DeezerClient().search_albums(q, limit=album_limit)

        def _do_amazon_tracks():
            from backend.search import AmazonSearchClient
            return AmazonSearchClient().search_tracks(q, limit=external_limit)

        # Shared Spotify client (auth is expensive, reuse across tracks + albums)
        _spotify_results = {}

        def _do_spotify_tracks():
            from backend.search import SpotifySearchClient
            client = SpotifySearchClient()
            tracks = client.search_tracks(q, limit=external_limit, offset=offset)
            # Also fetch albums with same authed client
            try:
                _spotify_results["albums"] = client.search_albums(q, limit=album_limit)
            except Exception:
                _spotify_results["albums"] = []
            return tracks

        def _do_soundcloud_tracks():
            from backend.soundcloud import SoundCloudClient
            return SoundCloudClient().search_tracks(q, limit=external_limit)

        # Shared container for tidal albums extracted from track search
        _tidal_results = {}

        def _do_tidal_tracks():
            from backend.tidal import TidalSearchClient
            client = TidalSearchClient()
            tracks = client.search_tracks(q, limit=external_limit)
            if client.last_exception:
                raise client.last_exception
            _tidal_results["albums"] = client.get_last_albums()
            return tracks

        def _do_youtube():
            return _youtube_search(q, external_limit)

        # Build list of (label, future) pairs so we can emit when each completes.
        # Single-call mode: always query all services in one request.
        tasks = [
            ("qobuz_tracks",   _do_qobuz_tracks),
            ("qobuz_artists",  _do_qobuz_artists),
            ("qobuz_albums",   _do_qobuz_albums),
            ("youtube_tracks", _do_youtube),
            ("spotify_tracks", _do_spotify_tracks),
            ("amazon_tracks", _do_amazon_tracks),
            ("deezer_tracks", _do_deezer_tracks),
            ("soundcloud_tracks", _do_soundcloud_tracks),
            ("tidal_tracks", _do_tidal_tracks),
            ("itunes_tracks",  _do_itunes_tracks),
            ("itunes_artists", _do_itunes_artists),
            ("itunes_albums",  _do_itunes_albums),
            ("deezer_albums",  _do_deezer_albums),
        ]

        result = {
            "tracks": [], "artists": [], "albums": [],
            "youtube_tracks": [], "spotify_tracks": [], "amazon_tracks": [],
            "deezer_tracks": [], "deezer_albums": [], "soundcloud_tracks": [], "tidal_tracks": [],
            "itunes_tracks": [], "itunes_artists": [], "itunes_albums": [],
            "source": "qobuz",
            "has_more": False, "offset": offset, "q": q,
        }
        done_labels = set()
        with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
            futures = {ex.submit(_run_source, label, fn): label for label, fn in tasks}
            for future in as_completed(futures):
                label = futures[future]
                done_labels.add(label)
                data = future.result()

                if label == "qobuz_tracks":
                    track_items = data.get("items", []) if isinstance(data, dict) else (data or [])
                    has_more = bool(data.get("has_more", False)) if isinstance(data, dict) else False
                    result["tracks"].extend(track_items)
                    result["has_more"] = False
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "tracks", "data": track_items, "done": list(done_labels),
                            "source": result["source"], "has_more": result["has_more"], "append": True, "q": q,
                        }, room=sid)
                elif label == "qobuz_artists":
                    result["artists"].extend(data)
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "artists", "data": data, "done": list(done_labels), "append": True, "q": q,
                        }, room=sid)
                elif label == "qobuz_albums":
                    result["albums"].extend(data)
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "albums", "data": data, "done": list(done_labels), "append": True, "q": q,
                        }, room=sid)
                elif label == "youtube_tracks":
                    norm = []
                    for item in (data or []):
                        row = dict(item)
                        row["source"] = "youtube_music"
                        row["service"] = "YouTube Music"
                        norm.append(row)
                    result["youtube_tracks"] = norm
                    result["tracks"].extend(norm)
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "youtube_tracks", "data": norm, "done": list(done_labels), "append": True, "q": q,
                        }, room=sid)
                        socketio.emit("search_partial", {
                            "section": "tracks", "data": norm, "done": list(done_labels),
                            "source": "youtube_music", "has_more": False, "append": True, "q": q,
                        }, room=sid)
                elif label == "spotify_tracks":
                    norm = []
                    for item in (data or []):
                        row = dict(item)
                        row["source"] = "spotify"
                        row["service"] = "Spotify"
                        norm.append(row)
                    result["spotify_tracks"] = norm
                    result["tracks"].extend(norm)
                    # Merge albums fetched alongside tracks
                    spotify_albums = _spotify_results.get("albums", [])
                    if spotify_albums:
                        result["albums"].extend(spotify_albums)
                        if sid:
                            socketio.emit("search_partial", {
                                "section": "albums", "data": spotify_albums, "done": list(done_labels), "append": True, "q": q,
                            }, room=sid)
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "spotify_tracks", "data": norm, "done": list(done_labels), "append": True, "q": q,
                        }, room=sid)
                        socketio.emit("search_partial", {
                            "section": "tracks", "data": norm, "done": list(done_labels),
                            "source": "spotify", "has_more": False, "append": True, "q": q,
                        }, room=sid)
                elif label == "amazon_tracks":
                    norm = []
                    for item in (data or []):
                        row = dict(item)
                        row["source"] = "amazon"
                        row["service"] = "Amazon Music"
                        norm.append(row)
                    result["amazon_tracks"] = norm
                    result["tracks"].extend(norm)
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "amazon_tracks", "data": norm, "done": list(done_labels), "append": True, "q": q,
                        }, room=sid)
                        socketio.emit("search_partial", {
                            "section": "tracks", "data": norm, "done": list(done_labels),
                            "source": "amazon", "has_more": False, "append": True, "q": q,
                        }, room=sid)
                elif label == "deezer_tracks":
                    norm = []
                    for item in (data or []):
                        row = dict(item)
                        row["source"] = "deezer"
                        row["service"] = "Deezer"
                        norm.append(row)
                    result["deezer_tracks"] = norm
                    result["tracks"].extend(norm)
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "deezer_tracks", "data": norm, "done": list(done_labels), "append": True, "q": q,
                        }, room=sid)
                        socketio.emit("search_partial", {
                            "section": "tracks", "data": norm, "done": list(done_labels),
                            "source": "deezer", "has_more": False, "append": True, "q": q,
                        }, room=sid)
                elif label == "soundcloud_tracks":
                    norm = []
                    for item in (data or []):
                        row = dict(item)
                        row["source"] = "soundcloud"
                        row["service"] = "SoundCloud"
                        norm.append(row)
                    result["soundcloud_tracks"] = norm
                    result["tracks"].extend(norm)
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "soundcloud_tracks", "data": norm, "done": list(done_labels), "append": True, "q": q,
                        }, room=sid)
                        socketio.emit("search_partial", {
                            "section": "tracks", "data": norm, "done": list(done_labels),
                            "source": "soundcloud", "has_more": False, "append": True, "q": q,
                        }, room=sid)
                elif label == "tidal_tracks":
                    norm = []
                    for item in (data or []):
                        row = dict(item)
                        row["source"] = "tidal"
                        row["service"] = "Tidal"
                        norm.append(row)
                    result["tidal_tracks"] = norm
                    result["tracks"].extend(norm)
                    # Merge albums extracted from tidal track results
                    tidal_albums = _tidal_results.get("albums", [])
                    if tidal_albums:
                        result["albums"].extend(tidal_albums)
                        if sid:
                            socketio.emit("search_partial", {
                                "section": "albums", "data": tidal_albums, "done": list(done_labels), "append": True, "q": q,
                            }, room=sid)
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "tidal_tracks", "data": norm, "done": list(done_labels), "append": True, "q": q,
                        }, room=sid)
                        socketio.emit("search_partial", {
                            "section": "tracks", "data": norm, "done": list(done_labels),
                            "source": "tidal", "has_more": False, "append": True, "q": q,
                        }, room=sid)
                elif label == "itunes_tracks":
                    track_items = data.get("items", []) if isinstance(data, dict) else (data or [])
                    has_more = bool(data.get("has_more", False)) if isinstance(data, dict) else False
                    result["tracks"].extend(track_items)
                    result["source"] = "itunes"
                    result["has_more"] = False
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "tracks", "data": track_items, "done": list(done_labels),
                            "source": "itunes", "has_more": result["has_more"], "append": True, "q": q,
                        }, room=sid)
                elif label == "itunes_artists":
                    result["artists"].extend(data)
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "artists", "data": data, "done": list(done_labels), "append": True, "q": q,
                        }, room=sid)
                elif label == "itunes_albums":
                    result["albums"].extend(data)
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "albums", "data": data, "done": list(done_labels), "append": True, "q": q,
                        }, room=sid)
                elif label == "deezer_albums":
                    result["deezer_albums"] = data or []
                    result["albums"].extend(data or [])
                    if sid:
                        socketio.emit("search_partial", {
                            "section": "albums", "data": data or [], "done": list(done_labels), "append": True, "q": q,
                        }, room=sid)

        if sid:
            socketio.emit("search_done", {
                "tracks": result["tracks"], "artists": result["artists"],
                "albums": result["albums"], "youtube_tracks": result["youtube_tracks"],
                "spotify_tracks": result["spotify_tracks"],
                "amazon_tracks": result["amazon_tracks"],
                "deezer_tracks": result["deezer_tracks"],
                "soundcloud_tracks": result["soundcloud_tracks"],
                "tidal_tracks": result.get("tidal_tracks", []),
                "source_status": source_status,
                "source": result["source"], "has_more": result["has_more"],
                "offset": result["offset"], "q": q,
            }, room=sid)

        result["source_status"] = source_status
        return result

    try:
        return jsonify(_run_concurrent(q, offset))
    except Exception as e:
        return jsonify({"error": f"Search failed: {str(e)}"}), 500

@app.route("/api/search/expand", methods=["GET"])
def search_expand():
    """Fetch expandable details for album tracks or artist albums."""
    kind = request.args.get("kind", "").strip().lower()  # album | artist
    source = request.args.get("source", "").strip().lower()
    item_id = request.args.get("id", "").strip()

    if source in ("apple", "apple_music"):
        source = "itunes"
    elif source == "youtube_music":
        source = "youtube"

    if kind not in ("album", "artist"):
        return jsonify({"error": "kind must be album or artist"}), 400
    if not item_id:
        return jsonify({"error": "id required"}), 400

    album_sources = {"qobuz", "itunes", "spotify", "amazon", "youtube", "deezer", "tidal"}
    artist_sources = {"qobuz", "itunes"}

    if kind == "album" and source not in album_sources:
        return jsonify({"error": f"source must be one of: {', '.join(sorted(album_sources))}"}), 400
    if kind == "artist" and source not in artist_sources:
        return jsonify({"error": f"source must be one of: {', '.join(sorted(artist_sources))}"}), 400

    try:
        if kind == "album" and source == "spotify":
            from backend.spotify import SpotifyDownloader

            tracks = SpotifyDownloader().expand_album(item_id)
            return jsonify({"kind": kind, "source": source, "items": tracks or []})

        if kind == "album" and source == "youtube":
            from backend.youtube import YouTubeDownloader

            tracks = YouTubeDownloader().expand_album(item_id)
            return jsonify({"kind": kind, "source": source, "items": tracks or []})

        if kind == "album" and source == "amazon":
            from backend.amazon import AmazonDownloader

            amazon = AmazonDownloader()
            album_url = item_id if item_id.startswith("http") else f"https://music.amazon.com/albums/{item_id}"
            tracks = amazon.expand_album(album_url)
            return jsonify({"kind": kind, "source": source, "items": tracks or []})

        if kind == "album" and source == "deezer":
            return jsonify({"kind": kind, "source": source, "items": _deezer_album_tracks(item_id)})

        if kind == "album" and source == "tidal":
            return jsonify({"kind": kind, "source": source, "items": tidal.fetch_album_tracks(item_id)})

        if source == "qobuz":
            from backend.qobuz import QobuzDownloader
            qobuz = QobuzDownloader()

            if kind == "album":
                resp = qobuz.session.get(
                    "https://www.qobuz.com/api.json/0.2/album/get",
                    params={"album_id": item_id, "app_id": qobuz.APP_ID},
                    timeout=20,
                )
                resp.raise_for_status()
                album = resp.json()
                album_title = album.get("title", "")
                album_cover = album.get("image", {}).get("large", "")
                album_year = (album.get("release_date_original") or "")[:4]
                total_tracks = int(album.get("tracks_count", 0) or 0)
                items = []
                for t in album.get("tracks", {}).get("items", []):
                    items.append({
                        "id": t.get("id"),
                        "title": t.get("title", ""),
                        "artist": t.get("performer", {}).get("name", ""),
                        "duration_ms": int((t.get("duration", 0) or 0) * 1000),
                        "track_number": int(t.get("track_number", 0) or 0),
                        "disc_number": int(t.get("media_number", 0) or 1),
                        "total_tracks": total_tracks,
                        "album": album_title,
                        "album_artist": album.get("artist", {}).get("name", ""),
                        "cover_url": album_cover,
                        "year": album_year,
                        "isrc": t.get("isrc", ""),
                        "url": "",
                        "source": "qobuz",
                    })
                return jsonify({"kind": kind, "source": source, "items": items})

            # artist
            resp = qobuz.session.get(
                "https://www.qobuz.com/api.json/0.2/artist/get",
                params={"artist_id": item_id, "extra": "albums", "limit": 50, "app_id": qobuz.APP_ID},
                timeout=20,
            )
            resp.raise_for_status()
            artist = resp.json()
            albums = artist.get("albums", {})
            rows = albums.get("items", []) if isinstance(albums, dict) else albums or []
            items = []
            for al in rows:
                items.append({
                    "id": al.get("id"),
                    "title": al.get("title", ""),
                    "artist": al.get("artist", {}).get("name", "") or artist.get("name", ""),
                    "cover_url": al.get("image", {}).get("large", ""),
                    "tracks_count": al.get("tracks_count", 0),
                    "release_date": al.get("release_date_original", ""),
                    "source": "qobuz",
                })
            return jsonify({"kind": kind, "source": source, "items": items})

        # iTunes source
        if kind == "album":
            resp = http_requests.get(
                "https://itunes.apple.com/lookup",
                params={"id": item_id, "entity": "song"},
                timeout=20,
            )
            resp.raise_for_status()
            results = resp.json().get("results", [])
            rows = [r for r in results if r.get("wrapperType") == "track"]
            collection = _collection(results)
            album_name = rows[0].get("collectionName", "") if rows else ""
            album_year = (collection.get("releaseDate") or (rows[0].get("releaseDate") if rows else "") or "")[:4]
            total_tracks = int(rows[0].get("trackCount", 0) or len(rows)) if rows else 0
            album_cover = ""
            if rows:
                album_cover = rows[0].get("artworkUrl100", "")
                if album_cover:
                    album_cover = album_cover.replace("100x100bb", "600x600bb")
            items = []
            for t in rows:
                items.append({
                    "id": t.get("trackId"),
                    "title": t.get("trackName", ""),
                    "artist": t.get("artistName", ""),
                    "duration_ms": int(t.get("trackTimeMillis", 0) or 0),
                    "track_number": int(t.get("trackNumber", 0) or 0),
                    "disc_number": int(t.get("discNumber", 0) or 1),
                    "total_tracks": total_tracks,
                    "album": album_name,
                    "album_artist": collection.get("artistName") or t.get("collectionArtistName", ""),
                    "cover_url": album_cover,
                    "year": album_year,
                    "isrc": "",
                    "url": t.get("trackViewUrl", ""),
                    "source": "itunes",
                })
            return jsonify({"kind": kind, "source": source, "items": items})

        # iTunes artist albums
        resp = http_requests.get(
            "https://itunes.apple.com/lookup",
            params={"id": item_id, "entity": "album", "limit": 200},
            timeout=20,
        )
        resp.raise_for_status()
        rows = [
            r for r in resp.json().get("results", [])
            if r.get("wrapperType") == "collection" and r.get("collectionType") == "Album"
        ]
        seen = set()
        items = []
        for al in rows:
            if al.get("collectionId") in seen:
                continue
            seen.add(al.get("collectionId"))
            art = al.get("artworkUrl100", "")
            if art:
                art = art.replace("100x100bb", "600x600bb")
            items.append({
                "id": al.get("collectionId"),
                "title": al.get("collectionName", ""),
                "artist": al.get("artistName", ""),
                "cover_url": art,
                "tracks_count": al.get("trackCount", 0),
                "release_date": al.get("releaseDate", ""),
                "source": "itunes",
            })
        return jsonify({"kind": kind, "source": source, "items": items})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/availability", methods=["GET"])
def availability():
    """Check platform availability for a URL."""
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    try:
        data = songlink_client.check_availability(url)
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/song-preview", methods=["GET"])
def song_preview():
    """Redirect to a 30-second preview of a song."""
    # Another website must not use up the searches.
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return jsonify({"error": "Cross-origin request rejected"}), 403
    limits = {"title": 300, "artist": 300, "album": 300, "isrc": 20, "url": 200, "duration_ms": 10}
    track = {name: request.args.get(name, "").strip() for name in limits}
    if any(len(track[name]) > limit for name, limit in limits.items()):
        return jsonify({"error": "A parameter is too long"}), 400
    track["duration_ms"] = request.args.get("duration_ms", 0, type=int)
    try:
        url = songlink_client.find_preview(track)
    except Exception as e:
        print(f"[Preview] failed: {classify_search_error(e)[1]}")
        return jsonify({"error": "Preview is not available now. Try again later."}), 503
    if not url:
        return jsonify({"error": "No preview found for this song."}), 404
    response = redirect(url, 302)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/lyrics", methods=["GET"])
def lyrics():
    track = request.args.get("track", "")
    artist = request.args.get("artist", "")
    album = request.args.get("album", "")
    if not track or not artist:
        return jsonify({"error": "track and artist required"}), 400
    try:
        data = lyrics_client.fetch(track, artist, album)
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/musicbrainz", methods=["GET"])
def musicbrainz_lookup():
    """Look up genre/label by ISRC."""
    isrc = request.args.get("isrc", "").strip()
    if not isrc:
        return jsonify({"error": "ISRC required"}), 400
    try:
        data = musicbrainz_client.fetch_metadata(isrc)
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Download routes ──────────────────────────────────────────

@app.route("/api/download", methods=["POST"])
def download():
    body = request.get_json(silent=True) or {}
    try:
        options = check_options(body.get("options"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    url = body.get("url", "").strip()
    isrc = body.get("isrc", "").strip()
    title = body.get("title", "").strip()
    artist = body.get("artist", "").strip()
    if not url and not isrc and not (title and artist):
        return jsonify({"error": "url, isrc, or title+artist required"}), 400
    task_id = download_manager.add_track(
        url=url, isrc=isrc,
        title=title,
        artist=artist,
        album=body.get("album", ""),
        album_artist=str(body.get("album_artist") or ""),
        cover_url=body.get("cover_url", ""),
        duration_ms=int(body.get("duration_ms", 0)),
        requested_source=str(body.get("source", "")).strip().lower(),
        track_number=int(body.get("track_number", 0)),
        total_tracks=int(body.get("total_tracks", 0)),
        disc_number=int(body.get("disc_number", 0)),
        total_discs=int(body.get("total_discs", 0)),
        year=str(body.get("year", ""))[:4],
        options=options,
    )
    return jsonify({"task_id": task_id})


@app.route("/api/download/batch", methods=["POST"])
def download_batch():
    body = request.get_json(silent=True) or {}
    try:
        options = check_options(body.get("options"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    tracks = body.get("tracks", [])
    if not tracks:
        return jsonify({"error": "tracks list required"}), 400
    batch_id = str(uuid.uuid4())[:8]
    ids = []
    for idx, t in enumerate(tracks):
        task_id = download_manager.add_track(
            url=t.get("url", ""),
            isrc=t.get("isrc", ""),
            title=t.get("title", ""),
            artist=t.get("artist", ""),
            album=t.get("album", ""),
            album_artist=str(t.get("album_artist") or ""),
            cover_url=t.get("cover_url", ""),
            duration_ms=int(t.get("duration_ms", 0)),
            track_number=int(t.get("track_number", 0)),
            total_tracks=int(t.get("total_tracks", 0)),
            disc_number=int(t.get("disc_number", 0)),
            total_discs=int(t.get("total_discs", 0)),
            year=str(t.get("year", ""))[:4],
            batch_id=batch_id,
            batch_seq=idx,
            options=options,
        )
        ids.append(task_id)
    return jsonify({"task_ids": ids})


@app.route("/api/download/album", methods=["POST"])
def download_album():
    body = request.get_json(silent=True) or {}
    try:
        options = check_options(body.get("options"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    album_id = str(body.get("album_id", "")).strip()
    source = str(body.get("source", "qobuz")).strip().lower()
    app.logger.warning("[DEBUG] /api/download/album called with album_id=%s source=%s", album_id, source)
    if not album_id:
        return jsonify({"error": "album_id required"}), 400

    task_ids = []
    batch_id = str(uuid.uuid4())[:8]

    if source == "qobuz":
        try:
            from backend.qobuz import QobuzDownloader

            qobuz = QobuzDownloader()
            resp = qobuz.session.get(
                "https://www.qobuz.com/api.json/0.2/album/get",
                params={"album_id": album_id, "app_id": qobuz.APP_ID},
                timeout=20,
            )
            resp.raise_for_status()
            album = resp.json()
            title = album.get("title", body.get("album", ""))
            artist = album.get("artist", {}).get("name", body.get("artist", ""))
            cover_url = album.get("image", {}).get("large", body.get("cover_url", ""))
            total_tracks = int(album.get("tracks_count", 0) or 0)
            total_discs = int(album.get("media_count", 0) or 0)
            album_year = (album.get("release_date_original") or "")[:4]

            tracks = album.get("tracks", {}).get("items", [])
            if not tracks:
                return jsonify({"error": "No tracks found for this album"}), 404

            for idx, t in enumerate(tracks):
                task_id = download_manager.add_track(
                    isrc=t.get("isrc", ""),
                    title=t.get("title", ""),
                    artist=t.get("performer", {}).get("name", "") or artist,
                    album=title,
                    album_artist=album.get("artist", {}).get("name", ""),
                    cover_url=cover_url,
                    duration_ms=int((t.get("duration", 0) or 0) * 1000),
                    track_number=int(t.get("track_number", 0) or 0),
                    total_tracks=total_tracks,
                    disc_number=int(t.get("media_number", 0) or 1),
                    total_discs=total_discs,
                    year=album_year,
                    batch_id=batch_id,
                    batch_seq=idx,
                    options=options,
                )
                task_ids.append(task_id)
            return jsonify({"task_ids": task_ids, "count": len(task_ids)})
        except Exception as e:
            return jsonify({"error": f"Qobuz album fetch failed: {str(e)}"}), 500

    if source in ("itunes", "apple", "apple_music"):
        try:
            lookup = http_requests.get(
                "https://itunes.apple.com/lookup",
                params={"id": album_id, "entity": "song"},
                timeout=20,
            )
            lookup.raise_for_status()
            rows = lookup.json().get("results", [])
            tracks = [r for r in rows if r.get("wrapperType") == "track"]
            if not tracks:
                return jsonify({"error": "No tracks found for this album"}), 404

            album_name = tracks[0].get("collectionName", body.get("album", ""))
            cover_url = body.get("cover_url", "")
            if not cover_url:
                cover_url = tracks[0].get("artworkUrl100", "").replace("100x100bb", "600x600bb")
            total_tracks = int(tracks[0].get("trackCount", 0) or len(tracks))
            collection = _collection(rows)
            album_year = (collection.get("releaseDate") or tracks[0].get("releaseDate") or "")[:4]

            for idx, t in enumerate(tracks):
                task_id = download_manager.add_track(
                    url=t.get("trackViewUrl", ""),
                    title=t.get("trackName", ""),
                    artist=t.get("artistName", ""),
                    album=album_name,
                    album_artist=collection.get("artistName") or t.get("collectionArtistName", ""),
                    cover_url=cover_url,
                    duration_ms=int(t.get("trackTimeMillis", 0) or 0),
                    track_number=int(t.get("trackNumber", 0) or 0),
                    total_tracks=total_tracks,
                    disc_number=int(t.get("discNumber", 0) or 1),
                    total_discs=int(t.get("discCount", 0) or 1),
                    year=album_year,
                    batch_id=batch_id,
                    batch_seq=idx,
                    options=options,
                )
                task_ids.append(task_id)
            return jsonify({"task_ids": task_ids, "count": len(task_ids)})
        except Exception as e:
            return jsonify({"error": f"Apple Music album fetch failed: {str(e)}"}), 500

    if source == "spotify":
        try:
            from backend.spotify import SpotifyDownloader
            spotify = SpotifyDownloader()
            tracks = spotify.expand_album(album_id)
            if not tracks:
                return jsonify({"error": "No tracks found for this Spotify album"}), 404

            for idx, t in enumerate(tracks):
                task_id = download_manager.add_track(
                    url=t.get("url", ""),
                    isrc=t.get("isrc", ""),
                    title=t.get("title", ""),
                    artist=t.get("artist", ""),
                    album=t.get("album", ""),
                    album_artist=t.get("album_artist", ""),
                    cover_url=t.get("cover_url", ""),
                    duration_ms=int(t.get("duration_ms", 0)),
                    track_number=int(t.get("track_number", 0) or 0),
                    total_tracks=int(t.get("total_tracks", 0) or 0),
                    disc_number=int(t.get("disc_number", 0) or 1),
                    total_discs=1,
                    year=str(t.get("year", ""))[:4],
                    batch_id=batch_id,
                    batch_seq=idx,
                    options=options,
                )
                task_ids.append(task_id)
            return jsonify({"task_ids": task_ids, "count": len(task_ids)})
        except Exception as e:
            return jsonify({"error": f"Spotify album fetch failed: {str(e)}"}), 500

    if source == "amazon":
        try:
            from backend.amazon import AmazonDownloader
            amazon = AmazonDownloader()
            tracks = amazon.expand_album(
                f"https://music.amazon.com/albums/{album_id}"
                if not album_id.startswith("http") else album_id
            )
            if not tracks:
                return jsonify({"error": "No tracks found for this Amazon album"}), 404

            total_discs = max(int(t.get("disc_number", 0) or 1) for t in tracks)
            for idx, t in enumerate(tracks):
                task_id = download_manager.add_track(
                    url=t.get("url", ""),
                    isrc=t.get("isrc", ""),
                    title=t.get("title", ""),
                    artist=t.get("artist", ""),
                    album=t.get("album", ""),
                    album_artist=t.get("album_artist", ""),
                    cover_url=t.get("cover_url", ""),
                    duration_ms=int(t.get("duration_ms", 0)),
                    track_number=int(t.get("track_number", 0) or 0),
                    total_tracks=int(t.get("total_tracks", 0) or 0),
                    disc_number=int(t.get("disc_number", 0) or 1),
                    total_discs=total_discs,
                    year=str(t.get("year", ""))[:4],
                    batch_id=batch_id,
                    batch_seq=idx,
                    options=options,
                )
                task_ids.append(task_id)
            return jsonify({"task_ids": task_ids, "count": len(task_ids)})
        except Exception as e:
            return jsonify({"error": f"Amazon album fetch failed: {str(e)}"}), 500

    if source == "youtube":
        try:
            from backend.youtube import YouTubeDownloader
            yt = YouTubeDownloader()
            tracks = yt.expand_album(album_id)
            if not tracks:
                return jsonify({"error": "No tracks found for this YouTube album"}), 404

            for idx, t in enumerate(tracks):
                task_id = download_manager.add_track(
                    url=t.get("url", ""),
                    title=t.get("title", ""),
                    artist=t.get("artist", ""),
                    album=t.get("album", ""),
                    album_artist=t.get("album_artist", ""),
                    cover_url=t.get("cover_url", ""),
                    duration_ms=int(t.get("duration_ms", 0)),
                    track_number=int(t.get("track_number", 0) or 0),
                    total_tracks=int(t.get("total_tracks", 0) or 0),
                    disc_number=1,
                    total_discs=1,
                    year=str(t.get("year", ""))[:4],
                    batch_id=batch_id,
                    batch_seq=idx,
                    options=options,
                )
                task_ids.append(task_id)
            return jsonify({"task_ids": task_ids, "count": len(task_ids)})
        except Exception as e:
            return jsonify({"error": f"YouTube album fetch failed: {str(e)}"}), 500

    if source in ("deezer", "tidal"):
        name = source.title()
        try:
            tracks = tidal.fetch_album_tracks(album_id) if source == "tidal" else _deezer_album_tracks(album_id)
            if not tracks:
                return jsonify({"error": f"No tracks found for this {name} album"}), 404

            total_discs = max(t["disc_number"] for t in tracks)
            for idx, t in enumerate(tracks):
                task_id = download_manager.add_track(
                    url=t["url"],
                    isrc=t["isrc"],
                    title=t["title"],
                    artist=t["artist"],
                    album=t["album"],
                    album_artist=t.get("album_artist", ""),
                    cover_url=t["cover_url"],
                    duration_ms=t["duration_ms"],
                    track_number=t["track_number"],
                    total_tracks=t["total_tracks"],
                    disc_number=t["disc_number"],
                    total_discs=total_discs,
                    year=t["year"],
                    batch_id=batch_id,
                    batch_seq=idx,
                    options=options,
                )
                task_ids.append(task_id)
            return jsonify({"task_ids": task_ids, "count": len(task_ids)})
        except Exception as e:
            return jsonify({"error": f"{name} album fetch failed: {str(e)}"}), 500

    return jsonify({"error": f"Album download not supported for source: {source}"}), 400


@app.route("/api/download/playlist", methods=["POST"])
def download_playlist():
    """Download all tracks from a playlist URL."""
    body = request.get_json(silent=True) or {}
    try:
        options = check_options(body.get("options"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    playlist_url = str(body.get("url", "")).strip()
    source = str(body.get("source", "apple_music")).strip().lower()
    app.logger.warning("[DEBUG] /api/download/playlist called with url=%s source=%s", playlist_url, source)

    if not playlist_url:
        return jsonify({"error": "url required"}), 400

    task_ids = []
    playlist_batch_id = str(uuid.uuid4())[:8]

    if source in ("apple_music", "apple"):
        try:
            from backend.applemusic import AppleMusicDownloader
            apple = AppleMusicDownloader()
            tracks = apple.expand_playlist(playlist_url)
            if not tracks:
                return jsonify({"error": "Could not retrieve playlist tracks. Note: Apple Music playlists require authentication."}), 404

            for idx, t in enumerate(tracks):
                task_id = download_manager.add_track(
                    url=t.get("url", ""),
                    isrc=t.get("isrc", ""),
                    title=t.get("title", ""),
                    artist=t.get("artist", ""),
                    album=t.get("album", ""),
                    cover_url=t.get("cover_url", ""),
                    duration_ms=int(t.get("duration_ms", 0)),
                    track_number=int(t.get("track_number", 0) or 0),
                    total_tracks=int(t.get("total_tracks", 0) or 0),
                    disc_number=int(t.get("disc_number", 0) or 1),
                    total_discs=1,
                    year=str(t.get("year", ""))[:4],
                    batch_id=playlist_batch_id,
                    batch_seq=idx,
                    options=options,
                )
                task_ids.append(task_id)
            return jsonify({"task_ids": task_ids, "count": len(task_ids)})
        except Exception as e:
            return jsonify({"error": f"Apple Music playlist fetch failed: {str(e)}"}), 500

    if source == "spotify":
        try:
            from backend.spotify import SpotifyDownloader
            spotify = SpotifyDownloader()
            tracks = spotify.expand_playlist(playlist_url)
            if not tracks:
                return jsonify({"error": "Could not retrieve playlist tracks. Spotify playlists may require authentication."}), 404

            for idx, t in enumerate(tracks):
                task_id = download_manager.add_track(
                    url=t.get("url", ""),
                    isrc=t.get("isrc", ""),
                    title=t.get("title", ""),
                    artist=t.get("artist", ""),
                    album=t.get("album", ""),
                    album_artist=t.get("album_artist", ""),
                    cover_url=t.get("cover_url", ""),
                    duration_ms=int(t.get("duration_ms", 0)),
                    track_number=int(t.get("track_number", 0) or 0),
                    total_tracks=int(t.get("total_tracks", 0) or 0),
                    disc_number=int(t.get("disc_number", 0) or 1),
                    year=str(t.get("year", ""))[:4],
                    batch_id=playlist_batch_id,
                    batch_seq=idx,
                    options=options,
                )
                task_ids.append(task_id)
            return jsonify({"task_ids": task_ids, "count": len(task_ids), "notice": spotify.notice})
        except Exception as e:
            return jsonify({"error": f"Spotify playlist fetch failed: {str(e)}"}), 500

    if source == "youtube":
        try:
            from backend.youtube import YouTubeDownloader
            yt = YouTubeDownloader()
            tracks = yt.expand_playlist(playlist_url)
            if not tracks:
                return jsonify({"error": "Could not retrieve YouTube playlist tracks."}), 404

            for idx, t in enumerate(tracks):
                task_id = download_manager.add_track(
                    url=t.get("url", ""),
                    title=t.get("title", ""),
                    artist=t.get("artist", ""),
                    album=t.get("album", ""),
                    cover_url=t.get("cover_url", ""),
                    duration_ms=int(t.get("duration_ms", 0)),
                    track_number=int(t.get("track_number", 0) or 0),
                    total_tracks=int(t.get("total_tracks", 0) or 0),
                    disc_number=1,
                    total_discs=1,
                    year=str(t.get("year", ""))[:4],
                    batch_id=playlist_batch_id,
                    batch_seq=idx,
                    options=options,
                )
                task_ids.append(task_id)
            return jsonify({"task_ids": task_ids, "count": len(task_ids)})
        except Exception as e:
            return jsonify({"error": f"YouTube playlist fetch failed: {str(e)}"}), 500

    return jsonify({"error": f"Playlist download not supported for source: {source}"}), 400


@app.route("/api/queue", methods=["GET"])
def queue():
    return jsonify(download_manager.get_queue())


@app.route("/api/providers/health", methods=["GET"])
def providers_health():
    return jsonify(download_manager.get_provider_health())


@app.route("/api/queue/clear", methods=["POST"])
def clear_queue():
    download_manager.clear_completed()
    return jsonify({"ok": True})


@app.route("/api/queue/cancel/<task_id>", methods=["POST"])
def cancel_task(task_id: str):
    download_manager.cancel_task(task_id)
    return jsonify({"ok": True})


@app.route("/api/queue/retry/<task_id>", methods=["POST"])
def retry_task(task_id: str):
    if not download_manager.retry_task(task_id):
        return jsonify({"error": "This download cannot be started again"}), 409
    return jsonify({"ok": True})


@app.route("/api/queue/cancel-all", methods=["POST"])
def cancel_all_tasks():
    download_manager.cancel_all()
    return jsonify({"ok": True})


# ── Analysis routes ──────────────────────────────────────────

@app.route("/api/analysis", methods=["POST"])
def analyze_file():
    """Analyze an audio file's technical metadata."""
    body = request.get_json(silent=True) or {}
    filepath = body.get("path", "").strip()
    if not filepath:
        return jsonify({"error": "path required"}), 400
    if not os.path.isfile(filepath):
        return jsonify({"error": "File not found"}), 404
    try:
        data = analysis.get_track_metadata(filepath)
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/analysis/batch", methods=["POST"])
def analyze_batch():
    """Analyze multiple audio files."""
    body = request.get_json(silent=True) or {}
    paths = body.get("paths", [])
    if not paths:
        return jsonify({"error": "paths required"}), 400
    results = []
    for p in paths:
        try:
            results.append(analysis.get_track_metadata(p))
        except Exception as e:
            results.append({"file_path": p, "error": str(e)})
    # Track in history
    history.add_operation("analyze", paths, f"Analyzed {len(results)} file(s)")
    return jsonify(results)


def _move_in_history(old_path: str, new_path: str, tags: dict | None = None) -> None:
    # The file is already changed, so a history error must not fail the request.
    try:
        history.move_download(old_path, new_path, tags)
    except Exception:
        app.logger.exception("Could not update the download history")


# ── Resample routes ──────────────────────────────────────────

@app.route("/api/resample", methods=["POST"])
def resample_files():
    """Resample audio files to new sample rate / bit depth."""
    body = request.get_json(silent=True) or {}
    files = body.get("files", [])
    sample_rate = body.get("sample_rate", "")
    bit_depth = body.get("bit_depth", "")
    delete_original = body.get("delete_original", False)
    if not files:
        return jsonify({"error": "files required"}), 400
    if not sample_rate and not bit_depth:
        return jsonify({"error": "sample_rate or bit_depth required"}), 400
    try:
        results = resample.resample_audio(files, sample_rate, bit_depth, delete_original)
        # Track in history
        details = []
        if sample_rate:
            details.append(f"Sample rate: {sample_rate} Hz")
        if bit_depth:
            details.append(f"Bit depth: {bit_depth}-bit")
        if delete_original:
            details.append("Delete originals: Yes")
        history.add_operation("resample", files, ", ".join(details))
        for r in results:
            if r.get("original_deleted"):
                _move_in_history(r["input_file"], r["output_file"])
        return jsonify(results)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/resample/info", methods=["POST"])
def resample_info():
    """Get sample rate/bit depth info for audio files."""
    body = request.get_json(silent=True) or {}
    paths = body.get("paths", [])
    if not paths:
        return jsonify({"error": "paths required"}), 400
    try:
        results = resample.get_flac_info_batch(paths)
        return jsonify(results)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/resample/schedule", methods=["GET"])
def resample_schedule_list():
    with scheduler_lock:
        jobs = list(scheduler_jobs.values())
    jobs.sort(key=lambda j: j.get("run_at", 0))
    return jsonify(jobs)


@app.route("/api/resample/schedule", methods=["POST"])
def resample_schedule_create():
    body = request.get_json(silent=True) or {}
    files = body.get("files", [])
    sample_rate = str(body.get("sample_rate", "")).strip()
    bit_depth = str(body.get("bit_depth", "")).strip()
    run_at_raw = str(body.get("run_at", "")).strip()
    name = str(body.get("name", "Scheduled conversion")).strip() or "Scheduled conversion"

    if not files:
        return jsonify({"error": "files required"}), 400
    if not sample_rate and not bit_depth:
        return jsonify({"error": "sample_rate or bit_depth required"}), 400
    if not run_at_raw:
        return jsonify({"error": "run_at required"}), 400

    try:
        run_at_dt = _parse_schedule_time(run_at_raw)
    except Exception:
        return jsonify({"error": "run_at must be ISO datetime"}), 400

    if run_at_dt <= datetime.now():
        return jsonify({"error": "run_at must be in the future"}), 400

    job_id = str(uuid.uuid4())[:8]
    job = {
        "id": job_id,
        "name": name,
        "files": files,
        "sample_rate": sample_rate,
        "bit_depth": bit_depth,
        "run_at": int(run_at_dt.timestamp()),
        "status": "scheduled",
        "error": "",
        "created_at": int(time.time()),
        "last_run": 0,
    }
    with scheduler_lock:
        scheduler_jobs[job_id] = job
    return jsonify(job)


@app.route("/api/resample/schedule/<job_id>", methods=["DELETE"])
def resample_schedule_delete(job_id: str):
    with scheduler_lock:
        job = scheduler_jobs.get(job_id)
        if not job:
            return jsonify({"error": "schedule not found"}), 404
        if job.get("status") == "running":
            return jsonify({"error": "cannot delete a running schedule"}), 409
        del scheduler_jobs[job_id]
    return jsonify({"ok": True})


# ── File Manager routes ──────────────────────────────────────

@app.route("/api/files/list", methods=["GET"])
def files_list():
    """List directory contents."""
    path = request.args.get("path", settings["output_dir"])
    try:
        data = filemanager.list_directory(path)
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/files/audio", methods=["GET"])
def files_audio():
    """List audio files in a directory."""
    path = request.args.get("path", settings["output_dir"])
    try:
        data = filemanager.list_audio_files(path)
        total = len(data)
        offset = request.args.get("offset", 0, type=int)
        limit = request.args.get("limit", 50, type=int)
        page = data[offset: offset + limit]
        for f in page:
            try:
                f["metadata"] = filemanager.read_audio_metadata(f["path"])
            except Exception:
                pass  # a broken file shows its name only
        return jsonify({
            "files": page,
            "total": total,
            "has_more": (offset + limit) < total,
            "offset": offset,
            "library": settings["output_dir"],
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/files/search", methods=["GET"])
def files_search():
    """Search audio files by filename and metadata fields."""
    path = request.args.get("path", settings["output_dir"])
    query = request.args.get("q", "").strip()
    metadata_filters = {
        "title": request.args.get("title", "").strip(),
        "artist": request.args.get("artist", "").strip(),
        "album": request.args.get("album", "").strip(),
        "album_artist": request.args.get("album_artist", "").strip(),
        "year": request.args.get("year", "").strip(),
    }
    has_filters = any(v for v in metadata_filters.values())
    if not query and not has_filters:
        return jsonify({"error": "q or at least one metadata filter is required"}), 400

    try:
        data = filemanager.search_audio_files(path, query, metadata_filters)
        total = len(data)
        offset = request.args.get("offset", 0, type=int)
        limit = request.args.get("limit", 50, type=int)
        page = data[offset: offset + limit]
        return jsonify({
            "files": page,
            "total": total,
            "has_more": (offset + limit) < total,
            "offset": offset,
            "library": settings["output_dir"],
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/files/metadata", methods=["POST"])
def files_metadata():
    """Read audio metadata for a file."""
    body = request.get_json(silent=True) or {}
    filepath = body.get("path", "").strip()
    if not filepath:
        return jsonify({"error": "path required"}), 400
    try:
        data = filemanager.read_audio_metadata(filepath)
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/files/rename/preview", methods=["POST"])
def files_rename_preview():
    """Preview batch rename."""
    body = request.get_json(silent=True) or {}
    files = body.get("files", [])
    fmt = body.get("format", "{track} {title} - {artist}")
    if not files:
        return jsonify({"error": "files required"}), 400
    data = filemanager.preview_rename(files, fmt)
    return jsonify(data)


@app.route("/api/files/rename", methods=["POST"])
def files_rename():
    """Execute batch rename."""
    body = request.get_json(silent=True) or {}
    files = body.get("files", [])
    fmt = body.get("format", "{track} {title} - {artist}")
    if not files:
        return jsonify({"error": "files required"}), 400
    data = filemanager.rename_files(files, fmt)
    history.add_operation("rename", files, f"Format: {fmt}")
    for r in data:
        if r["success"]:
            _move_in_history(r["old_path"], r["new_path"], r.get("tags"))
    return jsonify(data)


@app.route("/api/files/delete", methods=["POST"])
def files_delete():
    """Delete audio files from disk."""
    body = request.get_json(silent=True) or {}
    files = body.get("files", [])
    if not files:
        return jsonify({"error": "files required"}), 400
    try:
        results = download_manager.change_library(
            _run_off_main_thread, filemanager.delete_files, files, settings["output_dir"])
        success_count = sum(1 for r in results if r.get("success"))
        history.add_operation("delete", files, f"Deleted: {success_count}/{len(files)}")
        return jsonify(results)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/files/album", methods=["GET"])
def files_album():
    """What the deletion of an album folder would remove."""
    info = _run_off_main_thread(filemanager.album_info, request.args.get("path", ""), settings["output_dir"])
    if not info:
        return _file_not_found()
    return jsonify(info)


@app.route("/api/files/album/delete", methods=["POST"])
def files_album_delete():
    """Delete the files of an album folder that the user confirmed."""
    body = request.get_json(silent=True) or {}
    path, files = body.get("path"), body.get("files")
    if not path or not isinstance(path, str):
        return jsonify({"error": "path required"}), 400
    if not files or not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        return jsonify({"error": "files required"}), 400
    try:
        result = download_manager.change_library(
            _run_off_main_thread, filemanager.delete_album, path, settings["output_dir"], files)
    except filemanager.FolderBusy:
        return jsonify({"error": "A download into this album is running"}), 409
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    if not result:
        return _file_not_found()
    try:
        history.add_operation("delete", [path], f"Deleted album: {result['songs']} songs, "
                              f"{result['others']} other files, {len(result['errors'])} errors")
    except Exception:  # the files are gone, so the request did not fail
        app.logger.exception("Could not add the deletion to the history")
    return jsonify(result)


def _playable_file() -> str | None:
    return filemanager.playable_path(request.args.get("path", ""), settings["output_dir"])


_FILE_HEADERS = {"Cross-Origin-Resource-Policy": "same-origin", "X-Content-Type-Options": "nosniff"}


def _file_not_found():
    # One answer, so it does not tell which files exist outside the folder.
    return jsonify({"error": "File not found"}), 404


# Large, because each block costs a change of thread.
STREAM_BLOCK = 256 * 1024


def _read_blocks(body):
    """The blocks of a file response. A read blocks all of eventlet, so a slow disk needs another thread."""
    blocks = iter(body)
    end = object()
    while (block := _run_off_main_thread(next, blocks, end)) is not end:
        yield block


@app.route("/api/files/stream", methods=["GET"])
def files_stream():
    """Send an audio file of the download folder, with range requests."""
    path = _playable_file()
    if not path:
        return _file_not_found()
    # Not the wrapper of gunicorn: it cannot seek, so a range would read the file from its start.
    request.environ["wsgi.file_wrapper"] = lambda file, _size: FileWrapper(file, STREAM_BLOCK)
    response = send_file(path, mimetype=filemanager.AUDIO_TYPES[os.path.splitext(path)[1].lower()], conditional=True)
    body = response.response
    response.response = _read_blocks(body)
    response.direct_passthrough = False  # so that the server closes the response, and with it the file
    response.call_on_close(body.close)
    response.headers.update(_FILE_HEADERS)
    return response


@app.route("/api/files/cover", methods=["GET"])
def files_cover():
    """Send the embedded cover of an audio file of the download folder."""
    path = _playable_file()
    try:
        cover = _run_off_main_thread(filemanager.read_cover, path) if path else None
    except Exception:
        cover = None  # a broken file has no cover
    if not cover:
        return _file_not_found()
    return app.response_class(cover[0], mimetype=cover[1], headers={
        "Cache-Control": "private, max-age=300", **_FILE_HEADERS,
    })


# ── History routes ───────────────────────────────────────────

@app.route("/api/history/downloads", methods=["GET"])
def history_downloads():
    items = history.get_downloads()
    if request.args.get("existing") != "1":
        return jsonify(items)
    root = os.path.join(os.path.abspath(settings["output_dir"]), "")
    found = []
    for item in items:
        path = item["path"]
        if path and os.path.abspath(path).startswith(root) and os.path.isfile(path):
            folders = os.path.dirname(os.path.abspath(path))[len(root):].split(os.sep)
            if any(map(filemanager.is_hidden_dir, folders)):
                continue  # the Library does not show it
            found.append(item)
            if len(found) == 500:
                break
    return jsonify(found)


@app.route("/api/history/downloads/clear", methods=["POST"])
def history_downloads_clear():
    history.clear_downloads()
    return jsonify({"ok": True})


@app.route("/api/history/fetches", methods=["GET"])
def history_fetches():
    return jsonify(history.get_fetches())


@app.route("/api/history/fetches/clear", methods=["POST"])
def history_fetches_clear():
    history.clear_fetches()
    return jsonify({"ok": True})


@app.route("/api/history/operations", methods=["GET"])
def history_operations():
    return jsonify(history.get_operations())


@app.route("/api/history/operations/clear", methods=["POST"])
def history_operations_clear():
    history.clear_operations()
    return jsonify({"ok": True})


def _check_for_updates():
    result = {"current": VERSION, "update_available": False}
    current = _version_numbers(VERSION)
    if not current:
        return {**result, "error": "This copy has no version number."}
    try:
        resp = http_requests.get(RELEASE_URL, timeout=5)
        resp.raise_for_status()
        release = resp.json()
        tag = str(release["tag_name"])
    except Exception:
        return {**result, "error": "GitHub gave no release information."}
    latest = _version_numbers(tag)
    if not latest:
        return {**result, "error": "The newest release has no version number."}
    return {
        "current": VERSION,
        "latest": tag.removeprefix("v"),
        "update_available": latest > current,
        "published_at": release.get("published_at"),
        "url": release.get("html_url"),
    }


@app.route("/api/check-update", methods=["GET"])
def check_update():
    return jsonify(_check_for_updates())


def _verify_github_signature(payload_bytes: bytes, signature_header: str, secret: str) -> bool:
    if not secret:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    digest = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
    expected = f"sha256={digest}"
    return hmac.compare_digest(expected, signature_header)


@app.route("/api/proxies/refresh", methods=["POST"])
def refresh_proxies():
    """Manually refresh provider proxies from the upstream SpotiFLAC registry."""
    try:
        summary = refresh_registry()
        if download_manager:
            download_manager.reload_provider_clients()
        return jsonify({
            **summary,
            "reloaded": True,
        })
    except Exception as e:
        return jsonify({"error": f"proxy refresh failed: {str(e)}"}), 500


@app.route("/webhooks/spotiflac-proxies", methods=["POST"])
def webhook_spotiflac_proxies():
    """GitHub webhook receiver to refresh proxy endpoints after upstream updates."""
    event = request.headers.get("X-GitHub-Event", "")
    signature = request.headers.get("X-Hub-Signature-256", "")
    payload_bytes = request.get_data() or b""
    secret = os.environ.get("SPOTIFLAC_WEBHOOK_SECRET", "")

    if not _verify_github_signature(payload_bytes, signature, secret):
        return jsonify({"error": "invalid webhook signature"}), 401

    body = request.get_json(silent=True) or {}
    repo_full_name = ((body.get("repository") or {}).get("full_name") or "").strip()
    if repo_full_name and repo_full_name.lower() != REGISTRY_SOURCE_REPO.lower():
        return jsonify({"ok": True, "ignored": True, "reason": "unrelated repository"})

    # Accept only events that imply endpoint changes may have happened.
    if event not in {"push", "release", "workflow_run"}:
        return jsonify({"ok": True, "ignored": True, "reason": f"event {event} not handled"})

    try:
        summary = refresh_registry()
        if download_manager:
            download_manager.reload_provider_clients()
        return jsonify({
            **summary,
            "event": event,
            "repository": repo_full_name or REGISTRY_SOURCE_REPO,
            "reloaded": True,
        })
    except Exception as e:
        return jsonify({"error": f"webhook proxy refresh failed: {str(e)}"}), 500


@app.route("/api/proxies/dispatch", methods=["POST"])
def dispatch_proxy_sync():
    """Refresh the shared proxy registry file from the upstream GitHub registry."""
    try:
        summary = refresh_registry()
        if download_manager:
            download_manager.reload_provider_clients()
        return jsonify({**summary, "reloaded": bool(download_manager)})
    except Exception as e:
        return jsonify({"error": f"proxy refresh failed: {str(e)}"}), 500


# ── Settings ─────────────────────────────────────────────────

@app.route("/api/settings", methods=["GET"])
def get_settings():
    return jsonify({**settings, "source_list_updated_at": updated_at()})


@app.route("/api/settings", methods=["POST"])
def update_settings():
    body = request.get_json(silent=True) or {}
    if "output_dir" in body:
        d = body["output_dir"].strip()
        if d:
            settings["output_dir"] = d
            download_manager.output_dir = d
            os.makedirs(d, exist_ok=True)
    if "preferred_source" in body:
        settings["preferred_source"] = body["preferred_source"]
        download_manager.preferred_source = body["preferred_source"]
    if "quality" in body:
        settings["quality"] = body["quality"]
        download_manager.quality = body["quality"]
    if "embed_lyrics" in body:
        settings["embed_lyrics"] = bool(body["embed_lyrics"])
        download_manager.embed_lyrics_flag = bool(body["embed_lyrics"])
    if "auto_resample" in body:
        settings["auto_resample"] = bool(body["auto_resample"])
        download_manager.auto_resample = bool(body["auto_resample"])
    _save_settings()
    return jsonify(settings)


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "version": VERSION})


# ── WebSocket ────────────────────────────────────────────────

@socketio.on("connect")
def on_connect():
    emit("connected", {"status": "ok"})


if __name__ == "__main__":
    socketio.run(app, host=os.environ.get("SONGSFETCH_HOST") or "127.0.0.1", port=4000)
