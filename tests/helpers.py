"""Setup that more than one test file needs. It is not a test file."""
import json
import os
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch

import requests
from mutagen.ogg import OggPage


class TestCase(unittest.TestCase):
    def start(self, target, *args, **kwargs):
        """patch() until the end of the test."""
        return self._patch_for_this_test(patch(target, *args, **kwargs))

    def start_object(self, target, name, *args, **kwargs):
        """patch.object() until the end of the test."""
        return self._patch_for_this_test(patch.object(target, name, *args, **kwargs))

    def _patch_for_this_test(self, patcher):
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def temp_dir(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return folder.name

    def block_network(self):
        """Every request fails. Returns the list of the requested URLs."""
        sent = []

        def send(session, request, **kwargs):
            sent.append(request.url)
            raise requests.ConnectionError("offline")

        self.start_object(requests.Session, "send", send)
        return sent

    def offline_manager(self, output_dir=""):
        """A DownloadManager that starts no worker. self.history gets the history entries."""
        from backend.downloader import DownloadManager

        self.start("builtins.print")
        self.start("backend.downloader.traceback.print_exc")
        self.history = self.start("backend.downloader.add_download")
        manager = DownloadManager(output_dir or self.temp_dir())
        manager._ensure_running = lambda: None
        return manager

    def app_client(self, manager):
        """A Flask test client with default settings, a temporary settings file and this manager."""
        import app as app_module  # not at the top: most test files do not load the app

        # The save loop of the app runs beside the tests. A test calls self.save_queue itself.
        # These two patches come first, so that they are undone last.
        self.start_object(app_module, "QUEUE_FILE", os.path.join(self.temp_dir(), "queue.json"))
        self.save_queue = app_module._save_queue
        self.start_object(app_module, "_save_queue", lambda: None)
        self.start_object(app_module, "SETTINGS_FILE", os.path.join(self.temp_dir(), "settings.json"))
        self._patch_for_this_test(patch.dict(app_module.settings, app_module.DEFAULT_SETTINGS))
        self.start_object(app_module, "download_manager", manager)
        return app_module.app.test_client()


def fake_response(body="", status=200, url="https://example.test/"):
    """A real requests.Response. A body that is not text is sent as JSON."""
    result = requests.Response()
    result.status_code, result.url, result.encoding = status, url, "utf-8"
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    result._content = text.encode("utf-8")
    return result


def run_in_threads(*targets):
    """Run them at the same time and wait for all."""
    threads = [threading.Thread(target=target) for target in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive(), "a thread did not end"


def write_file(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


def write_work_file(folder, name, data=b"audio"):
    """A downloaded file: it is in a work folder of its own."""
    return write_file(os.path.join(tempfile.mkdtemp(prefix=".download-", dir=folder), name), data)


def write_flac(path, seconds):
    """A FLAC file without audio data. Its header gives the length, and it takes tags."""
    rate = 44100
    info = struct.pack(">HH", 4096, 4096) + bytes(6)
    info += (rate << 44 | 1 << 41 | 15 << 36 | rate * seconds).to_bytes(8, "big") + bytes(16)
    return write_file(path, b"fLaC" + b"\x80\x00\x00\x22" + info)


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
    return path
