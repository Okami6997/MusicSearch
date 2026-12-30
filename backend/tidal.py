"""Tidal downloader - downloads tracks via Tidal API proxies."""

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import html
import json
import os
import random
import re
import subprocess
import time
from typing import Optional

import requests

from .search import classify_search_error
from .upstream_proxy_registry import merge_proxy_list, provider_overrides


class TidalSearchClient:
    """Search Tidal tracks via proxy APIs with health tracking."""

    UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/145.0.0.0 Safari/537.36"
    )
    GATEWAY_TIMEOUT = 8
    TOTAL_TIMEOUT = 20

    def __init__(self):
        from .proxy_config import configure_session_proxy
        self.session = requests.Session()
        self.session.headers["User-Agent"] = self.UA
        configure_session_proxy(self.session)
        self.APIS = []
        try:
            overrides = provider_overrides()
            self.APIS = merge_proxy_list(self.APIS, overrides.get("tidal_stream", []))
        except Exception:
            pass
        self.last_status: str = "unknown"
        self.last_error: str = ""
        self.last_exception: Exception | None = None

    def _search_items(self, query: str, limit: int, deadline: float) -> list:
        """Return the track items of the first gateway that gives a valid answer."""
        if self.APIS:
            last_exc: Exception = requests.Timeout("Tidal search time is used up")
        else:
            last_exc = ValueError("No Tidal endpoints available")
        for api in self.APIS:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                resp = self.session.get(
                    f"{api}/search",
                    params={"s": query, "limit": limit},
                    timeout=min(self.GATEWAY_TIMEOUT, remaining),
                )
                resp.raise_for_status()
                result = resp.json()
                items = result
                if isinstance(result, dict):
                    items = result.get("data")
                    if isinstance(items, dict):
                        items = items.get("items")
                    if not items:
                        items = result.get("tracks", items)
                if not isinstance(items, list):
                    raise ValueError("Tidal answer has no track list")
                return items
            except Exception as exc:
                last_exc = exc
        raise last_exc

    @staticmethod
    def _cover_url(cover_uuid) -> str:
        if not cover_uuid:
            return ""
        return f"https://resources.tidal.com/images/{cover_uuid.replace('-', '/')}/640x640.jpg"

    def search_tracks(self, query: str, limit: int = 20) -> list[dict]:
        """Search Tidal tracks by query term using the proxy API search endpoint."""
        self.last_status = "unknown"
        self.last_error = ""
        self.last_exception = None
        self._last_albums = []

        try:
            items = self._search_items(query, limit, time.monotonic() + self.TOTAL_TIMEOUT)

            tracks = []
            for item in items[:limit]:
                if isinstance(item, dict):
                    # Standardize response format
                    track_id = item.get("id") or item.get("trackId") or ""
                    if not track_id:
                        continue
                    # Artist can be a string or dict
                    artist_val = item.get("artist") or ""
                    if isinstance(artist_val, dict):
                        artist_val = artist_val.get("name") or ""
                    album_val = item.get("album") or item.get("albumName") or ""
                    album_cover = ""
                    if isinstance(album_val, dict):
                        album_cover = self._cover_url(album_val.get("cover"))
                        album_val = album_val.get("title") or ""
                    tracks.append({
                        "id": str(track_id),
                        "title": item.get("title") or "",
                        "artist": artist_val,
                        "album": album_val,
                        "cover_url": album_cover or item.get("cover") or item.get("albumArt") or item.get("image") or "",
                        "duration_ms": (item.get("duration", 0) or 0) * 1000,
                        "isrc": item.get("isrc", ""),
                        "hires": item.get("hires", False),
                        "bit_depth": item.get("bit_depth", 0) or item.get("audioQuality", 0),
                        "sample_rate": item.get("sample_rate", 0),
                        "url": item.get("url", "") or f"https://tidal.com/track/{track_id}",
                        "preview_url": "",
                        "source": "tidal",
                        "service": "Tidal",
                        "year": "",
                    })

            # Extract unique albums from track results
            seen_album_ids = set()
            albums_out = []
            for item in items[:50]:  # scan more items for album diversity
                if isinstance(item, dict):
                    album_obj = item.get("album", {})
                    if not isinstance(album_obj, dict) or not album_obj.get("id"):
                        continue
                    aid = album_obj["id"]
                    if aid in seen_album_ids:
                        continue
                    seen_album_ids.add(aid)
                    # Resolve artist name
                    artist_val = item.get("artist") or ""
                    if isinstance(artist_val, dict):
                        artist_val = artist_val.get("name") or ""
                    cover_url = self._cover_url(album_obj.get("cover"))
                    albums_out.append({
                        "id": str(aid),
                        "title": album_obj.get("title") or "",
                        "artist": artist_val,
                        "cover_url": cover_url,
                        "tracks_count": 0,
                        "release_date": "",
                        "year": "",
                        "hires": False,
                        "source": "tidal",
                        "service": "Tidal",
                    })
            self._last_albums = albums_out
            self.last_status = "healthy"

            return tracks

        except Exception as e:
            self.last_exception = e
            self.last_status, self.last_error = classify_search_error(e)
            return []

    def get_last_albums(self) -> list[dict]:
        """Return albums extracted from the previous search_tracks call."""
        return getattr(self, "_last_albums", [])

