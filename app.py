"""SongsFetch - Flask web application for music search and download."""

import importlib.metadata
import hmac
import hashlib
import json
import logging
import os
import subprocess
import time
import uuid
from datetime import datetime
from threading import Lock, Thread

from flask import Flask, render_template, request, jsonify
from flask_socketio import SocketIO, emit
from werkzeug.middleware.proxy_fix import ProxyFix

import requests as http_requests

from backend.songlink import SongLinkClient, is_music_url, parse_music_url
from backend.lyrics import LyricsClient
from backend.downloader import DownloadManager
from backend.musicbrainz import MusicBrainzClient
from backend.youtube import YouTubeDownloader
from backend.proxy_config import disable_unreachable_local_proxies
from backend.upstream_proxy_registry import refresh_registry, REGISTRY_SOURCE_REPO
from backend import analysis, resample, filemanager, history

# If shell proxy variables point to an unavailable localhost proxy,
# clear them so requests can use direct connections.
disable_unreachable_local_proxies()

try:
    import eventlet
    eventlet.monkey_patch()
    _async_mode = "eventlet"
except Exception:
    _async_mode = "threading"

app = Flask(__name__)
app.config["SECRET_KEY"] = os.urandom(32).hex()
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode=_async_mode, ping_timeout=60)

# ── Global state ─────────────────────────────────────────────

songlink_client = SongLinkClient()
lyrics_client = LyricsClient()
musicbrainz_client = MusicBrainzClient()
download_manager: DownloadManager | None = None

DEFAULT_DIR = os.environ.get("SONGSFETCH_OUTPUT_DIR") or os.path.join(os.path.expanduser("~"), "Music", "SongsFetch")
SETTINGS_FILE = os.path.join(os.path.dirname(__file__), ".songsfetch-settings.json")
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
    except Exception:
        pass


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
_ensure_scheduler_running()
youtube_client = YouTubeDownloader()


def _youtube_search(q: str, limit: int = 10) -> list[dict]:
    """Search YouTube Music and return tracks in the standard format."""
    try:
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
    except Exception:
        return []


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


