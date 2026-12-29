"""Parse music URLs and find the same track on other services."""

import re
import time
import unicodedata
from threading import Lock, Thread
from urllib.parse import parse_qs, urlparse

import requests

from . import tidal
from .amazon import AmazonDownloader
from .applemusic import AppleMusicDownloader
from .deezer import DeezerClient, DeezerDownloader
from .qobuz import QobuzDownloader
from .search import SpotifySearchClient, classify_search_error
from .spotify import SpotifyDownloader
from .youtube import VIDEO_ID, YouTubeDownloader

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/145.0.0.0 Safari/537.36"
)

AMAZON_ALBUM_TRACK = re.compile(r"/albums/[A-Z0-9]{10}/(B[0-9A-Z]{9})")
AMAZON_TRACK = re.compile(r"/tracks/(B[0-9A-Z]{9})")

SEARCH_LIMIT = 10  # seconds for all searches together
SPOTIFY_PAUSE = 300  # seconds without Spotify after a timeout

# Credits that one service writes in the title and another does not.
TITLE_CREDITS = re.compile(
    r"[(\[]\s*(?:feat\b|ft\b|featuring\b|with\b)[^)\]]*[)\]]"
    r"|\s-\s+(?:feat\b|ft\b|featuring\b)(?:(?!\s-\s)[^()\[\]])*(?=\s-\s|$)", re.I)
# Only with a quoted film name: "(From The Basement)" is another recording.
TITLE_FILM = re.compile(
    r'[(\[]\s*from\b[^"\u201c\u201d)\]]*["\u201c][^"\u201c\u201d]*["\u201d][^)\]]*[)\]]'
    r'|\s-\s+from\b[^"\u201c\u201d]*["\u201c][^"\u201c\u201d]*["\u201d]\s*$', re.I)
REMASTER = re.compile(
    r"[(\[]\s*(?:\d{4}\s+)?remaster(?:ed)?(?:\s+version)?(?:\s+\d{4})?\s*[)\]]"
    r"|\s-\s+(?:\d{4}\s+)?remaster(?:ed)?(?:\s+version)?(?:\s+\d{4})?\s*$"
    r"|\bremaster(?:ed)?\b(?:\s+version\b)?", re.I)
GUEST_WORD = re.compile(r"^\s*(?:feat|ft|featuring|with)\b\.?", re.I)
ARTIST_SPLIT = re.compile(r"[,;&/\u3001]|\b(?:feat|ft|featuring|with|vs)\b\.?", re.I)
LANGUAGE_WORDS = set(
    "hindi tamil telugu kannada malayalam punjabi bengali marathi gujarati urdu english spanish "
    "french german italian portuguese japanese korean chinese mandarin arabic turkish russian".split())
VERSION_WORDS = {
    "live", "remix", "acoustic", "karaoke", "instrumental", "cover",
    "sped", "slowed", "lofi", "edit", "version",
} | LANGUAGE_WORDS
URL_KEYS = {
    "tidal": "tidal_url", "amazon": "amazon_url", "deezer": "deezer_url",
    "spotify": "spotify_url", "youtube": "youtube_url",
    "soundcloud": "soundcloud_url", "apple_music": "apple_url",
}
TRACK_FIELDS = ("title", "artist", "album", "cover_url", "duration_ms", "isrc", "year")