def _get_page(url: str) -> str:
    from .proxy_config import configure_session_proxy
    session = requests.Session()
    session.headers["User-Agent"] = TidalSearchClient.UA
    configure_session_proxy(session)
    resp = session.get(url, timeout=15)
    resp.raise_for_status()
    resp.encoding = "utf-8"
    return resp.text


def fetch_album_tracks(album_id: str) -> list[dict]:
    """Return the tracks of an album from its public embed page."""
    if not re.fullmatch(r"\d+", str(album_id)):
        raise ValueError(f"Invalid Tidal album id: {album_id}")
    page = _get_page(f"https://embed.tidal.com/albums/{album_id}")
    found = re.search(r"window\.tidalMediaSessionMetadata\s*=\s*", page)
    if not found:
        raise ValueError("Tidal album page has no track data")
    try:
        meta = json.JSONDecoder().raw_decode(page, found.end())[0]
    except ValueError:
        meta = None
    if not isinstance(meta, dict) or not all(isinstance(v, dict) for v in meta.values()):
        raise ValueError("Tidal album page has unreadable track data")
    header = re.search(r'<span class="media-artist" title="Artist: ([^"]*)"', page)
    album_artist = html.unescape(header.group(1)) if header else ""

    tracks, row_ids = [], []
    disc, last_index = 1, 0
    for row in re.split(r"<list-item\s", page)[1:]:
        row = row.split("</list-item>")[0]
        attrs = dict(re.findall(r'(product-id|product-type)="([^"]*)"', row.split(">")[0]))
        track_id = attrs.get("product-id", "")
        row_ids.append(track_id)
        is_track = attrs.get("product-type") == "track"
        index = re.search(r'<span slot="index">\s*(\d+)\s*</span>', row)
        if not index:
            if not is_track:
                continue
            raise ValueError("Tidal album page has a track row that cannot be read")
        number = int(index.group(1))
        # The list shows no disc field: the numbers start again on each disc.
        if number <= last_index:
            disc += 1
        last_index = number
        # Videos count in the numbering but are not tracks.
        if not is_track:
            continue
        title = re.search(r'<span slot="title">(.*?)</span>', row, re.S)
        if track_id not in meta or not title or not title.group(1).strip():
            raise ValueError("Tidal album page has a track row that cannot be read")
        length = re.search(r'<time slot="duration">\s*([\d:]+)\s*</time>', row)
        seconds = 0
        for part in length.group(1).split(":") if length else []:
            seconds = seconds * 60 + int(part or 0)
        entry = meta[track_id]
        artwork = {a.get("sizes"): a.get("src") for a in entry.get("artwork") or []}
        artist = entry.get("artist") or ""
        # Guest artists would split one album into many folders. No split on
        # commas: a name can contain one.
        if album_artist and artist.startswith(f"{album_artist}, "):
            artist = album_artist
        tracks.append({
            "title": html.unescape(title.group(1)).strip(),
            "artist": artist,
            "album": entry.get("album") or "",
            "album_artist": album_artist,
            "cover_url": artwork.get("640x640") or next(iter(artwork.values()), ""),
            "duration_ms": seconds * 1000,
            "track_number": number,
            "disc_number": disc,
            "year": "",
            "isrc": "",
            "url": f"https://tidal.com/track/{track_id}",
            "source": "tidal",
        })
    # A track in the data but not in the list means a partial list.
    if not tracks or not set(meta) <= set(row_ids) or len(set(row_ids)) != len(row_ids):
        raise ValueError("Tidal album page: track list and track data do not fit")
    for track in tracks:
        track["total_tracks"] = len(tracks)
    return tracks


