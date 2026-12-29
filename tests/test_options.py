import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from mutagen.mp3 import MP3

import app as app_module
from backend.downloader import DownloadManager, DownloadStatus, DownloadTask

TRACK = {"url": "u", "isrc": "i", "title": "Get Lucky", "artist": "Daft Punk", "album": "RAM",
         "cover_url": "c", "duration_ms": 1, "track_number": 1, "total_tracks": 1,
         "disc_number": 1, "year": "2013"}
OPTIONS = {"source": "youtube", "quality": "HI_RES", "format": "mp3", "resample": False,
           "lyrics": False, "cover": False, "details": False}


class OptionsTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.start("builtins.print")
        self.start("backend.downloader.traceback.print_exc")
        self.history = self.start("backend.downloader.add_download")
        self.manager = DownloadManager(self.tmp)
        self.manager._ensure_running = lambda: None

    def start(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def file(self, name, data=b"audio"):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as f:
            f.write(data)
        return path


class DefaultTests(OptionsTestCase):
    """A download without options. Uses nothing that the options added."""

    def test_the_settings_apply_at_the_time_of_the_download(self):
        resample = self.start("backend.resample.resample_inplace", side_effect=lambda path: path)
        musicbrainz = self.manager.musicbrainz = MagicMock()
        musicbrainz.fetch_metadata.return_value = {}
        lyrics = self.manager.lyrics = MagicMock()
        lyrics.fetch.return_value = {"found": False}
        cover = self.start("backend.downloader.download_cover")
        self.start("backend.downloader.embed_metadata")
        path = self.file("a.flac")
        self.manager._download = lambda *a: path
        task_id = self.manager.add_track(isrc="i", title="t", artist="a", cover_url="c")
        task = self.manager.tasks[task_id]
        # Changed while the task waits: the new values count.
        self.manager.auto_resample, self.manager.quality = True, "HI_RES"
        self.start("backend.downloader._req.get", side_effect=OSError)
        self.manager.qobuz = MagicMock()
        self.manager._process(task)
        self.assertEqual(task.status, DownloadStatus.COMPLETED)
        for fake in (resample, cover, lyrics.fetch, musicbrainz.fetch_metadata):
            self.assertEqual(fake.call_count, 1)
        entry = self.history.call_args.args[0]
        self.assertEqual((entry["format"], entry["quality"]), ("FLAC", "HI_RES"))


class CheckTests(OptionsTestCase):
    def test_values(self):
        from backend.downloader import check_options
        self.assertEqual(check_options(None), {})
        self.assertEqual(check_options(OPTIONS), OPTIONS)
        for bad in ([], "mp3", {"format": "ogg"}, {"format": "flac"}, {"source": "apple"}, {"quality": "MP3"},
                    {"resample": 1}, {"lyrics": "false"}, {"cover": None}, {"details": []},
                    {"bitrate": 320}):
            with self.assertRaises(ValueError, msg=bad):
                check_options(bad)


class TaskTests(OptionsTestCase):
    def add(self, options, **kwargs):
        task_id = self.manager.add_track(title="t", artist="a", isrc="i", cover_url="c",
                                         options=options, **kwargs)
        return self.manager.tasks[task_id]

    def test_options_are_completed_and_keep_the_settings_of_that_moment(self):
        task = self.add({"format": "mp3"})
        self.manager.quality, self.manager.auto_resample = "HI_RES", False
        self.manager.embed_lyrics_flag, self.manager.preferred_source = False, "qobuz"
        self.assertEqual(task.options, {"source": "", "quality": "LOSSLESS", "format": "mp3",
                                        "resample": True, "lyrics": True, "cover": True, "details": True})
        links = {"tidal_url": "t", "spotify_url": "s"}
        self.assertEqual(self.manager._ordered_sources(links, "i", task)[0][0], "Tidal")
        self.assertEqual(task.to_dict()["options"], task.options)

    def test_source(self):
        task = self.add({"source": "youtube"}, requested_source="tidal")
        self.assertEqual([n for n, _ in self.manager._ordered_sources({"tidal_url": "t"}, "i", task)],
                         ["YouTube"])
        # A source in the options wins, also "Automatic". Without one the request's source applies.
        for options, expected in (({"source": ""}, ""), ({"format": "mp3"}, "tidal"), ({}, "tidal")):
            with self.subTest(options=options):
                self.assertEqual(self.add(options, requested_source="tidal").requested_source, expected)

    def test_quality(self):
        for name in ("tidal", "qobuz", "deezer"):
            setattr(self.manager, name, MagicMock())
        task = self.add({"quality": "HI_RES"})
        links = {"tidal_url": "t", "deezer_url": "d"}
        for _, fn in self.manager._ordered_sources(links, "i", task)[:3]:
            fn("dir", "file", None)
        self.assertEqual(self.manager.tidal.download_track.call_args.args[2], "HI_RES")
        self.assertEqual(self.manager.qobuz.download_track.call_args.args[2], "27")
        self.assertEqual(self.manager.deezer.download_track.call_args.kwargs["quality"], "27")

    def test_tags(self):
        embed = self.start("backend.downloader.embed_metadata")
        cover = self.start("backend.downloader.download_cover")
        self.manager.musicbrainz, self.manager.lyrics = MagicMock(), MagicMock()
        self.manager.musicbrainz.fetch_metadata.return_value = {"genre": "Disco"}
        self.manager.lyrics.fetch.return_value = {"found": True, "plain": "la"}
        for name in ("lyrics", "cover", "details"):
            for fake in (cover, self.manager.musicbrainz.fetch_metadata, self.manager.lyrics.fetch):
                fake.reset_mock()
            self.manager._embed("a.flac", self.add({name: False}), "i")
            meta = embed.call_args.args[1]
            self.assertEqual((bool(meta.lyrics), cover.called, bool(meta.genre)),
                             (name != "lyrics", name != "cover", name != "details"), name)

    def process(self, options, name="a.flac"):
        path = self.file(name)
        self.manager._download = lambda *a: path
        self.manager._embed = MagicMock()
        task = self.add(options)
        self.start("backend.downloader._req.get", side_effect=OSError)
        self.manager.qobuz = MagicMock()
        self.manager._process(task)
        self.assertEqual(task.status, DownloadStatus.COMPLETED)
        return task

    def test_resample(self):
        resample = self.start("backend.resample.resample_inplace", side_effect=lambda path: path)
        self.manager.auto_resample = False
        self.process({"resample": True}, "a.opus")
        resample.assert_not_called()
        self.process({"resample": True})
        self.assertEqual(resample.call_count, 1)
        self.manager.auto_resample = True
        self.process({"resample": False})
        self.process({"format": "original", "resample": False})
        self.assertEqual(resample.call_count, 1)

    def test_mp3(self):
        resample = self.start("backend.resample.resample_inplace")
        target = os.path.join(self.tmp, "a.mp3")
        convert = self.start("backend.resample.convert_to_mp3", return_value=target)
        task = self.process({"format": "mp3", "resample": True})
        resample.assert_not_called()
        self.assertEqual((task.output_path, task.error), (target, ""))
        self.assertEqual(self.manager._embed.call_args.args[0], target)
        entry = self.history.call_args.args[0]
        self.assertEqual((entry["format"], entry["quality"]), ("MP3", "320 kbps"))
        convert.reset_mock()
        self.process({"format": "mp3"}, "b.mp3")
        convert.assert_not_called()

    def test_mp3_never_touches_a_file_of_the_album_folder(self):
        album = os.path.join(self.tmp, "a", "Unknown Album")
        os.makedirs(album)
        old = self.file(os.path.join(album, "t.flac"), b"old")
        self.manager._embed = MagicMock()
        self.start("backend.downloader._req.get", side_effect=OSError)
        self.manager.qobuz = MagicMock()
        self.manager.validate_duration = False

        def source(directory, name, progress_cb):
            path = os.path.join(directory, name)
            with open(path, "wb") as f:
                f.write(b"new")
            return path

        def broken(directory, name, progress_cb):
            source(directory, name, progress_cb)
            raise OSError("broken")

        self.manager._ordered_sources = lambda *a: [("Broken", broken), ("Tidal", source)]

        def convert(path):
            os.replace(path, path[:-5] + ".mp3")
            return path[:-5] + ".mp3"

        def fail(path):
            raise RuntimeError("no ffmpeg")

        def stop(path):
            self.manager.cancel_task(task.id)
            return convert(path)

        for case, fake, status, added in (
                ("success", convert, DownloadStatus.COMPLETED, ["t.mp3"]),
                ("failure", fail, DownloadStatus.COMPLETED, ["t (1).flac"]),
                ("cancel", stop, DownloadStatus.CANCELLED, [])):
            with self.subTest(case), patch("backend.resample.convert_to_mp3", side_effect=fake):
                task = self.add({"format": "mp3"})
                # As a worker does: a cancel then does not end a task that waits.
                task.status = DownloadStatus.RESOLVING
                self.manager._process(task)
                self.assertEqual(task.status, status, task.error)
                self.assertEqual(sorted(os.listdir(album)), sorted(["t.flac", *added]))
                with open(old, "rb") as f:
                    self.assertEqual(f.read(), b"old")
                for name in added:
                    os.remove(os.path.join(album, name))

        with self.subTest("no title"):
            work_dir = os.path.join(album, ".download-x")
            os.makedirs(work_dir)
            path = self.manager._leave_work_dir(source(work_dir, "t.flac", None), DownloadTask())
            self.assertEqual(os.path.basename(path), "t (1).flac")

    def test_cancel_after_the_192_khz_conversion_keeps_the_file(self):
        path = self.file("a.flac")
        self.manager._download = lambda *a: path
        self.start("backend.downloader._req.get", side_effect=OSError)
        self.manager.qobuz = MagicMock()
        task = self.add({"resample": True})
        task.status = DownloadStatus.RESOLVING

        def stop(file):
            self.manager.cancel_task(task.id)
            return file

        self.start("backend.resample.resample_inplace", side_effect=stop)
        self.manager._process(task)
        self.assertEqual(task.status, DownloadStatus.CANCELLED)
        self.assertTrue(os.path.exists(path))

    def test_failed_conversion_keeps_the_file(self):
        self.start("backend.resample.convert_to_mp3", side_effect=RuntimeError("no ffmpeg"))
        task = self.process({"format": "mp3"}, "a.opus")
        self.assertTrue(os.path.exists(task.output_path))
        self.assertIn("kept the original file", task.error)
        entry = self.history.call_args.args[0]
        self.assertEqual((entry["format"], entry["quality"]), ("OPUS", "LOSSLESS"))

    def test_retry_keeps_the_options(self):
        self.start("backend.downloader.Timer")
        task = self.add({"format": "mp3", "source": "youtube"})
        options = dict(task.options)
        for retry in (lambda: self.manager._requeue(task.id, task.retry_at),
                      lambda: self.manager.retry_task(task.id)):
            with self.manager._lock:
                self.manager._set_failed(task)
            self.assertTrue(retry())
            self.assertEqual((task.status, task.options, task.requested_source),
                             (DownloadStatus.QUEUED, options, "youtube"))


class RouteTests(OptionsTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch.object(app_module, "download_manager", self.manager)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.start("app.app.logger.warning")
        track = dict(TRACK, disc_number=1, total_tracks=2)
        tracks = [track, track]
        for target in ("app._deezer_album_tracks", "app.tidal.fetch_album_tracks",
                       "backend.spotify.SpotifyDownloader.expand_album",
                       "backend.spotify.SpotifyDownloader.expand_playlist",
                       "backend.amazon.AmazonDownloader.expand_album",
                       "backend.youtube.YouTubeDownloader.expand_album",
                       "backend.youtube.YouTubeDownloader.expand_playlist",
                       "backend.applemusic.AppleMusicDownloader.expand_playlist"):
            self.start(target, return_value=tracks)
        qobuz = self.start("backend.qobuz.QobuzDownloader")
        qobuz.return_value.session.get.return_value.json.return_value = {"tracks": {"items": [{}, {}]}}
        itunes = self.start("app.http_requests.get")
        itunes.return_value.json.return_value = {"results": [{"wrapperType": "track"}] * 2}
        self.client = app_module.app.test_client()
        self.routes = [("/api/download", TRACK, 1), ("/api/download/batch", {"tracks": tracks}, 2)]
        self.routes += [("/api/download/album", {"album_id": "1", "source": source}, 2)
                        for source in ("qobuz", "itunes", "spotify", "amazon", "youtube", "deezer", "tidal")]
        self.routes += [("/api/download/playlist", {"url": "p", "source": source}, 2)
                        for source in ("apple_music", "spotify", "youtube")]

    def post(self, path, body):
        return self.client.post(path, json=body, base_url="http://localhost:4000")

    def test_every_task_gets_the_options(self):
        for path, body, count in self.routes:
            for options in (OPTIONS, None):
                with self.subTest(path, source=body.get("source"), options=bool(options)):
                    self.manager.tasks.clear()
                    response = self.post(path, dict(body, options=options) if options else body)
                    self.assertEqual(response.status_code, 200, response.get_json())
                    self.assertEqual([t.options for t in self.manager.tasks.values()],
                                     [options or {}] * count)

    def test_wrong_value(self):
        for path, body, _ in self.routes:
            response = self.post(path, dict(body, options={"format": "ogg"}))
            self.assertEqual(response.status_code, 400, path)
            self.assertEqual(response.get_json()["error"], "Unknown value for option format: 'ogg'")
        self.assertEqual(self.manager.tasks, {})


class ConvertTests(OptionsTestCase):
    def convert(self, name, code=0):
        from backend.resample import convert_to_mp3

        def run(args, **kwargs):
            with open(args[-1], "wb") as f:
                f.write(b"new")
            return subprocess.CompletedProcess(args, code, b"", b"bad input")

        self.run = self.start("backend.resample.subprocess.run", side_effect=run)
        return convert_to_mp3(self.file(name))

    def read(self, name):
        with open(os.path.join(self.tmp, name), "rb") as f:
            return f.read()

    def test_command_and_existing_file(self):
        self.file("a.mp3", b"old")
        out = self.convert("a.opus")
        self.assertEqual(os.path.basename(out), "a (1).mp3")
        self.assertEqual(sorted(os.listdir(self.tmp)), ["a (1).mp3", "a.mp3"])
        self.assertEqual((self.read("a.mp3"), self.read("a (1).mp3")), (b"old", b"new"))
        args = self.run.call_args.args[0]
        source = os.path.join(self.tmp, "a.opus")
        self.assertEqual(args[:-1], ["ffmpeg", "-i", source, "-y", "-vn", "-c:a", "libmp3lame",
                                     "-b:a", "320k", "-map_metadata", "0", "-map_metadata:g", "0:s:0"])

    def test_flac_keeps_its_global_tags(self):
        self.convert("a.flac")
        self.assertNotIn("-map_metadata:g", self.run.call_args.args[0])

    def test_error_leaves_the_original(self):
        with self.assertRaisesRegex(RuntimeError, "bad input"):
            self.convert("a.flac", code=1)
        self.assertEqual(os.listdir(self.tmp), ["a.flac"])


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class RealConvertTests(OptionsTestCase):
    def test_opus_and_flac(self):
        from backend.resample import convert_to_mp3
        for ext in ("opus", "flac"):
            source = os.path.join(self.tmp, f"{ext}.{ext}")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1",
                            "-metadata", "title=Get Lucky", "-metadata", "artist=Daft Punk", source],
                           check=True, timeout=60)
            out = convert_to_mp3(source)
            audio = MP3(out)
            self.assertEqual(round(audio.info.bitrate / 1000), 320, ext)  # 44.1 kHz gives 320001
            self.assertEqual((str(audio["TIT2"]), str(audio["TPE1"])), ("Get Lucky", "Daft Punk"), ext)
            self.assertEqual(os.listdir(self.tmp), [os.path.basename(out)], ext)
            os.remove(out)


if __name__ == "__main__":
    unittest.main()
