import base64
import os
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from mutagen.flac import Picture
from mutagen.ogg import OggPage
from mutagen.oggopus import OggOpus

from backend.analysis import get_audio_duration
from backend.downloader import DownloadManager, DownloadStatus, DownloadTask
from backend.filemanager import delete_files, list_audio_files, read_audio_metadata, rename_files, search_audio_files
from backend.metadata import Metadata, embed_metadata
from backend.youtube import YouTubeDownloader


def write_opus(path):
    """The smallest valid Ogg Opus file: header, empty tags, one silent packet."""
    packets = (b"OpusHead" + struct.pack("<BBHIhB", 1, 2, 312, 48000, 0, 0),
               b"OpusTags" + struct.pack("<II", 0, 0), b"\xfc\xff\xfe")
    with open(path, "wb") as f:
        for number, packet in enumerate(packets):
            page = OggPage()
            page.packets, page.serial, page.sequence = [packet], 1, number
            page.position = 48000 if number == 2 else 0
            page.first, page.last = number == 0, number == 2
            f.write(page.write())


class FormatTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def path(self, name):
        return os.path.join(self.tmp, name)

    def start(self, target, *args, **kwargs):
        patcher = patch(target, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()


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
            return subprocess.CompletedProcess(command, self.code, "", self.stderr)

        self.start("subprocess.run", side_effect=run)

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
        with open(self.path("a.opus"), "wb") as f:
            f.write(b"old")
        paths = [self.youtube.download_external_url("https://soundcloud.com/a/b", self.tmp, "a.flac") for _ in range(2)]
        self.assertEqual(paths, [self.path("a (1).opus"), self.path("a (2).opus")])
        with open(self.path("a.opus"), "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertEqual(sorted(os.listdir(self.tmp)), ["a (1).opus", "a (2).opus", "a.opus"])

    def test_missing_or_unclear_result(self):
        for files in ([], ["audio.webm", "audio.opus"]):
            with patch("backend.youtube.os.listdir", return_value=files), \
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
        cover = self.path("cover.jpg")
        with open(cover, "wb") as f:
            f.write(b"image")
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
        self.assertEqual([f["name"] for f in list_audio_files(self.tmp)], ["a.opus", "b.opus"])
        self.assertEqual([f["name"] for f in search_audio_files(self.tmp)], ["a.opus", "b.opus"])
        renamed = rename_files([self.file], "{artist} - {title}")[0]
        self.assertEqual((renamed["error"], os.path.basename(renamed["new_path"])), ("", "A - T.opus"))
        self.assertTrue(delete_files([renamed["new_path"]])[0]["success"])


class DownloadFormatTests(FormatTestCase):
    def test_only_lossless_files_are_resampled(self):
        self.start("builtins.print")
        add = self.start("backend.downloader.add_download")
        resample = self.start("backend.resample.resample_inplace", side_effect=lambda path: path)
        manager = DownloadManager(self.tmp)
        manager._embed = lambda *a: None
        for name in ("a.opus", "a.m4a", "a.mp3", "a.flac"):
            manager._download = lambda *a: self.path(name)
            task = DownloadTask(id=name, title="t", artist="a")
            manager._process(task)
            self.assertEqual(task.status, DownloadStatus.COMPLETED)
        resample.assert_called_once_with(self.path("a.flac"))
        self.assertEqual([c.args[0]["format"] for c in add.call_args_list], ["OPUS", "M4A", "MP3", "FLAC"])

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
            with patch("backend.analysis.subprocess.run", return_value=subprocess.CompletedProcess([], 0, output, "")) as run:
                self.assertEqual(get_audio_duration("x"), seconds)
            self.assertIn("stream=duration:format=duration", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