# Patterns for recognized music platform URLs
MUSIC_URL_PATTERNS = [
    re.compile(r"open\.spotify\.com/(?:intl-[\w-]+/)?(track|album|playlist)/([a-zA-Z0-9]+)"),
    re.compile(r"spotify:(track|album|playlist):([a-zA-Z0-9]+)"),
    re.compile(r"tidal\.com.*?/(track|album|playlist)/(\d+)"),
    re.compile(r"music\.amazon\..+?/(tracks|albums|playlists|playlists)/(B[0-9A-Z]{9})"),
    re.compile(r"deezer\.com.*?/(track|album|playlist)/(\d+)"),
    re.compile(r"music\.apple\.com/.+?/(album|playlist|song)/"),
    re.compile(r"itunes\.apple\.com/.+?/id\d+"),
    re.compile(r"(?:^|//|\.)youtube\.com/(?:watch\?(?:.*&)?v=|(?:embed|shorts|live)/)[\w-]{11}"),
    re.compile(r"(?:^|//|\.)youtu\.be/[\w-]{11}"),
    re.compile(r"(?:^|//|\.)youtube\.com/playlist\?(?:.*&)?list=[\w-]+"),
    re.compile(r"music\.youtube\.com/browse/"),
    re.compile(r"soundcloud\.com/"),
    re.compile(r"qobuz\.com/(?:.+?/)?(album|track)/"),
    re.compile(r"(pandora\.com|www\.pandora\.com)/"),
    re.compile(r"(?:monochrome\.tf|eu-central\.monochrome\.tf|us-west\.monochrome\.tf)"),
    re.compile(r"(?:slsknet\.org|slskd\.net)"),
]


def is_music_url(url: str) -> bool:
    """Check if a URL is a recognized music platform URL."""
    return any(p.search(url) for p in MUSIC_URL_PATTERNS)


def _expand_soundcloud_short_url(url: str) -> str:
    """Expand on.soundcloud.com short links to their canonical URL."""
    if "on.soundcloud.com/" not in url:
        return url
    try:
        resp = requests.head(url, allow_redirects=True, timeout=20, headers={"User-Agent": UA})
        final_url = (resp.url or "").strip()
        return final_url or url
    except Exception:
        return url


def parse_music_url(url: str) -> dict:
    """Parse a music URL and return platform info."""
    url = _expand_soundcloud_short_url(url)
    if "tidal.com" in url:
        m = re.search(r"tidal\.com.*?/(track|album|playlist)/(\d+)", url)
        if m:
            return {"platform": "tidal", "type": m.group(1), "id": m.group(2)}
    if "music.amazon" in url:
        m = AMAZON_TRACK.search(url) or AMAZON_ALBUM_TRACK.search(url)
        if m:
            return {"platform": "amazon", "type": "track", "id": m.group(1)}

        parsed = urlparse(url)
        q = parse_qs(parsed.query)
        track_asin = (q.get("trackAsin") or q.get("trackasin") or [""])[0]
        if re.fullmatch(r"B[0-9A-Z]{9}", track_asin or ""):
            return {"platform": "amazon", "type": "track", "id": track_asin}

        m = re.search(r"/albums/([A-Z0-9]{10})", url)
        if m:
            return {"platform": "amazon", "type": "album", "id": m.group(1)}
        m = re.search(r"/playlists/([A-Z0-9]{10})", url)
        if m:
            return {"platform": "amazon", "type": "playlist", "id": m.group(1)}
    if "deezer.com" in url:
        m = re.search(r"deezer\.com.*?/(track|album|playlist)/(\d+)", url)
        if m:
            return {"platform": "deezer", "type": m.group(1), "id": m.group(2)}
    if "qobuz.com" in url:
        m = re.search(r"qobuz\.com.*?/(album|track)/(?:[\w-]+/)?(\w+)", url)
        if m:
            return {"platform": "qobuz", "type": m.group(1), "id": m.group(2)}
    if "youtube.com" in url or "youtu.be" in url:
        # Album URLs: /browse/MPREb_...
        m = re.search(r"music\.youtube\.com/browse/(MPREb_[A-Za-z0-9_-]+)", url)
        if m:
            return {"platform": "youtube", "type": "album", "id": m.group(1)}
        # Playlist/album URLs: /playlist?list=...
        m = re.search(r"youtube\.com/playlist\?(?:.*&)?list=([\w-]+)", url)
        if m:
            list_id = m.group(1)
            p_type = "album" if list_id.startswith("OLAK") else "playlist"
            return {"platform": "youtube", "type": p_type, "id": list_id}
        # Single video
        m = VIDEO_ID.search(url)
        if m:
            return {"platform": "youtube", "type": "track", "id": m.group(1)}
    if "open.spotify.com" in url or url.startswith("spotify:"):
        m = re.search(r"(?:open\.spotify\.com/(?:intl-[\w-]+/)?|spotify:)(track|album|playlist)[:/]([a-zA-Z0-9]+)", url)
        if m:
            return {"platform": "spotify", "type": m.group(1), "id": m.group(2)}
    if "music.apple.com" in url or "itunes.apple.com" in url:
        m = re.search(r"[?&]i=(\d+)", url)
        if m:
            return {"platform": "apple_music", "type": "song", "id": m.group(1)}
        m = re.search(r"/(album|playlist|song)/[^/]+/([a-zA-Z0-9._-]+)", url)
        if m:
            return {"platform": "apple_music", "type": m.group(1), "id": m.group(2)}
        m = re.search(r"/id(\d+)", url)
        if m:
            return {"platform": "apple_music", "type": "song", "id": m.group(1)}
        return {"platform": "apple_music", "type": "unknown", "id": ""}
    if "soundcloud.com" in url:
        # SoundCloud set/playlist URLs contain /sets/
        if "/sets/" in url:
            m = re.search(r"soundcloud\.com/([^/?]+)/sets/([^/?]+)", url)
            set_id = f"{m.group(1)}/sets/{m.group(2)}" if m else ""
            return {"platform": "soundcloud", "type": "playlist", "id": set_id}
        return {"platform": "soundcloud", "type": "track", "id": ""}
    if "pandora.com" in url:
        return {"platform": "pandora", "type": "track", "id": url}
    if "monochrome.tf" in url:
        return {"platform": "monochrome", "type": "track", "id": url}
    if "slsknet.org" in url or "slskd.net" in url:
        return {"platform": "slsknet", "type": "track", "id": url}
    # Generic
    return {"platform": "unknown", "type": "unknown", "id": ""}


