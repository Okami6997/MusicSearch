"""Pandora URL parsing and download support through the configured proxy gateway."""

import os
import re

import requests

from .upstream_proxy_registry import provider_overrides


class PandoraDownloader:
    UA = "SpotiFLAC-Mobile/1.0"
    TRACK_RE = re.compile(r"pandora\.com.*?/((?:TR:[A-Za-z0-9_-]+)|(?:[A-Za-z0-9_-]+))")

    def __init__(self, timeout: float = 60.0):
        from .proxy_config import configure_session_proxy

        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["User-Agent"] = self.UA
        configure_session_proxy(self.session)
        overrides = provider_overrides()
        self.download_apis = list(overrides.get("pandora_download", []) or [])

    def extract_track_id(self, url: str) -> str:
        match = re.search(r"(?:TR:|track/|/)([A-Za-z0-9_-]+)", url or "")
        if not match:
            raise ValueError(f"No Pandora track id in URL: {url}")
        value = match.group(1)
        return value if value.startswith("TR:") else f"TR:{value}"

    def get_stream_url(self, pandora_url: str) -> str:
        if not self.download_apis:
            raise ValueError("No Pandora download endpoints are configured")

        errors = []
        for api_url in self.download_apis:
            try:
                resp = self.session.post(
                    api_url,
                    json={"platform": "pandora", "url": pandora_url},
                    headers={"Content-Type": "application/json", "User-Agent": self.UA},
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                data = resp.json()
                if data.get("success") is False:
                    raise ValueError(data.get("message", "success=false"))
                stream_url = (
                    data.get("direct_download_url")
                    or data.get("download_url")
                    or data.get("url")
                    or ((data.get("data") or {}).get("url") if isinstance(data.get("data"), dict) else "")
                )
                if stream_url:
                    return stream_url
                raise ValueError("missing stream URL")
            except Exception as exc:
                errors.append(f"{api_url}: {exc}")
        raise ValueError("Pandora download API failed: " + "; ".join(errors))

    def download_track(self, pandora_url: str, output_dir: str, filename: str,
                       progress_cb=None) -> str:
        stream_url = self.get_stream_url(pandora_url)
        os.makedirs(output_dir, exist_ok=True)
        output_path = os.path.join(output_dir, filename)
        tmp_path = output_path + ".part"
        try:
            resp = self.session.get(stream_url, stream=True, timeout=180)
            resp.raise_for_status()
            total = int(resp.headers.get("content-length", 0))
            done = 0
            with open(tmp_path, "wb") as fh:
                for chunk in resp.iter_content(256 * 1024):
                    if not chunk:
                        continue
                    fh.write(chunk)
                    done += len(chunk)
                    if progress_cb:
                        progress_cb(done, total)
            os.replace(tmp_path, output_path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
        return output_path
