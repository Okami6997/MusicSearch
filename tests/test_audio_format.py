import base64
import fcntl
import os
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

from mutagen.flac import Picture
from mutagen.oggopus import OggOpus

from backend.analysis import get_audio_duration
from backend.downloader import DownloadStatus, DownloadTask, _CancelledError
from backend.filemanager import delete_files, list_audio_files, read_audio_metadata, rename_files, search_audio_files
from backend.metadata import Metadata, embed_metadata
from backend.youtube import YouTubeDownloader
from helpers import TestCase, write_file, write_opus, write_work_file


class FormatTestCase(TestCase):
    def setUp(self):
        self.tmp = self.temp_dir()

    def path(self, name):
        return os.path.join(self.tmp, name)


class YtDlpStopTests(FormatTestCase):
    def test_a_stop_ends_the_process_and_tries_no_other_way(self):
        # As yt-dlp with FFmpeg: a second process. It holds a lock until it ends.
        lock = open(os.path.join(self.temp_dir(), "lock"), "w")
        self.addCleanup(lock.close)
        child = (f"import fcntl, time; lock = open({lock.name!r}, 'w'); fcntl.flock(lock, fcntl.LOCK_EX); "
                 "open('ready', 'w').close(); time.sleep(20)")
        parent = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(20)"

        def stop(*args):
            if any("ready" in names for _, _, names in os.walk(self.tmp)):
                raise _CancelledError

        def child_runs():
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True

        youtube = YouTubeDownloader()
        self.start_object(youtube, "_ytdlp_base_cmd", return_value=[sys.executable, "-c", parent])
        proxy = self.start_object(youtube, "_download_via_proxy")
        started, popen = [], subprocess.Popen
        self.start("subprocess.Popen", side_effect=lambda *a, **k: started.append(popen(*a, **k)) or started[-1])
        with self.assertRaises(_CancelledError):
            youtube.download_track("https://youtu.be/zAiIgYOH4Ys", self.tmp, "a.flac", stop)
        self.assertIsNotNone(started[0].returncode)
        deadline = time.time() + 3
        while child_runs() and time.time() < deadline:
            time.sleep(0.01)
        self.assertFalse(child_runs())
        proxy.assert_not_called()
        self.assertEqual(os.listdir(self.tmp), [])


