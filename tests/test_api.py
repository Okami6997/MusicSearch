import concurrent.futures
import importlib.util
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import app as app_module
from backend.qobuz import QobuzDownloader

HOST = "localhost:4000"
SOCKET_URL = "/socket.io/?EIO=4&transport=polling"


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.manager = MagicMock()
        self.manager.add_track.return_value = "task"
        for patcher in (
            patch.object(app_module, "SETTINGS_FILE", os.path.join(self.tmp, "settings.json")),
            patch.dict(app_module.settings, app_module.DEFAULT_SETTINGS),
            patch.object(app_module, "download_manager", self.manager),
            patch.object(app_module.history, "add_operation"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = app_module.app.test_client()

    def send(self, method, path, host=HOST, headers=None, **kwargs):
        return self.client.open(
            path, method=method, base_url=f"http://{host}", headers=headers or {}, **kwargs
        )


class UpdateCheckTests(ApiTestCase):
    def test_compares_the_newest_release_with_the_own_version(self):
        offline = OSError("offline")
        cases = [  # own version, release tag or failure, update_available, has an error
            ("1.9.0", "v1.10.0", True, False),
            ("1.10.0", "v1.9.0", False, False),
            ("1.5.0", "v1.5.0", False, False),
            ("1.5.0", "latest", False, True),
            ("1.5.0", offline, False, True),
            ("unknown", "v1.5.0", False, True),
        ]
        for own, tag, available, error in cases:
            with self.subTest(own=own, tag=tag), patch.object(app_module, "VERSION", own), \
                    patch.object(app_module.http_requests, "get") as get:
                get.side_effect = tag if tag is offline else None
                get.return_value.json.return_value = {"tag_name": tag}
                body = self.send("GET", "/api/check-update").get_json()
                self.assertEqual((body["current"], body["update_available"], "error" in body), (own, available, error))


class SettingsTests(ApiTestCase):
    def test_source_list_date_is_read_only(self):
        with patch.object(app_module, "updated_at", return_value=123):
            self.assertEqual(self.send("GET", "/api/settings").get_json()["source_list_updated_at"], 123)
            self.send("POST", "/api/settings", json={"source_list_updated_at": 5})
        with open(app_module.SETTINGS_FILE, encoding="utf-8") as fh:
            self.assertNotIn("source_list_updated_at", json.load(fh))


class OriginTests(ApiTestCase):
    def post(self, origin=None, host=HOST, headers=None):
        headers = dict(headers or {})
        if origin is not None:
            headers["Origin"] = origin
        return self.send("POST", "/api/queue/clear", host=host, headers=headers)

    def test_cross_origin_post_is_rejected(self):
        for origin in ("http://evil.example", "http://localhost:5000", "http://localhost", "http://localhost:x"):
            response = self.post(origin)
            self.assertEqual(response.status_code, 403, origin)
            self.assertIn("error", response.get_json())
        self.assertEqual(self.manager.method_calls, [])

    def test_cross_origin_delete_is_rejected(self):
        response = self.send("DELETE", "/api/resample/schedule/x", headers={"Origin": "http://evil.example"})
        self.assertEqual(response.status_code, 403)

    def test_host_names_with_underscore_and_ipv6(self):
        for host in ("songs_fetch:3000", "[::1]:4000"):
            self.assertEqual(self.post(f"http://{host}", host=host).status_code, 200, host)
            self.assertEqual(self.post("http://evil.example", host=host).status_code, 403, host)
        forwarded = {"X-Forwarded-Host": "songs_fetch:3000"}
        self.assertEqual(self.post("http://songs_fetch:3000", headers=forwarded).status_code, 200)
        self.assertEqual(self.post("http://songs_fetch:3001", headers=forwarded).status_code, 403)

    def test_null_origin_is_rejected(self):
        self.assertEqual(self.post("null").status_code, 403)

    def test_same_origin_post_is_allowed(self):
        self.assertEqual(self.post(f"http://{HOST}").status_code, 200)

    def test_default_ports_match(self):
        for origin, host in (
            ("https://music.example", "music.example"),
            ("https://music.example", "music.example:443"),
            ("http://music.example", "music.example:80"),
        ):
            self.assertEqual(self.post(origin, host=host).status_code, 200, host)

    def test_same_origin_post_behind_proxy_is_allowed(self):
        forwarded = {"X-Forwarded-Host": "music.example", "X-Forwarded-Proto": "https"}
        self.assertEqual(self.post("https://music.example", headers=forwarded).status_code, 200)
        self.assertEqual(self.post("https://evil.example", headers=forwarded).status_code, 403)

    def test_post_without_origin_is_allowed(self):
        self.assertEqual(self.post().status_code, 200)

    def test_no_cors_header_on_responses(self):
        for method in ("GET", "OPTIONS"):
            response = self.send(method, "/api/health", headers={"Origin": "http://evil.example"})
            self.assertNotIn("Access-Control-Allow-Origin", response.headers)

    def test_socket_rejects_cross_origin(self):
        response = self.send("GET", SOCKET_URL, headers={"Origin": "http://evil.example"})
        self.assertEqual(response.status_code, 400)

    def test_socket_allows_same_origin_direct_and_behind_proxy(self):
        direct = self.send("GET", SOCKET_URL, headers={"Origin": f"http://{HOST}"})
        tls_proxy = self.send("GET", SOCKET_URL, host="music.example", headers={
            "Origin": "https://music.example", "X-Forwarded-Proto": "https",
        })
        host_proxy = self.send("GET", SOCKET_URL, headers={
            "Origin": "https://music.example",
            "X-Forwarded-Host": "music.example", "X-Forwarded-Proto": "https",
        })
        self.assertEqual([r.status_code for r in (direct, tls_proxy, host_proxy)], [200, 200, 200])


class RetryTests(ApiTestCase):
    def test_retry_route(self):
        for started, code in ((True, 200), (False, 409)):
            self.manager.retry_task.return_value = started
            self.assertEqual(self.send("POST", "/api/queue/retry/abc").status_code, code)
            self.manager.retry_task.assert_called_with("abc")


class DeleteTests(ApiTestCase):
    def delete(self, name):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as fh:
            fh.write(b"x")
        response = self.send("POST", "/api/files/delete", json={"files": [path]})
        return path, response.get_json()[0]

    def test_non_audio_file_is_kept(self):
        path, result = self.delete("notes.txt")
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "Not an audio file")
        self.assertTrue(os.path.exists(path))

    def test_audio_file_is_removed(self):
        path, result = self.delete("song.FLAC")
        self.assertTrue(result["success"])
        self.assertFalse(os.path.exists(path))


class DownloadHistoryTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        history = app_module.history
        patcher = patch.object(history, "_db", None)
        patcher.start()
        self.addCleanup(patcher.stop)
        history.init_db(os.path.join(self.tmp, "history.db"))
        self.addCleanup(history._db.close)
        self.music = os.path.join(self.tmp, "music")
        app_module.settings["output_dir"] = self.music

    def add(self, *parts):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(b"x")
        app_module.history.add_download({"title": "Old", "album": "Album", "path": path})
        return path

    def entries(self, query=""):
        return self.send("GET", "/api/history/downloads" + query).get_json()

    def test_only_existing_files_of_the_download_folder(self):
        kept = self.add("music", "a.flac")
        os.remove(self.add("music", "gone.flac"))
        self.add("elsewhere", "b.flac")
        self.add("music2", "c.flac")
        self.add("music", ".38 Special", "d.flac")
        dots = self.add("music", "...And Justice for All", "e.flac")
        app_module.history.add_download({"path": ""})
        self.assertCountEqual([e["path"] for e in self.entries("?existing=1")], [kept, dots])
        self.assertEqual(len(self.entries()), 7)

    def test_path_follows_rename_and_conversion(self):
        old = self.add("music", "a.flac")
        app_module.history.add_download({"album": "Stale", "path": os.path.join(self.music, "New.flac")})
        before = self.entries()
        with patch.object(app_module.filemanager, "read_audio_metadata", side_effect=OSError("broken")):
            self.send("POST", "/api/files/rename", json={"files": [old], "format": "{title}"})
        self.assertEqual(self.entries(), before)
        meta = {"title": "New", "artist": "Artist", "album": "Album"}
        with patch.object(app_module.filemanager, "read_audio_metadata", return_value=meta), \
                patch.object(app_module.filemanager, "embed_metadata"):
            renamed = self.send("POST", "/api/files/rename", json={"files": [old], "format": "{title}"}).get_json()[0]
        [entry] = self.entries("?existing=1")  # the stale entry does not come back
        self.assertEqual((entry["path"], entry["title"]), (renamed["new_path"], "New"))

        converted = os.path.join(self.music, "192", "New.mp3")
        result = {"input_file": entry["path"], "output_file": converted, "success": True, "original_deleted": True}
        with patch.object(app_module.resample, "resample_audio", return_value=[result]):
            self.send("POST", "/api/resample", json={"files": [entry["path"]], "bit_depth": "24"})
        self.assertCountEqual([(e["path"], e["format"]) for e in self.entries()], [(converted, "MP3"), ("", "")])


class SettingsFileTests(ApiTestCase):
    def settings_path(self, data_dir):
        spec = importlib.util.spec_from_file_location("app_settings_probe", app_module.__file__)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ):
            os.environ.pop("SONGSFETCH_DATA_DIR", None)
            if data_dir:
                os.environ["SONGSFETCH_DATA_DIR"] = data_dir
            spec.loader.exec_module(module)
        return module.SETTINGS_FILE

    def test_uses_data_dir_when_set(self):
        self.assertEqual(self.settings_path(self.tmp), os.path.join(self.tmp, ".songsfetch-settings.json"))

    def test_stays_next_to_app_without_data_dir(self):
        expected = os.path.join(os.path.dirname(app_module.__file__), ".songsfetch-settings.json")
        self.assertEqual(self.settings_path(None), expected)

    def test_failed_save_is_logged(self):
        with patch.object(app_module, "SETTINGS_FILE", os.path.join(self.tmp, "missing", "s.json")):
            with self.assertLogs(app_module.app.logger, "WARNING") as logs:
                app_module._save_settings()
        self.assertIn("Could not save settings", logs.output[0])


