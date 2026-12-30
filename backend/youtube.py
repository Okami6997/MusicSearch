"""YouTube Music and SoundCloud downloader (yt-dlp, with proxy APIs as fallback)."""

import contextlib
import os
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from urllib.parse import quote

import requests

from .upstream_proxy_registry import provider_overrides

VIDEO_ID = re.compile(r"(?:v=|youtu\.be/|youtube\.com/(?:v|embed|shorts|live)/)([\w-]{11})")


class YouTubeDownloader:
    """Download the original audio stream (Opus or M4A) via yt-dlp.

    The SpotubeDL / Cobalt proxy APIs are the fallback and give MP3.
    Use as a last-resort fallback after Tidal/Qobuz/Amazon.
    """

    @staticmethod
    def _ytdlp_base_cmd() -> list[str]:
        """Return a runnable yt-dlp command, even when binary is not on PATH."""
        bin_path = shutil.which("yt-dlp")
        if bin_path:
            return [bin_path]
        try:
            import yt_dlp  # noqa: F401
            return [sys.executable, "-m", "yt_dlp"]
        except Exception as e:
            raise ValueError("yt-dlp not found in PATH and Python module unavailable") from e

    UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/145.0.0.0 Safari/537.36"
    )

    def __init__(self):
        from .proxy_config import configure_session_proxy
        self.session = requests.Session()
        self.session.headers["User-Agent"] = self.UA
        self.session.timeout = 120
        configure_session_proxy(self.session)
        self.spotubedl_base = (provider_overrides().get("youtube_spotubedl") or [""])[0]
        self.cobalt_endpoints = []
        try:
            overrides = provider_overrides()
            preferred = list(overrides.get("youtube_cobalt", []) or []) + self.cobalt_endpoints
            seen = set()
            self.cobalt_endpoints = [u for u in preferred if u and not (u in seen or seen.add(u))]
        except Exception:
            pass

    @staticmethod
    def _yt_dlp_common_args() -> list[str]:
        """Common yt-dlp options that reduce 403s and noisy update warnings."""
        return [
            "--no-update",
            "--extractor-args", "youtube:player_client=default,tv",
            "--add-header", "Accept-Language:en-US,en;q=0.9",
        ]

    # ── URL helpers ──────────────────────────────────────────────

    @staticmethod
    def extract_video_id(url: str) -> str:
        """Extract an 11-char YouTube video ID from any YouTube URL."""
        m = VIDEO_ID.search(url)
        if m:
            return m.group(1)
        raise ValueError(f"Could not extract YouTube video ID from: {url}")

    def search_video(self, track_name: str, artist_name: str) -> str:
        """Search YouTube for a track and return the first video URL.

        Uses YouTube's HTML search page — no API key required.
        """
        query = quote(f"{track_name} {artist_name} audio")
        search_url = f"https://www.youtube.com/results?search_query={query}"

        try:
            resp = self.session.get(search_url, timeout=15)
            resp.raise_for_status()
            m = re.search(r'"videoId":"([a-zA-Z0-9_-]{11})"', resp.text)
            if m:
                return f"https://music.youtube.com/watch?v={m.group(1)}"
        except Exception as e:
            print(f"[YouTube] Search error: {e}")

        return ""

    @staticmethod
    def _metadata_from_info(info: dict) -> dict:
        """Normalize yt-dlp track metadata into the application's metadata shape."""
        if not isinstance(info, dict):
            return {}
        title = str(info.get("track") or info.get("title") or "").strip()
        artist = str(
            info.get("artist")
            or info.get("channel")
            or info.get("uploader")
            or ""
        ).strip()
        album = str(info.get("album") or "").strip()
        thumbnail = str(info.get("thumbnail") or "").strip()
        thumbnails = info.get("thumbnails") or []
        if not thumbnail and thumbnails:
            thumbnail = str(thumbnails[-1].get("url") or "").strip()
        upload_date = str(info.get("release_date") or info.get("upload_date") or "").strip()
        year = upload_date[:4] if len(upload_date) >= 4 else ""
        duration_ms = int((info.get("duration") or 0) * 1000)
        return {
            "title": title,
            "artist": artist,
            "album": album,
            "cover_url": thumbnail,
            "duration_ms": duration_ms,
            "year": year,
        }

    def fetch_track_metadata(self, youtube_url: str) -> dict:
        """Fetch title, artist, album, artwork, duration, and year for a YouTube URL."""
        try:
            from yt_dlp import YoutubeDL
        except Exception as e:
            raise ValueError("yt-dlp not found") from e

        video_id = ""
        try:
            video_id = self.extract_video_id(youtube_url)
        except Exception:
            video_id = ""
        canonical_url = f"https://music.youtube.com/watch?v={video_id}" if video_id else youtube_url
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
        }
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(canonical_url, download=False)
        return self._metadata_from_info(info or {})

    def search_tracks(self, query: str, limit: int = 20) -> list[dict]:
        """Search YouTube Music for tracks and return a list of results.

        Uses YouTube Music's search page — no API key required.
        """
        # Primary path: parse YouTube Music search results directly.
        # Fallback to ytsearch only if Music search is sparse.

        search_url = (
            f"https://music.youtube.com/search?q={quote(query)}"
        )
        headers = {
            "User-Agent": self.UA,
            "Accept-Language": "en-US,en;q=0.9",
        }
        resp = self.session.get(search_url, headers=headers, timeout=15)
        resp.raise_for_status()
        text = resp.text

        # Extract video data from the page's initial data JSON
        results = []
        seen_ids = set()

        # Find all videoId + title pairs from the page
        # YouTube embeds data in ytInitialData JSON
        import json as _json
        m = re.search(r'var ytInitialData\s*=\s*(\{.+?\});', text)
        if not m:
            # Fallback: scrape videoId occurrences
            for vid_match in re.finditer(
                r'"videoId":"([a-zA-Z0-9_-]{11})"', text
            ):
                vid = vid_match.group(1)
                if vid not in seen_ids and len(results) < limit:
                    seen_ids.add(vid)
                    results.append({
                        "id": vid,
                        "title": "",
                        "artist": "",
                        "album": "",
                        "cover_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                        "duration_ms": 0,
                        "url": f"https://music.youtube.com/watch?v={vid}",
                    })
        else:
            try:
                data = _json.loads(m.group(1))
                # Navigate the nested structure to find music results
                tabs = ((data.get("contents") or {}).get("tabbedSearchResultsRenderer") or {}).get("tabs")
                tab = ((tabs or [{}])[0] or {}).get("tabRenderer") or {}
                contents = ((tab.get("content") or {}).get("sectionListRenderer") or {}).get("contents") or []
                for section in contents:
                    items = ((section or {}).get("musicShelfRenderer") or {}).get("contents") or []
                    for item in items:
                        if len(results) >= limit:
                            break
                        renderer = (item or {}).get("musicResponsiveListItemRenderer") or {}
                        # Extract video ID
                        play_btn = renderer.get("overlay") or {}
                        for name in ("musicItemThumbnailOverlayRenderer", "content", "musicPlayButtonRenderer",
                                     "playNavigationEndpoint", "watchEndpoint"):
                            play_btn = play_btn.get(name) or {}
                        vid = play_btn.get("videoId", "")
                        if not vid or vid in seen_ids:
                            continue
                        seen_ids.add(vid)

                        # Extract title and artist from flex columns
                        flex_cols = renderer.get("flexColumns") or []
                        title = ""
                        artist = ""
                        album = ""
                        if len(flex_cols) > 0:
                            column = (flex_cols[0] or {}).get("musicResponsiveListItemFlexColumnRenderer") or {}
                            runs = (column.get("text") or {}).get("runs") or []
                            if runs:
                                title = (runs[0] or {}).get("text") or ""
                        if len(flex_cols) > 1:
                            column = (flex_cols[1] or {}).get("musicResponsiveListItemFlexColumnRenderer") or {}
                            runs = (column.get("text") or {}).get("runs") or []
                            parts = [(r or {}).get("text") or "" for r in runs]
                            # Format: "Artist • Album • Duration" separated by " • "
                            text_parts = "".join(parts).split(" \u2022 ")
                            if text_parts:
                                artist = text_parts[0].strip()
                            if len(text_parts) > 1:
                                album = text_parts[1].strip()

                        # Extract thumbnail
                        thumbs = (renderer.get("thumbnail") or {}).get("musicThumbnailRenderer") or {}
                        thumbs = (thumbs.get("thumbnail") or {}).get("thumbnails") or []
                        cover = ""
                        if thumbs:
                            cover = (thumbs[-1] or {}).get("url") or ""

                        results.append({
                            "id": vid,
                            "title": title,
                            "artist": artist,
                            "album": album,
                            "cover_url": cover or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                            "duration_ms": 0,
                            "url": f"https://music.youtube.com/watch?v={vid}",
                        })
            except Exception as e:
                print(f"[YouTube Music] Parse error: {e}")
                # Fallback to simple videoId scraping
                for vid_match in re.finditer(
                    r'"videoId":"([a-zA-Z0-9_-]{11})"', text
                ):
                    vid = vid_match.group(1)
                    if vid not in seen_ids and len(results) < limit:
                        seen_ids.add(vid)
                        results.append({
                            "id": vid,
                            "title": "",
                            "artist": "",
                            "album": "",
                            "cover_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                            "duration_ms": 0,
                            "url": f"https://music.youtube.com/watch?v={vid}",
                        })

        if len(results) < max(8, limit // 2):
            results = self._merge_unique_tracks(results, self._playlist_tracks_from_search(query, limit), limit)

        if len(results) < max(4, limit // 4):
            results = self._merge_unique_tracks(results, self._yt_dlp_youtube_search_tracks(query, limit), limit)

        return results

    def _merge_unique_tracks(self, base: list[dict], extra: list[dict], limit: int) -> list[dict]:
        out = list(base or [])
        seen = set((t.get("id") or "") for t in out)
        for t in (extra or []):
            vid = t.get("id") or ""
            if not vid or vid in seen:
                continue
            seen.add(vid)
            out.append(t)
            if len(out) >= limit:
                break
        return out

    def _yt_dlp_youtube_search_tracks(self, query: str, limit: int) -> list[dict]:
        """Fallback search via yt_dlp ytsearch when YT Music parsing is sparse."""
        try:
            from yt_dlp import YoutubeDL
        except Exception:
            return []

        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": True,
            "noplaylist": True,
        }
        try:
            with YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
            entries = (info or {}).get("entries", []) or []
        except Exception as e:
            print(f"[YouTube Music] yt_dlp fallback search error: {e}")
            return []

        out = []
        seen = set()
        for e in entries:
            vid = (e or {}).get("id", "")
            if not vid or vid in seen:
                continue
            seen.add(vid)
            out.append({
                "id": vid,
                "title": (e or {}).get("title", ""),
                "artist": (e or {}).get("uploader", "") or (e or {}).get("channel", ""),
                "album": "",
                "cover_url": (e or {}).get("thumbnail", "") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                "duration_ms": int(((e or {}).get("duration") or 0) * 1000),
                "url": f"https://music.youtube.com/watch?v={vid}",
            })
            if len(out) >= limit:
                break
        return out

    def _playlist_tracks_from_search(self, query: str, limit: int) -> list[dict]:
        """Expand top playlist hits from YouTube Music search into track-like entries."""
        try:
            from yt_dlp import YoutubeDL
        except Exception:
            return []

        search_url = f"https://music.youtube.com/search?q={quote(query)}"
        try:
            resp = self.session.get(search_url, headers={"User-Agent": self.UA}, timeout=20)
            resp.raise_for_status()
            html = resp.text
        except Exception:
            return []

        playlist_ids = []
        seen_ids = set()
        for m in re.finditer(r'"playlistId":"([A-Za-z0-9_-]{10,})"', html):
            pid = m.group(1)
            if pid in seen_ids:
                continue
            seen_ids.add(pid)
            playlist_ids.append(pid)
            if len(playlist_ids) >= 3:
                break

        if not playlist_ids:
            return []

        out = []
        for pid in playlist_ids:
            remain = max(1, limit - len(out))
            fetch_n = min(25, remain)
            ydl_opts = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "extract_flat": True,
                "noplaylist": False,
                "playlistend": fetch_n,
            }
            try:
                with YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(f"https://music.youtube.com/playlist?list={pid}", download=False)
                entries = (info or {}).get("entries", []) or []
                for e in entries:
                    vid = (e or {}).get("id", "")
                    if not vid:
                        continue
                    out.append({
                        "id": vid,
                        "title": (e or {}).get("title", ""),
                        "artist": (e or {}).get("uploader", "") or (e or {}).get("channel", ""),
                        "album": ((info or {}).get("title") or "").removeprefix("Album - "),
                        "cover_url": (e or {}).get("thumbnail", "") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                        "duration_ms": int(((e or {}).get("duration") or 0) * 1000),
                        "url": f"https://music.youtube.com/watch?v={vid}",
                    })
                    if len(out) >= limit:
                        return out
            except Exception:
                continue

        return out

    def expand_album(self, url_or_id: str) -> list[dict]:
        """Expand a YouTube Music album/playlist URL into individual tracks."""
        from yt_dlp import YoutubeDL

        # yt-dlp opens any address, so only the ID of a link is used.
        if url_or_id.startswith("http"):
            m = re.search(r"/browse/(MPREb_[\w-]+)|[?&]list=([\w-]+)", url_or_id)
            if not m:
                raise ValueError("No YouTube album or playlist in this link")
            url_or_id = m.group(1) or m.group(2)
        if url_or_id.startswith("OLAK") or url_or_id.startswith("PL"):
            playlist_url = f"https://music.youtube.com/playlist?list={url_or_id}"
        elif url_or_id.startswith("MPRE"):
            playlist_url = f"https://music.youtube.com/browse/{url_or_id}"
        else:
            playlist_url = f"https://music.youtube.com/playlist?list={url_or_id}"

        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": "in_playlist",  # a /browse/ link points to the playlist of the album
            "noplaylist": False,
        }
        try:
            with YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(playlist_url, download=False)
        except Exception:
            return []

        if not info:
            return []

        title = info.get("title") or ""
        album_title = title.removeprefix("Album - ")
        entries = info.get("entries", []) or []
        total_tracks = len(entries)
        tracks = []
        for idx, e in enumerate(entries):
            if not e:
                continue
            vid = e.get("id", "")
            if not vid:
                continue
            tracks.append({
                "title": e.get("title", ""),
                "artist": (e.get("uploader") or e.get("channel") or "").removesuffix(" - Topic"),
                "album": album_title,
                "album_artist": "",
                "cover_url": e.get("thumbnail", "") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                "duration_ms": int((e.get("duration") or 0) * 1000),
                "track_number": idx + 1,
                "total_tracks": total_tracks,
                "disc_number": 1,
                "year": "",
                "url": f"https://music.youtube.com/watch?v={vid}",
                "source": "youtube",
            })
        # YouTube does not name the album artist. A playlist has none.
        if tracks and title != album_title:
            artist, count = Counter(t["artist"] for t in tracks).most_common(1)[0]
            for t in tracks:
                t["album_artist"] = artist if count * 2 > len(tracks) else "Various Artists"
        return tracks

    def expand_playlist(self, url_or_id: str) -> list[dict]:
        """Expand a YouTube Music playlist URL into individual tracks.

        Delegates to expand_album since yt-dlp handles both identically.
        """
        return self.expand_album(url_or_id)

    # ── Download APIs ────────────────────────────────────────────

    def _run_ytdlp(self, url: str, output_base: str, progress_cb=None) -> str:
        """Download the best audio stream and keep its format. Returns the file path."""
        import signal
        import subprocess
        from .proxy_config import get_proxy

        # On the same disk, so the last step is one rename. The path itself stays out of
        # the command, because yt-dlp expands % and $ in it.
        # An error of the cleanup must not hide the reason of a stop. The caller removes the rest.
        with tempfile.TemporaryDirectory(prefix=".download-", dir=os.path.dirname(output_base),
                                         ignore_cleanup_errors=True) as tmp:
            cmd = [
                *self._ytdlp_base_cmd(),
                *self._yt_dlp_common_args(),
                "--no-playlist",
                "--format", "bestaudio/best",
                "--extract-audio",
                # "best" copies the stream. Only uncompressed files are encoded, without a loss.
                "--audio-format", "wav>flac/aiff>flac/aif>flac/best",
                "--output", "audio.%(ext)s",
                "--no-progress",
                "--quiet",
            ]
            proxy = get_proxy()
            if proxy:
                cmd += ["--proxy", proxy]
            node_path = shutil.which("node")
            if node_path:
                cmd += ["--js-runtimes", f"node:{node_path}"]
            cmd.append(url)
            with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as log:
                process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=log, cwd=tmp,
                                           start_new_session=True)
                try:
                    end = time.monotonic() + 300
                    while process.poll() is None:
                        if time.monotonic() > end:
                            raise ValueError("yt-dlp timed out")
                        if progress_cb:
                            progress_cb(0, 1)  # raises if the user stopped the download
                        time.sleep(0.5)
                finally:
                    if process.poll() is None:
                        with contextlib.suppress(OSError):  # it ended just now
                            os.killpg(process.pid, signal.SIGKILL)  # with its FFmpeg
                    process.wait()
                log.seek(0)
                errors = [line.strip() for line in log if line.startswith("ERROR:")]
            if process.returncode != 0:
                raise ValueError(errors[-1] if errors else f"yt-dlp exited {process.returncode}")
            files = os.listdir(tmp)
            if len(files) != 1:
                raise ValueError("yt-dlp finished but output file not found")
            path = self._free_path(output_base, os.path.splitext(files[0])[1])
            os.rename(os.path.join(tmp, files[0]), path)
            return path

    def _request_spotube_dl(self, video_id: str) -> str:
        """Try SpotubeDL proxy engines for an MP3 download URL."""
        for engine in ("v1", "v3", "v2"):
            api_url = (
                f"{self.spotubedl_base}/api/download/{video_id}"
                f"?engine={engine}&format=mp3&quality=320"
            )
            try:
                resp = self.session.get(api_url, timeout=15)
                if resp.status_code == 200:
                    data = resp.json()
                    dl = data.get("url", "")
                    if dl:
                        if dl.startswith("/"):
                            dl = self.spotubedl_base + dl
                        return dl
            except Exception:
                continue
        return ""

    def _request_cobalt(self, video_id: str) -> str:
        """Fallback: Cobalt API for an MP3 download URL."""
        payload = {
            "url": f"https://music.youtube.com/watch?v={video_id}",
            "audioFormat": "mp3",
            "audioBitrate": "320",
            "downloadMode": "audio",
            "filenameStyle": "basic",
            "disableMetadata": True,
        }
        for endpoint in self.cobalt_endpoints:
            try:
                resp = self.session.post(
                    endpoint,
                    json=payload,
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    timeout=15,
                )
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if data.get("status") in ("tunnel", "redirect") and data.get("url"):
                    return data["url"]
            except Exception:
                continue
        return ""

    def _download_via_proxy(self, video_id: str, output_path: str,
                            progress_cb=None) -> str:
        """Download via SpotubeDL/Cobalt proxy APIs. Returns output_path."""
        dl_url = self._request_spotube_dl(video_id)
        if not dl_url:
            dl_url = self._request_cobalt(video_id)
        if not dl_url:
            raise ValueError("All YouTube proxy APIs failed")

        resp = self.session.get(dl_url, stream=True, timeout=120)
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))
        done = 0
        with open(output_path, "wb") as f:
            for chunk in resp.iter_content(8192):
                if chunk:
                    f.write(chunk)
                    done += len(chunk)
                    if progress_cb:
                        progress_cb(done, total)
        return output_path

    # ── Public interface ─────────────────────────────────────────

    def download_track(self, youtube_url: str, output_dir: str,
                       filename: str = "", progress_cb=None) -> str:
        """Download a track from a YouTube Music URL.

        Tries yt-dlp first (reliable, maintained), falls back to
        SpotubeDL/Cobalt proxy APIs, which give MP3. Returns the file path.
        """
        video_id = self.extract_video_id(youtube_url)
        output_base = self._output_base(output_dir, filename or f"{video_id}.mp3")

        errors = []
        try:
            return self._run_ytdlp(f"https://music.youtube.com/watch?v={video_id}", output_base, progress_cb)
        except Exception as e:
            errors.append(f"yt-dlp: {e}")

        try:
            return self._download_via_proxy(video_id, self._free_path(output_base, ".mp3"), progress_cb)
        except Exception as e:
            errors.append(f"proxy: {e}")

        raise ValueError("YouTube download failed: " + "; ".join(errors))

    def download_external_url(self, media_url: str, output_dir: str,
                              filename: str = "", progress_cb=None) -> str:
        """Download audio from an arbitrary URL (e.g., SoundCloud) via yt-dlp."""
        return self._run_ytdlp(media_url, self._output_base(output_dir, filename or "external.mp3"), progress_cb)

    @staticmethod
    def _free_path(base: str, ext: str) -> str:
        path, number = base + ext, 0
        while os.path.lexists(path):
            number += 1
            path = f"{base} ({number}){ext}"
        return path

    @staticmethod
    def _output_base(output_dir: str, filename: str) -> str:
        os.makedirs(output_dir, exist_ok=True)
        return os.path.join(output_dir, os.path.splitext(filename)[0])

    def search_and_download(self, track_name: str, artist_name: str,
                            output_dir: str, filename: str = "",
                            progress_cb=None) -> str:
        """Search YouTube for a track by name+artist and download it.

        Tries yt-dlp ytsearch first (no URL needed), falls back to
        HTML scrape + download_track.
        """
        filename = filename or f"{track_name}.mp3"

        errors = []
        try:
            return self._run_ytdlp(f"ytsearch1:{track_name} {artist_name} audio",
                                   self._output_base(output_dir, filename), progress_cb)
        except Exception as e:
            errors.append(f"yt-dlp search: {e}")

        # Fallback: HTML scrape for URL then download
        try:
            yt_url = self.search_video(track_name, artist_name)
            if not yt_url:
                raise ValueError("No results from HTML search")
            return self.download_track(yt_url, output_dir, filename, progress_cb)
        except Exception as e:
            errors.append(f"html search: {e}")

        raise ValueError(
            f"YouTube search failed for '{track_name}' by '{artist_name}': "
            + "; ".join(errors)
        )
