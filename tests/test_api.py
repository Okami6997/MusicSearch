import concurrent.futures
import importlib.util
import json
import os
import runpy
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import requests

import app as app_module
from backend.qobuz import QobuzDownloader
from helpers import TestCase, fake_response, write_file

HOST = "localhost:4000"
EVIL = "http://evil.example"
SOCKET_URL = "/socket.io/?EIO=4&transport=polling"


class ApiTestCase(TestCase):
    def setUp(self):
        self.tmp = self.temp_dir()
        self.manager = MagicMock()
        self.manager.add_track.return_value = "task"
        self.client = self.app_client(self.manager)
        self.start_object(app_module.history, "add_operation")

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
        for name, origin in (("other host", EVIL), ("other port", "http://localhost:5000"),
                             ("no port", "http://localhost"), ("bad port", "http://localhost:x"),
                             ("null", "null")):
            with self.subTest(name):
                response = self.post(origin)
                self.assertEqual(response.status_code, 403)
                self.assertIn("error", response.get_json())
        self.assertEqual(self.manager.method_calls, [])

    def test_cross_origin_delete_is_rejected(self):
        response = self.send("DELETE", "/api/resample/schedule/x", headers={"Origin": EVIL})
        self.assertEqual(response.status_code, 403)

    def test_allowed_posts(self):
        for name, origin, host in (
            ("same origin", f"http://{HOST}", HOST),
            ("no origin", None, HOST),
            ("https default port", "https://music.example", "music.example"),
            ("https explicit port", "https://music.example", "music.example:443"),
            ("http explicit port", "http://music.example", "music.example:80"),
        ):
            with self.subTest(name):
                self.assertEqual(self.post(origin, host=host).status_code, 200)

    def test_host_names_with_underscore_and_ipv6(self):
        for host in ("songs_fetch:3000", "[::1]:4000"):
            with self.subTest(host=host):
                self.assertEqual(self.post(f"http://{host}", host=host).status_code, 200)
                self.assertEqual(self.post(EVIL, host=host).status_code, 403)

    def test_origin_is_compared_with_the_forwarded_host(self):
        underscore = {"X-Forwarded-Host": "songs_fetch:3000"}
        proxy = {"X-Forwarded-Host": "music.example", "X-Forwarded-Proto": "https"}
        for origin, headers, code in (
            ("http://songs_fetch:3000", underscore, 200),
            ("http://songs_fetch:3001", underscore, 403),
            ("https://music.example", proxy, 200),
            ("https://evil.example", proxy, 403),
        ):
            with self.subTest(origin=origin):
                self.assertEqual(self.post(origin, headers=headers).status_code, code)

    def test_no_cors_header_on_responses(self):
        for method in ("GET", "OPTIONS"):
            with self.subTest(method):
                response = self.send(method, "/api/health", headers={"Origin": EVIL})
                self.assertNotIn("Access-Control-Allow-Origin", response.headers)

    def test_socket_checks_the_origin(self):
        proxy = {"Origin": "https://music.example", "X-Forwarded-Proto": "https"}
        for name, host, headers, code in (
            ("cross origin", HOST, {"Origin": EVIL}, 400),
            ("direct", HOST, {"Origin": f"http://{HOST}"}, 200),
            ("TLS proxy", "music.example", proxy, 200),
            ("host proxy", HOST, {**proxy, "X-Forwarded-Host": "music.example"}, 200),
        ):
            with self.subTest(name):
                self.assertEqual(self.send("GET", SOCKET_URL, host=host, headers=headers).status_code, code)


class RetryTests(ApiTestCase):
    def test_retry_route(self):
        for started, code in ((True, 200), (False, 409)):
            self.manager.retry_task.return_value = started
            self.assertEqual(self.send("POST", "/api/queue/retry/abc").status_code, code)
            self.manager.retry_task.assert_called_with("abc")


class DeleteTests(ApiTestCase):
    def test_only_audio_files_are_removed(self):
        for name, removed, error in (("notes.txt", False, "Not an audio file"), ("song.FLAC", True, "")):
            with self.subTest(name):
                path = write_file(os.path.join(self.tmp, name))
                [result] = self.send("POST", "/api/files/delete", json={"files": [path]}).get_json()
                self.assertEqual((result["success"], result["error"], os.path.exists(path)),
                                 (removed, error, not removed))


class DownloadHistoryTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        history = app_module.history
        self.start_object(history, "_db", None)
        history.init_db(os.path.join(self.tmp, "history.db"))
        self.addCleanup(history._db.close)
        self.music = os.path.join(self.tmp, "music")
        app_module.settings["output_dir"] = self.music

    def add(self, *parts):
        path = write_file(os.path.join(self.tmp, *parts))
        app_module.history.add_download({"title": "Old", "album": "Album", "path": path})
        return path

    def entries(self, query=""):
        return self.send("GET", "/api/history/downloads" + query).get_json()

    def test_only_existing_files_of_the_download_folder(self):
        kept = self.add("music", "a.flac")
        os.remove(self.add("music", "gone.flac"))
        self.add("elsewhere", "b.flac")
        self.add("music2", "c.flac")
        self.add("music", ".Trash-1000", "d.flac")
        special = self.add("music", ".38 Special", "f.flac")
        dots = self.add("music", "...And Justice for All", "e.flac")
        app_module.history.add_download({"path": ""})
        self.assertCountEqual([e["path"] for e in self.entries("?existing=1")], [kept, special, dots])
        self.assertEqual(len(self.entries()), 8)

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
            # No thread: without a data dir this copy of the app reads the queue of the repository.
            with patch.object(threading.Thread, "start"):
                spec.loader.exec_module(module)
        return module.SETTINGS_FILE

    def test_path(self):
        next_to_app = os.path.dirname(app_module.__file__)
        for name, data_dir, folder in (("data dir set", self.tmp, self.tmp), ("no data dir", None, next_to_app)):
            with self.subTest(name):
                self.assertEqual(self.settings_path(data_dir), os.path.join(folder, ".songsfetch-settings.json"))

    def test_failed_save_is_logged(self):
        with patch.object(app_module, "SETTINGS_FILE", os.path.join(self.tmp, "missing", "s.json")):
            with self.assertLogs(app_module.app.logger, "WARNING") as logs:
                app_module._save_settings()
        self.assertIn("Could not save settings", logs.output[0])


# The app in a child process. The first run is killed, the second one finishes the queue.
RESTART_SCRIPT = '''
try:  # before requests loads, as app.py does it
    import eventlet
    eventlet.monkey_patch()
except Exception:
    pass
import os, signal, socket, sys, tempfile, time, requests
def blocked(*a, **k): raise OSError("network blocked")
def send(self, request, **k): raise requests.ConnectionError("network blocked")
socket.create_connection = socket.getaddrinfo = blocked
requests.Session.send = send
sys.path.insert(0, sys.argv[1])
import backend.downloader as downloader
first = sys.argv[2] == "first"
def download(self, task, *a):
    if sys.argv[2] == "crash":
        time.sleep(0.6)  # less than the save interval
        os.kill(os.getpid(), signal.SIGKILL)
    if first:
        time.sleep(60)
    path = os.path.join(tempfile.mkdtemp(prefix=".download-", dir=self.output_dir), task.title + ".mp3")  # no conversion, so no FFmpeg
    open(path, "w").close()
    return path
downloader.add_download = lambda *a: None
downloader.DownloadManager._download = download
downloader.DownloadManager._embed = lambda *a: None
downloader.DownloadManager._refresh_old_sources = lambda self: None
import app
if sys.argv[2] != "crash":
    app.QUEUE_SAVE_INTERVAL = 0.02
def wait(condition):
    deadline = time.time() + 10
    while not condition():
        assert time.time() < deadline, "too slow"
        time.sleep(0.02)
tasks = app.download_manager.tasks
if first:
    app.download_manager._max_workers = 1
    for title in ("running", "waiting"):
        app.download_manager.add_track(title=title)
    wait(lambda: os.path.exists(app.QUEUE_FILE) and '"waiting"' in open(app.QUEUE_FILE).read()
         and '"active"' in open(app.QUEUE_FILE).read())
    os.kill(os.getpid(), signal.SIGKILL)
wait(lambda: all(t.status in ("completed", "failed") for t in tasks.values()))
print("done", [(t.title, t.status.value, t.attempts) for t in tasks.values()])
'''


class QueueFileTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.manager.saved_tasks.return_value = []
        self.jobs = self.start_object(app_module, "scheduler_jobs", {})
        self.forget()

    def forget(self):
        """The state of a new process."""
        self.start_object(app_module, "_queue_written", app_module._queue_written)
        app_module._queue_written = json.dumps({"downloads": [], "schedules": []})
        app_module._queue_error = ""
        self.jobs.clear()

    def job(self, job_id, status, error=""):
        return {"id": job_id, "name": "n", "files": ["a.flac"], "sample_rate": "44100", "bit_depth": "",
                "run_at": 1000, "status": status, "error": error, "created_at": 1, "last_run": 0}

    def saved(self):
        with open(app_module.QUEUE_FILE, encoding="utf-8") as fh:
            return json.load(fh)

    def test_schedules_after_a_restart(self):
        lost = "The app stopped during this conversion. The last converted files can be incomplete: delete them before you convert again."
        cases = {  # before: status and error after the restart, or None if it is gone
            "scheduled": ("scheduled", ""), "queued": ("failed", lost), "running": ("failed", lost),
            "failed": ("failed", "boom"), "completed": None,
        }
        self.jobs.update({s: self.job(s, s, "boom" if s == "failed" else "") for s in cases})
        self.manager.saved_tasks.return_value = [{"id": "d"}]
        self.save_queue()
        self.forget()
        app_module._restore_queue()
        for status, expected in cases.items():
            with self.subTest(status):
                job = self.jobs.get(status)
                self.assertEqual(job and (job["status"], job["error"]), expected)
        self.manager.restore_tasks.assert_called_once_with([{"id": "d"}])
        # The new state differs from the file, so the next save writes it.
        self.save_queue()
        self.assertEqual({j["id"]: j["status"] for j in self.saved()["schedules"]}["running"], "failed")

    def test_writes_only_changes_and_logs_an_error_one_time(self):
        write = self.start_object(app_module, "_write_file", wraps=app_module._write_file)
        self.save_queue()
        self.assertFalse(os.path.exists(app_module.QUEUE_FILE))
        self.jobs["a"] = self.job("a", "scheduled")
        self.save_queue()
        self.save_queue()
        self.assertEqual(write.call_count, 1)

        self.jobs["b"] = self.job("b", "scheduled")
        with patch.object(app_module.os, "replace", side_effect=OSError("disk full")):
            with self.assertLogs(app_module.app.logger, "WARNING") as logs:
                self.save_queue()
                self.save_queue()
        self.assertEqual(len(logs.output), 1)
        self.assertEqual([j["id"] for j in self.saved()["schedules"]], ["a"])  # the old file is whole
        self.save_queue()
        self.assertEqual([j["id"] for j in self.saved()["schedules"]], ["a", "b"])
        del self.jobs["b"]
        with patch.object(app_module.os, "replace", side_effect=OSError("disk full")):
            with self.assertLogs(app_module.app.logger, "WARNING"):
                self.save_queue()

    def test_missing_and_broken_file(self):
        with self.assertNoLogs(app_module.app.logger, "WARNING"):
            app_module._restore_queue()
        for text in ("{", "[]", '{"downloads": 1, "schedules": []}', "\xff"):
            with self.subTest(text):
                write_file(app_module.QUEUE_FILE, text.encode("latin-1"))
                with self.assertLogs(app_module.app.logger, "WARNING") as logs:
                    app_module._restore_queue()
                self.assertEqual(len(logs.output), 1)
                self.manager.restore_tasks.assert_not_called()

    def test_a_queue_that_ends_before_the_first_save_leaves_the_file(self):
        write_file(app_module.QUEUE_FILE, b'{"downloads": [{"id": "d"}], "schedules": []}')
        app_module._restore_queue()
        self.save_queue()
        self.assertEqual(self.saved()["downloads"], [])

    def test_a_broken_schedule_does_not_drop_the_others(self):
        jobs = [None, {"id": "x"}, {**self.job("y", "scheduled"), "run_at": "soon"}, self.job("ok", "scheduled")]
        write_file(app_module.QUEUE_FILE, json.dumps({"downloads": [], "schedules": jobs}).encode())
        with self.assertLogs(app_module.app.logger, "WARNING"):
            app_module._restore_queue()
        self.assertEqual(list(self.jobs), ["ok"])

    def test_the_save_loop_goes_on_after_an_error(self):
        self.start_object(app_module, "QUEUE_SAVE_INTERVAL", 0.01)
        self.manager.saved_tasks.side_effect = [RuntimeError("boom")] + [[{"id": "d"}]] * 1000
        with self.assertLogs(app_module.app.logger, "WARNING"):
            with patch.object(app_module, "_save_queue", self.save_queue):
                deadline = time.time() + 5  # the loop can still be in its first, long sleep
                while not os.path.exists(app_module.QUEUE_FILE) and time.time() < deadline:
                    time.sleep(0.01)
        self.assertEqual(self.saved()["downloads"], [{"id": "d"}])

    def test_only_the_server_process_of_debug_mode_takes_the_queue(self):
        folder = self.temp_dir()
        write_file(os.path.join(folder, ".songsfetch-queue.json"),
                   b'{"downloads": [{"id": "d", "status": "failed"}], "schedules": []}')
        for debug, child, tasks in (("0", "", ["d"]), ("1", "", []), ("1", "true", ["d"])):
            with self.subTest(debug=debug, child=child), \
                    patch.dict(os.environ, {"FLASK_DEBUG": debug, "WERKZEUG_RUN_MAIN": child,
                                            "SONGSFETCH_DATA_DIR": folder}), \
                    patch.object(threading.Thread, "start"), patch("flask_socketio.SocketIO.run"):
                started = runpy.run_path(app_module.__file__, run_name="__main__")
                self.assertEqual(list(started["download_manager"].tasks), tasks)

    def start_app(self, folder, *runs):
        root = os.path.dirname(app_module.__file__)
        env = {**os.environ, "SONGSFETCH_DATA_DIR": folder, "SONGSFETCH_OUTPUT_DIR": self.temp_dir()}
        return [subprocess.run([sys.executable, "-B", "-c", RESTART_SCRIPT, root, run], env=env,
                               capture_output=True, text=True, timeout=30) for run in runs]

    def test_a_killed_app_runs_its_queue_at_the_next_start(self):
        first, second = self.start_app(self.temp_dir(), "first", "second")
        self.assertEqual(first.returncode, -signal.SIGKILL, first.stderr)
        self.assertIn("done [('running', 'completed', 1), ('waiting', 'completed', 0)]", second.stdout, second.stderr)

    def test_a_download_that_stops_the_app_at_once_does_not_stop_it_for_ever(self):
        folder = self.temp_dir()
        write_file(os.path.join(folder, ".songsfetch-queue.json"),
                   b'{"downloads": [{"id": "d", "title": "bad", "status": "active"}], "schedules": []}')
        runs = self.start_app(folder, "crash", "crash", "crash")
        self.assertEqual([run.returncode for run in runs], [-signal.SIGKILL, -signal.SIGKILL, 0], runs[2].stderr)
        self.assertIn("done [('bad', 'failed', 3)]", runs[2].stdout)