def _response(payload):
    response = MagicMock(status_code=200)
    response.json.return_value = payload
    return response


def _deezer_get(url, **kwargs):
    if url.endswith("/album/42/tracks"):
        return _response({"data": [
            {"id": 1, "title": "One", "artist": {"name": "A"}, "duration": 10, "track_position": 1,
             "disk_number": 1, "isrc": "USAAA0000001", "link": "https://www.deezer.com/track/1"},
            {"id": 2, "title": "Two", "duration": 20, "track_position": 1,
             "disk_number": 2, "isrc": "USAAA0000002", "link": "https://www.deezer.com/track/2"},
        ]})
    return _response({"title": "Alb", "artist": {"name": "A"}, "cover_big": "c",
                      "release_date": "2001-02-03", "nb_tracks": 2})


class AlbumTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch.object(app_module.http_requests, "get", side_effect=_deezer_get)
        self.get = patcher.start()
        self.addCleanup(patcher.stop)

    def download(self, source, album_id):
        return self.send("POST", "/api/download/album", json={"album_id": album_id, "source": source})

    def open_album(self, source, album_id, url):
        return (
            self.download(source, album_id),
            self.send("GET", f"/api/search/expand?kind=album&source={source}&id={album_id}"),
            self.send("GET", "/api/resolve/album", query_string={"url": url}),
        )

    def test_download_deezer(self):
        response = self.download("deezer", "42")
        self.assertEqual(response.get_json(), {"task_ids": ["task", "task"], "count": 2})
        second = self.manager.add_track.call_args_list[1].kwargs
        self.assertEqual(
            (second["title"], second["artist"], second["album"], second["isrc"], second["total_discs"]),
            ("Two", "A", "Alb", "USAAA0000002", 2),
        )
        self.assertEqual(second["url"], "https://www.deezer.com/track/2")

    def test_view_deezer(self):
        data = self.send("GET", "/api/search/expand?kind=album&source=deezer&id=42").get_json()
        self.assertEqual((data["kind"], data["source"]), ("album", "deezer"))
        self.assertEqual([t["id"] for t in data["items"]], [1, 2])

    def test_resolve_deezer(self):
        data = self.send(
            "GET", "/api/resolve/album", query_string={"url": "https://www.deezer.com/album/42"}
        ).get_json()
        self.assertEqual((data["platform"], data.get("count")), ("deezer", 2))
        self.assertNotIn("id", data["tracks"][0])

    def test_deezer_track_list_is_not_cut_at_one_page(self):
        self.download("deezer", "42")
        self.get.assert_any_call(
            "https://api.deezer.com/album/42/tracks", params={"limit": 500}, timeout=15
        )

    def test_deezer_error_body_fails_the_request(self):
        for failing in ("/album/42", "/album/42/tracks"):
            def get(url, **kwargs):
                if url.endswith(failing):
                    return _response({"error": {"type": "DataException", "message": "no data", "code": 800}})
                return _deezer_get(url)

            self.get.side_effect = get
            for response in self.open_album("deezer", "42", "https://www.deezer.com/album/42"):
                self.assertEqual(response.status_code, 500, failing)
                self.assertIn("no data", response.get_json()["error"])
        self.manager.add_track.assert_not_called()

    def tidal_rows(self, **kwargs):
        patcher = patch.object(app_module.tidal, "fetch_album_tracks", create=True, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_tidal_album(self):
        row = {"title": "One", "artist": "A", "album": "Alb", "cover_url": "c", "duration_ms": 1000,
               "track_number": 1, "total_tracks": 2, "disc_number": 1, "year": "2001",
               "isrc": "USAAA0000001", "url": "https://tidal.com/browse/track/1", "source": "tidal"}
        fetch = self.tidal_rows(return_value=[row, {**row, "disc_number": 2}])
        download, expand, resolve = self.open_album("tidal", "777", "https://tidal.com/browse/album/777")
        self.assertEqual(download.get_json(), {"task_ids": ["task", "task"], "count": 2})
        first = self.manager.add_track.call_args_list[0].kwargs
        self.assertEqual((first["url"], first["isrc"], first["year"], first["total_discs"], first["batch_seq"]),
                         (row["url"], row["isrc"], "2001", 2, 0))
        self.assertEqual(expand.get_json()["items"][0], row)
        self.assertEqual((resolve.get_json()["platform"], resolve.get_json()["count"]), ("tidal", 2))
        self.assertEqual({c.args for c in fetch.call_args_list}, {("777",)})

    def test_amazon_album_counts_its_discs(self):
        rows = [{"title": "One", "disc_number": 1}, {"title": "Two", "disc_number": 2}]
        with patch("backend.amazon.AmazonDownloader.expand_album", return_value=rows):
            self.assertEqual(self.download("amazon", "B000000000").status_code, 200)
        calls = self.manager.add_track.call_args_list
        self.assertEqual([(c.kwargs["disc_number"], c.kwargs["total_discs"]) for c in calls], [(1, 2), (2, 2)])

    def test_tidal_album_page_without_data(self):
        self.tidal_rows(side_effect=ValueError("Tidal page has no track data"))
        for response in self.open_album("tidal", "777", "https://tidal.com/browse/album/777"):
            self.assertEqual(response.status_code, 500)
            self.assertIn("no track data", response.get_json()["error"])
        self.manager.add_track.assert_not_called()

    def test_link_errors_use_plain_words(self):
        def error(path, url):
            return self.send("GET", path, query_string={"url": url}).get_json()["error"]

        self.assertEqual(error("/api/resolve", "https://example.com/x"), "This link is not from a supported service.")
        self.assertEqual(error("/api/resolve/playlist", "https://tidal.com/playlist/777"), "Could not open this Tidal playlist.")
        self.assertEqual(error("/api/resolve/playlist", "https://example.com/x"), "Could not open this playlist.")

    def test_tidal_track_and_playlist_urls_are_unchanged(self):
        for url in ("https://tidal.com/track/777", "https://tidal.com/playlist/777"):
            response = self.send("GET", "/api/resolve/album", query_string={"url": url})
            self.assertEqual(response.status_code, 404, url)
            self.assertEqual(response.get_json(), {"error": "Could not open this Tidal album."})


class SearchRouteTests(ApiTestCase):
    def test_preview_route_is_gone(self):
        self.assertEqual(self.send("GET", "/api/preview?url=x").status_code, 404)

    def search(self, query):
        # The broken executor stops the text search before it reaches any provider.
        self.manager.deezer.fetch_track.side_effect = ValueError("unknown ISRC")
        with patch.object(QobuzDownloader, "search_by_isrc", return_value={"duration": 1}) as by_isrc, \
                patch.object(concurrent.futures, "ThreadPoolExecutor", side_effect=RuntimeError("stop")):
            self.send("GET", "/api/search", query_string={"q": query})
        return by_isrc.called

    def test_isrc_goes_to_isrc_path(self):
        for query in ("USRC17607839", "gbaye0601498", "USS1Z9900001"):
            self.assertTrue(self.search(query), query)

    def test_twelve_letter_word_is_a_text_search(self):
        for query in ("Interstellar", "12USA1234567", "USRC1760783X"):
            self.assertFalse(self.search(query), query)


if __name__ == "__main__":
    unittest.main()
