import importlib.util
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import upstream_proxy_registry as reg

REPO_ROOT = Path(__file__).resolve().parents[1]
NAME = ".upstream-proxy-registry.json"
# The runner can import the module from another checkout than the tests.
BUNDLED = Path(reg.__file__).resolve().parents[1] / NAME


def payload(fetched_at, url, fallback=None):
    registry = {"tidal": {"post": [url]}}
    if fallback:
        registry["fallbacks"] = {"tidal_post": [fallback]}
    return {"_fetched_at": int(fetched_at), "registry": registry}


def load_module_copy(data_dir):
    spec = importlib.util.spec_from_file_location("backend._registry_copy", reg.__file__)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ):
        os.environ.pop("SONGSFETCH_DATA_DIR", None)
        if data_dir:
            os.environ["SONGSFETCH_DATA_DIR"] = data_dir
        spec.loader.exec_module(module)
    return module


class RegistryPathTests(unittest.TestCase):
    def test_data_dir_used_when_set(self):
        with tempfile.TemporaryDirectory() as data_dir:
            module = load_module_copy(data_dir)

            self.assertEqual(module.REGISTRY_CACHE_FILE, Path(data_dir) / NAME)
            self.assertEqual(module.BUNDLED_CACHE_FILE, BUNDLED)

    def test_default_location_when_not_set(self):
        self.assertEqual(load_module_copy(None).REGISTRY_CACHE_FILE, BUNDLED)


class RegistryLoadTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bundled = Path(folder.name) / "app" / NAME
        self.writable = Path(folder.name) / "data" / NAME
        self.bundled.parent.mkdir()
        self.writable.parent.mkdir()
        # create=True lets the same tests run against code without these names.
        for name, value in (("BUNDLED_CACHE_FILE", self.bundled),
                            ("REGISTRY_CACHE_FILE", self.writable),
                            ("_unsaved_cache", {})):
            patcher = patch.object(reg, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(reg, "_fetch_upstream_registry",
                               return_value={"tidal": {"post": ["remote"]}})
        self.fetch = patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def urls(self, registry):
        return registry["tidal"]["post"]

    def test_newer_volume_copy_wins(self):
        self.write(self.bundled, payload(time.time() - 100, "bundled"))
        self.write(self.writable, payload(time.time(), "volume"))

        registry, source = reg.load_registry()

        self.assertEqual((self.urls(registry), source), (["volume"], "cache"))

    def test_newer_bundled_copy_wins(self):
        self.write(self.bundled, payload(time.time(), "bundled"))
        self.write(self.writable, payload(time.time() - 100, "volume"))

        registry, source = reg.load_registry()

        self.assertEqual((self.urls(registry), source), (["bundled"], "cache"))
        self.fetch.assert_not_called()

    def test_updated_at_is_the_newest_copy(self):
        for bundled, volume in ((100, 200), (200, 100)):
            self.write(self.bundled, payload(bundled, "bundled"))
            self.write(self.writable, payload(volume, "volume"))

            self.assertEqual(reg.updated_at(), 200)

    def test_fallbacks_come_from_bundled_copy(self):
        self.write(self.bundled, payload(time.time() - 100, "bundled", fallback="curated"))
        self.write(self.writable, payload(time.time(), "volume", fallback="outdated"))

        cached, _ = reg.load_registry()
        fetched, _ = reg.load_registry(force_refresh=True)

        self.assertEqual(cached["fallbacks"], {"tidal_post": ["curated"]})
        self.assertEqual(fetched["fallbacks"], {"tidal_post": ["curated"]})

    def test_fetch_is_saved_to_volume_only(self):
        original = payload(0, "bundled", fallback="curated")
        self.write(self.bundled, original)

        reg.load_registry()

        self.assertEqual(self.urls(json.loads(self.writable.read_text())["registry"]), ["remote"])
        self.assertEqual(json.loads(self.bundled.read_text()), original)

    def test_save_failure_keeps_new_list_without_refetching(self):
        self.write(self.bundled, payload(0, "bundled"))

        with patch.object(reg, "_save_cache", side_effect=PermissionError("read only")):
            with self.assertLogs(reg.__name__, "WARNING"):
                first, source = reg.load_registry()
            second, _ = reg.load_registry()

            self.assertEqual((self.urls(first), source), (["remote"], "remote"))
            self.assertEqual(self.urls(second), ["remote"])
            self.assertEqual(self.fetch.call_count, 1)

            later = time.time() + reg.REGISTRY_CACHE_TTL_SECONDS + 1
            with patch.object(reg.time, "time", return_value=later), self.assertLogs(reg.__name__, "WARNING"):
                reg.load_registry()
            self.assertEqual(self.fetch.call_count, 2)

    def test_forced_refresh_always_fetches(self):
        self.write(self.writable, payload(time.time(), "volume"))

        with patch.object(reg, "_save_cache", side_effect=PermissionError("read only")), \
                self.assertLogs(reg.__name__, "WARNING"):
            reg.refresh_registry()
            summary = reg.refresh_registry()

        self.assertEqual((self.fetch.call_count, summary["source"]), (2, "remote"))

    def test_failed_forced_refresh_is_visible(self):
        self.write(self.writable, payload(time.time(), "volume"))
        self.fetch.side_effect = OSError("offline")

        with self.assertRaises(OSError):
            reg.refresh_registry()

    def test_failed_forced_refresh_returns_error_from_api(self):
        import app as app_module

        self.write(self.writable, payload(time.time(), "volume"))
        self.fetch.side_effect = OSError("offline")

        response = app_module.app.test_client().post("/api/proxies/refresh")

        self.assertEqual(response.status_code, 500)
        self.assertIn("offline", response.get_json()["error"])

    def test_normal_load_falls_back_when_fetch_fails(self):
        self.write(self.writable, payload(0, "volume"))
        self.fetch.side_effect = OSError("offline")

        registry, source = reg.load_registry()

        self.assertEqual((self.urls(registry), source), (["volume"], "cache"))

    def test_unusable_volume_copy_does_not_break_loading(self):
        self.write(self.bundled, payload(time.time() - 10, "bundled"))
        bad = {
            "not an object": "[1]",
            "text stamp": json.dumps({"_fetched_at": "abc", "registry": {}}),
            "list stamp": json.dumps({"_fetched_at": [1], "registry": {}}),
            "infinite stamp": '{"_fetched_at": 1e400, "registry": {}}',
        }
        for name, text in bad.items():
            with self.subTest(name):
                self.writable.write_text(text, encoding="utf-8")

                registry, _ = reg.load_registry()
                self.assertEqual(self.urls(registry), ["bundled"])
                reg.refresh_registry()

                saved = json.loads(self.writable.read_text())["registry"]
                self.assertEqual(self.urls(saved), ["remote"])

    def test_future_stamp_does_not_win(self):
        self.write(self.bundled, payload(time.time() - 10, "bundled"))
        self.write(self.writable, payload(time.time() + 10 ** 6, "future"))

        registry, _ = reg.load_registry()

        self.assertEqual(self.urls(registry), ["bundled"])

    def test_future_stamp_alone_causes_a_fetch(self):
        self.write(self.writable, payload(time.time() + 10 ** 6, "future"))

        registry, source = reg.load_registry()

        self.assertEqual((self.urls(registry), source), (["remote"], "remote"))

    def test_bundled_copy_without_fallbacks_drops_volume_fallbacks(self):
        self.write(self.bundled, payload(time.time() - 100, "bundled"))
        self.write(self.writable, payload(time.time(), "volume", fallback="removed"))

        cached, _ = reg.load_registry()
        fetched, _ = reg.load_registry(force_refresh=True)

        self.assertFalse(cached.get("fallbacks"))
        self.assertFalse(fetched.get("fallbacks"))

    def test_volume_fallbacks_kept_when_bundled_copy_is_unreadable(self):
        self.bundled.write_text("{oops", encoding="utf-8")
        self.write(self.writable, payload(time.time(), "volume", fallback="kept"))

        registry, _ = reg.load_registry()

        self.assertEqual(registry["fallbacks"], {"tidal_post": ["kept"]})

    def test_failed_fetch_uses_bundled_fallbacks(self):
        self.write(self.bundled, payload(1, "bundled", fallback="curated"))
        self.write(self.writable, payload(2, "volume", fallback="outdated"))
        self.fetch.side_effect = OSError("offline")

        registry, source = reg.load_registry()

        self.assertEqual((self.urls(registry), source), (["volume"], "cache"))
        self.assertEqual(registry["fallbacks"], {"tidal_post": ["curated"]})

    def test_missing_data_folder_is_created(self):
        target = self.writable.parent / "new" / "deeper" / NAME
        with patch.object(reg, "REGISTRY_CACHE_FILE", target):
            reg.load_registry()

        self.assertEqual(self.urls(json.loads(target.read_text())["registry"]), ["remote"])


class UpstreamAnswerTests(unittest.TestCase):
    def test_an_answer_without_addresses_is_an_error(self):
        with patch.object(reg.requests.Session, "get"), \
                patch.object(reg, "_decrypt_base64_payload") as decrypt:
            for answer in ({}, [1], {"tidal": {}}, {"fallbacks": {"tidal_post": ["curated"]}}):
                decrypt.return_value = answer
                with self.subTest(answer=answer), self.assertRaises(ValueError):
                    reg._fetch_upstream_registry()
            decrypt.return_value = {"community": {"deezer": "one"}}
            self.assertEqual(reg._fetch_upstream_registry(), decrypt.return_value)


class SyncScriptTests(unittest.TestCase):
    def test_sync_script_checks_writes_and_keeps_fallbacks(self):
        spec = importlib.util.spec_from_file_location(
            "sync_upstream_proxies", REPO_ROOT / "scripts" / "sync_upstream_proxies.py")
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        url = "https://remote"
        full = {"tidal": {"post": [url]}, "qobuz": {"dl": [url]},
                "amazon": {"community": url}, "deezer": {"community": url}}
        old = payload(0, "old", fallback="curated")
        with tempfile.TemporaryDirectory() as folder:
            cache_file = Path(folder) / NAME
            cache_file.write_text(json.dumps(old), encoding="utf-8")

            with patch.object(script, "CACHE_FILE", cache_file), \
                    patch.object(script, "_fetch_upstream_registry") as fetch, \
                    patch("builtins.print") as output:
                for name, args, result, code in (
                    ("down", [], OSError("offline"), 1),
                    ("incomplete", [], {**full, "deezer": {"other": url}}, 1),
                    ("check", ["--check"], full, 0),
                ):
                    with self.subTest(name):
                        fetch.side_effect = [result]
                        self.assertEqual(script.main(args), code)
                        self.assertEqual(json.loads(cache_file.read_text(encoding="utf-8")), old)
                fetch.side_effect = [full]
                self.assertEqual(script.main([]), 0)

            registry = json.loads(cache_file.read_text(encoding="utf-8"))["registry"]

        self.assertNotIn("https://", str(output.call_args_list))
        self.assertEqual(registry, {**full, "fallbacks": {"tidal_post": ["curated"]}})


if __name__ == "__main__":
    unittest.main()
