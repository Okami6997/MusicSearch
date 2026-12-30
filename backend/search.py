"""Search clients for external music services.

This module is search-only. Download flows remain in service-specific downloaders.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any

import requests
from urllib3.exceptions import ReadTimeoutError

RETRY_STATUSES = (429, 500, 502, 503, 504)
RETRY_BUDGET = 5  # seconds; a slow failure is not tried again


def _is_timeout(exc: Exception) -> bool:
    # A read timeout while the body loads arrives as a ConnectionError.
    return isinstance(exc, requests.Timeout) or (
        isinstance(exc, requests.ConnectionError)
        and bool(exc.args)
        and isinstance(exc.args[0], ReadTimeoutError)
    )


def call_with_retries(func):
    """Call func, and retry up to 2 times on transient HTTP and connection failures."""
    start = time.monotonic()
    for delay in (0.5, 1.0):
        try:
            return func()
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code not in RETRY_STATUSES:
                raise
            if time.monotonic() - start > RETRY_BUDGET:
                raise
        except requests.ConnectionError as exc:
            if _is_timeout(exc):
                raise
            if time.monotonic() - start > RETRY_BUDGET:
                raise
        time.sleep(delay)
    return func()


def classify_search_error(exc: Exception) -> tuple[str, str]:
    """Map an exception to a (status, error text) pair.

    The text of a requests error is not used, because it holds the URL with the query.
    """
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        code = exc.response.status_code
        if code == 429:
            status = "rate_limited"
        elif code in (401, 403):
            status = "blocked"
        else:
            status = "degraded" if code >= 500 else "error"
        return status, f"HTTP {code}"
    if _is_timeout(exc):
        return "degraded", "timeout"
    if isinstance(exc, requests.ConnectionError):
        return "degraded", "connection error"
    if isinstance(exc, requests.JSONDecodeError):
        return "error", "invalid JSON response"
    if isinstance(exc, requests.RequestException):
        return "error", type(exc).__name__
    return "error", str(exc) or type(exc).__name__


class AmazonSearchClient:
    """Anonymous Amazon Music search via the GraphQL service of the web player."""

    UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/145.0.0.0 Safari/537.36"
    )
    # The web player sends this key for visitors without a login.
    API_KEY = "amzn1.application.0358fbc02a0f449698f433a15e1f8712"
    # The web player sends the hash of a longer query, which can change with each release.
    QUERY = """
        query Search($text: String!, $specifications: [SearchSpecification]) {
          specificationSearch(specificationSearchInput: {searchText: $text, specifications: $specifications}) {
            result { edges { node { ... on Track {
              id title duration previewUrl
              contributingArtists { edges { role node { name } } }
              album { title contributingArtists { edges { role node { name } } } }
              images { url width }
            } } } }
          }
        }
    """

    def __init__(self, timeout: float = 15.0):
        from .proxy_config import configure_session_proxy
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["User-Agent"] = self.UA
        configure_session_proxy(self.session)

    @staticmethod
    def _entries(parent: dict | None, name: str) -> list[dict]:
        """A list of the answer. GraphQL sends null in place of a part that failed."""
        return [entry for entry in (parent or {}).get(name) or [] if entry]

    @classmethod
    def _artist_names(cls, artists: dict | None) -> str:
        """The names as the Amazon pages write them: "A, B & C feat. D"."""
        main, guests = [], []
        for edge in cls._entries(artists, "edges"):
            name = (edge.get("node") or {}).get("name")
            if name:
                (guests if edge.get("role") == "FEATURED" else main).append(name)
        return " feat. ".join(" & ".join(filter(None, (", ".join(names[:-1]), names[-1])))
                              for names in (main, guests) if names)

    def search_tracks(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        config = self.session.get("https://music.amazon.com/config.json", timeout=self.timeout)
        config.raise_for_status()
        device = config.json()
        if not device.get("deviceId") or not device.get("deviceType"):
            raise ValueError("Amazon public config has no device ID")
        resp = self.session.post(
            "https://gql.music.amazon.com/",
            json={"query": self.QUERY, "variables": {
                "text": query,
                "specifications": [{"label": "songs", "types": ["track"], "limit": limit}],
            }},
            headers={
                "x-api-key": self.API_KEY,
                "x-amzn-device-id": device["deviceId"],
                "x-amzn-device-type": device["deviceType"],
                "music-territory": "US",
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        answer = resp.json()
        search = (answer.get("data") or {}).get("specificationSearch") or {}
        nodes = [edge.get("node") or {} for part in self._entries(search, "result") for edge in self._entries(part, "edges")]
        tracks: list[dict[str, Any]] = []
        for node in nodes[:limit]:
            asin, album = node.get("id"), node.get("album") or {}
            if not asin or not node.get("title"):
                continue
            images = sorted(self._entries(node, "images"), key=lambda image: image.get("width") or 0)
            tracks.append({
                "id": asin,
                # Other services do not have this mark, so it would hide the same song there.
                "title": node["title"].removesuffix(" [Explicit]"),
                "artist": self._artist_names(node.get("contributingArtists")),
                "album": album.get("title") or "",
                "album_artist": self._artist_names(album.get("contributingArtists")),
                # The smallest one has 500 pixels, the largest one up to 2560.
                "cover_url": images[0].get("url") or "" if images else "",
                "duration_ms": (node.get("duration") or 0) * 1000,
                "url": f"https://music.amazon.com/tracks/{asin}",
                "isrc": "",
                "hires": False,
                "bit_depth": 0,
                "sample_rate": 0,
                "year": "",
                "preview_url": node.get("previewUrl") or "",
                "source": "amazon",
                "service": "Amazon Music",
            })
        errors = self._entries(answer, "errors")
        # An error can also be about one field only, beside good tracks.
        if search.get("result") is None or (errors and not tracks):
            raise ValueError(f"Amazon search failed: {errors[0].get('message') if errors else 'no result'}")
        return tracks


class SpotifySearchClient:
    """Anonymous Spotify search via api-partner pathfinder endpoint."""

    UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/145.0.0.0 Safari/537.36"
    )
    APP_SERVER_CONFIG_RE = re.compile(
        r'<script id="appServerConfig" type="text/plain">([^<]+)</script>'
    )

    TOTP_SECRET_B32 = (
        "GM3TMMJTGYZTQNZVGM4DINJZHA4TGOBYGMZTCMRTGEYDSMJRHE4TEOBUG4YTCMRU"
        "GQ4DQOJUGQYTAMRRGA2TCMJSHE3TCMBY"
    )
    TOTP_VERSION = 61
    TOTP_PERIOD = 30
    TOTP_DIGITS = 6

    SEARCH_SHA256 = "21b3fe49546912ba782db5c47e9ef5a7dbd20329520ba0c7d0fcfadee671d24e"
    PLAYLIST_SHA256 = "5c94045b048151be305a86df3e5c339309cbe07082e2f7975dbf14b055b06e6b"
    PLAYLIST_PAGE = 200

    def __init__(self, timeout: float = 20.0):
        from .proxy_config import configure_session_proxy
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["User-Agent"] = self.UA
        configure_session_proxy(self.session)
        self._client_version = ""
        self._device_id = ""
        self._client_id = ""
        self._access_token = ""
        self._client_token = ""

    def _totp_now(self) -> str:
        key = base64.b32decode(self.TOTP_SECRET_B32, casefold=True)
        counter = int(time.time() // self.TOTP_PERIOD)
        msg = counter.to_bytes(8, "big")
        digest = hmac.new(key, msg, hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        code_int = int.from_bytes(digest[offset:offset + 4], "big") & 0x7FFFFFFF
        return str(code_int % (10 ** self.TOTP_DIGITS)).zfill(self.TOTP_DIGITS)

    def _init_web_session(self) -> None:
        if self._client_version and self._device_id:
            return
        resp = self.session.get("https://open.spotify.com", timeout=self.timeout)
        resp.raise_for_status()

        match = self.APP_SERVER_CONFIG_RE.search(resp.text)
        if not match:
            raise ValueError("Spotify appServerConfig not found")

        raw = base64.b64decode(match.group(1)).decode("utf-8")
        cfg = json.loads(raw)
        self._client_version = cfg.get("clientVersion", "") or ""
        self._device_id = self.session.cookies.get("sp_t", "") or ""
        if not self._client_version or not self._device_id:
            raise ValueError("Spotify web session missing client version/device id")

    def _fetch_access_token(self) -> None:
        if self._access_token and self._client_id:
            return
        self._init_web_session()

        totp_code = self._totp_now()
        token_resp = self.session.get(
            "https://open.spotify.com/api/token",
            params={
                "reason": "init",
                "productType": "web-player",
                "totp": totp_code,
                "totpServer": totp_code,
                "totpVer": str(self.TOTP_VERSION),
            },
            headers={
                "User-Agent": self.UA,
                "Accept": "application/json",
                "Content-Type": "application/json;charset=UTF-8",
                "Referer": "https://open.spotify.com/",
                "Origin": "https://open.spotify.com",
            },
            timeout=self.timeout,
        )
        token_resp.raise_for_status()
        try:
            payload = token_resp.json()
        except Exception:
            raise ValueError(f"Spotify token API (status {token_resp.status_code}) returned invalid/HTML response (down or blocked)")
        self._access_token = payload.get("accessToken", "") or ""
        self._client_id = payload.get("clientId", "") or ""

        if not self._access_token or not self._client_id:
            raise ValueError("Spotify access token bootstrap failed")

    def _fetch_client_token(self) -> None:
        if self._client_token:
            return
        self._fetch_access_token()

        body = {
            "client_data": {
                "client_version": self._client_version,
                "client_id": self._client_id,
                "js_sdk_data": {
                    "device_brand": "unknown",
                    "device_model": "unknown",
                    "os": "windows",
                    "os_version": "NT 10.0",
                    "device_id": self._device_id,
                    "device_type": "computer",
                },
            }
        }
        resp = self.session.post(
            "https://clienttoken.spotify.com/v1/clienttoken",
            json=body,
            headers={
                "User-Agent": self.UA,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._access_token}",
                "Spotify-App-Version": self._client_version,
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        try:
            data = resp.json()
        except Exception:
            raise ValueError(f"Spotify clienttoken API (status {resp.status_code}) returned invalid/HTML response (down or blocked)")
        self._client_token = (
            (data.get("granted_token") or {}).get("token", "")
            or ""
        )
        if not self._client_token:
            raise ValueError("Spotify client token bootstrap failed")

    @staticmethod
    def _track_id_from_uri(uri: str) -> str:
        if not uri:
            return ""
        if ":" in uri:
            return uri.split(":")[-1]
        return uri.rstrip("/").split("/")[-1]

    def _query(self, operation: str, sha256: str, variables: dict) -> dict:
        self._fetch_client_token()
        resp = self.session.post(
            "https://api-partner.spotify.com/pathfinder/v2/query",
            json={
                "variables": variables,
                "operationName": operation,
                "extensions": {"persistedQuery": {"version": 1, "sha256Hash": sha256}},
            },
            headers={
                "User-Agent": self.UA,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._access_token}",
                "Client-Token": self._client_token,
                "Spotify-App-Version": self._client_version,
                "Origin": "https://open.spotify.com",
                "Referer": "https://open.spotify.com/",
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _names(artists: dict | None) -> str:
        names = [((a or {}).get("profile") or {}).get("name") for a in (artists or {}).get("items") or []]
        return ", ".join(filter(None, names))

    def playlist_tracks(self, playlist_id: str) -> list[dict[str, Any]]:
        """All tracks of a public playlist. Raises an error if a part is missing."""
        tracks: list[dict[str, Any]] = []
        offset, total = 0, 1
        while offset < total:
            data = call_with_retries(lambda: self._query("fetchPlaylistContents", self.PLAYLIST_SHA256, {
                "uri": f"spotify:playlist:{playlist_id}", "offset": offset, "limit": self.PLAYLIST_PAGE,
                "includeEpisodeContentRatingsV2": False,
            }))
            content = ((data.get("data") or {}).get("playlistV2") or {}).get("content") or {}
            items, total = content.get("items") or [], content.get("totalCount")
            if total is None or (total > offset and not items):
                raise ValueError("Spotify did not send the full playlist")
            offset += len(items)
            for item in items:
                track = ((item or {}).get("itemV2") or {}).get("data") or {}
                uri = track.get("uri") or ""
                # An episode is no song. A local file has no page, and other names for its fields.
                if not track.get("name") or not uri.startswith(("spotify:track:", "spotify:local:")):
                    continue
                album = track.get("albumOfTrack") or {}
                covers = sorted((album.get("coverArt") or {}).get("sources") or [], key=lambda c: c.get("height") or 0)
                tracks.append({
                    "title": track["name"],
                    "artist": self._names(track.get("artists")) or track.get("artistName") or "",
                    "album": album.get("name") or track.get("albumName") or "",
                    "album_artist": self._names(album.get("artists")),
                    "cover_url": covers[-1].get("url") or "" if covers else "",
                    "duration_ms": int((track.get("trackDuration") or track.get("localTrackDuration") or {})
                                       .get("totalMilliseconds") or 0),
                    "track_number": track.get("trackNumber") or 0,
                    "total_tracks": 0,
                    "disc_number": track.get("discNumber") or 1,
                    "year": ((album.get("date") or {}).get("isoString") or "")[:4],
                    "isrc": "",
                    "url": f"https://open.spotify.com/track/{uri.split(':')[-1]}" if uri.startswith("spotify:track:") else "",
                    "source": "spotify",
                })
        return tracks

    def search_tracks(self, query: str, limit: int = 10, offset: int = 0) -> list[dict[str, Any]]:
        data = self._query("searchDesktop", self.SEARCH_SHA256, {
            "searchTerm": query,
            "offset": max(0, int(offset)),
            "limit": max(1, min(int(limit), 50)),
            "numberOfTopResults": 5,
            "includeAudiobooks": True,
            "includeArtistHasConcertsField": False,
            "includePreReleases": True,
            "includeAuthors": False,
            "includeEpisodeContentRatingsV2": False,
        })

        items = (
            (((data.get("data") or {}).get("searchV2") or {}).get("tracksV2") or {})
            .get("items") or []
        )
        out: list[dict[str, Any]] = []
        for node in items:
            track_data = (((node or {}).get("item") or {}).get("data") or {})
            if not track_data:
                continue

            uri = track_data.get("uri", "") or ""
            track_id = self._track_id_from_uri(uri)
            artists = (((track_data.get("artists") or {}).get("items")) or [])
            artist_names = []
            for artist in artists:
                name = ((artist or {}).get("profile") or {}).get("name", "")
                if name:
                    artist_names.append(name)

            album_obj = track_data.get("albumOfTrack") or {}
            cover_sources = ((album_obj.get("coverArt") or {}).get("sources") or [])
            cover = ""
            if cover_sources:
                cover = (cover_sources[0] or {}).get("url", "") or ""

            duration_ms = int((track_data.get("duration") or {}).get("totalMilliseconds", 0) or 0)
            title = track_data.get("name", "") or ""
            if not title or not track_id:
                continue

            out.append({
                "id": track_id,
                "title": title,
                "artist": ", ".join(artist_names),
                "album": album_obj.get("name", "") or "",
                "cover_url": cover,
                "duration_ms": duration_ms,
                "url": f"https://open.spotify.com/track/{track_id}",
                "isrc": "",
                "hires": False,
                "bit_depth": 0,
                "sample_rate": 0,
                "year": "",
                "preview_url": "",
                "source": "spotify",
                "service": "Spotify",
            })

        return out

    def search_albums(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        """Search Spotify albums via pathfinder endpoint."""
        data = self._query("searchDesktop", self.SEARCH_SHA256, {
            "searchTerm": query,
            "offset": 0,
            "limit": max(1, min(int(limit), 50)),
            "numberOfTopResults": 5,
            "includeAudiobooks": True,
            "includeArtistHasConcertsField": False,
            "includePreReleases": True,
            "includeAuthors": False,
            "includeEpisodeContentRatingsV2": False,
        })

        items = (
            (((data.get("data") or {}).get("searchV2") or {}).get("albumsV2") or {})
            .get("items") or []
        )
        out: list[dict[str, Any]] = []
        for node in items:
            album_data = ((node or {}).get("data") or {})
            if not album_data:
                continue
            uri = album_data.get("uri", "") or ""
            album_id = self._track_id_from_uri(uri)
            name = album_data.get("name", "") or ""
            if not name or not album_id:
                continue

            artists = ((album_data.get("artists") or {}).get("items") or [])
            artist_names = [
                ((a or {}).get("profile") or {}).get("name", "")
                for a in artists
            ]
            artist_names = [n for n in artist_names if n]

            cover_sources = ((album_data.get("coverArt") or {}).get("sources") or [])
            cover = ""
            for src in cover_sources:
                src = src or {}
                url = src.get("url", "")
                if url:
                    cover = url
                    if (src.get("width") or 0) >= 300:
                        break

            year = ""
            date_obj = album_data.get("date") or {}
            if date_obj.get("year"):
                year = str(date_obj["year"])

            out.append({
                "id": album_id,
                "title": name,
                "artist": ", ".join(artist_names),
                "cover_url": cover,
                "tracks_count": 0,
                "release_date": "",
                "year": year,
                "hires": False,
                "source": "spotify",
                "service": "Spotify",
            })

        return out