# ── Routes ───────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/resolve", methods=["GET"])
def resolve_url():
    """Resolve any music platform URL to cross-platform links."""
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    if not is_music_url(url):
        return jsonify({"error": "Not a recognized music URL"}), 400
    try:
        parsed = parse_music_url(url)
        links = songlink_client.check_availability(url, original_url=url)
        metadata = {}
        try:
            platform = parsed.get("platform")
            if platform in ("youtube", "soundcloud"):
                metadata = download_manager.youtube.fetch_track_metadata(url)
            elif platform == "spotify":
                metadata = download_manager.spotify.fetch_track_metadata(url)
            elif platform == "amazon":
                metadata = download_manager.amazon.fetch_track_metadata(url)
            elif platform == "deezer" and parsed.get("type") == "track":
                track = download_manager.deezer.fetch_track(
                    download_manager.deezer.extract_track_id(url)
                )
                artist_data = track.get("artist") or {}
                album_data = track.get("album") or {}
                metadata = {
                    "title": track.get("title", ""),
                    "artist": artist_data.get("name", "") if isinstance(artist_data, dict) else "",
                    "album": album_data.get("title", "") if isinstance(album_data, dict) else "",
                    "cover_url": (
                        album_data.get("cover_xl") or album_data.get("cover_big")
                        or album_data.get("cover_medium") or ""
                    ) if isinstance(album_data, dict) else "",
                    "duration_ms": int(track.get("duration", 0) or 0) * 1000,
                }
            elif platform == "apple_music" and parsed.get("type") == "song":
                track = download_manager.applemusic.lookup_track(int(parsed["id"]))
                metadata = {
                    "title": track.get("trackName", ""),
                    "artist": track.get("artistName", ""),
                    "album": track.get("collectionName", ""),
                    "cover_url": track.get("artworkUrl100", "").replace("100x100", "600x600"),
                    "duration_ms": track.get("trackTimeMillis", 0),
                    "year": str(track.get("releaseDate", ""))[:4],
                }
        except Exception as e:
            app.logger.warning("Metadata lookup failed for %s: %s", url, e)
            links["metadata_error"] = str(e)
        for field in ("title", "artist", "album", "cover_url", "duration_ms", "year"):
            if metadata.get(field) and not links.get(field):
                links[field] = metadata[field]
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
                    "duration_ms": int((t.get("duration", 0) or 0) * 1000),
                    "track_number": int(t.get("track_number", 0) or 0),
                    "total_tracks": total_tracks,
                    "disc_number": int(t.get("media_number", 0) or 1),
                    "year": album_year, "isrc": t.get("isrc", ""),
                    "url": "", "source": "qobuz",
                })
        elif platform == "deezer":
            r = http_requests.get(f"https://api.deezer.com/album/{album_id}/tracks", timeout=15)
            if r.status_code == 200:
                data = r.json()
                album_r = http_requests.get(f"https://api.deezer.com/album/{album_id}", timeout=10).json()
                album_title = album_r.get("title", "")
                album_artist = album_r.get("artist", {}).get("name", "")
                cover_url = album_r.get("cover_big", "")
                album_year = (album_r.get("release_date") or "")[:4]
                total_tracks = album_r.get("nb_tracks", 0)
                for t in data.get("data", []):
                    tracks.append({
                        "title": t.get("title", ""),
                        "artist": t.get("artist", {}).get("name", "") or album_artist,
                        "album": album_title, "cover_url": cover_url,
                        "duration_ms": int((t.get("duration", 0) or 0) * 1000),
                        "track_number": int(t.get("track_position", 0) or 0),
                        "total_tracks": total_tracks,
                        "disc_number": int(t.get("disk_number", 0) or 1),
                        "year": album_year, "isrc": t.get("isrc", ""),
                        "url": t.get("link", ""), "source": "deezer",
                    })
        elif platform == "amazon":
            from backend.amazon import AmazonDownloader
            tracks = AmazonDownloader().expand_album(url)

        if not tracks:
            return jsonify({"error": f"Could not expand album for {platform}"}), 404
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
    try:
        if platform == "spotify":
            from backend.spotify import SpotifyDownloader
            tracks = SpotifyDownloader().expand_playlist(url)
        elif platform == "youtube":
            from backend.youtube import YouTubeDownloader
            tracks = YouTubeDownloader().expand_playlist(url)
        elif platform in ("apple_music", "itunes", "apple"):
            from backend.applemusic import AppleMusicDownloader
            tracks = AppleMusicDownloader().expand_playlist(url)
        elif platform == "amazon":
            # Amazon playlists are not publicly expandable without auth
            return jsonify({"error": "Amazon playlist expansion is not supported yet"}), 400
        elif platform == "soundcloud":
            from backend.soundcloud import SoundCloudClient
            tracks = SoundCloudClient().resolve_set(url)

        if not tracks:
            return jsonify({"error": f"Could not expand playlist for {platform}"}), 404
        return jsonify({"tracks": tracks, "count": len(tracks), "platform": platform})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/preview", methods=["GET"])