def _normalize(text: str) -> str:
    """Lower case, without accents and punctuation. All scripts stay."""
    text = unicodedata.normalize("NFKD", (text or "").casefold())
    text = text.replace("&", " and ").replace("+", " and ")
    text = re.sub(r"\bpt\b\.?\s*(?=\d)", "part ", text)
    text = re.sub(r"\.(?=\d)", " ", text)  # "1.5" is not "15"
    out, base = [], ""
    for char in text:
        category = unicodedata.category(char)
        if category[0] != "M":
            base = char
        # Only accents of Latin letters: other marks are part of the letter or the word.
        elif "\u0300" <= char <= "\u036f" and unicodedata.name(base, "").startswith("LATIN"):
            continue
        if char in "'\u2019." or category == "Cf":
            continue
        out.append(char if category[0] in "LMN" else " ")
    words = " ".join("".join(out).split())
    return re.sub(r"\blo fi\b", "lofi", unicodedata.normalize("NFC", words))


def _clean_title(title: str) -> str:
    return REMASTER.sub(" ", TITLE_CREDITS.sub(" ", TITLE_FILM.sub(" ", title or "")))


def _versions(title: str) -> set:
    words = _normalize(REMASTER.sub(" ", TITLE_FILM.sub(" ", title or ""))).split()
    # A film name can name the language: From "Pushpa (Tamil)".
    return VERSION_WORDS.intersection(words) | _languages(title)


def _languages(text: str) -> set:
    return LANGUAGE_WORDS.intersection(_normalize(text).split())


def _names(artist: str) -> set:
    names = set()
    for part in ARTIST_SPLIT.split((artist or "").removesuffix(" - Topic")):
        names.update(name.removeprefix("the ") for name in _normalize(part).split(" and "))
    return names - {""}


def _same_name(one: str, other: str) -> bool:
    # The services write Indian names differently: "Kaala Bhairava", "Kala Bhairava".
    one, other = (re.sub(r"(\D)\1+", r"\1", name.replace(" ", "")) for name in (one, other))
    return one == other


def _covered(names: set, others: set) -> bool:
    return all(any(_same_name(name, other) for other in others) for name in names)


def _guests(title: str) -> set:
    """Names in the "(feat. X)", "[with X]" and "- feat. X" credits of a title."""
    names = set()
    for credit in TITLE_CREDITS.finditer(title or ""):
        names |= _names(GUEST_WORD.sub("", credit.group().strip().strip("()[]-")))
    return names


