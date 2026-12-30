"""Download orchestrator - manages downloads from multiple sources."""

import errno
import glob
import os
import re
import shutil
import tempfile
import time
import traceback
import unicodedata
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from enum import Enum
from threading import Lock, Thread, Timer, main_thread
from typing import Callable, Optional

import requests as _req
from mutagen import File as MutagenFile

from .amazon import AmazonDownloader
from .analysis import validate_download_duration
from .applemusic import AppleMusicDownloader
from .deezer import DeezerDownloader
from .filemanager import read_audio_metadata
from .history import add_download
from .lyrics import LyricsClient
from .metadata import Metadata, download_cover, embed_metadata
from .musicbrainz import MusicBrainzClient
from .pandora import PandoraDownloader
from .qobuz import QobuzDownloader
from .search import classify_search_error
from .songlink import SongLinkClient, parse_music_url
from .spotify import SpotifyDownloader
from .tidal import TidalDownloader
from .upstream_proxy_registry import refresh_registry, updated_at
from .youtube import YouTubeDownloader


SOURCE_LIST_MAX_AGE = 6 * 60 * 60
SOURCE_LIST_RETRY_DELAY = 30 * 60


class DownloadStatus(str, Enum):
    QUEUED = "queued"
    RESOLVING = "resolving"
    DOWNLOADING = "downloading"
    CONVERTING = "converting"
    RESAMPLING = "resampling"
    EMBEDDING = "embedding"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class _CancelledError(BaseException):
    """Raised internally when a task is cancelled. Not an Exception: a source must not catch it."""


class _InLibrary(Exception):
    """Raised internally when the library has the song of a task."""

    def __init__(self, path: str):
        super().__init__(path)
        self.path = path


# The name of a work folder shows if this process made it.
_WORK_PREFIX = f".download-{uuid.uuid4().hex[:6]}-"
_FINISHED = (DownloadStatus.COMPLETED, DownloadStatus.FAILED, DownloadStatus.CANCELLED)
# Seconds before each automatic retry of a failed download.
RETRY_DELAYS = (30, 120)
# What a restart needs to run a task again. No progress: it changes all the time.
_SAVED_FIELDS = (
    "id", "url", "isrc", "title", "artist", "album", "album_artist", "year", "cover_url",
    "duration_ms", "requested_source", "track_number", "total_tracks", "disc_number",
    "total_discs", "batch_id", "batch_seq", "attempts", "error", "options", "preferred_source",
)
# The allowed values of the options of one download.
OPTION_VALUES = {
    "source": ("", "tidal", "spotify", "qobuz", "amazon", "youtube", "deezer", "soundcloud"),
    "quality": ("LOSSLESS", "HI_RES"),
    "format": ("original", "mp3"),
    "resample": (True, False),
    "lyrics": (True, False),
    "cover": (True, False),
    "details": (True, False),
}


def check_options(options) -> dict:
    """Return the options of a request. Raise ValueError for an unknown name or value."""
    if options is None:
        return {}
    if not isinstance(options, dict):
        raise ValueError("options must be an object")
    for name, value in options.items():
        allowed = OPTION_VALUES.get(name)
        if allowed is None:
            raise ValueError(f"Unknown option: {name}")
        # The type check keeps 1 and 0 from passing as true and false.
        if type(value) is not type(allowed[0]) or value not in allowed:
            raise ValueError(f"Unknown value for option {name}: {value!r}")
    return dict(options)


@dataclass
class DownloadTask:
    id: str = ""
    url: str = ""
    isrc: str = ""
    title: str = ""
    artist: str = ""
    album: str = ""
    album_artist: str = ""  # names the folder and the ALBUMARTIST tag; empty: the artist
    year: str = ""
    cover_url: str = ""
    duration_ms: int = 0
    requested_source: str = ""
    track_number: int = 0
    total_tracks: int = 0
    disc_number: int = 0
    total_discs: int = 0
    status: str = DownloadStatus.QUEUED
    progress: float = 0.0
    error: str = ""
    output_path: str = ""
    source: str = ""
    batch_id: str = ""
    batch_seq: int = 0
    attempts: int = 0  # automatic retries so far
    retry_at: float = 0.0  # time of the next automatic retry
    # Empty: the settings at the time of the download apply.
    options: dict = field(default_factory=dict)
    preferred_source: str = ""  # the setting when the options were chosen

    def to_dict(self) -> dict:
        return {
            "id": self.id, "url": self.url, "isrc": self.isrc,
            "title": self.title, "artist": self.artist, "album": self.album,
            "cover_url": self.cover_url, "duration_ms": self.duration_ms,
            "requested_source": self.requested_source,
            "status": self.status, "progress": self.progress,
            "error": self.error, "output_path": self.output_path,
            "source": self.source, "year": self.year,
            "batch_id": self.batch_id, "retry_at": self.retry_at,
            "options": self.options,
        }