def proxy_preview():
    """Proxy audio preview URLs to bypass CORS restrictions.
    
    Accepts a URL parameter and streams the audio content with
    appropriate headers to allow browser playback.
    """
    import requests as _requests
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    
    # Validate it's a media URL (preview URLs typically contain audio/video extensions or known CDN patterns)
    valid_patterns = [
        "preview", "mp3", "audio", "cdn", "scdn", "dzcdn",
        "itunes", "apple", "spotify", "youtube", "video"
    ]
    if not any(p in url.lower() for p in valid_patterns):
        return jsonify({"error": "Invalid preview URL"}), 400
    
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "audio/*,*/*",
            "Accept-Encoding": "identity",
        }
        resp = _requests.get(url, headers=headers, timeout=30, stream=True)
        resp.raise_for_status()
        
        # Stream the response with appropriate headers
        from flask import Response
        return Response(
            resp.iter_content(chunk_size=65536),
            status=resp.status_code,
            headers={
                "Content-Type": resp.headers.get("Content-Type", "audio/mpeg"),
                "Content-Length": resp.headers.get("Content-Length", ""),
                "Accept-Ranges": "none",
                "Cache-Control": "public, max-age=3600",
            }
        )
    except Exception as e:
        return jsonify({"error": f"Failed to proxy preview: {str(e)}"}), 500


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

    # If it looks like an ISRC, search by ISRC via Qobuz (fast single-result path)
    if len(q) == 12 and q[:2].isalpha() and q[2:].isalnum():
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

    # ── Retry helper for transient HTTP failures ─────────────────────────────
    def _with_retries(func, retries: int = 2, backoff: float = 1.0):
        """Execute a search function with exponential-backoff retry on transient failures."""
        last_exc = None
        for attempt in range(retries + 1):
            try:
                return func()
            except Exception as exc:
                last_exc = exc
                # Retry on 429, 5xx; fail immediately on 4xx client errors
                if hasattr(exc, "response") and exc.response is not None:
                    status = exc.response.status_code
                    if status in (429, 500, 502, 503, 504) and attempt < retries:
                        time.sleep(backoff * (2 ** attempt))
                        continue
                    if status in (401, 403, 404):
                        raise  # don't retry client errors
                elif attempt < retries:
                    time.sleep(backoff * (2 ** attempt))
                    continue
                raise
        raise last_exc if last_exc else RuntimeError("Unexpected retry error")

    # ── Concurrent search helper ────────────────────────────────────────────
    def _run_concurrent(q: str, offset: int, fallback: bool = False) -> dict:
        """Run all service searches concurrently; emit partial SocketIO events
        as each one completes, then return the final aggregated dict."""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from backend.qobuz import QobuzDownloader

        # Per-source health status updated as each task completes
        source_status: dict[str, dict] = {}

        def _update_status(label: str, status: str, error: str = "", latency_ms: int = 0):
            source_status[label] = {"status": status, "error": error, "latency_ms": latency_ms}

        def _do_qobuz_tracks():
            import time
            t0 = time.monotonic()
            try:
                qobuz_dl = QobuzDownloader()
                r = _with_retries(lambda: qobuz_dl.session.get(
                    "https://www.qobuz.com/api.json/0.2/track/search",
                    params={"query": q, "limit": track_limit, "offset": offset, "app_id": qobuz_dl.APP_ID},
                    timeout=15,
                ))
                r.raise_for_status()
                payload = r.json()
                tracks_obj = payload.get("tracks", {})
                out = []
                for t in tracks_obj.get("items", []):
                    album_data = t.get("album", {})
                    out.append({
                        "id": t.get("id"), "title": t.get("title", ""),
                        "artist": t.get("performer", {}).get("name", ""),
                        "album": album_data.get("title", ""),
                        "cover_url": album_data.get("image", {}).get("large", ""),
                        "duration_ms": (t.get("duration", 0) or 0) * 1000,
                        "isrc": t.get("isrc", ""),
                        "hires": t.get("hires_streamable", False),
                        "bit_depth": t.get("maximum_bit_depth", 0),
                        "sample_rate": t.get("maximum_sampling_rate", 0),
                        "track_number": t.get("track_number", 0),
                        "total_tracks": t.get("album", {}).get("tracks_count", 0),
                        "disc_number": t.get("media_number", 0) or 1,
                        "year": (album_data.get("release_date_original") or "")[:4],
                        "preview_url": "",
                        "source": "qobuz", "service": "Qobuz",
                    })
                total = int(tracks_obj.get("total", 0) or 0)
                _ = total  # total kept for debugging/telemetry if needed
                _update_status("qobuz_tracks", "healthy", "", int((time.monotonic() - t0) * 1000))
                return {"items": out, "has_more": False}
            except Exception as e:
                _update_status("qobuz_tracks", "error", str(e), int((time.monotonic() - t0) * 1000))
                if not (isinstance(e, http_requests.HTTPError) and e.response is not None and e.response.status_code == 401):
                    import logging
                    logging.getLogger("search").warning(f"qobuz_tracks failed: {e}")
                return {"items": [], "has_more": False}

        def _do_qobuz_artists():
            try:
                qobuz_dl = QobuzDownloader()
                r = qobuz_dl.session.get(
                    "https://www.qobuz.com/api.json/0.2/artist/search",
                    params={"query": q, "limit": artist_limit, "app_id": qobuz_dl.APP_ID},
                    timeout=15,
                )
                r.raise_for_status()
                out = []
                for a in r.json().get("artists", {}).get("items", []):
                    img = a.get("image", {})
                    out.append({
                        "id": a.get("id"), "name": a.get("name", ""),
                        "image_url": img.get("large", "") or img.get("medium", "") or img.get("small", ""),
                        "albums_count": a.get("albums_count", 0),
                        "source": "qobuz", "service": "Qobuz",
                    })
                return out
            except Exception as e:
                if not (isinstance(e, http_requests.HTTPError) and e.response is not None and e.response.status_code == 401):
                    import logging
                    logging.getLogger("search").warning(f"qobuz_artists failed: {e}")
                return []

        def _do_qobuz_albums():
            try:
                qobuz_dl = QobuzDownloader()
                r = qobuz_dl.session.get(
                    "https://www.qobuz.com/api.json/0.2/album/search",
                    params={"query": q, "limit": album_limit, "app_id": qobuz_dl.APP_ID},
                    timeout=15,
                )
                r.raise_for_status()
                out = []
                for al in r.json().get("albums", {}).get("items", []):
                    out.append({
                        "id": al.get("id"), "title": al.get("title", ""),
                        "artist": al.get("artist", {}).get("name", ""),
                        "cover_url": al.get("image", {}).get("large", ""),
                        "tracks_count": al.get("tracks_count", 0),
                        "release_date": al.get("release_date_original", ""),
                        "year": (al.get("release_date_original") or "")[:4],
                        "hires": al.get("hires_streamable", False),
                        "source": "qobuz", "service": "Qobuz",
                    })
                return out
            except Exception as e:
                if not (isinstance(e, http_requests.HTTPError) and e.response is not None and e.response.status_code == 401):
                    import logging
                    logging.getLogger("search").warning(f"qobuz_albums failed: {e}")
                return []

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
            import time as _time
            t0 = _time.monotonic()
            try:
                from backend.tidal import TidalSearchClient
                client = TidalSearchClient()
                tracks = client.search_tracks(q, limit=external_limit)
                _tidal_results["albums"] = client.get_last_albums()
                _update_status("tidal_tracks", client.last_status, client.last_error, int((_time.monotonic() - t0) * 1000))
                return tracks
            except Exception as e:
                _update_status("tidal_tracks", "error", str(e), int((_time.monotonic() - t0) * 1000))
                return []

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
        if fallback:
            result["source"] = "itunes"

        done_labels = set()
        with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
            futures = {ex.submit(fn): label for label, fn in tasks}
            for future in as_completed(futures):
                label = futures[future]
                done_labels.add(label)
                try:
                    data = future.result()
                except Exception as exc:
                    data = []
                    print(f"[search] {label} failed: {exc}")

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

    # ── Try Qobuz first; fall back to iTunes on any error ──────────────────
    try:
        result = _run_concurrent(q, offset, fallback=False)
        if result["tracks"] or result["artists"] or result["albums"]:
            return jsonify(result)
    except Exception:
        pass

    # iTunes fallback
    try:
        result = _run_concurrent(q, offset, fallback=True)
        return jsonify(result)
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

    album_sources = {"qobuz", "itunes", "spotify", "amazon", "youtube", "deezer"}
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
            album_r = http_requests.get(f"https://api.deezer.com/album/{item_id}", timeout=10)
            album_r.raise_for_status()
            album = album_r.json() or {}

            tracks_r = http_requests.get(f"https://api.deezer.com/album/{item_id}/tracks", timeout=15)
            tracks_r.raise_for_status()
            rows = tracks_r.json().get("data", []) or []

            album_title = album.get("title", "")
            album_artist = album.get("artist", {}).get("name", "")
            album_cover = album.get("cover_big", "")
            album_year = (album.get("release_date") or "")[:4]
            total_tracks = int(album.get("nb_tracks", 0) or len(rows))

            items = []
            for t in rows:
                items.append({
                    "id": t.get("id"),
                    "title": t.get("title", ""),
                    "artist": t.get("artist", {}).get("name", "") or album_artist,
                    "duration_ms": int((t.get("duration", 0) or 0) * 1000),
                    "track_number": int(t.get("track_position", 0) or 0),
                    "disc_number": int(t.get("disk_number", 0) or 1),
                    "total_tracks": total_tracks,
                    "album": album_title,
                    "cover_url": album_cover,
                    "year": album_year,
                    "isrc": t.get("isrc", ""),
                    "url": t.get("link", ""),
                    "source": "deezer",
                })
            return jsonify({"kind": kind, "source": source, "items": items})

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
            rows = [r for r in resp.json().get("results", []) if r.get("wrapperType") == "track"]
            album_name = rows[0].get("collectionName", "") if rows else ""
            album_year = (rows[0].get("releaseDate", "")[:4]) if rows else ""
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
        data = songlink_client.check_availability(url, original_url=url)
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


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
        cover_url=body.get("cover_url", ""),
        duration_ms=int(body.get("duration_ms", 0)),
        requested_source=str(body.get("source", "")).strip().lower(),
        track_number=int(body.get("track_number", 0)),
        total_tracks=int(body.get("total_tracks", 0)),
        disc_number=int(body.get("disc_number", 0)),
        total_discs=int(body.get("total_discs", 0)),
        year=str(body.get("year", ""))[:4],
    )
    return jsonify({"task_id": task_id})