def _deezer_get(url, **kwargs):
    if url.endswith("/album/42/tracks"):
        return fake_response({"data": [
            {"id": 1, "title": "One", "artist": {"name": "A"}, "duration": 10, "track_position": 1,
             "disk_number": 1, "isrc": "USAAA0000001", "link": "https://www.deezer.com/track/1"},
            {"id": 2, "title": "Two", "duration": 20, "track_position": 1,
             "disk_number": 2, "isrc": "USAAA0000002", "link": "https://www.deezer.com/track/2"},
        ]})
    return fake_response({"title": "Alb", "artist": {"name": "A"}, "cover_big": "c",
                      "release_date": "2001-02-03", "nb_tracks": 2})


class AlbumTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.get = self.start_object(app_module.http_requests, "get", side_effect=_deezer_get)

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
                    return fake_response({"error": {"type": "DataException", "message": "no data", "code": 800}})
                return _deezer_get(url)

            self.get.side_effect = get
            for response in self.open_album("deezer", "42", "https://www.deezer.com/album/42"):
                self.assertEqual(response.status_code, 500, failing)
                self.assertIn("no data", response.get_json()["error"])
        self.manager.add_track.assert_not_called()

    def test_every_album_route_passes_the_album_artist_to_one_folder(self):
        manager = self.offline_manager()
        self.start_object(app_module, "download_manager", manager)
        rows = [{"title": t, "artist": artist, "album": "Alb", "album_artist": "A", "cover_url": "", "url": "",
                 "isrc": "", "duration_ms": 0, "track_number": n, "total_tracks": 2, "disc_number": 1, "year": ""}
                for n, (t, artist) in enumerate((("One", "A"), ("Two", "A, Guest")), 1)]
        for target in ("backend.spotify.SpotifyDownloader", "backend.amazon.AmazonDownloader",
                       "backend.youtube.YouTubeDownloader"):
            self.start(f"{target}.expand_album", return_value=rows)
        self.tidal_rows(return_value=rows)
        performers = [{"title": "One", "performer": {"name": "A"}}, {"title": "Two", "performer": {"name": "B"}}]
        self.start_object(QobuzDownloader, "__init__", lambda s: setattr(s, "session", MagicMock(
            get=lambda *a, **k: fake_response({"title": "Alb", "artist": {"name": "A"},
                                               "tracks": {"items": performers}}))))
        itunes = [{"wrapperType": "collection", "artistName": "A", "releaseDate": "2005-01-01"},
                  {"wrapperType": "track", "trackName": "Two", "artistName": "A & B", "collectionName": "Alb",
                   "releaseDate": "1967-01-01"}]

        def check(source):
            tasks = list(manager.tasks.values())
            self.assertEqual({t.album_artist for t in tasks}, {"A"}, source)
            if source == "itunes":
                self.assertEqual({t.year for t in tasks}, {"2005"})
            self.assertEqual({os.path.basename(os.path.dirname(manager._target(t)[0])) for t in tasks}, {"A"})
            manager.tasks.clear()

        for source in ("spotify", "amazon", "youtube", "tidal", "deezer", "qobuz", "itunes"):
            if source == "itunes":
                self.get.side_effect = lambda url, **kwargs: fake_response({"results": itunes})
                items = self.send("GET", "/api/search/expand?kind=album&source=itunes&id=1").get_json()["items"]
                self.assertEqual((items[0]["album_artist"], items[0]["year"]), ("A", "2005"))
            self.assertEqual(self.download(source, "42").status_code, 200, source)
            check(source)
        # "Download all" and the button of one track send the rows back.
        self.send("POST", "/api/download/batch", json={"tracks": rows})
        check("batch")
        self.send("POST", "/api/download", json=rows[1])
        check("one track")

    def tidal_rows(self, **kwargs):
        return self.start_object(app_module.tidal, "fetch_album_tracks", **kwargs)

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

    def test_song_preview_redirects_only_to_known_hosts(self):
        apple = self.start_object(app_module.songlink_client.apple, "search_track")
        self.start_object(app_module.songlink_client, "_search_spotify", return_value=[])
        self.start("builtins.print")
        for i, (address, code) in enumerate((
            ("https://audio-ssl.itunes.apple.com/a.m4a", 302),
            ("https://p.scdn.co/mp3-preview/a", 302),
            ("http://p.scdn.co/a", 404),
            ("https://p.scdn.co.evil.test/a", 404),
            ("https://evil.test/audio-ssl.itunes.apple.com", 404),
            ("https://user@p.scdn.co/a", 404),
            ("https://p.scdn.co@evil.test/a", 404),
            ("https://p.scdn.co/a b", 404),
            ("https://p.scdn.co/a\r\nX: y", 404),
        )):
            with self.subTest(address):
                apple.return_value = [{"trackName": f"T{i}", "artistName": "A", "trackTimeMillis": 1000,
                                       "trackViewUrl": "u", "previewUrl": address}]
                response = self.send("GET", "/api/song-preview", query_string={
                    "title": f"T{i}", "artist": "A", "duration_ms": 1000, "url": "https://evil.test/x"})
                self.assertEqual(response.status_code, code)
                self.assertEqual(response.headers.get("Location"), address if code == 302 else None)
        for site, code in (("cross-site", 403), ("same-origin", 404)):
            response = self.send("GET", "/api/song-preview?title=S&artist=A", headers={"Sec-Fetch-Site": site})
            self.assertEqual(response.status_code, code)
        apple.side_effect = requests.ConnectionError("offline")
        response = self.send("GET", "/api/song-preview?title=F&artist=A&duration_ms=1")
        self.assertEqual((response.status_code, list(response.get_json())), (503, ["error"]))
        self.assertEqual(self.send("GET", "/api/song-preview?title=" + "x" * 301).status_code, 400)

    def search(self, query):
        # The broken executor stops the text search before it reaches any provider.
        self.manager.deezer.fetch_track.side_effect = ValueError("unknown ISRC")
        with patch.object(QobuzDownloader, "search_by_isrc", return_value={"duration": 1}) as by_isrc, \
                patch.object(concurrent.futures, "ThreadPoolExecutor", side_effect=RuntimeError("stop")):
            self.send("GET", "/api/search", query_string={"q": query})
        return by_isrc.called

    def test_only_an_isrc_goes_to_the_isrc_path(self):
        for query, isrc in (("USRC17607839", True), ("gbaye0601498", True), ("USS1Z9900001", True),
                            ("Interstellar", False), ("12USA1234567", False), ("USRC1760783X", False)):
            with self.subTest(query=query):
                self.assertEqual(self.search(query), isrc)


if __name__ == "__main__":
    unittest.main()