class DownloadManager:
    """Manages download queue and runs downloads from Tidal/Qobuz/Amazon/YouTube."""

    def __init__(self, output_dir: str = "",
                 on_progress: Optional[Callable] = None):
        self.output_dir = output_dir or os.environ.get("SONGSFETCH_OUTPUT_DIR") or os.path.join(
            os.path.expanduser("~"), "Music", "SongsFetch")
        os.makedirs(self.output_dir, exist_ok=True)
        self.on_progress = on_progress
        self.tasks: OrderedDict[str, DownloadTask] = OrderedDict()
        self._lock = Lock()
        self._library_lock = Lock()  # one file at a time gets its final name
        self._workers = 0
        self.tidal = TidalDownloader()
        self.qobuz = QobuzDownloader()
        self.amazon = AmazonDownloader()
        self.applemusic = AppleMusicDownloader()
        self.deezer = DeezerDownloader()
        self.youtube = YouTubeDownloader()
        self.spotify = SpotifyDownloader()
        self.pandora = PandoraDownloader()
        # Age of the list that these clients use.
        self._sources_at = updated_at()
        self._next_source_refresh = 0.0
        self._source_refresh_lock = Lock()
        self._source_refresh_thread: Optional[Thread] = None
        self.songlink = SongLinkClient()
        self.lyrics = LyricsClient()
        self.musicbrainz = MusicBrainzClient()
        self.preferred_source: str = "tidal"
        self.quality: str = "LOSSLESS"
        self.embed_lyrics_flag: bool = True
        self.validate_duration: bool = True
        self.auto_resample: bool = True
        # Performance: cache link searches and ISRC lookups
        self._sl_cache: dict[str, dict] = {}
        self._isrc_cache: dict[str, dict] = {}
        self._max_workers = 5
        self._source_backoff_until: dict[str, float] = {}
        self._source_last_error: dict[str, str] = {}
        # Batch ordering: buffer completed tasks until they can be flushed in seq order
        self._batch_buffer: dict[str, dict[int, tuple]] = {}  # bid -> {seq: (task, failed)}
        self._cancelled_ids: set[str] = set()

    def add_track(self, url: str = "", isrc: str = "", title: str = "",
                  artist: str = "", album: str = "", cover_url: str = "",
                  duration_ms: int = 0, track_number: int = 0,
                  total_tracks: int = 0, disc_number: int = 0,
                  total_discs: int = 0, year: str = "",
                  batch_id: str = "", batch_seq: int = 0,
                  requested_source: str = "", album_artist: str = "",
                  options: Optional[dict] = None) -> str:
        """Add a track to the download queue. Provide URL or ISRC."""
        task_id = str(uuid.uuid4())[:8]
        preferred_source = ""
        if options:
            # A source in the options wins, also the empty one (automatic).
            requested_source = options.get("source", requested_source)
            # Complete them now: a later change of the settings must not change this task.
            options = {
                "source": "", "quality": self.quality, "format": "original",
                "resample": self.auto_resample, "lyrics": self.embed_lyrics_flag,
                "cover": True, "details": True, **options,
            }
            preferred_source = self.preferred_source
        task = DownloadTask(
            options=options or {}, preferred_source=preferred_source,
            id=task_id, url=url, isrc=isrc,
            title=title or url or isrc, artist=artist,
            album=album, album_artist=album_artist, year=year, cover_url=cover_url, duration_ms=duration_ms,
            requested_source=requested_source,
            track_number=track_number, total_tracks=total_tracks,
            disc_number=disc_number, total_discs=total_discs,
            batch_id=batch_id, batch_seq=batch_seq,
        )
        with self._lock:
            self.tasks[task_id] = task
        self._notify(task)
        self._ensure_running()
        return task_id

    def get_queue(self) -> list[dict]:
        with self._lock:
            return [t.to_dict() for t in self.tasks.values()]

    def saved_tasks(self) -> list[dict]:
        """The tasks that a restart must keep."""
        saved = []
        with self._lock:
            for task in self.tasks.values():
                # With a path the file is in the library: the task only waits for its batch.
                if task.output_path or task.id in self._cancelled_ids:
                    continue
                record = {name: getattr(task, name) for name in _SAVED_FIELDS}
                record["error"] = ""
                if task.retry_at:
                    # Without its batch, as in _requeue.
                    status, record["batch_id"] = "queued", ""
                elif task.status in (DownloadStatus.COMPLETED, DownloadStatus.CANCELLED):
                    continue
                elif task.status == DownloadStatus.FAILED:
                    status, record["error"] = "failed", task.error
                else:
                    status = "queued" if task.status == DownloadStatus.QUEUED else "active"
                saved.append({**record, "status": status})
        return saved

    def restore_tasks(self, saved: list):
        """Put the tasks of saved_tasks() back and start them."""
        with self._lock:
            for record in saved:
                try:
                    task = DownloadTask(**{k: record[k] for k in _SAVED_FIELDS if k in record})
                    status = record["status"]
                    if not (task.id and isinstance(task.id, str) and isinstance(task.options, dict)
                            and status in ("queued", "active", "failed")):
                        raise ValueError("not a task")
                    if status == "failed":
                        task.status = DownloadStatus.FAILED
                    elif status == "active":
                        # A download that stops the app each time must not run for ever.
                        task.attempts += 1
                        if task.attempts > len(RETRY_DELAYS):
                            task.status = DownloadStatus.FAILED
                            task.error = "The app stopped during this download"
                except Exception as e:
                    print(f"[Queue] Skipped a saved download: {e}")
                    continue
                self.tasks[task.id] = task
            waiting = sum(t.status == DownloadStatus.QUEUED for t in self.tasks.values())
        for _ in range(waiting):
            self._ensure_running()

    def get_provider_health(self) -> list[dict]:
        now = time.time()
        providers = [
            "Tidal",
            "Spotify",
            "Deezer",
            "Qobuz",
            "Amazon",
            "Pandora",
            "Monochrome",
            "slsknet.org",
            "SoundCloud",
            "YouTube",
        ]
        health = []
        for name in providers:
            key = name.lower()
            backoff_until = self._source_backoff_until.get(key, 0)
            retry_after = max(0, int(backoff_until - now))
            health.append({
                "name": name,
                "status": "cooldown" if retry_after > 0 else "ready",
                "retry_after_seconds": retry_after,
                "last_error": self._source_last_error.get(key, ""),
            })
        return health

    def cancel_task(self, task_id: str):
        """Cancel a queued or in-progress download."""
        self._cancel(task_id)

    def cancel_all(self):
        """Cancel all queued and in-progress downloads."""
        self._cancel()

    def _cancel(self, task_id: Optional[str] = None):
        dropped = []
        with self._lock:
            for task in self.tasks.values():
                if task_id not in (None, task.id):
                    continue
                if task.retry_at:
                    task.status, task.retry_at = DownloadStatus.CANCELLED, 0.0
                    dropped.append(task)
                if task.status in _FINISHED:
                    continue
                self._cancelled_ids.add(task.id)
                if task.status == DownloadStatus.QUEUED:
                    task.status = DownloadStatus.CANCELLED
                    dropped.append(task)
        # Read before the callbacks: a retry clears the batch of a task.
        batches = {t.batch_id for t in dropped if t.batch_id}
        for task in dropped:
            self._notify(task)
        for bid in batches:
            self._flush_batch(bid)

    def clear_completed(self):
        with self._lock:
            self.tasks = OrderedDict(
                (k, v) for k, v in self.tasks.items()
                if v.status not in _FINISHED or v.retry_at
            )
            self._cancelled_ids.intersection_update(self.tasks)

    def retry_task(self, task_id: str) -> bool:
        """Queue a failed or cancelled download again."""
        return self._requeue(task_id)

    def _requeue(self, task_id: str, planned: Optional[float] = None) -> bool:
        with self._lock:
            task = self.tasks.get(task_id)
            if not task or task.status not in (DownloadStatus.FAILED, DownloadStatus.CANCELLED):
                return False
            if planned is None:
                task.attempts = 0
            elif task.retry_at != planned:
                return False
            # Without its batch: the later tracks must not wait for it again.
            task.batch_id = task.error = task.source = ""
            task.progress = task.retry_at = 0.0
            task.status = DownloadStatus.QUEUED
            self._cancelled_ids.discard(task_id)
        self._notify(task)
        self._ensure_running()
        return True

    def _set_failed(self, task: DownloadTask):
        """End a failed task and plan its next try. The caller holds the lock."""
        if task.id in self._cancelled_ids:
            self._cancelled_ids.discard(task.id)
            task.status, task.error = DownloadStatus.CANCELLED, "Cancelled"
            return
        task.status = DownloadStatus.FAILED
        if task.attempts < len(RETRY_DELAYS):
            delay = RETRY_DELAYS[task.attempts]
            task.attempts += 1
            task.retry_at = time.time() + delay
            timer = Timer(delay, self._requeue, (task.id, task.retry_at))
            timer.daemon = True
            timer.start()

    def reload_provider_clients(self):
        """Re-create provider clients so refreshed endpoint overrides are picked up."""
        self.tidal = TidalDownloader()
        self.qobuz = QobuzDownloader()
        self.amazon = AmazonDownloader()
        self.deezer = DeezerDownloader()
        self.youtube = YouTubeDownloader()
        self.spotify = SpotifyDownloader()
        self.pandora = PandoraDownloader()
        self._sources_at = updated_at()

    def _refresh_old_sources(self):
        """Start a refresh of an old source list. No download waits for it."""
        if not self._source_refresh_lock.acquire(blocking=False):
            return
        now = time.time()
        # A negative age means that the clock was ahead.
        if 0 <= now - self._sources_at <= SOURCE_LIST_MAX_AGE or now < self._next_source_refresh:
            self._source_refresh_lock.release()
            return
        self._source_refresh_thread = Thread(target=self._refresh_sources, daemon=True)
        try:
            self._source_refresh_thread.start()
        except RuntimeError:  # no more threads: the download goes on with the old list
            self._source_refresh_lock.release()

    def _refresh_sources(self):
        try:
            refresh_registry()
            self.reload_provider_clients()
        except Exception as e:
            self._next_source_refresh = time.time() + SOURCE_LIST_RETRY_DELAY
            # Only the type: the message can contain an address.
            print(f"[Sources] Could not refresh the source list: {type(e).__name__}")
        finally:
            self._source_refresh_lock.release()

    def _ensure_running(self):
        with self._lock:
            if self._workers >= self._max_workers:
                return
            self._workers += 1
        # Not daemon (request threads are): exit must not truncate a running download.
        Thread(target=self._worker, daemon=False).start()

    def _worker(self):
        while True:
            task = self._claim_next_task()
            if task is None:
                return
            try:
                self._refresh_old_sources()
                self._process(task)
            except Exception:
                traceback.print_exc()

    def _claim_next_task(self) -> Optional[DownloadTask]:
        with self._lock:
            # The main thread counts as stopped while Python joins the workers.
            queued = self.tasks.values() if main_thread().is_alive() else ()
            for t in queued:
                if t.status == DownloadStatus.QUEUED:
                    t.status = DownloadStatus.RESOLVING
                    return t
            # Retire under the same lock, so add_track cannot miss a free slot.
            self._workers -= 1
        return None

    def _check_cancelled(self, task: DownloadTask):
        if task.id in self._cancelled_ids:
            raise _CancelledError()

    def _process(self, task: DownloadTask):
        try:
            self._check_cancelled(task)
            task.status = DownloadStatus.RESOLVING
            self._notify(task)

            # Resolve URL to platform-specific links
            links = {}
            isrc = task.isrc
            if task.url:
                parsed = parse_music_url(task.url)
                # If it's a direct platform URL, set it directly
                if parsed["platform"] == "tidal" and parsed["type"] == "track":
                    links["tidal_url"] = task.url
                elif parsed["platform"] == "amazon" and parsed["type"] == "track":
                    # Always keep the original Amazon URL.
                    links["amazon_url"] = task.url
                    # add_track defaults title to the URL when none is provided,
                    # so treat url-as-title the same as "no title".
                    has_real_title = task.title and task.title != task.url
                    if parsed["type"] == "track" and not has_real_title:
                        try:
                            ameta = self.amazon.fetch_track_metadata(task.url)
                            # Use ameta values directly — task.title may be the
                            # URL placeholder and should be overwritten.
                            task.title = ameta.get("title", "") or task.title
                            task.artist = ameta.get("artist", "") or task.artist
                            task.album = ameta.get("album", "") or task.album
                            task.year = ameta.get("year", "") or task.year
                            if not isrc:
                                isrc = ameta.get("isrc", "")
                        except Exception:
                            pass
                elif parsed["platform"] == "youtube" and parsed["type"] != "album":
                    links["youtube_url"] = task.url
                    if (
                        not self._has_real_title(task) or not task.artist or not task.album
                        or not task.cover_url or not task.duration_ms or not task.year
                    ):
                        try:
                            ymeta = self.youtube.fetch_track_metadata(task.url)
                            self._apply_track_metadata(task, ymeta, links)
                        except Exception as e:
                            print(f"[Metadata] YouTube lookup failed: {e}")
                elif parsed["platform"] == "deezer" and parsed["type"] == "track":
                    links["deezer_url"] = task.url
                elif parsed["platform"] == "soundcloud":
                    links["soundcloud_url"] = task.url
                    if not self._has_real_title(task) or not task.artist or not task.album:
                        try:
                            scmeta = self.youtube.fetch_track_metadata(task.url)
                            self._apply_track_metadata(task, scmeta, links)
                        except Exception as e:
                            print(f"[Metadata] SoundCloud lookup failed: {e}")
                elif parsed["platform"] == "spotify" and parsed["type"] == "track":
                    links["spotify_url"] = task.url
                    has_real_title = self._has_real_title(task)
                    if not has_real_title:
                        try:
                            smeta = self.spotify.fetch_track_metadata(task.url)
                            task.title = smeta.get("title", "") or task.title
                            task.artist = smeta.get("artist", "") or task.artist
                            task.year = smeta.get("year", "") or task.year
                            if smeta.get("cover_url"):
                                task.cover_url = task.cover_url or smeta["cover_url"]
                            if smeta.get("duration_ms"):
                                task.duration_ms = task.duration_ms or smeta["duration_ms"]
                        except Exception:
                            pass
                elif parsed["platform"] == "apple_music" and not self._has_real_title(task):
                    # Apple Music is not a download source. Its data is used so
                    # Tidal/Qobuz/etc. can download the actual full track.
                    try:
                        tracks = self.applemusic.expand_album(task.url)
                        if tracks:
                            t = tracks[0]
                            task.title = t.get("title", "") or task.title
                            task.artist = t.get("artist", "") or task.artist
                            task.album = t.get("album", "") or task.album
                            task.duration_ms = task.duration_ms or t.get("duration_ms", 0)
                            task.track_number = task.track_number or t.get("track_number", 0)
                            task.total_tracks = task.total_tracks or t.get("total_tracks", 0)
                            task.disc_number = task.disc_number or t.get("disc_number", 1)
                            if not isrc:
                                isrc = t.get("isrc", "")
                    except Exception:
                        pass
                # Find the track on other services (with cache)
                try:
                    cache_key = f"sl:{task.url}"
                    sl = self._sl_cache.get(cache_key)
                    if sl is None:
                        sl = self.songlink.get_all_urls(task.url, {
                            "title": task.title if self._has_real_title(task) else "",
                            "artist": task.artist, "album": task.album,
                            "duration_ms": task.duration_ms, "isrc": isrc,
                        })
                        if sl.get("complete"):
                            self._sl_cache[cache_key] = sl
                    links.setdefault("tidal_url", sl.get("tidal_url", ""))
                    # The Amazon URL of the task is already set and must stay.
                    if not links.get("amazon_url"):
                        links["amazon_url"] = sl.get("amazon_url", "")
                    links.setdefault("deezer_url", sl.get("deezer_url", ""))
                    links.setdefault("youtube_url", sl.get("youtube_url", ""))
                    links.setdefault("spotify_url", sl.get("spotify_url", ""))
                    links.setdefault("soundcloud_url", sl.get("soundcloud_url", ""))
                    if not isrc:
                        isrc = sl.get("isrc", "")
                    if not self._has_real_title(task):
                        task.title = sl.get("title", "") or task.title
                        task.artist = sl.get("artist", "") or task.artist
                        task.album = sl.get("album", "") or task.album
                except Exception:
                    pass

            if not isrc and links.get("deezer_url"):
                try:
                    deezer_track_id = self.deezer.extract_track_id(links["deezer_url"])
                    deezer_meta = self.deezer.fetch_track(deezer_track_id)
                    deezer_isrc = (deezer_meta.get("isrc") or "").upper().strip()
                    if deezer_isrc:
                        isrc = deezer_isrc
                    if not self._has_real_title(task):
                        task.title = deezer_meta.get("title", "") or task.title
                    if not task.artist:
                        task.artist = deezer_meta.get("artist", {}).get("name", "") or task.artist
                    if not task.album:
                        task.album = deezer_meta.get("album", {}).get("title", "") or task.album
                    if not task.cover_url:
                        task.cover_url = (
                            deezer_meta.get("album", {}).get("cover_xl")
                            or deezer_meta.get("album", {}).get("cover_big")
                            or deezer_meta.get("album", {}).get("cover_medium")
                            or task.cover_url
                        )
                    if not task.duration_ms and deezer_meta.get("duration"):
                        task.duration_ms = int((deezer_meta.get("duration") or 0) * 1000)
                except Exception:
                    pass

            if not isrc and links.get("amazon_url"):
                try:
                    ameta = self.amazon.fetch_track_metadata(links["amazon_url"])
                    if ameta.get("isrc"):
                        isrc = ameta.get("isrc", "")
                    task.title = ameta.get("title", "") or task.title
                    task.artist = ameta.get("artist", "") or task.artist
                    task.album = ameta.get("album", "") or task.album
                    task.year = ameta.get("year", "") or task.year
                except Exception:
                    pass
            elif isrc:
                # ISRC only — resolve cross-platform URLs via Deezer and search (with cache)
                links["isrc"] = isrc
                # Check ISRC cache first
                isrc_cache_key = f"isrc:{isrc}"
                cached = self._isrc_cache.get(isrc_cache_key)
                if cached:
                    links.setdefault("deezer_url", cached.get("deezer_url", ""))
                    links.setdefault("tidal_url", cached.get("tidal_url", ""))
                    links.setdefault("amazon_url", cached.get("amazon_url", ""))
                    links.setdefault("youtube_url", cached.get("youtube_url", ""))
                    links.setdefault("spotify_url", cached.get("spotify_url", ""))
                else:
                    try:
                        dr = _req.get(
                            f"https://api.deezer.com/2.0/track/isrc:{isrc}",
                            timeout=10,
                        )
                        if dr.status_code == 200:
                            deezer_data = dr.json()
                            if deezer_data.get("id"):
                                deezer_url = deezer_data.get("link", "")
                                if deezer_url:
                                    links.setdefault("deezer_url", deezer_url)
                                    # A task with a URL was searched above.
                                    if not task.url:
                                        try:
                                            sl = self.songlink.get_all_urls(deezer_url, {
                                                "title": deezer_data.get("title", ""),
                                                "artist": (deezer_data.get("artist") or {}).get("name", ""),
                                                "album": (deezer_data.get("album") or {}).get("title", ""),
                                                "duration_ms": int((deezer_data.get("duration") or 0) * 1000),
                                                "isrc": isrc,
                                            })
                                            links.setdefault("tidal_url", sl.get("tidal_url", ""))
                                            links.setdefault("amazon_url", sl.get("amazon_url", ""))
                                            links.setdefault("youtube_url", sl.get("youtube_url", ""))
                                            links.setdefault("spotify_url", sl.get("spotify_url", ""))
                                            # Cache the ISRC resolution
                                            if sl.get("complete"):
                                                self._isrc_cache[isrc_cache_key] = {
                                                    "deezer_url": deezer_url,
                                                    "tidal_url": sl.get("tidal_url", ""),
                                                    "amazon_url": sl.get("amazon_url", ""),
                                                    "youtube_url": sl.get("youtube_url", ""),
                                                    "spotify_url": sl.get("spotify_url", ""),
                                                }
                                        except Exception:
                                            pass
                    except Exception:
                        pass

                # Resolve title+artist via Qobuz for YouTube fallback search (with ISRC cache)
                if not self._has_real_title(task):
                    qres_cache_key = f"qobuz_isrc:{isrc}"
                    qres = self._isrc_cache.get(qres_cache_key)
                    if qres is None:
                        try:
                            qres = self.qobuz.search_by_isrc(isrc)
                            if qres and qres.get("title") and qres.get("artist"):
                                self._isrc_cache[qres_cache_key] = qres
                        except Exception:
                            qres = {}
                    if qres and qres.get("title") and qres.get("artist"):
                        task.title = qres.get("title", "") or task.title
                        task.artist = task.artist or qres.get("artist", "")
                        task.album = task.album or qres.get("album", "")

            # If we have title+artist but no links at all, ensure YouTube can search
            if task.title and task.artist:
                links.setdefault("title", task.title)
                links.setdefault("artist", task.artist)

            task.isrc = isrc
            self._check_cancelled(task)
            task.status = DownloadStatus.DOWNLOADING
            self._notify(task)

            def progress_cb(done, total):
                self._check_cancelled(task)
                if total:
                    task.progress = done / total * 100
                else:
                    # No Content-Length — estimate progress assuming a typical
                    # track size (~5 MB). Cap at 99 so the bar moves visibly.
                    task.progress = min(done / 5_000_000 * 100, 99)
                self._notify(task)

            print(f"[Download] Starting download for '{task.title}' — links: {links}")
            try:
                task.output_path, quality = self._fetch_file(task, links, isrc, progress_cb)
            except _InLibrary as found:
                task.output_path, task.source = found.path, ""
                task.error = "Already in your library"
                task.progress = 100
                # In a batch it waits for the earlier tracks, like a tagged file.
                task.status = DownloadStatus.EMBEDDING
                self._notify(task)
            else:
                # Save to history
                fmt = os.path.splitext(task.output_path)[1][1:].upper()
                try:
                    add_download({
                        "url": task.url, "title": task.title,
                        "artist": task.artist, "album": task.album,
                        "cover_url": task.cover_url, "quality": quality,
                        "format": fmt, "path": task.output_path, "source": task.source,
                    })
                except Exception:
                    pass

            # Batch-ordered completion: buffer and flush in sequence order
            if task.batch_id:
                self._flush_batch_completion(task, failed=False)
            else:
                task.status = DownloadStatus.COMPLETED
                self._notify(task)

        except _CancelledError:
            batch_id = task.batch_id
            task.status = DownloadStatus.CANCELLED
            task.error = "Cancelled"
            with self._lock:
                self._cancelled_ids.discard(task.id)
            self._notify(task)
            if batch_id:
                self._flush_batch(batch_id)
        except Exception as e:
            task.error = str(e)
            traceback.print_exc()
            if task.batch_id:
                self._flush_batch_completion(task, failed=True)
            else:
                with self._lock:
                    self._set_failed(task)
                self._notify(task)

    def _fetch_file(self, task: DownloadTask, links: dict, isrc: str,
                    progress_cb) -> tuple[str, str]:
        """Download, convert and tag a file in a work folder, then give it its final name.

        Returns the path and the quality.
        """
        filepath = self._download(task, links, isrc, progress_cb)
        work_dir = os.path.dirname(filepath)
        try:
            task.error = ""

            self._check_cancelled(task)

            # Auto-resample to 192kHz/24-bit if enabled
            # A lossy file stays as it is: a FLAC of it is larger, not better.
            to_mp3 = task.options.get("format") == "mp3"
            resample = task.options.get("resample", self.auto_resample)
            if resample and not to_mp3 and filepath.endswith(".flac"):
                task.status = DownloadStatus.RESAMPLING
                self._notify(task)
                from .resample import resample_inplace
                try:
                    filepath = resample_inplace(filepath)
                except Exception as e:
                    if not self._is_audio(filepath):
                        raise
                    traceback.print_exc()
                    task.error = f"Hi-Res conversion failed, kept the original file: {e}"
                self._check_cancelled(task)

            quality = task.options.get("quality", self.quality)
            if to_mp3 and not filepath.endswith(".mp3"):
                task.status = DownloadStatus.CONVERTING
                self._notify(task)
                from .resample import convert_to_mp3
                try:
                    filepath = convert_to_mp3(filepath)
                    quality = "320 kbps"
                except Exception as e:
                    # A retry would download the file again, so keep what is there.
                    traceback.print_exc()
                    task.error = f"MP3 conversion failed, kept the original file: {e}"
                self._check_cancelled(task)

            task.status = DownloadStatus.EMBEDDING
            task.progress = 100
            self._notify(task)
            self._embed(filepath, task, isrc)
            self._check_cancelled(task)

            # The last step: the library never shows a half file.
            return self._move_into_library(filepath, task), quality
        finally:
            # Never the folder of a file that comes from another place.
            if os.path.basename(work_dir).startswith(".download-"):
                self._remove_work_dir(work_dir)

    @staticmethod
    def _has_real_title(task: 'DownloadTask') -> bool:
        """Return True if task.title contains an actual track name, not a URL placeholder."""
        t = task.title.strip()
        if not t:
            return False
        if t == task.url:
            return False
        if t.startswith(("http://", "https://")):
            return False
        return True

    @staticmethod
    def _apply_track_metadata(task: DownloadTask, metadata: dict, links: dict) -> None:
        """Fill missing task metadata from a provider response."""
        for field in ("title", "artist", "album", "cover_url", "duration_ms", "year"):
            value = metadata.get(field)
            if field == "title" and value and not DownloadManager._has_real_title(task):
                setattr(task, field, value)
            elif field != "title" and value and not getattr(task, field):
                setattr(task, field, value)
        for field in ("title", "artist", "album"):
            if metadata.get(field) and not links.get(field):
                links[field] = metadata[field]

    def _download(self, task: DownloadTask, links: dict, isrc: str,
                  progress_cb) -> str:
        # Use resolved metadata if title not provided
        resolved_title = links.get("title", "") if isinstance(links, dict) else ""
        resolved_artist = links.get("artist", "") if isinstance(links, dict) else ""
        resolved_album = links.get("album", "") if isinstance(links, dict) else ""

        has_real = self._has_real_title(task)
        if not has_real and resolved_title:
            task.title = resolved_title
            has_real = True
        if not task.artist and resolved_artist:
            task.artist = resolved_artist
        if not task.album and resolved_album:
            task.album = resolved_album

        album_dir, stem = self._target(task)
        filename = f"{stem}.flac"
        existing = self._in_library(task, ".mp3" if task.options.get("format") == "mp3" else ".flac")
        if existing:
            raise _InLibrary(existing)

        sources = self._ordered_sources(links, isrc, task)
        errors = []
        expected_sec = (task.duration_ms // 1000) if task.duration_ms > 0 else 0

        print(f"[Download] '{task.title}' — available links: Tidal={bool(links.get('tidal_url'))} Spotify={bool(links.get('spotify_url'))} Deezer={bool(links.get('deezer_url'))} Qobuz={bool(isrc)} Amazon={bool(links.get('amazon_url'))} YouTube={bool(links.get('youtube_url'))} SoundCloud={bool(links.get('soundcloud_url'))}")
        print(f"[Download] '{task.title}' — source order: {[n for n,_ in sources]}")

        for name, fn in sources:
            print(f"[Download] '{task.title}' — trying {name}…")
            # A source writes only here, so it cannot replace or remove a file of the library.
            work_dir = self._make_work_dir(album_dir)
            keep = False
            try:
                path = fn(work_dir, filename, progress_cb)
                with open(path, "rb") as f:
                    # A gateway can send a web page or JSON with status 200.
                    if f.read(64).lstrip()[:1] in (b"<", b"{", b""):
                        raise ValueError("The source sent an error page")
                # Validate duration to reject preview/sample clips before accepting
                if self.validate_duration and expected_sec > 0:
                    valid, err_msg = validate_download_duration(path, expected_sec)
                    if not valid:
                        print(f"[Validation] {name}: {err_msg} — skipping, trying next source")
                        task.error = f"Preview from {name}, retrying…"
                        self._notify(task)
                        task.error = ""
                        errors.append(f"{name}: {err_msg}")
                        continue
                if not (self._has_real_title(task) and task.artist and task.album):
                    self._populate_task_from_embedded_metadata(path, task)
                task.source = name
                keep = True
                return path
            except Exception as e:
                # A cancel raised in progress_cb (maybe wrapped) is not a source failure.
                self._check_cancelled(task)
                print(f"[Download] '{task.title}' — {name} failed: {e}")
                self._record_source_failure(name, str(e))
                task.error = f"{name} failed, trying next source"
                self._notify(task)
                errors.append(f"{name}: {self._short_reason(e)}")
            finally:
                if not keep:
                    self._remove_work_dir(work_dir)

        raise ValueError("; ".join(errors) or "No source has this track")

    def _make_work_dir(self, album_dir: str) -> str:
        # The lock stops another task of the album from removing the empty folder in between.
        with self._library_lock:
            os.makedirs(album_dir, exist_ok=True)
            return tempfile.mkdtemp(prefix=_WORK_PREFIX, dir=album_dir)

    def _remove_work_dir(self, work_dir: str):
        """Remove a work folder, and the folders of its album and artist if they are empty."""
        shutil.rmtree(work_dir, ignore_errors=True)
        folder = os.path.dirname(work_dir)
        with self._library_lock:
            for _ in range(2):
                # The download folder itself stays, also an old one after a change of the settings.
                if not folder.startswith(os.path.join(os.path.abspath(self.output_dir), "")):
                    return
                try:
                    os.rmdir(folder)
                except OSError:
                    return
                folder = os.path.dirname(folder)

    def remove_old_work_dirs(self):
        """Remove the work folders of an app that was killed. Uses no lock, so any thread can run it."""
        # Older versions had no mark in the name. A digit or "_" tells them from names such as ".download-complete".
        name = re.compile(r"\.download-([0-9a-f]{6}-|(?=[a-z]*[0-9_]))[a-z0-9_]{8}")
        for level in ("", "*", os.path.join("*", "*")):  # an empty artist or album name gives no folder
            for path in glob.glob(os.path.join(glob.escape(self.output_dir), level, ".download-*"), include_hidden=True):
                if _WORK_PREFIX not in path and name.fullmatch(os.path.basename(path)):
                    shutil.rmtree(path, ignore_errors=True)

    @staticmethod
    def _short_reason(exc: Exception) -> str:
        text = classify_search_error(exc)[1]
        # yt-dlp gives the reason after "ERROR:".
        text = text.partition("ERROR: ")[2] or text
        # The addresses of gateways help nobody and hide the reason.
        text = re.sub(r"\s*(?:for url: ?)?https?://\S+|\w+Pool\(host=[^)]*\):? ?", "", text).strip()
        return (text or type(exc).__name__).splitlines()[0][:120]

    def _target(self, task: DownloadTask) -> tuple[str, str]:
        """The album folder of a task and the file name without extension."""
        # Lidarr-compatible layout: Artist / Album (Year) / track - Title
        artist = self._safe_name(task.album_artist or task.artist or "Unknown Artist")
        album = self._safe_name(task.album or "Unknown Album")
        year = (task.year or "").strip()
        title = self._safe_name(task.title if self._has_real_title(task) else (task.isrc or "track"))
        if task.track_number:
            title = f"{task.track_number:02d} - {title}"
        return os.path.join(self.output_dir, artist, f"{album} ({year})" if year else album), title

    def _in_library(self, task: DownloadTask, ext: str) -> str:
        """The file that the library has under the name of the task, or ""."""
        # Without a title or an ISRC the name is "track", which says nothing about the song.
        if not (self._has_real_title(task) or task.isrc):
            return ""
        album_dir, stem = self._target(task)
        # Older versions used the folder of the artist for each track of an album.
        artist_dir = self._target(replace(task, album_artist=""))[0]
        for folder in dict.fromkeys((album_dir, artist_dir)):
            path = self._find(folder, stem + ext)
            if path and self._other_disc(path, task):
                path = self._find(folder, f"{stem} (Disc {task.disc_number}){ext}")
            if path:
                return path
        return ""

    @staticmethod
    def _find(folder: str, name: str) -> str:
        """The path of a file in any letter case, or ""."""
        def key(text):
            # macOS can store an accent as a character of its own.
            return unicodedata.normalize("NFC", text).lower()

        try:
            return next((os.path.join(folder, n) for n in os.listdir(folder) if key(n) == key(name)), "")
        except OSError:
            return ""

    @staticmethod
    def _is_audio(path: str) -> bool:
        try:
            return MutagenFile(path) is not None
        except Exception:
            return False

    @staticmethod
    def _other_disc(path: str, task: DownloadTask) -> bool:
        """Disc 1 and disc 2 can both have an "01 - Intro"."""
        try:
            disc = read_audio_metadata(path)["disc_number"]
        except Exception:
            return False
        return bool(disc and task.disc_number and disc != task.disc_number)

    def _move_into_library(self, filepath: str, task: DownloadTask) -> str:
        """Give a finished file its final name. An existing file is never replaced."""
        ext = os.path.splitext(filepath)[1] or ".flac"
        album_dir, stem = self._target(task)
        # The lock stops two tasks from taking the same name.
        with self._library_lock:
            os.makedirs(album_dir, exist_ok=True)
            existing = self._in_library(task, ext)
            if existing:
                raise _InLibrary(existing)
            other = self._find(album_dir, stem + ext)
            if other and self._other_disc(other, task):
                stem += f" (Disc {task.disc_number})"
            target = YouTubeDownloader._free_path(os.path.join(album_dir, stem), ext)
            try:
                os.replace(filepath, target)
            except OSError as e:
                if e.errno != errno.EXDEV:
                    raise
                # A pooled file system: copy next to the target, so no half file shows.
                staging = tempfile.mkdtemp(prefix=_WORK_PREFIX, dir=album_dir)
                try:
                    copy = shutil.copyfile(filepath, os.path.join(staging, "copy" + ext))
                    os.replace(copy, target)
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
            return target

    def _ordered_sources(self, links: dict, isrc: str, task: DownloadTask):
        sources = []
        tidal_url = links.get("tidal_url", "")
        amazon_url = links.get("amazon_url", "")
        youtube_url = links.get("youtube_url", "")
        spotify_url = links.get("spotify_url", "")
        deezer_url = links.get("deezer_url", "")
        soundcloud_url = links.get("soundcloud_url", "")

        quality = task.options.get("quality", self.quality)

        def tidal_fn(d, f, cb):
            if not tidal_url:
                raise ValueError("No Tidal link")
            return self.tidal.download_track(tidal_url, d, quality, f, cb)

        def spotify_fn(d, f, cb):
            if not spotify_url:
                raise ValueError("No Spotify link")
            return self.spotify.download_track(spotify_url, d, f, cb)

        def qobuz_fn(d, f, cb):
            if not isrc:
                raise ValueError("No ISRC")
            q = "27" if quality == "HI_RES" else "6"
            return self.qobuz.download_track(isrc, d, q, f, cb)

        def deezer_fn(d, f, cb):
            if not deezer_url:
                raise ValueError("No Deezer link")
            q = "27" if quality == "HI_RES" else "6"
            return self.deezer.download_track(
                deezer_url=deezer_url,
                output_dir=d,
                filename=f,
                quality=q,
                progress_cb=cb,
                isrc=isrc,
            )

        def amazon_fn(d, f, cb):
            if not amazon_url:
                raise ValueError("No Amazon link")
            asin = self.amazon.extract_asin(amazon_url)
            return self.amazon.download_by_asin(asin, d, f, cb)

        def pandora_fn(d, f, cb):
            if "pandora.com" not in (task.url or ""):
                raise ValueError("No Pandora link")
            return self.pandora.download_track(task.url, d, f, cb)

        def youtube_fn(d, f, cb):
            # Try direct URL first, fall back to text search
            if youtube_url:
                return self.youtube.download_track(youtube_url, d, f, cb)
            if task.title and task.artist:
                return self.youtube.search_and_download(
                    task.title, task.artist, d, f, cb)
            raise ValueError("No YouTube URL and no title/artist for search")

        def soundcloud_fn(d, f, cb):
            if soundcloud_url:
                return self.youtube.download_external_url(soundcloud_url, d, f, cb)
            raise ValueError("No SoundCloud URL")

        order = {
            "tidal": ("Tidal", tidal_fn, bool(tidal_url)),
            "spotify": ("Spotify", spotify_fn, bool(spotify_url)),
            "deezer": ("Deezer", deezer_fn, bool(deezer_url)),
            "qobuz": ("Qobuz", qobuz_fn, bool(isrc)),
            "amazon": ("Amazon", amazon_fn, bool(amazon_url)),
        }
        if task.requested_source:
            requested_source = task.requested_source.lower()
            direct_sources = {
                "tidal": ("Tidal", bool(tidal_url), tidal_fn),
                "spotify": ("Spotify", bool(spotify_url), spotify_fn),
                "deezer": ("Deezer", bool(deezer_url), deezer_fn),
                "qobuz": ("Qobuz", bool(isrc), qobuz_fn),
                "amazon": ("Amazon", bool(amazon_url), amazon_fn),
                "youtube": ("YouTube", bool(youtube_url or task.title and task.artist), youtube_fn),
                "youtube_music": ("YouTube", bool(youtube_url or task.title and task.artist), youtube_fn),
                "soundcloud": ("SoundCloud", bool(soundcloud_url), soundcloud_fn),
                "apple": ("Apple Music", False, None),
                "apple_music": ("Apple Music", False, None),
                "itunes": ("Apple Music", False, None),
            }
            selected = direct_sources.get(requested_source)
            if not selected:
                raise ValueError(f"Unsupported selected download source: {requested_source}")
            if not selected[1]:
                raise ValueError(f"Selected download source is unavailable: {selected[0]}")
            return [(selected[0], selected[2])]

        pref = (task.preferred_source or self.preferred_source).lower()
        preferred_fallbacks = {
            "youtube": ("YouTube", youtube_fn, bool(youtube_url or task.title and task.artist)),
            "youtube_music": ("YouTube", youtube_fn, bool(youtube_url or task.title and task.artist)),
            "soundcloud": ("SoundCloud", soundcloud_fn, bool(soundcloud_url)),
        }
        if pref in preferred_fallbacks:
            name, fn, has_data = preferred_fallbacks[pref]
            if has_data and not self._is_source_in_backoff(name):
                sources.append((name, fn))

        cooled_down = []
        if pref in order:
            name, fn, has_data = order.pop(pref)
            if has_data:
                (cooled_down if self._is_source_in_backoff(name) else sources).append((name, fn))

        # Then remaining sources that actually have data.
        with_data = []
        for key, (name, fn, has_data) in order.items():
            if has_data and not self._is_source_in_backoff(name) and not any(
                existing_name == name for existing_name, _ in sources
            ):
                with_data.append((name, fn))
        sources.extend(with_data)

        # Providers in cooldown are appended after healthy primaries and fallback-only sources.
        for key, (name, fn, has_data) in order.items():
            if has_data and self._is_source_in_backoff(name) and not any(
                existing_name == name for existing_name, _ in sources
            ):
                cooled_down.append((name, fn))

        # SoundCloud fallback — only when a SoundCloud URL is available.
        soundcloud_in_sources = any(n.lower() == "soundcloud" for n, _ in sources)
        if not soundcloud_in_sources and soundcloud_url:
            (cooled_down if self._is_source_in_backoff("SoundCloud") else sources).append(
                ("SoundCloud", soundcloud_fn))

        # YouTube last resort — only appended after all other sources including SoundCloud.
        # Uses title+artist search when no youtube_url is available.
        youtube_in_sources = any(n.lower() == "youtube" for n, _ in sources)
        if not youtube_in_sources and (bool(youtube_url) or bool(task.title and task.artist)):
            sources.append(("YouTube", youtube_fn))

        sources.extend(cooled_down)

        if "pandora.com" in (task.url or ""):
            sources.insert(0, ("Pandora", pandora_fn))

        return sources

    def _is_source_in_backoff(self, source_name: str) -> bool:
        key = source_name.lower()
        return self._source_backoff_until.get(key, 0) > time.time()

    def _record_source_failure(self, source_name: str, error_message: str):
        cooldown = self._source_cooldown_seconds(error_message)
        key = source_name.lower()
        self._source_last_error[key] = error_message
        if cooldown > 0:
            self._source_backoff_until[key] = time.time() + cooldown

    @staticmethod
    def _source_cooldown_seconds(error_message: str) -> int:
        message = error_message.lower()
        if any(token in message for token in (
            "failed to resolve",
            "name resolution",
            "service unavailable",
            "bad gateway",
            "read timed out",
            "connection",
            "forbidden",
            "unauthorized",
            "token refresh failed",
            "expecting value",
            "invalid json",
            "received html",
            "support unavailable",
            "user authentication is required",
        )):
            return 15 * 60
        return 0

    def _flush_batch_completion(self, task: DownloadTask, failed: bool = False):
        """Buffer a completed/failed batch task, then flush the batch."""
        with self._lock:
            self._batch_buffer.setdefault(task.batch_id, {})[task.batch_seq] = (task, failed)
        self._flush_batch(task.batch_id)

    def _flush_batch(self, bid: str):
        """Finish buffered tasks, in seq order, that no earlier unfinished task blocks."""
        flushed = []
        with self._lock:
            buffer = self._batch_buffer.get(bid, {})
            while buffer:
                seq = min(buffer)
                if any(t.batch_id == bid and t.batch_seq < seq and t.status not in _FINISHED
                       for t in self.tasks.values()):
                    break
                task, failed = buffer.pop(seq)
                if failed:
                    self._set_failed(task)
                else:
                    task.status = DownloadStatus.COMPLETED
                    self._cancelled_ids.discard(task.id)
                flushed.append(task)
            if not buffer:
                self._batch_buffer.pop(bid, None)
        for task in flushed:
            self._notify(task)

    def _embed(self, filepath: str, task: DownloadTask, isrc: str):
        meta = Metadata(
            title=task.title if self._has_real_title(task) else "",
            artist=task.artist, album=task.album,
            album_artist=task.album_artist or task.artist,
            track_number=task.track_number or 0,
            total_tracks=task.total_tracks or 0,
            disc_number=task.disc_number or 0,
            total_discs=task.total_discs or 0,
            isrc=isrc,
        )

        # Fetch genre/label/year from MusicBrainz
        if isrc and task.options.get("details", True):
            try:
                mb = self.musicbrainz.fetch_metadata(
                    isrc, task.title, task.artist, task.album,
                    single_genre=True,
                )
                if mb.get("genre"):
                    meta.genre = mb["genre"]
                if mb.get("publisher"):
                    meta.publisher = mb["publisher"]
                if mb.get("year"):
                    meta.date = str(mb["year"])
            except Exception:
                pass

        if task.options.get("lyrics", self.embed_lyrics_flag) and task.title and task.artist:
            try:
                lr = self.lyrics.fetch(task.title, task.artist, task.album)
                if lr.get("found"):
                    meta.lyrics = lr.get("synced") or lr.get("plain", "")
            except Exception:
                pass

        cover_path = ""
        if task.cover_url and task.options.get("cover", True):
            try:
                cover_path = os.path.join(
                    tempfile.gettempdir(), f"sf_cover_{task.id}.jpg")
                download_cover(task.cover_url, cover_path)
            except Exception:
                cover_path = ""

        try:
            embed_metadata(filepath, meta, cover_path)
        except Exception:
            pass
        finally:
            if cover_path and os.path.exists(cover_path):
                os.remove(cover_path)

    def _populate_task_from_embedded_metadata(self, filepath: str, task: DownloadTask) -> None:
        try:
            audio = MutagenFile(filepath)
            tags = getattr(audio, "tags", None)
            if not tags:
                return
        except Exception:
            return

        def first_tag(*names: str) -> str:
            for name in names:
                try:
                    value = tags.get(name)
                except Exception:
                    # Some mutagen tag containers can raise for unknown keys.
                    continue
                if not value:
                    continue
                if isinstance(value, list):
                    value = value[0]
                if hasattr(value, "text"):
                    text = getattr(value, "text", [])
                    if text:
                        value = text[0]
                if isinstance(value, bytes):
                    value = value.decode("utf-8", errors="ignore")
                if value:
                    return str(value).strip()
            return ""

        try:
            title = first_tag("TITLE", "title", "©nam")
            artist = first_tag("ARTIST", "artist", "albumartist", "©ART")
            album = first_tag("ALBUM", "album", "©alb")

            # Overwrite title if current value is a URL placeholder
            has_real = DownloadManager._has_real_title(task)
            if title and not has_real:
                task.title = title
            if artist and not task.artist:
                task.artist = artist
            if album and not task.album:
                task.album = album
        except Exception:
            pass

    def _notify(self, task: DownloadTask):
        if self.on_progress:
            try:
                self.on_progress(task.to_dict())
            except Exception:
                pass

    @staticmethod
    def _safe_name(name: str) -> str:
        for c in '<>:"/\\|?*':
            name = name.replace(c, "")
        name = name.strip()[:200]
        return "_" if name in (".", "..") else name  # these two are folders, not names