class YtDlpTests(FormatTestCase):
    def setUp(self):
        super().setUp()
        self.youtube = YouTubeDownloader()
        self.ext, self.code, self.commands = "opus", 0, []
        self.stderr = "ERROR: first\nERROR: [youtube] x: Video unavailable\nWARNING: old version\n"

        def run(command, **kwargs):
            self.commands.append(command)
            if self.code == 0:
                self.assertEqual(os.path.dirname(kwargs["cwd"]), self.tmp)
                write_opus(os.path.join(kwargs["cwd"], command[command.index("--output") + 1].replace("%(ext)s", self.ext)))
            kwargs["stderr"].write(self.stderr)
            return MagicMock(returncode=self.code, poll=lambda: self.code)

        self.start("subprocess.Popen", side_effect=run)

    def test_stream_keeps_its_format(self):
        for ext in ("opus", "m4a", "mp3"):
            self.ext = ext
            for number, (download, *args) in enumerate((
                    (self.youtube.download_track, "https://youtu.be/zAiIgYOH4Ys"),
                    (self.youtube.download_external_url, "https://soundcloud.com/a/b"),
                    (self.youtube.search_and_download, "Mr. X", "Y"))):
                self.assertEqual(download(*args, self.tmp, f"{number} - Mr. X.flac"),
                                 self.path(f"{number} - Mr. X.{ext}"))
        for command in self.commands:
            self.assertIn("--extract-audio", command)
            self.assertEqual(command[command.index("--format") + 1], "bestaudio/best")
            self.assertEqual(command[command.index("--audio-format") + 1], "wav>flac/aiff>flac/aif>flac/best")
            self.assertNotIn("--audio-quality", command)
            self.assertIn("youtube:player_client=default,tv", command)
        self.assertEqual({command[-1] for command in self.commands},
                         {"https://music.youtube.com/watch?v=zAiIgYOH4Ys", "https://soundcloud.com/a/b",
                          "ytsearch1:Mr. X Y audio"})

    def test_title_is_not_part_of_the_command(self):
        for title in ("100%(sure)", "$HOME song", "a\u2028b", "-x", "तुम ही हो"):
            path = self.youtube.download_external_url("https://soundcloud.com/a/b", self.tmp, f"{title}.flac")
            self.assertEqual(path, self.path(f"{title}.opus"))
            self.assertTrue(os.path.isfile(path))
            self.assertFalse([part for part in self.commands[-1] if title in part and title != "-x"])

    def test_existing_file_stays(self):
        write_file(self.path("a.opus"), b"old")
        paths = [self.youtube.download_external_url("https://soundcloud.com/a/b", self.tmp, "a.flac") for _ in range(2)]
        self.assertEqual(paths, [self.path("a (1).opus"), self.path("a (2).opus")])
        with open(self.path("a.opus"), "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertEqual(sorted(os.listdir(self.tmp)), ["a (1).opus", "a (2).opus", "a.opus"])

    def test_missing_or_unclear_result(self):
        for files in ([], ["audio.webm", "audio.opus"]):
            with self.subTest(files=files), patch("backend.youtube.os.listdir", return_value=files), \
                    self.assertRaisesRegex(ValueError, "output file not found"):
                self.youtube.download_external_url("https://soundcloud.com/a/b", self.tmp, "a.flac")

    def test_old_file_is_not_the_result(self):
        write_opus(self.path("a.mp3"))
        self.code = 1
        self.start("backend.youtube.YouTubeDownloader._request_spotube_dl", return_value="")
        self.start("backend.youtube.YouTubeDownloader._request_cobalt", return_value="")
        with self.assertRaisesRegex(ValueError, r"yt-dlp: ERROR: \[youtube\] x: Video unavailable; proxy"):
            self.youtube.download_track("https://youtu.be/zAiIgYOH4Ys", self.tmp, "a.flac")

    def test_fallback_services_give_mp3(self):
        self.code = 1
        self.start("backend.youtube.YouTubeDownloader._download_via_proxy", side_effect=lambda i, path, cb: path)
        self.assertEqual(self.youtube.download_track("https://youtu.be/zAiIgYOH4Ys", self.tmp, "a.flac"),
                         self.path("a.mp3"))
        write_opus(self.path("a.mp3"))
        self.assertEqual(self.youtube.download_track("https://youtu.be/zAiIgYOH4Ys", self.tmp, "a.flac"),
                         self.path("a (1).mp3"))


class OpusTagTests(FormatTestCase):
    def setUp(self):
        super().setUp()
        self.file = self.path("a.opus")
        write_opus(self.file)

    def test_tags_and_cover(self):
        cover = write_file(self.path("cover.jpg"), b"image")
        for title in ("first", "तुम ही हो"):
            embed_metadata(self.file, Metadata(title=title, artist="A", album="B", album_artist="C", date="2013",
                                               track_number=3, total_tracks=9, disc_number=2, isrc="X",
                                               lyrics="la"), cover)
        self.assertEqual(read_audio_metadata(self.file), {
            "title": "तुम ही हो", "artist": "A", "album": "B", "album_artist": "C",
            "track_number": 3, "disc_number": 2, "year": "2013"})
        tags = OggOpus(self.file)
        self.assertEqual((tags["isrc"], tags["lyrics"], tags["totaltracks"]), (["X"], ["la"], ["9"]))
        self.assertEqual(len(tags["metadata_block_picture"]), 1)
        self.assertEqual(Picture(base64.b64decode(tags["metadata_block_picture"][0])).data, b"image")

    def test_file_manager_knows_opus(self):
        embed_metadata(self.file, Metadata(title="T", artist="A"))
        # A download in progress is in a hidden folder.
        os.makedirs(self.path(".download-x"))
        write_opus(self.path(".download-x/audio.opus"))
        # Two dots start an album title, not a hidden folder.
        os.makedirs(self.path("...And Justice for All"))
        write_opus(self.path("...And Justice for All/b.opus"))
        # A dot can start the name of an artist. Trash and snapshot folders stay hidden.
        for folder in (".38 Special", ".Trash-1000", ".@__thumb", ".SNAPSHOT"):
            os.makedirs(self.path(folder))
            write_opus(self.path(f"{folder}/{folder[1:3]}.opus"))
        for found in (list_audio_files(self.tmp), search_audio_files(self.tmp)):
            self.assertCountEqual([f["name"] for f in found], ["a.opus", "b.opus", "38.opus"])
        renamed = rename_files([self.file], "{artist} - {title}")[0]
        self.assertEqual((renamed["error"], os.path.basename(renamed["new_path"])), ("", "A - T.opus"))
        # A rename never replaces another file.
        shutil.copy(renamed["new_path"], self.file)
        self.assertEqual(rename_files([self.file], "{artist} - {title}")[0]["error"], "File already exists")
        self.assertTrue(os.path.exists(self.file))
        self.assertTrue(delete_files([renamed["new_path"]])[0]["success"])


class DownloadFormatTests(FormatTestCase):
    def test_only_lossless_files_are_resampled(self):
        manager = self.offline_manager(self.tmp)
        resample = self.start("backend.resample.resample_inplace", side_effect=lambda path: path)
        manager._embed = lambda *a: None
        for name in ("a.opus", "a.m4a", "a.mp3", "a.flac"):
            path = write_work_file(self.tmp, name)
            manager._download = lambda *a: path
            task = DownloadTask(id=name, title="t", artist="a")
            manager._process(task)
            self.assertEqual(task.status, DownloadStatus.COMPLETED)
        resample.assert_called_once_with(path)
        self.assertEqual([c.args[0]["format"] for c in self.history.call_args_list], ["OPUS", "M4A", "MP3", "FLAC"])

    def test_resampled_opus_keeps_its_tags(self):
        from backend.resample import resample_audio
        write_opus(self.path("a.opus"))
        run = self.start("backend.resample.subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"", b""))
        resample_audio([self.path("a.opus")], "48000", "16")
        command = next(c.args[0] for c in run.call_args_list if "-i" in c.args[0] and c.args[0][0] == "ffmpeg")
        # Checked with ffmpeg: without the second option all tags of an Opus file are lost.
        self.assertEqual(command[-5:-1], ["-map_metadata", "0", "-map_metadata:g", "0:s:0"])

    def test_length_from_the_container(self):
        for output, seconds in (("N/A\n200.5\n", 200.5), ("201.0\n200.5\n", 201.0), ("N/A\n", 0.0), ("", 0.0)):
            done = subprocess.CompletedProcess([], 0, output, "")
            with self.subTest(output=output), patch("backend.analysis.subprocess.run", return_value=done) as run:
                self.assertEqual(get_audio_duration("x"), seconds)
                self.assertIn("stream=duration:format=duration", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
