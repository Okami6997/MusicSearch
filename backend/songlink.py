"""SongLink client for resolving any music URL to other platforms."""

import re
from urllib.parse import parse_qs, urlparse

import requests

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/145.0.0.0 Safari/537.36"
)

AMAZON_ALBUM_TRACK = re.compile(r"/albums/[A-Z0-9]{10}/(B[0-9A-Z]{9})")
AMAZON_TRACK = re.compile(r"/tracks/(B[0-9A-Z]{9})")
TIDAL_TRACK = re.compile(r"tidal\.com.*?/track/(\d+)")
DEEZER_TRACK = re.compile(r"deezer\.com.*?/track/(\d+)")

# Patterns for recognized music platform URLs
MUSIC_URL_PATTERNS = [
    re.compile(r"open\.spotify\.com/(track|album|playlist)/([a-zA-Z0-9]+)"),
    re.compile(r"spotify:(track|album|playlist):([a-zA-Z0-9]+)"),
    re.compile(r"tidal\.com.*?/(track|album|playlist)/(\d+)"),
    re.compile(r"music\.amazon\..+?/(tracks|albums|playlists|playlists)/(B[0-9A-Z]{9})"),
    re.compile(r"deezer\.com.*?/(track|album|playlist)/(\d+)"),
    re.compile(r"music\.apple\.com/.+?/(album|playlist|song)/"),
    re.compile(r"itunes\.apple\.com/.+?/id\d+"),
    re.compile(r"music\.youtube\.com/watch"),
    re.compile(r"music\.youtube\.com/playlist"),
    re.compile(r"music\.youtube\.com/browse/"),
    re.compile(r"soundcloud\.com/"),
    re.compile(r"qobuz\.com/.+?/(album|track)/"),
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
        m = re.search(r"qobuz\.com.*?/(album|track)/[\w-]+/([\w]+)", url)
        if m:
            return {"platform": "qobuz", "type": m.group(1), "id": m.group(2)}
    if "youtube.com" in url or "youtu.be" in url:
        # Album URLs: /browse/MPREb_...
        m = re.search(r"music\.youtube\.com/browse/(MPREb_[A-Za-z0-9_-]+)", url)
        if m:
            return {"platform": "youtube", "type": "album", "id": m.group(1)}
        # Playlist/album URLs: /playlist?list=...
        m = re.search(r"music\.youtube\.com/playlist\?list=([A-Za-z0-9_-]+)", url)
        if m:
            list_id = m.group(1)
            p_type = "album" if list_id.startswith("OLAK") else "playlist"
            return {"platform": "youtube", "type": p_type, "id": list_id}
        # Single video
        m = re.search(r"(?:v=|/v/|youtu\.be/|/embed/)([a-zA-Z0-9_-]{11})", url)
        if m:
            return {"platform": "youtube", "type": "track", "id": m.group(1)}
    if "open.spotify.com" in url or url.startswith("spotify:"):
        m = re.search(r"(?:open\.spotify\.com|spotify)[:/](track|album|playlist)[:/]([a-zA-Z0-9]+)", url)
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
    # Generic — let song.link try to resolve it
    return {"platform": "unknown", "type": "unknown", "id": ""}


class SongLinkClient:
    """Resolve any music URL to cross-platform links and ISRC."""

    def __init__(self):
        from .proxy_config import configure_session_proxy
        self.session = requests.Session()
        self.session.headers["User-Agent"] = UA
        configure_session_proxy(self.session)

    def resolve_url(self, url: str, region: str = "") -> dict:
        """Resolve any music platform URL to all available platform links."""
        return self._resolve_by_url(url, region)

    def get_all_urls(self, url: str, region: str = "") -> dict:
        """Get Tidal/Amazon/YouTube/Spotify/ISRC from any music URL."""
        links = self._resolve_by_url(url, region)
        entities = links.get("entitiesByUniqueId", {})
        song_title = ""
        song_artist = ""
        song_album = ""
        for entity in entities.values():
            if entity.get("isrc") or entity.get("title"):
                song_title = entity.get("title", "")
                song_artist = entity.get("artistName", "")
                song_album = entity.get("albumName", "")
                break

        misresolved = self._is_misresolved_as_album(url, links)
        if misresolved:
            # SongLink returned album-level data for a track URL.
            # Correct the Amazon URL and clear all album-level links / metadata.
            amazon_url = self._norm_amazon(url) if self._amazon_track_asin_from_url(url) else ""
            return {
                "tidal_url": "",
                "amazon_url": amazon_url,
                "deezer_url": "",
                "youtube_url": links.get("youtube_url", ""),
                "spotify_url": links.get("spotify_url", ""),
                "soundcloud_url": links.get("soundcloud_url", ""),
                "isrc": "",
                "title": "",
                "artist": "",
                "album": "",
            }

        return {
            "tidal_url": links.get("tidal_url", ""),
            "amazon_url": self._norm_amazon(links.get("amazon_url", "")),
            "deezer_url": links.get("deezer_url", ""),
            "youtube_url": links.get("youtube_url", ""),
            "spotify_url": links.get("spotify_url", ""),
            "soundcloud_url": links.get("soundcloud_url", ""),
            "isrc": links.get("isrc", ""),
            "title": song_title,
            "artist": song_artist,
            "album": song_album,
        }

    def check_availability(self, url: str, original_url: str = "") -> dict:
        """Check which platforms have this track."""
        _check_url = original_url or url
        links = self._resolve_by_url(url, "")
        entities_by_id = links.get("entitiesByUniqueId", {})

        # Ensure the original platform URL is always preserved even when
        # SongLink fails (e.g. rate-limited) — the URL itself is still valid.
        parsed = parse_music_url(_check_url)
        _platform_key_map = {
            "tidal": "tidal_url", "amazon": "amazon_url",
            "deezer": "deezer_url", "spotify": "spotify_url",
            "youtube": "youtube_url", "soundcloud": "soundcloud_url",
            "apple_music": "apple_url",
        }
        pk = _platform_key_map.get(parsed.get("platform", ""))
        if pk and parsed.get("type") in ("track", "album", "song") and not links.get(pk):
            links[pk] = _check_url

        misresolved = self._is_misresolved_as_album(_check_url, links)
        if misresolved:
            # SongLink resolved a track URL to album-level data.
            # Return only the corrected Amazon track URL; clear all album-level links.
            amazon = self._norm_amazon(_check_url) if self._amazon_track_asin_from_url(_check_url) else ""
            youtube = links.get("youtube_url", "")
            spotify = links.get("spotify_url", "")
            return {
                "tidal": False, "amazon": bool(amazon),
                "qobuz": False, "deezer": False,
                "youtube": bool(youtube), "spotify": bool(spotify),
                "apple": False, "soundcloud": False,
                "tidal_url": "", "amazon_url": amazon,
                "deezer_url": "", "youtube_url": youtube,
                "spotify_url": spotify,
                "apple_url": "", "soundcloud_url": "",
                "isrc": "",
                "title": "", "artist": "", "album": "",
                "entitiesByUniqueId": entities_by_id,
            }

        tidal = links.get("tidal_url", "")
        amazon = self._norm_amazon(links.get("amazon_url", ""))
        deezer = links.get("deezer_url", "")
        youtube = links.get("youtube_url", "")
        spotify = links.get("spotify_url", "")
        apple = links.get("apple_url", "")
        soundcloud = links.get("soundcloud_url", "")
        isrc = links.get("isrc", "")
        qobuz = self._check_qobuz(isrc) if isrc else False
        song_title = ""
        song_artist = ""
        song_album = ""
        for entity in entities_by_id.values():
            if entity.get("isrc") or entity.get("title"):
                song_title = entity.get("title", "")
                song_artist = entity.get("artistName", "")
                song_album = entity.get("albumName", "")
                break

        # Try to get ISRC from Deezer if not found
        if not isrc and deezer:
            isrc = self._get_deezer_isrc(deezer)
            if isrc:
                qobuz = self._check_qobuz(isrc)

        return {
            "tidal": bool(tidal), "amazon": bool(amazon),
            "qobuz": qobuz, "deezer": bool(deezer),
            "youtube": bool(youtube), "spotify": bool(spotify),
            "apple": bool(apple), "soundcloud": bool(soundcloud),
            "tidal_url": tidal, "amazon_url": amazon,
            "deezer_url": deezer, "youtube_url": youtube,
            "spotify_url": spotify,
            "apple_url": apple, "soundcloud_url": soundcloud,
            "isrc": isrc,
            "title": song_title, "artist": song_artist, "album": song_album,
            "entitiesByUniqueId": entities_by_id,
        }

    def get_isrc(self, url: str) -> str:
        """Get ISRC from any music URL."""
        links = self._resolve_by_url(url, "")
        isrc = links.get("isrc", "")
        if not isrc:
            deezer = links.get("deezer_url", "")
            if deezer:
                isrc = self._get_deezer_isrc(deezer)
        return isrc

    def _resolve_by_url(self, url: str, region: str) -> dict:
        """Resolve via song.link API using any music URL."""
        result = {"tidal_url": "", "amazon_url": "", "deezer_url": "", "isrc": "", "entitiesByUniqueId": {}}
        api = (
            f"https://api.song.link/v1-alpha.1/links"
            f"?url={requests.utils.quote(url, safe='')}"
        )
        if region:
            api += f"&userCountry={region}"
        try:
            resp = self.session.get(api, timeout=30)
            if resp.status_code == 200:
                data = resp.json()
                lbp = data.get("linksByPlatform", {})
                result["tidal_url"] = lbp.get("tidal", {}).get("url", "")
                result["amazon_url"] = lbp.get("amazonMusic", {}).get("url", "")
                result["deezer_url"] = lbp.get("deezer", {}).get("url", "")
                result["spotify_url"] = lbp.get("spotify", {}).get("url", "")
                result["qobuz_url"] = lbp.get("qobuz", {}).get("url", "")
                result["youtube_url"] = lbp.get("youtubeMusic", {}).get("url", "")
                result["apple_url"] = lbp.get("appleMusic", {}).get("url", "")
                result["soundcloud_url"] = lbp.get("soundcloud", {}).get("url", "")
                result["entitiesByUniqueId"] = data.get("entitiesByUniqueId", {})
                for entity in result["entitiesByUniqueId"].values():
                    if entity.get("isrc"):
                        result["isrc"] = entity["isrc"]
                        break
            elif resp.status_code == 429:
                print("[SongLink] Rate limited, trying fallback...")
        except Exception as e:
            print(f"[SongLink] Error: {e}")
        return result

    def _check_qobuz(self, isrc: str) -> bool:
        # Qobuz search API now requires user authentication (app_id alone
        # is no longer sufficient) and all known download proxies are also
        # down.  Return False until the upstream situation changes.
        return False

    def _get_deezer_isrc(self, deezer_url: str) -> str:
        """Get ISRC from a Deezer track URL."""
        m = DEEZER_TRACK.search(deezer_url)
        if not m:
            return ""
        try:
            r = self.session.get(
                f"https://api.deezer.com/track/{m.group(1)}", timeout=10
            )
            if r.status_code == 200:
                isrc = r.json().get("isrc", "")
                return isrc.upper().strip() if isrc else ""
        except Exception:
            pass
        return ""

    @staticmethod
    def _is_misresolved_as_album(url: str, links: dict) -> bool:
        """Return True when a track URL was misresolved to album-level entities.

        song.link sometimes maps an Amazon/Tidal/Deezer track URL to the parent
        album rather than the individual track, resulting in all entities having
        type 'album' and no ISRC being found.
        """
        input_is_track = bool(
            AMAZON_TRACK.search(url)
            or SongLinkClient._amazon_track_asin_from_url(url)
            or TIDAL_TRACK.search(url)
            or DEEZER_TRACK.search(url)
        )
        if not input_is_track:
            return False
        if links.get("isrc"):
            return False
        entities = links.get("entitiesByUniqueId", {})
        return bool(entities) and all(e.get("type") == "album" for e in entities.values())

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