@app.route("/api/download/batch", methods=["POST"])
def download_batch():
    body = request.get_json(silent=True) or {}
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
            cover_url=t.get("cover_url", ""),
            duration_ms=int(t.get("duration_ms", 0)),
            track_number=int(t.get("track_number", 0)),
            total_tracks=int(t.get("total_tracks", 0)),
            disc_number=int(t.get("disc_number", 0)),
            total_discs=int(t.get("total_discs", 0)),
            year=str(t.get("year", ""))[:4],
            batch_id=batch_id,
            batch_seq=idx,
        )
        ids.append(task_id)
    return jsonify({"task_ids": ids})


@app.route("/api/download/album", methods=["POST"])
def download_album():
    body = request.get_json(silent=True) or {}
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
                    cover_url=cover_url,
                    duration_ms=int((t.get("duration", 0) or 0) * 1000),
                    track_number=int(t.get("track_number", 0) or 0),
                    total_tracks=total_tracks,
                    disc_number=int(t.get("media_number", 0) or 1),
                    total_discs=total_discs,
                    year=album_year,
                    batch_id=batch_id,
                    batch_seq=idx,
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
            album_year = (tracks[0].get("releaseDate") or "")[:4]

            for idx, t in enumerate(tracks):
                task_id = download_manager.add_track(
                    url=t.get("trackViewUrl", ""),
                    title=t.get("trackName", ""),
                    artist=t.get("artistName", ""),
                    album=album_name,
                    cover_url=cover_url,
                    duration_ms=int(t.get("trackTimeMillis", 0) or 0),
                    track_number=int(t.get("trackNumber", 0) or 0),
                    total_tracks=total_tracks,
                    disc_number=int(t.get("discNumber", 0) or 1),
                    total_discs=int(t.get("discCount", 0) or 1),
                    year=album_year,
                    batch_id=batch_id,
                    batch_seq=idx,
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
                    cover_url=t.get("cover_url", ""),
                    duration_ms=int(t.get("duration_ms", 0)),
                    track_number=int(t.get("track_number", 0) or 0),
                    total_tracks=int(t.get("total_tracks", 0) or 0),
                    disc_number=int(t.get("disc_number", 0) or 1),
                    total_discs=1,
                    year=str(t.get("year", ""))[:4],
                    batch_id=batch_id,
                    batch_seq=idx,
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
                    batch_id=batch_id,
                    batch_seq=idx,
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
                    cover_url=t.get("cover_url", ""),
                    duration_ms=int(t.get("duration_ms", 0)),
                    track_number=int(t.get("track_number", 0) or 0),
                    total_tracks=int(t.get("total_tracks", 0) or 0),
                    disc_number=1,
                    total_discs=1,
                    year=str(t.get("year", ""))[:4],
                    batch_id=batch_id,
                    batch_seq=idx,
                )
                task_ids.append(task_id)
            return jsonify({"task_ids": task_ids, "count": len(task_ids)})
        except Exception as e:
            return jsonify({"error": f"YouTube album fetch failed: {str(e)}"}), 500

    return jsonify({"error": f"Album download not supported for source: {source}"}), 400


