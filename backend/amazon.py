"""Amazon Music downloader - downloads tracks via Amazon API proxy."""

import hashlib
import html
import os
import re
import subprocess
import time
from urllib.parse import parse_qs, urlparse

import requests

from .upstream_proxy_registry import merge_proxy_list, provider_overrides

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except Exception:
    AESGCM = None


def _get_aesgcm_class():
    global AESGCM
    if AESGCM is not None:
        return AESGCM
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM as imported_aesgcm
    except Exception:
        return None
    AESGCM = imported_aesgcm
    return AESGCM


class AmazonDownloader:
    """Download tracks from Amazon Music via API proxy."""

    API_BASES = []

    _DEBUG_KEY_SEED = b"spotif" + b"lac:am" + b"azon:spotbye:api:v1"
    _DEBUG_KEY_AAD = bytes([
        0x61, 0x6D, 0x61, 0x7A, 0x6F, 0x6E, 0x7C, 0x73, 0x70, 0x6F, 0x74, 0x62,
        0x79, 0x65, 0x7C, 0x64, 0x65, 0x62, 0x75, 0x67, 0x7C, 0x76, 0x31,
    ])
    _DEBUG_KEY_NONCE = bytes([
        0x52, 0x1F, 0xA4, 0x9C, 0x13, 0x77, 0x5B, 0xE2, 0x81, 0x44, 0x90, 0x6D,
    ])
    _DEBUG_KEY_CIPHERTEXT_TAG = bytes([
        0x5B, 0xF9, 0xC1, 0x2E, 0x58, 0xF8, 0x5B, 0xC0, 0x04, 0x68, 0x7E, 0xFF,
        0x3D, 0xD6, 0x8B, 0xE3, 0x86, 0x49, 0x6C, 0xFD, 0xC1, 0x49, 0x0B, 0xFB,
        0x6C, 0x21, 0x98, 0x51, 0xF2, 0x38, 0x4B, 0x4A, 0x23, 0xE1, 0xC6, 0xD7,
        0x65, 0x7F, 0xFB, 0xA1,
    ])

    UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/145.0.0.0 Safari/537.36"
    )
    ASIN_RE = re.compile(r"(B[0-9A-Z]{9})")

    def __init__(self):
        from .proxy_config import configure_session_proxy
        self.session = requests.Session()
        self.session.headers["User-Agent"] = self.UA
        configure_session_proxy(self.session)
        self.api_bases = list(self.API_BASES)
        try:
            overrides = provider_overrides()
            self.api_bases = merge_proxy_list(self.api_bases, overrides.get("amazon_api_bases", []))
        except Exception:
            pass
        self._debug_key: str | None = None

    def _get_debug_key(self) -> str:
        if self._debug_key is not None:
            return self._debug_key
        env_key = os.environ.get("AMAZON_DEBUG_KEY", "").strip()
        if env_key:
            self._debug_key = env_key
            return self._debug_key
        aesgcm_class = _get_aesgcm_class()
        if aesgcm_class is None:
            raise ValueError(
                "Amazon spotbye debug key support unavailable; set AMAZON_DEBUG_KEY or install cryptography"
            )

        key = hashlib.sha256(self._DEBUG_KEY_SEED).digest()
        aesgcm = aesgcm_class(key)
        plaintext = aesgcm.decrypt(
            self._DEBUG_KEY_NONCE,
            self._DEBUG_KEY_CIPHERTEXT_TAG,
            self._DEBUG_KEY_AAD,
        )
        self._debug_key = plaintext.decode()
        return self._debug_key

    def extract_asin(self, url: str) -> str:
        parsed = urlparse(url)
        q = parse_qs(parsed.query)
        track_asin = (q.get("trackAsin") or q.get("trackasin") or [""])[0]
        if self.ASIN_RE.fullmatch(track_asin or ""):
            return track_asin

        path = parsed.path or ""
        m_track = re.search(r"/(?:tracks|songs)/(B[0-9A-Z]{9})", path)
        if m_track:
            return m_track.group(1)

        m = self.ASIN_RE.search(url)
        if not m:
            raise ValueError(f"No ASIN in URL: {url}")
        return m.group(1)

    def get_stream(self, asin: str) -> dict:
        errors = []
        for api_base in self.api_bases:
            for attempt in range(3):
                try:
                    headers = {}
                    if "spotbye" in api_base:
                        headers["X-Debug-Key"] = self._get_debug_key()

                    is_post = "amz.spotbye.qzz.io" in api_base

                    if is_post:
                        headers["Content-Type"] = "application/json"
                        r = self.session.post(
                            f"{api_base}/track",
                            json={"asin": asin, "tier": "best"},
                            headers=headers,
                            timeout=60,
                        )
                    else:
                        r = self.session.get(
                            f"{api_base}/track/{asin}",
                            headers=headers,
                            timeout=60,
                        )

                    if r.status_code == 401:
                        raise ValueError("Amazon proxy API returned 401 Unauthorized")
                    r.raise_for_status()
                    try:
                        d = r.json()
                    except Exception:
                        raise ValueError(f"Amazon proxy API (status {r.status_code}) returned invalid/HTML response (down or blocked)")
                    if d.get("error"):
                        raise ValueError(f"Amazon API error: {d['error']}")

                    stream_url = ""
                    dec_key = ""

                    if isinstance(d.get("stream"), dict):
                        stream_url = d["stream"].get("url") or ""
                    if isinstance(d.get("drm"), dict):
                        dec_key = d["drm"].get("key") or ""

                    if not stream_url:
                        stream_url = d.get("streamUrl") or ""
                    if not dec_key:
                        dec_key = d.get("decryptionKey") or ""

                    if not stream_url:
                        raise ValueError("No stream URL from Amazon API")

                    return {
                        "stream_url": stream_url,
                        "decryption_key": dec_key,
                    }
                except (requests.ConnectionError, requests.Timeout) as e:
                    if attempt < 2:
                        time.sleep(2 ** attempt)
                        continue
                    errors.append(f"{api_base}: unavailable: {e}")
                except Exception as e:
                    errors.append(f"{api_base}: {e}")
                    break
        raise ValueError("Amazon proxy API failed: " + "; ".join(errors))

    def _embed_page(self, url_or_asin: str, asin: str, entity: str) -> str:
        host = urlparse(url_or_asin).netloc.lower()
        # Fetch only from Amazon Music hosts: the URL comes from the user.
        if not re.fullmatch(r"music\.amazon\.(?:com|in|co\.uk|de|fr|it|es|ca|co\.jp|com\.au|com\.br|com\.mx)", host):
            host = "music.amazon.com"
        resp = self.session.get(f"https://{host}/embed/{asin}", timeout=15)
        resp.raise_for_status()
        resp.encoding = "utf-8"
        if self._input_value(resp.text, "TYPE") != entity:
            raise ValueError(f"Amazon page for {asin} is not a readable {entity} page")
        return resp.text

    @staticmethod
    def _input_value(page: str, element_id: str) -> str:
        m = re.search(rf'<input id="{element_id}"[^>]*?value="([^"]*)"', page)
        return html.unescape(m.group(1)) if m else ""

    @staticmethod
    def _text(page: str, pattern: str) -> str:
        """Return the text of the first match, without tags."""
        m = re.search(pattern, page, re.S)
        return " ".join(html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).split()) if m else ""

    @staticmethod
    def _cover(page: str) -> str:
        for tag in re.findall(r"<img\b[^>]*>", page):
            src = re.search(r'\bsrc="([^"]*)"', tag)
            if 'alt="Cover Art"' in tag and src:
                # Without the size part (._SY240_) Amazon serves the full image.
                return re.sub(r"\._[A-Z0-9_,]+_(?=\.\w+$)", "", html.unescape(src.group(1)))
        return ""

    def fetch_track_metadata(self, amazon_url_or_asin: str) -> dict:
        asin = self.extract_asin(amazon_url_or_asin)
        page = self._embed_page(amazon_url_or_asin, asin, "track")
        title = self._text(page, r'class="trackTitle\b[^"]*">(.*?)</div>')
        if not title:
            raise ValueError("Amazon track page has no title")
        return {
            "title": title,
            "artist": self._text(page, r'class="trackArtist\b[^"]*">(.*?)</div>'),
            "album": self._input_value(page, "ALBUM_TITLE"),
            "cover_url": self._cover(page),
            "duration_ms": 0,
            "isrc": "",
            "year": "",
        }

    def expand_album(self, amazon_url: str) -> list[dict]:
        """Return the tracks of an album from its public embed page."""
        # extract_asin prefers ?trackAsin=, which is one track of the album.
        m = re.search(r"/albums/(B[0-9A-Z]{9})", urlparse(amazon_url).path)
        asin = m.group(1) if m else self.extract_asin(amazon_url)
        page = self._embed_page(amazon_url, asin, "album")
        rows = re.split(r'<li\s+class="trackItem\b', page)[1:]
        # aria-setsize is the number of tracks that the page declares.
        if not rows or set(re.findall(r'aria-setsize="(\d+)"', page)) != {str(len(rows))}:
            raise ValueError("Amazon album page has no complete track list")

        album = self._text(page, r'id="contentTitle"[^>]*>(.*?)</a>')
        cover = self._cover(page)
        album_artist = self._text(page, r'class="headerMetaData\b[^"]*">(.*?)</div>')
        # What can follow the album artist when a track has guests.
        guests = tuple(album_artist + s for s in
                       (", ", " & ", " and ", " feat. ", " feat ", " ft. ", " featuring ", " [feat"))
        tracks = []
        disc, last_number = 1, 0
        for row in rows:
            row = row.split("</li>")[0]
            track_asin = re.search(r'class="trackAsin"[^>]*?value="(B[0-9A-Z]{9})"', row)
            title = self._text(row, r'class="trackListTitle\b[^"]*">(.*?)</div>')
            number = self._text(row, r'class="indexNumber">(.*?)</div>')
            if not track_asin or not title or not number.isdigit():
                raise ValueError("Amazon album page has a track row that cannot be read")
            artist = self._text(row, r'class="trackListArtist\b[^"]*">(.*?)</div>')
            # Guest artists would split one album into many folders.
            if album_artist and artist.startswith(guests):
                artist = album_artist
            # The numbers start again on each disc.
            if int(number) <= last_number:
                disc += 1
            last_number = int(number)
            tracks.append({
                "title": title,
                "artist": artist,
                "album": album,
                "album_artist": album_artist,
                "cover_url": cover,
                "duration_ms": 0,
                "track_number": last_number,
                "total_tracks": len(rows),
                "disc_number": disc,
                "year": "",
                "isrc": "",
                "url": f"https://music.amazon.com/tracks/{track_asin.group(1)}",
                "source": "amazon",
            })
        return tracks

    def download_track(self, amazon_url: str, output_dir: str,
                       filename: str = "", progress_cb=None) -> str:
        """Download a track from an Amazon Music URL."""
        asin = self.extract_asin(amazon_url)
        return self.download_by_asin(asin, output_dir, filename, progress_cb)

    def download_by_asin(self, asin: str, output_dir: str,
                         filename: str = "", progress_cb=None) -> str:
        info = self.get_stream(asin)
        tmp = os.path.join(output_dir, f"{asin}.m4a")

        resp = self.session.get(info["stream_url"], stream=True, timeout=120)
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))
        done = 0
        with open(tmp, "wb") as f:
            for chunk in resp.iter_content(65536):
                f.write(chunk)
                done += len(chunk)
                if progress_cb:
                    progress_cb(done, total)

        codec = self._codec(tmp)
        ext = ".flac" if codec == "flac" else ".m4a"
        if not filename:
            filename = f"{asin}{ext}"

        out = os.path.join(output_dir, filename)
        if not out.endswith(ext):
            out = os.path.splitext(out)[0] + ext

        if info["decryption_key"]:
            self._decrypt(tmp, out, info["decryption_key"], ext)
        else:
            if tmp != out:
                os.rename(tmp, out)
        return out

    @staticmethod
    def _codec(path: str) -> str:
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "quiet", "-select_streams", "a:0",
                 "-show_entries", "stream=codec_name",
                 "-of", "default=noprint_wrappers=1:nokey=1", path],
                capture_output=True, text=True, timeout=30,
            )
            return r.stdout.strip()
        except Exception:
            return "aac"

    @staticmethod
    def _decrypt(src: str, dst: str, key: str, ext: str):
        try:
            cmd = ["ffmpeg", "-y", "-decryption_key", key, "-i", src]
            if ext == ".flac":
                cmd += ["-c:a", "flac", "-compression_level", "8"]
            else:
                cmd += ["-c:a", "copy"]
            cmd.append(dst)
            subprocess.run(cmd, capture_output=True, check=True, timeout=300)
        finally:
            if os.path.exists(src) and src != dst:
                os.remove(src)
