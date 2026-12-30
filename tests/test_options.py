import errno
import json
import os
import shutil
import subprocess
import threading
import unittest
from unittest.mock import MagicMock, patch

from mutagen import File as MutagenFile
from mutagen.mp3 import MP3

import app  # noqa: F401  (first: eventlet must patch before requests loads)
from backend.downloader import DownloadStatus, DownloadTask
from backend.metadata import Metadata, embed_metadata
from helpers import TestCase, run_in_threads, write_file, write_flac, write_work_file

TRACK = {"url": "u", "isrc": "i", "title": "Get Lucky", "artist": "Daft Punk", "album": "RAM",
         "cover_url": "c", "duration_ms": 1, "track_number": 1, "total_tracks": 1,
         "disc_number": 1, "year": "2013"}
OPTIONS = {"source": "youtube", "quality": "HI_RES", "format": "mp3", "resample": False,
           "lyrics": False, "cover": False, "details": False}


class OptionsTestCase(TestCase):
    def setUp(self):
        self.manager = self.offline_manager()
        self.tmp = self.manager.output_dir
        # The ISRC lookups of a download find nothing.
        self.start("backend.downloader._req.get", side_effect=OSError)
        self.manager.qobuz = MagicMock()

    def file(self, name, data=b"audio"):
        return write_file(os.path.join(self.tmp, name), data)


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
        path = write_work_file(self.tmp, "a.flac")
        self.manager._download = lambda *a: path
        task_id = self.manager.add_track(isrc="i", title="t", artist="a", cover_url="c")
        task = self.manager.tasks[task_id]
        # Changed while the task waits: the new values count.
        self.manager.auto_resample, self.manager.quality = True, "HI_RES"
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
            with self.subTest(bad=bad), self.assertRaises(ValueError):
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
            with self.subTest(off=name):
                for fake in (cover, self.manager.musicbrainz.fetch_metadata, self.manager.lyrics.fetch):
                    fake.reset_mock()
                self.manager._embed("a.flac", self.add({name: False}), "i")
                meta = embed.call_args.args[1]
                self.assertEqual((bool(meta.lyrics), cover.called, bool(meta.genre)),
                                 (name != "lyrics", name != "cover", name != "details"))
        for kwargs, album_artist in (({}, "a"), ({"album_artist": "V"}, "V")):
            self.manager._embed("a.flac", self.add({}, **kwargs), "i")
            meta = embed.call_args.args[1]
            self.assertEqual((meta.artist, meta.album_artist), ("a", album_artist))

    def process(self, options, name="a.flac"):
        path = write_work_file(self.tmp, name)
        self.manager._download = lambda *a: path
        self.manager._embed = MagicMock()
        task = self.add(options)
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
        def to_mp3(path):
            os.replace(path, path[:-5] + ".mp3")
            return path[:-5] + ".mp3"

        convert = self.start("backend.resample.convert_to_mp3", side_effect=to_mp3)
        target = os.path.join(self.tmp, "a", "Unknown Album", "t.mp3")
        task = self.process({"format": "mp3", "resample": True})
        resample.assert_not_called()
        self.assertEqual((task.output_path, task.error), (target, ""))
        self.assertTrue(self.manager._embed.call_args.args[0].endswith("a.mp3"))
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
        self.manager.validate_duration = False

        def source(directory, name, progress_cb):
            path = os.path.join(directory, name)
            with open(path, "wb") as f:  # not write_file: the app must make the folder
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
                ("failure", fail, DownloadStatus.COMPLETED, []),  # the FLAC is there already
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
            album = os.path.join(self.tmp, "Unknown Artist", "Unknown Album")
            self.file(os.path.join(album, "track.flac"), b"old")
            os.makedirs(os.path.join(album, ".download-x"))
            path = self.manager._move_into_library(
                source(os.path.join(album, ".download-x"), "track.flac", None), DownloadTask())
            self.assertEqual(os.path.basename(path), "track (1).flac")

    def source(self, seconds=200, during=lambda: None):
        """One fake source that writes a FLAC file. Returns the list of its calls."""
        self.manager._embed = MagicMock()
        self.manager.auto_resample = False
        # The length comes from ffprobe, which not every machine has.
        self.start("backend.analysis.get_audio_duration", side_effect=lambda p: MutagenFile(p).info.length)
        calls = []

        def fn(directory, name, progress_cb):
            calls.append(directory)
            path = write_flac(os.path.join(directory, name), seconds)
            during()
            return path

        self.manager._ordered_sources = lambda *a: [("Tidal", fn)]
        return calls

    def run_task(self, **kwargs):
        task_id = self.manager.add_track(**{"title": "Intro", "artist": "a", "album": "b", "duration_ms": 200000, **kwargs})
        task = self.manager.tasks[task_id]
        task.status = DownloadStatus.RESOLVING
        self.manager._process(task)
        return task

    def files(self):
        return sorted(os.path.relpath(os.path.join(root, name), self.tmp)
                      for root, dirs, files in os.walk(self.tmp) for name in dirs + files)

    def test_a_refused_clip_leaves_the_file_of_the_library(self):
        old = os.path.join(self.tmp, "a", "b", "Intro.flac")
        # The file comes after the first check, or there is no download.
        self.source(seconds=30, during=lambda: write_file(old, b"the file of the user"))
        task = self.run_task()
        self.assertEqual(task.status, DownloadStatus.FAILED)
        self.assertIn("preview", task.error)
        with open(old, "rb") as f:
            self.assertEqual(f.read(), b"the file of the user")
        self.assertEqual(self.files(), ["a", "a/b", "a/b/Intro.flac"])

    def test_a_song_of_the_library_is_not_downloaded_again(self):
        calls = self.source()
        first = self.run_task(disc_number=1)
        self.history.reset_mock()
        for kwargs in ({}, {"disc_number": 1}, {"duration_ms": 0}, {"duration_ms": 210000}, {"title": "INTRO"}):
            again = self.run_task(**kwargs)
            self.assertEqual((again.status, again.error, again.source, again.output_path),
                             (DownloadStatus.COMPLETED, "Already in your library", "", first.output_path))
        # The same name with each accent as a character of its own.
        self.file(os.path.join("a", "b", "De\u0301ja\u0300 Vu.flac"))
        self.assertEqual(self.run_task(title="D\u00e9j\u00e0 Vu").error, "Already in your library")
        self.assertEqual(len(calls), 1)
        self.history.assert_not_called()

    def test_a_restart_after_the_move_makes_no_copy(self):
        calls = self.source()
        move, saved = self.manager._move_into_library, []

        def move_then_stop(*args):
            path = move(*args)
            saved.extend(self.manager.saved_tasks())  # what is on disk when the process stops here
            return path

        self.manager._move_into_library = move_then_stop
        self.run_task()
        self.manager._move_into_library = move
        self.manager.tasks.clear()
        self.manager.restore_tasks(json.loads(json.dumps(saved)))
        [task] = self.manager.tasks.values()
        self.manager._process(self.manager._claim_next_task())
        self.assertEqual((task.status, task.error), (DownloadStatus.COMPLETED, "Already in your library"))
        self.assertEqual(self.files(), ["a", "a/b", "a/b/Intro.flac"])
        self.assertEqual(len(calls), 1)

    def test_a_skipped_track_of_a_batch_sends_its_status(self):
        self.source()
        self.run_task()
        seen = []
        self.manager.on_progress = lambda task: seen.append((task["status"], task["error"]))
        self.run_task(batch_id="b")
        self.assertIn((DownloadStatus.EMBEDDING, "Already in your library"), seen)

    def test_a_failed_hi_res_conversion_keeps_the_file(self):
        calls = self.source()
        self.manager.auto_resample = True
        self.start("backend.resample.resample_inplace", side_effect=RuntimeError("no ffmpeg"))
        task = self.run_task()
        self.assertEqual((task.status, task.error),
                         (DownloadStatus.COMPLETED, "Hi-Res conversion failed, kept the original file: no ffmpeg"))
        self.assertEqual(self.files(), ["a", "a/b", "a/b/Intro.flac"])
        self.assertEqual(self.run_task().error, "Already in your library")
        self.assertEqual(len(calls), 1)

    def test_a_file_that_is_not_audio_never_gets_into_the_library(self):
        self.source()
        self.manager.validate_duration = False  # it accepts a file that ffprobe cannot read
        [(_, good)] = self.manager._ordered_sources()

        def bad(data):
            return lambda directory, name, cb: write_file(os.path.join(directory, name), data)

        for page in (b"\n<!DOCTYPE html><html>", b'{"error": 1}', b""):
            self.manager._ordered_sources = lambda *a: [("Qobuz", bad(page)), ("Tidal", good)]
            task = self.run_task(album=f"b{len(page)}")
            self.assertEqual((task.status, task.source), (DownloadStatus.COMPLETED, "Tidal"))
        self.manager.auto_resample = True
        self.start("backend.resample.resample_inplace", side_effect=RuntimeError("no audio"))
        self.manager._ordered_sources = lambda *a: [("Qobuz", bad(b"noise"))]
        self.assertEqual(self.run_task(album="noise").status, DownloadStatus.FAILED)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "a", "noise")))

    def test_a_move_between_file_systems_copies_the_file(self):
        self.source()
        real, moves = os.replace, []

        def replace(source, target):
            moves.append((source, target))
            if len(moves) == 1:
                raise OSError(errno.EXDEV, "cross-device")
            real(source, target)

        self.start_object(os, "replace", side_effect=replace)
        self.assertEqual(self.run_task().status, DownloadStatus.COMPLETED)
        self.assertEqual(self.files(), ["a", "a/b", "a/b/Intro.flac"])
        # The copy is renamed from a work folder inside the album folder.
        folder = os.path.dirname(moves[1][0])
        self.assertEqual(os.path.dirname(folder), os.path.join(self.tmp, "a", "b"))
        self.assertTrue(os.path.basename(folder).startswith(".download-"))

    def test_the_same_name_on_two_discs_gives_two_files(self):
        calls = self.source()
        self.manager._embed = lambda path, task, isrc: embed_metadata(
            path, Metadata(disc_number=task.disc_number))
        for _ in range(2):
            paths = [os.path.basename(self.run_task(disc_number=disc).output_path) for disc in (1, 2)]
            self.assertEqual(paths, ["Intro.flac", "Intro (Disc 2).flac"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.files(), ["a", "a/b", "a/b/Intro (Disc 2).flac", "a/b/Intro.flac"])

    def test_no_second_copy_beside_an_album_that_is_split(self):
        calls = self.source()
        old = self.run_task(artist="a, Guest").output_path
        again = self.run_task(artist="a, Guest", album_artist="a")
        self.assertEqual((again.error, again.output_path), ("Already in your library", old))
        self.assertEqual(len(calls), 1)

    def test_a_name_of_two_dots_stays_in_the_music_folder(self):
        for artist, expected in (("..", "_"), (" . ", "_"), ("...", "..."), (".38 Special", ".38 Special")):
            folder, _ = self.manager._target(DownloadTask(title="t", album_artist=artist, album="b"))
            self.assertEqual(folder, os.path.join(self.manager.output_dir, expected, "b"))

    def test_the_same_song_two_times_at_once_gives_one_file(self):
        both = threading.Barrier(2, timeout=5)  # both passed the first check
        self.source(during=both.wait)
        tasks = []
        run_in_threads(*[lambda: tasks.append(self.run_task())] * 2)
        self.assertEqual(sorted(t.error for t in tasks), ["", "Already in your library"])
        self.assertEqual({t.output_path for t in tasks}, {os.path.join(self.tmp, "a", "b", "Intro.flac")})
        self.assertEqual(self.files(), ["a", "a/b", "a/b/Intro.flac"])
        self.assertEqual(self.history.call_count, 1)

    def test_only_a_work_folder_is_removed(self):
        song, new = self.file("album/song.flac"), self.file("album/new.flac")
        self.manager._download = lambda *a: new
        self.run_task()
        self.assertTrue(os.path.exists(song))

    def test_stop_leaves_no_folder_and_no_file(self):
        def stop():
            for task in self.manager.tasks.values():
                self.manager.cancel_task(task.id)

        def stop_and_fail(path):
            stop()
            raise RuntimeError("no ffmpeg")

        self.start("backend.resample.resample_inplace", side_effect=stop_and_fail)
        for stage in ("source", "resample", "tags"):
            with self.subTest(stage):
                self.source(during=stop if stage == "source" else lambda: None)
                self.manager.auto_resample = stage == "resample"
                if stage == "tags":
                    self.manager._embed = lambda *a: stop()
                else:
                    self.manager._embed = MagicMock()
                self.assertEqual(self.run_task().status, DownloadStatus.CANCELLED)
                self.assertEqual(self.files(), [])
                if stage != "tags":
                    self.manager._embed.assert_not_called()

    def test_a_stopped_download_keeps_the_other_albums_of_the_artist(self):
        self.file(os.path.join(self.tmp, "a", "other", "song.flac"), b"x")
        self.source(during=lambda: self.manager.cancel_all())
        self.assertEqual(self.run_task().status, DownloadStatus.CANCELLED)
        self.assertEqual(self.files(), ["a", "a/other", "a/other/song.flac"])

    def test_the_amazon_page_does_not_rename_a_song(self):
        self.source()
        url = "https://music.amazon.com/tracks/B000000001"
        self.start_object(self.manager.songlink, "get_all_urls", return_value={"amazon_url": url})
        page = self.start_object(self.manager.amazon, "fetch_track_metadata", return_value={
            "title": "Intro [Explicit]", "artist": "x", "album": "Deluxe", "cover_url": "https://img/c.jpg"})
        task = self.run_task(url=url)
        page.assert_called_once()
        self.assertEqual((task.status, task.cover_url), (DownloadStatus.COMPLETED, "https://img/c.jpg"))
        self.assertEqual(self.files(), ["a", "a/b", "a/b/Intro.flac"])

    def test_an_empty_download_folder_stays(self):
        # Names without a valid character give no folder, so the song goes directly into the download folder.
        music, new = (os.path.join(self.tmp, *names) for names in (("mine", "music"), ("new",)))
        for change in (False, True):
            with self.subTest(change=change):
                self.manager.output_dir = music
                self.source(during=lambda: (change and setattr(self.manager, "output_dir", new), self.manager.cancel_all()))
                self.assertEqual(self.run_task(artist="???", album="???").status, DownloadStatus.CANCELLED)
                self.assertEqual(self.files(), ["mine", "mine/music"])

    def test_an_old_download_folder_inside_the_new_one_stays(self):
        self.manager.output_dir = os.path.join(self.tmp, "sub", "flac")
        self.source(during=lambda: (setattr(self.manager, "output_dir", self.tmp), self.manager.cancel_all()))
        self.assertEqual(self.run_task().status, DownloadStatus.CANCELLED)
        self.assertEqual(self.files(), ["sub", "sub/flac"])

    def test_the_start_removes_the_work_folders_of_a_killed_app(self):
        own = self.manager._make_work_dir(os.path.join(self.tmp, "a", "b"))
        keep = [own, os.path.join(own, ".download-abcd_123"),  # yt-dlp works in a folder inside
                *(os.path.join(self.tmp, name) for name in (
                    "a/b/.download-notes for me", "a/b/.download-complete", "a/b/.download-COMPLET1", "a/b/deep/.download-abcd_123", ".38 Special/c", "a/b/download-abcd_123"))]
        old = [os.path.join(self.tmp, name) for name in (
            "a/b/.download-abcd_123", "a/b/.download-0123ab-abcd_123", ".38 Special/c/.download-abcd_123",
            "c/.download-abcd_123", ".download-abcd_123")]
        for folder in keep + old:
            self.file(os.path.join(folder, "x.flac"), b"x")
        self.manager.remove_old_work_dirs()
        self.assertEqual([p for p in keep + old if os.path.exists(os.path.join(p, "x.flac"))], keep)
        self.assertEqual([p for p in old if os.path.exists(p)], [])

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
        self.client = self.app_client(self.manager)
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

    def test_a_spotify_playlist_keeps_the_album_data_and_the_notice(self):
        row = dict(TRACK, album_artist="Various Artists", disc_number=2, track_number=7)
        with patch("backend.spotify.SpotifyDownloader") as spotify:
            spotify.return_value.expand_playlist.return_value = [row]
            spotify.return_value.notice = "cut"
            answer = self.post("/api/download/playlist", {"url": "p", "source": "spotify"}).get_json()
            shown = self.client.get("/api/resolve/playlist?url=https://open.spotify.com/playlist/abc").get_json()
        [task] = self.manager.tasks.values()
        self.assertEqual((task.album_artist, task.disc_number, task.track_number), ("Various Artists", 2, 7))
        self.assertEqual((answer["notice"], shown["notice"], shown["count"]), ("cut", "cut", 1))

    def test_wrong_value(self):
        for path, body, _ in self.routes:
            with self.subTest(path, source=body.get("source")):
                response = self.post(path, dict(body, options={"format": "ogg"}))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()["error"], "Unknown value for option format: 'ogg'")
        self.assertEqual(self.manager.tasks, {})


class ConvertTests(OptionsTestCase):
    def convert(self, name, code=0):
        from backend.resample import convert_to_mp3

        def run(args, **kwargs):
            write_file(args[-1], b"new")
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
