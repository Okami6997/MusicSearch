import os
import unittest

from mutagen.flac import FLAC, Picture

import app as app_module
from helpers import TestCase, write_file

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 20
# A FLAC file with no audio: enough for the tags.
EMPTY_FLAC = (b"fLaC\x80\x00\x00\x22\x10\x00\x10\x00" + b"\x00" * 6
              + b"\x0a\xc4\x42\xf0\x00\x00\x00\x00" + b"\x00" * 16)


class PlayerRouteTests(TestCase):
    def setUp(self):
        self.tmp = self.temp_dir()
        self.music = os.path.join(self.tmp, "music")
        os.makedirs(self.music)
        self.client = self.app_client(None)
        app_module.settings["output_dir"] = self.music

    def get(self, kind, path, **kwargs):
        response = self.client.get(f"/api/files/{kind}", query_string={"path": path}, **kwargs)
        self.addCleanup(response.close)
        return response

    def test_only_audio_files_of_the_download_folder_are_sent(self):
        outside = write_file(os.path.join(self.tmp, "outside.flac"), EMPTY_FLAC)
        os.symlink(outside, os.path.join(self.music, "link.flac"))
        cases = {
            "outside": outside,
            "similar name": write_file(os.path.join(self.tmp, "music2", "a.flac"), EMPTY_FLAC),
            "other type": write_file(os.path.join(self.music, "a.txt")),
            "missing": os.path.join(self.music, "none.flac"),
            "dot dot": os.path.join(self.music, "..", "outside.flac"),
            "symbolic link": os.path.join(self.music, "link.flac"),
            "folder": self.music,
            "null byte": os.path.join(self.music, "a\0.flac"),
            "empty": "",
        }
        for kind in ("stream", "cover"):
            for name, path in cases.items():
                with self.subTest(kind=kind, case=name):
                    response = self.get(kind, path)
                    self.assertEqual((response.status_code, response.get_json()), (404, {"error": "File not found"}))

    def test_a_range_request_gets_these_bytes(self):
        path = write_file(os.path.join(self.music, "Album", "a.m4a"), b"0123456789")
        response = self.get("stream", path, headers={"Range": "bytes=2-5"})
        self.assertEqual((response.status_code, response.data, response.mimetype), (206, b"2345", "audio/mp4"))
        self.assertEqual(response.headers["Content-Range"], "bytes 2-5/10")

    def test_the_stream_reads_outside_the_main_thread(self):
        data = os.urandom(app_module.STREAM_BLOCK * 2 + 1)
        path = write_file(os.path.join(self.music, "a.mp3"), data)
        run = self.start_object(app_module, "_run_off_main_thread", side_effect=lambda function, *args: function(*args))
        for headers, expected in (({}, data), ({"Range": "bytes=300000-"}, data[300000:])):
            run.reset_mock()
            response = self.get("stream", path, headers=headers)
            self.assertEqual(response.data, expected)
            self.assertGreaterEqual(run.call_count, 2)
            self.assertEqual(response.headers["Cross-Origin-Resource-Policy"], "same-origin")
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

    def test_the_embedded_cover(self):
        path = write_file(os.path.join(self.music, "a.flac"), EMPTY_FLAC)
        self.assertEqual(self.get("cover", path).status_code, 404)
        audio = FLAC(path)
        picture = Picture()
        picture.data, picture.type, picture.mime = PNG, 3, "text/html"
        audio.add_picture(picture)
        audio.save()
        response = self.get("cover", path)
        self.assertEqual((response.status_code, response.data, response.mimetype), (200, PNG, "image/png"))
        self.assertEqual(response.headers["Cache-Control"], "private, max-age=300")
        self.assertEqual(response.headers["Cross-Origin-Resource-Policy"], "same-origin")


if __name__ == "__main__":
    unittest.main()
