"""Sync and cache upstream provider endpoints from SpotiFLAC's cloud registry."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .proxy_config import configure_session_proxy

REGISTRY_SOURCE_REPO = "BartolomeoRusso9/SpotiFLAC-Module-Version"
REGISTRY_GIST_URL = (
    "https://gist.githubusercontent.com/BartolomeoRusso9/"
    "ef9fdbbc894818aea89d25a8d99f8c77/raw"
)
BUNDLED_CACHE_FILE = Path(__file__).resolve().parents[1] / ".upstream-proxy-registry.json"
_DATA_DIR = os.environ.get("SONGSFETCH_DATA_DIR")
REGISTRY_CACHE_FILE = Path(_DATA_DIR) / BUNDLED_CACHE_FILE.name if _DATA_DIR else BUNDLED_CACHE_FILE
REGISTRY_CACHE_TTL_SECONDS = 60 * 60
# The override keys that hold the addresses of each main provider.
MAIN_PROVIDERS = {
    "tidal": ("tidal_post", "tidal_stream"),
    "qobuz": ("qobuz_stream", "qobuz_dl", "qobuz_post"),
    "amazon": ("amazon_api_bases",),
    "deezer": ("deezer_api_candidates",),
}

_SEED_PARTS = [b"spotif", b"lac:co", b"mmunity:url:v1"]
_AAD = b"spotiflac|community|url|v1"

logger = logging.getLogger(__name__)
# Holds the last fetch when it cannot be written to disk.
_unsaved_cache: dict = {}


def _decrypt_base64_payload(b64_string: str) -> dict:
    clean = "".join((b64_string or "").split())
    clean = clean.replace("-", "+").replace("_", "/")
    if not clean:
        raise ValueError("empty upstream registry payload")
    clean += "=" * ((4 - len(clean) % 4) % 4)

    raw_bytes = base64.b64decode(clean)
    nonce = raw_bytes[:12]
    encrypted_payload = raw_bytes[12:]

    hasher = hashlib.sha256()
    for part in _SEED_PARTS:
        hasher.update(part)
    key = hasher.digest()

    decrypted = AESGCM(key).decrypt(nonce, encrypted_payload, _AAD)
    return json.loads(decrypted.decode("utf-8"))


def _fetch_upstream_registry() -> dict:
    session = requests.Session()
    session.headers["User-Agent"] = "SongsFetch-ProxySync/1.0"
    configure_session_proxy(session)
    resp = session.get(f"{REGISTRY_GIST_URL}?t={int(time.time())}", timeout=10)
    resp.raise_for_status()
    registry = _decrypt_base64_payload(resp.text)
    if not any(provider_counts(registry).values()):
        # It must not replace a good list.
        raise ValueError("upstream registry has no addresses")
    return registry


def _read_cache(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache(payload: dict) -> None:
    REGISTRY_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        dir=str(REGISTRY_CACHE_FILE.parent),
        prefix=".proxy-registry-",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
        os.replace(temp_path, REGISTRY_CACHE_FILE)
    finally:
        if os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except Exception:
                pass


def _merge_registries(upstream: dict, cached: dict) -> dict:
    """Keep locally curated fallback endpoints alongside upstream values."""
    merged = dict(upstream) if isinstance(upstream, dict) else {}
    cached_fallbacks = cached.get("fallbacks") if isinstance(cached, dict) else None
    if isinstance(cached_fallbacks, dict):
        merged["fallbacks"] = cached_fallbacks
    return merged


def _fetched_at(cache: dict, now: int) -> int:
    """Return the fetch time, or 0 when it is unreadable or in the future."""
    try:
        stamp = int(cache.get("_fetched_at", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return stamp if stamp <= now else 0


def updated_at() -> int:
    """Return the fetch time of the newest copy, or 0 when unknown."""
    now = int(time.time())
    copies = (_unsaved_cache, _read_cache(REGISTRY_CACHE_FILE), _read_cache(BUNDLED_CACHE_FILE))
    return max(_fetched_at(c, now) for c in copies)


def load_registry(force_refresh: bool = False) -> tuple[dict, str]:
    """Return (registry, source) where source is 'remote' or 'cache'."""
    global _unsaved_cache
    now = int(time.time())
    bundled = _read_cache(BUNDLED_CACHE_FILE)
    copies = (_unsaved_cache, _read_cache(REGISTRY_CACHE_FILE), bundled)
    cached = max(filter(None, copies), key=lambda c: _fetched_at(c, now), default={})
    curated = bundled.get("registry", {})
    if bundled:
        # A readable bundled copy without the section means no fallbacks.
        curated = {"fallbacks": {}, **(curated or {})}

    if not force_refresh and cached and (now - _fetched_at(cached, now)) < REGISTRY_CACHE_TTL_SECONDS:
        return _merge_registries(cached.get("registry", {}), curated), "cache"

    try:
        registry = _merge_registries(_fetch_upstream_registry(), curated)
    except Exception:
        if cached and not force_refresh:
            return _merge_registries(cached.get("registry", {}), curated), "cache"
        raise

    payload = {"_fetched_at": now, "registry": registry}
    try:
        _save_cache(payload)
    except OSError as exc:
        logger.warning("Could not save proxy registry to %s: %s", REGISTRY_CACHE_FILE, exc)
        _unsaved_cache = payload
    return registry, "remote"


def refresh_registry() -> dict:
    """Force-refresh upstream registry and return a summary payload."""
    registry, source = load_registry(force_refresh=True)
    return {
        "ok": True,
        "source": source,
        "updated_at": int(time.time()),
        "providers": sorted(k for k in registry.keys() if isinstance(registry.get(k), dict)),
        "registry_repo": REGISTRY_SOURCE_REPO,
    }


def _prepend_unique(values: list[str], extra: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for v in extra + values:
        if not v or v in seen:
            continue
        seen.add(v)
        out.append(v)
    return out


def provider_overrides() -> dict:
    """Build endpoint overrides consumed by downloader classes."""
    try:
        registry, _ = load_registry(force_refresh=False)
    except Exception:
        registry = {}
    return _build_overrides(registry)


def provider_counts(upstream) -> dict[str, int]:
    """Count the addresses that the app reads from an upstream list, for each main provider."""
    registry = {k: v for k, v in upstream.items() if k != "fallbacks"} if isinstance(upstream, dict) else {}
    overrides = _build_overrides(registry)
    return {name: sum(len(overrides[key]) for key in keys) for name, keys in MAIN_PROVIDERS.items()}


def _build_overrides(registry: dict) -> dict:
    fallbacks = registry.get("fallbacks") or {}
    tidal_post = list((registry.get("tidal") or {}).get("post") or [])
    tidal_stream = list((registry.get("tidal") or {}).get("stream") or [])

    qobuz_stream = list((registry.get("qobuz") or {}).get("stream") or [])
    qobuz_dl = list((registry.get("qobuz") or {}).get("dl") or [])
    qobuz_post = list((registry.get("qobuz") or {}).get("post") or [])

    deezer_section = registry.get("deezer") or {}
    deezer_api_candidates = [
        (registry.get("community") or {}).get("deezer", ""),
        deezer_section.get("community", ""),
    ]

    amazon_section = registry.get("amazon") or {}
    amazon_api_bases = [
        amazon_section.get("community", ""),
        amazon_section.get("s", ""),
        amazon_section.get("mono", ""),
    ]
    pandora_section = registry.get("pandora") or {}
    pandora_base = pandora_section.get("zarz_base", "")
    pandora_dl = pandora_section.get("zarz_dl", "")

    return {
        "tidal_post": _proxy_values(fallbacks, "tidal_post") + [u for u in tidal_post if isinstance(u, str) and u],
        "tidal_stream": _proxy_values(fallbacks, "tidal_stream") + [u for u in tidal_stream if isinstance(u, str) and u],
        "qobuz_stream": _proxy_values(fallbacks, "qobuz_stream") + [u for u in qobuz_stream if isinstance(u, str) and u],
        "qobuz_dl": _proxy_values(fallbacks, "qobuz_dl") + [u for u in qobuz_dl if isinstance(u, str) and u],
        "qobuz_post": _proxy_values(fallbacks, "qobuz_post") + [u for u in qobuz_post if isinstance(u, str) and u],
        "deezer_api_candidates": _proxy_values(fallbacks, "deezer_api_candidates") + [u for u in deezer_api_candidates if isinstance(u, str) and u],
        "amazon_api_bases": _proxy_values(fallbacks, "amazon_api_bases") + [u for u in amazon_api_bases if isinstance(u, str) and u],
        "youtube_cobalt": _proxy_values(fallbacks, "youtube_cobalt") + [
            u for u in list((registry.get("youtube") or {}).get("cobalt") or [])
            if isinstance(u, str) and u
        ],
        "spotify_session": _proxy_values(fallbacks, "spotify_session"),
        "spotify_token": _proxy_values(fallbacks, "spotify_token"),
        "spotify_download": _proxy_values(fallbacks, "spotify_download"),
        "youtube_spotubedl": _proxy_values(fallbacks, "youtube_spotubedl"),
        "pandora_download": ([pandora_base.rstrip("/") + pandora_dl] if pandora_base and pandora_dl else [])
        + _proxy_values(fallbacks, "pandora_download"),
        "slsknet_gateways": _proxy_values(fallbacks, "slsknet_gateways"),
        "monochrome_apis": _proxy_values(fallbacks, "tidal_post")
        + [u for u in (
            "https://eu-central.monochrome.tf",
            "https://us-west.monochrome.tf",
            "https://api.monochrome.tf",
        ) if u],
    }


def _proxy_values(fallbacks: dict, key: str) -> list[str]:
    values = fallbacks.get(key, []) if isinstance(fallbacks, dict) else []
    if isinstance(values, str):
        values = [values]
    return [value for value in values if isinstance(value, str) and value]


def merge_proxy_list(existing: list[str], preferred: list[str]) -> list[str]:
    """Public helper for classes to prepend upstream endpoints to local defaults."""
    return _prepend_unique(existing or [], preferred or [])