def _guests_agree(track: dict, row: dict) -> bool:
    """A named guest must be on the other side too, or it is another recording."""
    for one, other in ((track, row), (row, track)):
        guests = _guests(one.get("title", ""))
        others = _guests(other.get("title", "")) | _names(other.get("artist", ""))
        if guests and not any(_same_name(guest, name) for guest in guests for name in others):
            return False
    return True


def _artists_fit(one: dict, other: dict) -> bool:
    """All artists of one side are on the other side. One common composer is not enough."""
    first, second = _names(one.get("artist", "")), _names(other.get("artist", ""))
    return bool(first and second) and (_covered(first, second) or _covered(second, first))


def _artists_agree(track: dict, row: dict) -> bool:
    """A side may leave artists out only when something else shows the same recording."""
    if not _artists_fit(track, row):
        return False
    first, second = _names(track.get("artist", "")), _names(row.get("artist", ""))
    smaller, larger = (first, second) if _covered(first, second) else (second, first)
    missing = {name for name in larger if not _covered({name}, smaller)}
    album = _normalize(track.get("album", ""))
    return (
        not missing or len(smaller) >= 2
        or bool(album and album == _normalize(row.get("album", "")))
        or _covered(missing, _guests(track.get("title", "")) | _guests(row.get("title", "")))
    )


def _isrc(value: str) -> str:
    return (value or "").replace("-", "").strip().upper()


def _same_isrc(track: dict, row: dict) -> bool:
    return bool(_isrc(track.get("isrc"))) and _isrc(track.get("isrc")) == _isrc(row.get("isrc"))


def _same_track(track: dict, row: dict) -> bool:
    if _same_isrc(track, row):
        return True
    length, other = track.get("duration_ms") or 0, row.get("duration_ms") or 0
    title = _normalize(_clean_title(track.get("title", "")))
    albums = track.get("album"), row.get("album")
    # "Russian Roulette" is a title, not a language version.
    in_title = _languages(track.get("title", "")) | _languages(row.get("title", ""))
    return bool(
        length and other and abs(length - other) <= 3000
        and title and title == _normalize(_clean_title(row.get("title", "")))
        and _versions(track.get("title", "")) == _versions(row.get("title", ""))
        and (not all(albums) or _languages(albums[0]) - in_title == _languages(albums[1]) - in_title)
        and _artists_agree(track, row)
        and _guests_agree(track, row)
    )


def _best_match(track: dict, rows: list) -> dict:
    matches = [row for row in rows if row.get("url") and _same_track(track, row)]
    exact = [row for row in matches if _same_isrc(track, row)]
    matches = exact or matches
    album = _normalize(track.get("album", ""))
    same_album = [row for row in matches if album and _normalize(row.get("album", "")) == album]
    matches = same_album or matches
    # Other singers for the same title and length: the right recording is not known.
    if not exact and not all(_artists_fit(a, b) for a in matches for b in matches):
        return {}
    return (matches or [{}])[0]


