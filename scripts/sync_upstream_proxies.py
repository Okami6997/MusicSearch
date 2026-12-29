#!/usr/bin/env python3
"""Get the upstream source list and check it.

Writes it into .upstream-proxy-registry.json, or only checks it with --check.
Exit code 1: the list does not open, cannot be decrypted, or has no addresses for a main provider.
Prints provider names and counts only, because the workflow logs are public.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CACHE_FILE = REPO_ROOT / ".upstream-proxy-registry.json"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.upstream_proxy_registry import _fetch_upstream_registry, _merge_registries, provider_counts  # noqa: E402, SLF001


def main(argv: list[str] | None = None) -> int:
    check_only = "--check" in (sys.argv[1:] if argv is None else argv)
    try:
        upstream = _fetch_upstream_registry()
        counts = provider_counts(upstream)
    except Exception as e:
        # Only the type: the message can contain an address.
        print(f"Could not get the source list: {type(e).__name__}")
        return 1

    for name, count in counts.items():
        print(f"{name}: {count} addresses")
    if not all(counts.values()):
        print("The source list is incomplete")
        return 1

    if not check_only:
        try:
            cached = json.loads(CACHE_FILE.read_text(encoding="utf-8"))["registry"]
        except Exception:
            cached = {}
        payload = {"_fetched_at": int(time.time()), "registry": _merge_registries(upstream, cached)}
        CACHE_FILE.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print("Source list written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