def fetch_track_metadata(track_id: str) -> dict:
    """Return the metadata of a track from its public page."""
    if not re.fullmatch(r"\d+", str(track_id)):
        raise ValueError(f"Invalid Tidal track id: {track_id}")
    page = _get_page(f"https://tidal.com/track/{track_id}")
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "MusicRecording" and data.get("name"):
            break
    else:
        raise ValueError("Tidal track page has no track data")
    artists = data.get("byArtist") or []
    if isinstance(artists, dict):
        artists = [artists]
    length = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", data.get("duration") or "")
    hours, minutes, seconds = (int(v or 0) for v in (length.groups() if length else (0, 0, 0)))
    return {
        "title": data["name"],
        "artist": ", ".join(a["name"] for a in artists if a.get("name")),
        "album": (data.get("inAlbum") or {}).get("name") or "",
        "cover_url": data.get("image") or "",
        "duration_ms": (hours * 3600 + minutes * 60 + seconds) * 1000,
        "isrc": data.get("isrcCode") or "",
    }


class TidalDownloader:
    """Download tracks from Tidal via proxy APIs."""

    API_TIMEOUT = 6

    APIS = []
    UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/145.0.0.0 Safari/537.36"
    )

    def __init__(self, api_url: str = ""):
        from .proxy_config import configure_session_proxy
        self.session = requests.Session()
        self.session.headers["User-Agent"] = self.UA
        configure_session_proxy(self.session)
        self.api_pool = list(self.APIS)
        try:
            overrides = provider_overrides()
            preferred = (overrides.get("tidal_post", []) or []) + (overrides.get("tidal_stream", []) or [])
            self.api_pool = merge_proxy_list(self.api_pool, preferred)
        except Exception:
            pass
        if api_url:
            self.api_url = api_url
        else:
            try:
                self.api_url = self._pick_api()
            except ValueError:
                self.api_url = ""

    def _pick_api(self) -> str:
        if not self.api_pool:
            raise ValueError("No Tidal proxy endpoints available")
        for api in self.api_pool:
            try:
                if "zarz.moe" in api:
                    r = self.session.get("https://api.zarz.moe/v1/health", timeout=5)
                else:
                    r = self.session.head(api, timeout=5)
                if r.status_code < 500:
                    return api
            except Exception:
                continue
        return self.api_pool[0]

    @staticmethod
    def parse_track_id(tidal_url: str) -> int:
        parts = tidal_url.split("/track/")
        if len(parts) < 2:
            raise ValueError(f"Invalid Tidal URL: {tidal_url}")
        return int(parts[1].split("?")[0].strip())

    def get_download_url(self, track_id: int, quality: str = "LOSSLESS",
                         api_url: str = "") -> str:
        api_cleaning = (api_url or self.api_url).rstrip('/')
        is_post_api = "zarz.moe" in api_cleaning or api_cleaning.endswith("/tid2")
        headers = {"User-Agent": "SpotiFLAC-Mobile/1.0" if is_post_api else self.UA}

        if is_post_api:
            resp = self.session.post(
                api_cleaning,
                json={"id": str(track_id), "quality": quality},
                headers=headers,
                timeout=self.API_TIMEOUT,
            )
        else:
            url = f"{api_cleaning}/track/?id={track_id}&quality={quality}"
            resp = self.session.get(url, headers=headers, timeout=self.API_TIMEOUT)

        resp.raise_for_status()
        body = resp.json()

        if isinstance(body, dict):
            if body.get("data", {}).get("manifest"):
                return "MANIFEST:" + body["data"]["manifest"]
            if body.get("manifest"):
                return "MANIFEST:" + body["manifest"]
            if body.get("direct_download_url"):
                return body["direct_download_url"]
            if body.get("download_url"):
                return body["download_url"]
            if body.get("url"):
                return body["url"]

        if isinstance(body, list):
            for item in body:
                if isinstance(item, dict) and item.get("OriginalTrackUrl"):
                    return item["OriginalTrackUrl"]

        raise ValueError("No download URL in Tidal response")

    def _get_download_url_parallel(self, track_id: int, quality: str) -> tuple[str, str]:
        if not self.api_pool:
            raise ValueError("No Tidal proxy endpoints available")
        ordered_apis = [api for api in self.api_pool if api]
        errors = []

        executor = ThreadPoolExecutor(max_workers=min(len(ordered_apis), 6))
        try:
            futures = {
                executor.submit(self.get_download_url, track_id, quality, api): api
                for api in ordered_apis
            }
            for future in as_completed(futures, timeout=self.API_TIMEOUT + 2):
                api = futures[future]
                try:
                    return api, future.result()
                except Exception as e:
                    errors.append(f"{api}: {e}")
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        raise ValueError(f"All Tidal APIs failed: {'; '.join(errors)}")

    def download_file(self, url: str, output_path: str,
                      progress_cb=None) -> str:
        if url.startswith("MANIFEST:"):
            return self._download_manifest(url[9:], output_path, progress_cb)

        resp = self.session.get(url, stream=True, timeout=120)
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))
        done = 0
        with open(output_path, "wb") as f:
            for chunk in resp.iter_content(65536):
                f.write(chunk)
                done += len(chunk)
                if progress_cb:
                    progress_cb(done, total)
        return output_path

    def _download_manifest(self, b64: str, output_path: str,
                           progress_cb=None) -> str:
        manifest = json.loads(base64.b64decode(b64))
        mime = manifest.get("mimeType", "")
        urls = manifest.get("urls", [])
        if not urls:
            raise ValueError("No URLs in manifest")

        direct = urls[0]
        if "flac" in mime.lower():
            return self.download_file(direct, output_path, progress_cb)

        tmp = output_path + ".m4a.tmp"
        self.download_file(direct, tmp, progress_cb)
        return self._to_flac(tmp, output_path)

    @staticmethod
    def _to_flac(src: str, dst: str) -> str:
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", src, "-c:a", "flac",
                 "-compression_level", "8", dst],
                capture_output=True, check=True, timeout=300,
            )
            os.remove(src)
            return dst
        except subprocess.CalledProcessError as e:
            if os.path.exists(src):
                os.remove(src)
            raise ValueError(f"FFmpeg failed: {e.stderr.decode()}")

    def download_track(self, tidal_url: str, output_dir: str,
                       quality: str = "LOSSLESS", filename: str = "",
                       progress_cb=None) -> str:
        """Download a track from a Tidal URL."""
        track_id = self.parse_track_id(tidal_url)

        try:
            winning_api, dl_url = self._get_download_url_parallel(track_id, quality)
            self.api_url = winning_api
        except Exception:
            if quality == "HI_RES":
                return self.download_track(
                    tidal_url, output_dir, "LOSSLESS", filename, progress_cb)
            raise

        if not filename:
            filename = f"{track_id}.flac"
        if not filename.endswith(".flac"):
            filename += ".flac"
        return self.download_file(dl_url, os.path.join(output_dir, filename),
                                  progress_cb)