class SongLinkClient:
    """Read a track from the pasted link and find it on other services.

    The matching is done here: the public SongLink API is closed.
    """

    # One Spotify login for all clients and threads. The client is not thread-safe.
    _spotify_search = None
    _spotify_lock = Lock()
    _spotify_skip_until = 0.0

    def __init__(self):
        self.amazon = AmazonDownloader()
        self.apple = AppleMusicDownloader()
        self.deezer = DeezerDownloader()
        self.deezer_search = DeezerClient()
        self.qobuz = QobuzDownloader()
        self.spotify = SpotifyDownloader()
        self.youtube = YouTubeDownloader()

    def get_all_urls(self, url: str, track: dict | None = None) -> dict:
        """Links and track data for a download. Pass the known track data.

        "complete" is False when a lookup failed, so the answer must not be cached.
        """
        data, _, error, failed = self._resolve(url, track or {}, apple=False)
        data["complete"] = not (error or failed)
        return data

    def check_availability(self, url: str) -> dict:
        """Check which platforms have this track."""
        data, parsed, error, _ = self._resolve(url, {}, apple=True)
        is_track = parsed["type"] in ("track", "song")
        for key in URL_KEYS.values():
            data[key.removesuffix("_url")] = bool(data[key])
        # The downloader finds a YouTube song itself, by title and artist.
        data["youtube"] = data["youtube"] or bool(is_track and data["title"] and data["artist"])
        # A Qobuz download needs the ISRC.
        data["qobuz"] = bool(is_track and parsed["platform"] == "qobuz" and data["isrc"])
        if error:
            data["metadata_error"] = error
        return data

    def _resolve(self, url: str, known: dict, apple: bool) -> tuple:
        parsed = parse_music_url(url)
        platform, kind = parsed["platform"], parsed["type"]
        is_track = kind in ("track", "song")
        track = {key: value for key, value in known.items() if value}
        error = ""
        # Amazon gives no length and no ISRC, so another read adds nothing.
        # A Tidal page gives the exact ISRC, so read it when that is missing.
        complete = track.get("title") and track.get("artist") and (
            track.get("isrc") or platform == "amazon"
            or (track.get("duration_ms") and platform != "tidal"))
        # A download does not call iTunes (about 20 requests per minute).
        if is_track and not complete and (apple or platform != "apple_music"):
            try:
                for key, value in self._read_source(url, parsed).items():
                    if value and not track.get(key):
                        track[key] = value
            except Exception as e:
                error = classify_search_error(e)[1]  # str(e) can hold the request URL
                print(f"[Links] {platform} lookup failed: {error}")

        links = dict.fromkeys(URL_KEYS.values(), "")
        key = URL_KEYS.get(platform)
        if key and kind in ("track", "song", "album", "playlist"):
            links[key] = self._norm_amazon(url) if platform == "amazon" else url
        isrc = track["isrc"] = _isrc(track.get("isrc"))
        failed = False
        if is_track:
            searches = self._searches(platform, track, apple)
            results = self._search_all(searches)
            failed = len(results) < len(searches)
            for name, row in results.items():
                if row.get("url"):
                    links[f"{name}_url"] = row["url"]
                    isrc = isrc or _isrc(row.get("isrc"))

        data = {field: track.get(field, "") for field in TRACK_FIELDS}
        data.update(links, isrc=isrc, duration_ms=track.get("duration_ms", 0))
        return data, parsed, error, failed

    def _read_source(self, url: str, parsed: dict) -> dict:
        platform, item_id = parsed["platform"], parsed["id"]
        if platform in ("youtube", "soundcloud"):
            return self.youtube.fetch_track_metadata(url)
        if platform == "spotify":
            return self.spotify.fetch_track_metadata(url)
        if platform == "amazon":
            return self.amazon.fetch_track_metadata(url)
        if platform == "tidal":
            return tidal.fetch_track_metadata(item_id)
        if platform == "deezer":
            track = self.deezer.fetch_track(int(item_id))
            row = DeezerClient.track_row(track)
            row["year"] = (track.get("release_date") or "")[:4]
            return {field: row[field] for field in TRACK_FIELDS}
        if platform == "apple_music":
            track = self.apple.lookup_track(int(item_id))
            return {
                "title": track.get("trackName", ""),
                "artist": track.get("artistName", ""),
                "album": track.get("collectionName", ""),
                "cover_url": track.get("artworkUrl100", "").replace("100x100", "600x600"),
                "duration_ms": track.get("trackTimeMillis", 0),
                "year": str(track.get("releaseDate", ""))[:4],
            }
        if platform == "qobuz":
            resp = self.qobuz.session.get(
                f"{self.qobuz.API_BASE}/track/get",
                params={"track_id": item_id, "app_id": self.qobuz.APP_ID},
                timeout=20,
            )
            resp.raise_for_status()
            track = resp.json()
            album = track.get("album") or {}
            return {
                "title": track.get("title", ""),
                "artist": (track.get("performer") or {}).get("name", ""),
                "album": album.get("title", ""),
                "cover_url": (album.get("image") or {}).get("large", ""),
                "duration_ms": int((track.get("duration", 0) or 0) * 1000),
                "isrc": track.get("isrc", ""),
                "year": (album.get("release_date_original") or "")[:4],
            }
        return {}

    def _searches(self, platform: str, track: dict, apple: bool) -> dict:
        isrc = track.get("isrc", "")
        title, artist = track.get("title", ""), track.get("artist", "")
        query = f"{_clean_title(title)} {ARTIST_SPLIT.split(artist)[0]}".strip()
        # Without a length, only an equal ISRC can match.
        by_text = bool(title and artist and track.get("duration_ms"))
        searches = {}

        def deezer():
            if isrc:
                try:
                    return DeezerClient.track_row(self.deezer.fetch_track(f"isrc:{isrc}"))
                except ValueError as e:
                    if isinstance(e, requests.RequestException):
                        raise
                    # Deezer does not know this ISRC.
            if not by_text:
                return {}
            try:
                rows = self.deezer_search.search_tracks(query)
            except ValueError as e:
                # Deezer is closed in some regions. All other errors can pass.
                if not str(e).startswith("Deezer sent no rows"):
                    raise
                return {}
            return _best_match(track, rows)

        if platform != "deezer" and (isrc or by_text):
            searches["deezer"] = deezer
        if by_text and platform != "spotify":
            searches["spotify"] = lambda: _best_match(track, self._search_spotify(query))
        if by_text and apple and platform != "apple_music":
            searches["apple"] = lambda: _best_match(track, [{
                "title": row.get("trackName", ""),
                "artist": row.get("artistName", ""),
                "album": row.get("collectionName", ""),
                "duration_ms": row.get("trackTimeMillis", 0),
                "url": row.get("trackViewUrl", ""),
            } for row in self.apple.search_track(query, limit=25)])
        return searches

    @staticmethod
    def _search_all(searches: dict) -> dict:
        results = {}

        def run(name, search):
            try:
                results[name] = search()
            except Exception as e:
                print(f"[Links] {name} search failed: {classify_search_error(e)[1]}")

        # Daemon threads, not an executor: it refuses work while Python finishes the downloads.
        threads = [Thread(target=run, args=item, daemon=True) for item in searches.items()]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + SEARCH_LIMIT
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
        return dict(results)

    @staticmethod
    def _search_spotify(query: str) -> list:
        cls = SongLinkClient
        if not cls._spotify_lock.acquire(timeout=SEARCH_LIMIT):
            raise requests.Timeout("Spotify is busy")
        try:
            if time.monotonic() < cls._spotify_skip_until:
                raise requests.Timeout("Spotify is paused after a timeout")
            fresh = cls._spotify_search is None
            if fresh:
                cls._spotify_search = SpotifySearchClient(timeout=SEARCH_LIMIT)
            try:
                try:
                    return cls._spotify_search.search_tracks(query, limit=25)
                except requests.HTTPError as e:
                    # The anonymous login expires.
                    if fresh or e.response is None or e.response.status_code != 401:
                        raise
                    cls._spotify_search = SpotifySearchClient(timeout=SEARCH_LIMIT)
                    return cls._spotify_search.search_tracks(query, limit=25)
            except requests.RequestException as e:
                # A skip itself does not come here, so the pause is not made longer.
                if classify_search_error(e)[1] == "timeout":
                    cls._spotify_skip_until = time.monotonic() + SPOTIFY_PAUSE
                raise
        finally:
            cls._spotify_lock.release()

    @staticmethod
    def _amazon_track_asin_from_url(url: str) -> str:
        if not url:
            return ""
        m = AMAZON_ALBUM_TRACK.search(url) or AMAZON_TRACK.search(url)
        if m:
            return m.group(1)

        parsed = urlparse(url)
        q = parse_qs(parsed.query)
        track_asin = (q.get("trackAsin") or q.get("trackasin") or [""])[0]
        if re.fullmatch(r"B[0-9A-Z]{9}", track_asin or ""):
            return track_asin
        return ""

    @staticmethod
    def _norm_amazon(url: str) -> str:
        if not url:
            return ""
        track_asin = SongLinkClient._amazon_track_asin_from_url(url)
        if track_asin:
            return f"https://music.amazon.com/tracks/{track_asin}"
        return url