@app.route("/api/download/playlist", methods=["POST"])
def download_playlist():
    """Download all tracks from a playlist URL."""
    body = request.get_json(silent=True) or {}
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
                    cover_url=t.get("cover_url", ""),
                    duration_ms=int(t.get("duration_ms", 0)),
                    track_number=int(t.get("track_number", 0) or 0),
                    total_tracks=int(t.get("total_tracks", 0) or 0),
                    disc_number=1,
                    total_discs=1,
                    year=str(t.get("year", ""))[:4],
                    batch_id=playlist_batch_id,
                    batch_seq=idx,
                )
                task_ids.append(task_id)
            return jsonify({"task_ids": task_ids, "count": len(task_ids)})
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
    name = str(body.get("name", "Scheduled Remux")).strip() or "Scheduled Remux"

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
        return jsonify({
            "files": page,
            "total": total,
            "has_more": (offset + limit) < total,
            "offset": offset,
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
    return jsonify(data)


@app.route("/api/files/delete", methods=["POST"])
def files_delete():
    """Delete audio files from disk."""
    body = request.get_json(silent=True) or {}
    files = body.get("files", [])
    if not files:
        return jsonify({"error": "files required"}), 400
    try:
        results = filemanager.delete_files(files)
        success_count = sum(1 for r in results if r.get("success"))
        history.add_operation("delete", files, f"Deleted: {success_count}/{len(files)}")
        return jsonify(results)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── History routes ───────────────────────────────────────────

@app.route("/api/history/downloads", methods=["GET"])
def history_downloads():
    return jsonify(history.get_downloads())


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
    package_name = "songsfetch"
    try:
        current_version = importlib.metadata.version(package_name)
        resp = http_requests.get(f"https://pypi.org/pypi/{package_name}/json", timeout=2)
        if resp.status_code == 200:
            latest_version = resp.json()["info"]["version"]
            return {"current": current_version, "latest": latest_version, "update_available": current_version != latest_version}
    except Exception:
        pass
    return {"update_available": False}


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


def _get_dispatch_token() -> str:
    """Return GitHub token for repository_dispatch.

    Priority:
    1) SPOTIFLAC_DISPATCH_TOKEN env var
    2) GitHub CLI auth token (`gh auth token`) when available
    """
    token = os.environ.get("SPOTIFLAC_DISPATCH_TOKEN", "").strip()
    if token:
        return token

    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if proc.returncode == 0:
            gh_token = (proc.stdout or "").strip()
            if gh_token:
                return gh_token
    except Exception:
        pass

    return ""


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


@app.route("/webhooks/spotiflac-dispatch", methods=["POST"])
def webhook_spotiflac_dispatch():
    """Forward upstream webhook events to GitHub repository_dispatch.

    This is useful when you want an external webhook to trigger the
    `sync-upstream-proxies.yml` workflow in your repository immediately.
    """
    event = request.headers.get("X-GitHub-Event", "")
    signature = request.headers.get("X-Hub-Signature-256", "")
    payload_bytes = request.get_data() or b""

    secret = os.environ.get("SPOTIFLAC_DISPATCH_WEBHOOK_SECRET", "") or os.environ.get("SPOTIFLAC_WEBHOOK_SECRET", "")
    if not _verify_github_signature(payload_bytes, signature, secret):
        return jsonify({"error": "invalid webhook signature"}), 401

    body = request.get_json(silent=True) or {}
    repo_full_name = ((body.get("repository") or {}).get("full_name") or "").strip()
    if repo_full_name and repo_full_name.lower() != REGISTRY_SOURCE_REPO.lower():
        return jsonify({"ok": True, "ignored": True, "reason": "unrelated repository"})

    if event not in {"push", "release", "workflow_run"}:
        return jsonify({"ok": True, "ignored": True, "reason": f"event {event} not handled"})

    dispatch_repo = os.environ.get("SPOTIFLAC_DISPATCH_TARGET_REPO", "Okami6997/MusicSearch").strip()
    dispatch_token = _get_dispatch_token()
    dispatch_event_type = os.environ.get("SPOTIFLAC_DISPATCH_EVENT", "spotiflac_proxy_update").strip() or "spotiflac_proxy_update"

    if not dispatch_token:
        return jsonify({"error": "SPOTIFLAC_DISPATCH_TOKEN is not configured and `gh auth token` is unavailable"}), 500

    dispatch_url = f"https://api.github.com/repos/{dispatch_repo}/dispatches"
    client_payload = {
        "source_repo": repo_full_name or REGISTRY_SOURCE_REPO,
        "source_event": event,
        "source_delivery": request.headers.get("X-GitHub-Delivery", ""),
        "triggered_at": int(time.time()),
    }

    try:
        resp = http_requests.post(
            dispatch_url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {dispatch_token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "SongsFetch-Dispatch/1.0",
            },
            json={
                "event_type": dispatch_event_type,
                "client_payload": client_payload,
            },
            timeout=12,
        )
        if resp.status_code not in (200, 201, 202, 204):
            return jsonify({
                "error": "repository_dispatch failed",
                "status_code": resp.status_code,
                "response": (resp.text or "")[:500],
            }), 502
        return jsonify({
            "ok": True,
            "dispatched": True,
            "target_repo": dispatch_repo,
            "event_type": dispatch_event_type,
        })
    except Exception as e:
        return jsonify({"error": f"dispatch failed: {str(e)}"}), 500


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


@app.route("/api/proxies/github-dispatch", methods=["POST"])
def dispatch_proxy_sync_legacy():
    """Manually trigger GitHub repository_dispatch for proxy sync workflow."""
    dispatch_repo = os.environ.get("SPOTIFLAC_DISPATCH_TARGET_REPO", "Okami6997/MusicSearch").strip()
    dispatch_token = _get_dispatch_token()
    dispatch_event_type = os.environ.get("SPOTIFLAC_DISPATCH_EVENT", "spotiflac_proxy_update").strip() or "spotiflac_proxy_update"

    if not dispatch_token:
        return jsonify({"error": "SPOTIFLAC_DISPATCH_TOKEN is not configured and `gh auth token` is unavailable"}), 500

    dispatch_url = f"https://api.github.com/repos/{dispatch_repo}/dispatches"
    client_payload = {
        "source_repo": "manual",
        "source_event": "manual_ui_trigger",
        "source_delivery": "",
        "triggered_at": int(time.time()),
    }

    try:
        resp = http_requests.post(
            dispatch_url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {dispatch_token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "SongsFetch-Dispatch/1.0",
            },
            json={
                "event_type": dispatch_event_type,
                "client_payload": client_payload,
            },
            timeout=12,
        )
        if resp.status_code not in (200, 201, 202, 204):
            return jsonify({
                "error": "repository_dispatch failed",
                "status_code": resp.status_code,
                "response": (resp.text or "")[:500],
            }), 502
        return jsonify({
            "ok": True,
            "dispatched": True,
            "target_repo": dispatch_repo,
            "event_type": dispatch_event_type,
        })
    except Exception as e:
        return jsonify({"error": f"dispatch failed: {str(e)}"}), 500


# ── Settings ─────────────────────────────────────────────────

@app.route("/api/settings", methods=["GET"])
def get_settings():
    return jsonify(settings)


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
    return jsonify({"status": "ok", "version": "1.0.0"})


# ── WebSocket ────────────────────────────────────────────────

@socketio.on("connect")
def on_connect():
    emit("connected", {"status": "ok"})


if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=4000, debug=True)
