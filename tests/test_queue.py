import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

import requests

from backend.downloader import DownloadManager, DownloadStatus, DownloadTask
from backend.tidal import TidalDownloader
from helpers import TestCase, fake_response, run_in_threads, write_work_file

WAIT = 3

EXIT_SCRIPT = '''
import os, socket, sys, tempfile, threading, time, requests
def blocked(*a, **k): raise OSError("network blocked")
def send(self, request, **k): raise requests.ConnectionError("network blocked")
socket.create_connection = socket.getaddrinfo = blocked
requests.Session.send = send
sys.path.insert(0, sys.argv[1])
import backend.downloader as downloader
downloader.add_download = lambda *a: None
running = threading.Event()
def report(task):
    if task["status"] == "completed":
        sys.stderr.write("completed " + task["title"] + "\\n")
def download(task, *a):
    sys.stderr.write("started " + task.title + "\\n")
    running.set()
    time.sleep(0.3)
    path = os.path.join(tempfile.mkdtemp(prefix=".download-", dir=sys.argv[2]), "x.flac")
    open(path, "w").close()
    return path
manager = downloader.DownloadManager(sys.argv[2], on_progress=report)
manager.auto_resample = False
manager._max_workers = 1
manager._embed = lambda *a: None
manager._download = download
request = threading.Thread(target=lambda: [manager.add_track(title=t) for t in ("slow", "queued")],
                           daemon=True)
request.start()
request.join()
running.wait(5)
'''


class QueueTestCase(TestCase):
    """A manager with real worker threads. Only the download itself is fake."""

    def setUp(self):
        for target in ("backend.downloader.add_download", "backend.downloader.traceback.print_exc",
                       "builtins.print"):
            self.start(target)
        self.manager = DownloadManager(self.temp_dir())
        self.manager.auto_resample = False
        # A refresh would replace the provider clients that a test mocks.
        self.manager._refresh_old_sources = lambda: None
        self.manager._download = self.fake_download
        self.manager._embed = lambda *a: None
        self.lock = threading.Lock()
        self.gates, self.started, self.calls = {}, {}, []
        self.active = self.peak = 0
        self.failing = set()
        self.addCleanup(self.drain)

    def drain(self):
        with self.lock:
            for gate in self.gates.values():
                gate.set()
            self.gates.clear()
        self.manager.cancel_all()
        # A worker writes into the output folder, which is removed next.
        self.wait_until(lambda: not self.manager._workers)

    def event(self, store, name):
        with self.lock:
            return store.setdefault(name, threading.Event())

    def hold(self, *names):
        for name in names:
            self.event(self.gates, name)

    def release(self, name):
        self.gates[name].set()

    def fake_download(self, task, links, isrc, progress_cb):
        with self.lock:
            self.calls.append(task.title)
            self.active += 1
            self.peak = max(self.peak, self.active)
            gate = self.gates.get(task.title)
        self.event(self.started, task.title).set()
        try:
            if gate:
                gate.wait(WAIT * 2)
            progress_cb(1, 2)
            if task.title in self.failing:
                raise ValueError("boom")
            return write_work_file(self.manager.output_dir, f"{task.title}.flac")
        finally:
            with self.lock:
                self.active -= 1

    def block_the_only_worker(self):
        """Task "x" holds the one worker until release("x"): later tasks stay queued."""
        self.manager._max_workers = 1
        self.hold("x")
        self.add("x")
        self.wait_started("x")

    def add(self, name, **kwargs):
        return self.manager.add_track(title=name, **kwargs)

    def add_batch(self, *names):
        return [self.add(n, batch_id="b", batch_seq=i) for i, n in enumerate(names)]

    def wait_started(self, *names):
        for name in names:
            self.assertTrue(self.event(self.started, name).wait(WAIT), f"{name} did not start")

    def status(self, task_id):
        return self.manager.tasks[task_id].status

    def wait_until(self, condition):
        deadline = time.time() + WAIT
        while not condition() and time.time() < deadline:
            time.sleep(0.005)
        self.assertTrue(condition())

    def assert_status(self, task_id, expected):
        deadline = time.time() + WAIT
        while self.status(task_id) != expected and time.time() < deadline:
            time.sleep(0.005)
        self.assertEqual(self.status(task_id), expected)


class BatchTests(QueueTestCase):
    def test_cancel_queued_task_in_middle(self):
        self.manager._max_workers = 1
        self.hold("a")
        a, b, c = self.add_batch("a", "b", "c")
        self.wait_started("a")
        self.manager.cancel_task(b)
        self.release("a")
        self.assert_status(a, DownloadStatus.COMPLETED)
        self.assert_status(b, DownloadStatus.CANCELLED)
        self.assert_status(c, DownloadStatus.COMPLETED)

    def test_cancel_running_task(self):
        self.hold("a", "b")
        a, b, c = self.add_batch("a", "b", "c")
        self.wait_started("a", "b", "c")
        self.manager.cancel_task(b)
        self.release("b")
        self.release("a")
        self.assert_status(a, DownloadStatus.COMPLETED)
        self.assert_status(b, DownloadStatus.CANCELLED)
        self.assert_status(c, DownloadStatus.COMPLETED)

    def test_cancel_first_sequence(self):
        self.block_the_only_worker()
        a, b = self.add_batch("a", "b")
        self.manager.cancel_task(a)
        self.release("x")
        self.assert_status(a, DownloadStatus.CANCELLED)
        self.assert_status(b, DownloadStatus.COMPLETED)

    def test_cancelling_the_blocker_flushes_finished_tasks(self):
        self.block_the_only_worker()
        a = self.add("a", batch_id="b", batch_seq=0)
        b = self.add("b", batch_id="b", batch_seq=1)
        task = self.manager.tasks[b]
        task.status = DownloadStatus.EMBEDDING
        self.manager._flush_batch_completion(task)
        self.assertEqual(self.status(b), DownloadStatus.EMBEDDING)
        self.manager.cancel_task(a)
        self.assertEqual(self.status(b), DownloadStatus.COMPLETED)

    def test_cancel_all(self):
        self.manager._max_workers = 2
        self.hold("a", "b")
        a, b, c, d = self.add_batch("a", "b", "c", "d")
        self.wait_started("a", "b")
        self.manager.cancel_all()
        self.release("b")
        self.release("a")
        for task_id in (a, b, c, d):
            self.assert_status(task_id, DownloadStatus.CANCELLED)
        e = self.add("e", batch_id="b", batch_seq=4)
        self.assert_status(e, DownloadStatus.COMPLETED)

    def test_failed_task_does_not_block_batch(self):
        self.failing.add("a")
        self.hold("a")
        a, b = self.add_batch("a", "b")
        self.wait_started("a", "b")
        self.release("a")
        self.assert_status(a, DownloadStatus.FAILED)
        self.assert_status(b, DownloadStatus.COMPLETED)

    def test_first_task_ends_before_second_is_added(self):
        a = self.add("a", batch_id="b", batch_seq=0)
        self.assert_status(a, DownloadStatus.COMPLETED)
        b = self.add("b", batch_id="b", batch_seq=1)
        self.assert_status(b, DownloadStatus.COMPLETED)

    def test_later_task_waits_for_earlier_one(self):
        self.hold("a")
        a, b = self.add_batch("a", "b")
        self.wait_started("a", "b")
        self.assert_status(b, DownloadStatus.EMBEDDING)
        self.release("a")
        self.assert_status(a, DownloadStatus.COMPLETED)
        self.assert_status(b, DownloadStatus.COMPLETED)

    def test_cancel_running_first_task_flushes_buffered_task(self):
        self.hold("a")
        a, b = self.add_batch("a", "b")
        self.wait_started("a", "b")
        self.wait_until(lambda: self.manager._batch_buffer.get("b"))
        self.manager.cancel_task(a)
        self.release("a")
        self.assert_status(a, DownloadStatus.CANCELLED)
        self.assert_status(b, DownloadStatus.COMPLETED)

    def test_batch_completion_notifies_without_the_lock(self):
        free = []

        def on_progress(task):
            if task["status"] == DownloadStatus.COMPLETED:
                acquired = self.manager._lock.acquire(timeout=0.5)
                if acquired:
                    self.manager._lock.release()
                free.append(acquired)

        self.manager.on_progress = on_progress
        self.add_batch("a", "b")
        self.wait_until(lambda: len(free) >= 2)
        self.assertEqual(free, [True, True])

    def test_cancel_in_progress_callback_is_not_a_source_failure(self):
        del self.manager._download
        self.manager.output_dir = self.temp_dir()
        running, gate = threading.Event(), threading.Event()
        tried = []

        def source(name):
            def fn(directory, filename, progress_cb):
                tried.append(name)
                running.set()
                gate.wait(WAIT)
                progress_cb(1, 2)
            return name, fn

        self.manager._ordered_sources = lambda *a: [source("one"), source("two")]
        a = self.add("a")
        self.assertTrue(running.wait(WAIT))
        self.manager.cancel_task(a)
        gate.set()
        self.assert_status(a, DownloadStatus.CANCELLED)
        self.assertEqual(tried, ["one"])

    def test_notify_runs_without_the_lock(self):
        held = []
        self.manager.on_progress = lambda d: held.append(self.manager._lock.locked())
        self.manager._ensure_running = lambda: None
        self.add_batch("a", "b")
        self.manager.cancel_all()
        self.assertEqual(held, [False] * 4)


class SourceOrderTests(QueueTestCase):
    LINKS = {"tidal_url": "t", "spotify_url": "s", "youtube_url": "y", "soundcloud_url": "c"}

    def test_a_source_in_cooldown_goes_back(self):
        cases = [  # name, preferred, in cooldown, links, order
            ("preferred tidal", "tidal", ["tidal"], self.LINKS, ["Spotify", "SoundCloud", "YouTube", "Tidal"]),
            ("preferred is first among cooled down", "tidal", ["tidal", "spotify"], self.LINKS,
             ["SoundCloud", "YouTube", "Tidal", "Spotify"]),
            ("preferred youtube", "youtube", ["youtube"], self.LINKS,
             ["Tidal", "Spotify", "SoundCloud", "YouTube"]),
            ("preferred soundcloud", "soundcloud", ["youtube", "soundcloud"], self.LINKS,
             ["Tidal", "Spotify", "YouTube", "SoundCloud"]),
            ("soundcloud link only", "soundcloud", ["youtube", "soundcloud"], {"soundcloud_url": "c"},
             ["YouTube", "SoundCloud"]),
            ("youtube alone is still tried", "youtube", ["youtube"], {}, ["YouTube"]),
        ]
        task = DownloadTask(title="a", artist="b")
        for name, preferred, cooling, links, expected in cases:
            with self.subTest(name):
                self.manager._source_backoff_until = {source: time.time() + 60 for source in cooling}
                self.manager.preferred_source = preferred
                self.assertEqual([n for n, _ in self.manager._ordered_sources(links, "", task)], expected)


class RetryTests(QueueTestCase):
    def setUp(self):
        super().setUp()
        self.delays((0.01, 0.01))

    def delays(self, values):
        self.start("backend.downloader.RETRY_DELAYS", values)

    def test_failed_download_starts_again_two_times(self):
        self.failing.add("a")
        seen = []
        self.manager.on_progress = lambda task: seen.append((task["status"], bool(task["retry_at"])))
        a = self.add("a")
        self.wait_until(lambda: seen[-1] == ("failed", False))
        time.sleep(0.05)
        self.assertEqual(seen.count(("failed", True)), 2)
        self.assertEqual(self.calls, ["a"] * 3)
        self.assertEqual(self.manager.tasks[a].to_dict()["retry_at"], 0)
        self.assertEqual(self.manager.tasks[a].error, "boom")

    def test_automatic_retry_can_succeed(self):
        self.delays((0.05,))
        self.failing.add("a")
        a = self.add("a")
        self.assert_status(a, DownloadStatus.FAILED)
        self.assertGreater(self.manager.tasks[a].retry_at, 0)
        self.failing.clear()
        self.assert_status(a, DownloadStatus.COMPLETED)
        self.assertEqual((self.manager.tasks[a].error, self.manager.tasks[a].retry_at), ("", 0))

    def test_retry_by_hand(self):
        self.delays(())
        self.failing.add("a")
        a = self.add("a")
        self.assert_status(a, DownloadStatus.FAILED)
        self.failing.clear()
        self.assertTrue(self.manager.retry_task(a))
        self.assert_status(a, DownloadStatus.COMPLETED)
        self.assertFalse(self.manager.retry_task(a))
        self.assertFalse(self.manager.retry_task("unknown"))

    def test_retry_by_hand_gives_new_automatic_retries(self):
        self.failing.add("a")
        a = self.add("a")
        self.wait_until(lambda: len(self.calls) == 3 and self.status(a) == DownloadStatus.FAILED)
        self.manager.retry_task(a)
        self.wait_until(lambda: len(self.calls) == 6)

    def test_cancelled_download_can_start_again(self):
        self.hold("a")
        a = self.add("a")
        self.wait_started("a")
        self.assertFalse(self.manager.retry_task(a))
        self.manager.cancel_task(a)
        self.release("a")
        self.assert_status(a, DownloadStatus.CANCELLED)
        self.assertTrue(self.manager.retry_task(a))
        self.assert_status(a, DownloadStatus.COMPLETED)

    def test_retry_by_hand_replaces_the_planned_one(self):
        self.delays((0.1,))
        self.failing.add("a")
        a = self.add("a")
        self.assert_status(a, DownloadStatus.FAILED)
        self.failing.clear()
        self.manager.retry_task(a)
        self.assert_status(a, DownloadStatus.COMPLETED)
        time.sleep(0.15)
        self.assertEqual(self.calls, ["a", "a"])

    def test_cancel_stops_the_planned_retry(self):
        self.delays((0.1,))
        self.failing.update("ab")
        a, b = self.add("a"), self.add("b")
        self.assert_status(a, DownloadStatus.FAILED)
        self.assert_status(b, DownloadStatus.FAILED)
        self.manager.cancel_task(a)
        self.assertEqual((self.status(a), self.status(b)), (DownloadStatus.CANCELLED, DownloadStatus.FAILED))
        self.manager.cancel_all()
        self.assertEqual(self.status(b), DownloadStatus.CANCELLED)
        time.sleep(0.15)
        self.assertEqual(sorted(self.calls), ["a", "b"])

    def test_clear_completed_keeps_a_planned_retry(self):
        self.delays((60,))
        self.failing.add("a")
        a = self.add("a")
        self.assert_status(a, DownloadStatus.FAILED)
        self.manager.clear_completed()
        self.assertIn(a, self.manager.tasks)
        self.manager.cancel_task(a)
        self.manager.clear_completed()
        self.assertEqual(self.manager.tasks, {})

    def test_failed_album_track_does_not_hold_the_album(self):
        self.delays((0.1,))
        self.failing.add("a")
        a, b = self.add_batch("a", "b")
        self.assert_status(b, DownloadStatus.COMPLETED)
        self.assertEqual(self.status(a), DownloadStatus.FAILED)
        self.failing.clear()
        self.assert_status(a, DownloadStatus.COMPLETED)

    def test_running_retry_does_not_hold_the_album(self):
        self.delays(())
        self.failing.add("a")
        self.hold("b")
        a, b = self.add_batch("a", "b")
        self.wait_started("b")
        self.assert_status(a, DownloadStatus.FAILED)
        self.failing.clear()
        self.hold("a")
        self.manager.retry_task(a)
        self.wait_until(lambda: self.calls.count("a") == 2)
        self.release("b")
        self.assert_status(b, DownloadStatus.COMPLETED)
        self.release("a")
        self.assert_status(a, DownloadStatus.COMPLETED)

    def test_download_that_was_cancelled_in_the_queue_can_start_again(self):
        self.block_the_only_worker()
        a = self.add("a")
        self.manager.cancel_task(a)
        self.assertTrue(self.manager.retry_task(a))
        self.release("x")
        self.assert_status(a, DownloadStatus.COMPLETED)

    def test_retry_while_a_cancelled_track_leaves_its_album(self):
        self.hold("a")
        a, b = self.add_batch("a", "b")
        self.wait_started("a", "b")
        seen = []

        def on_progress(task):
            if task["id"] == a and task["status"] == "cancelled" and not seen:
                seen.append(a)
                self.manager.retry_task(a)

        self.manager.on_progress = on_progress
        self.manager.cancel_task(a)
        self.release("a")
        self.assert_status(b, DownloadStatus.COMPLETED)
        self.assert_status(a, DownloadStatus.COMPLETED)

    def test_cancel_of_a_failed_track_that_waits_for_its_album(self):
        self.failing.add("b")
        for cancel in (self.manager.cancel_task, lambda _: self.manager.cancel_all()):
            self.calls.clear()
            self.started.clear()
            self.gates.clear()
            self.hold("a")
            a, b = self.add_batch("a", "b")
            self.wait_until(lambda: 1 in self.manager._batch_buffer.get("b", {}))
            cancel(b)
            self.release("a")
            self.assert_status(b, DownloadStatus.CANCELLED)
            time.sleep(0.05)
            self.assertEqual((self.calls.count("b"), self.manager.tasks[b].retry_at), (1, 0))

    def test_cancel_at_the_last_failure(self):
        def download(task, *args):
            self.calls.append(task.title)
            self.manager.cancel_task(task.id)
            raise ValueError("boom")

        self.manager._download = download
        a = self.add("a")
        self.assert_status(a, DownloadStatus.CANCELLED)
        time.sleep(0.05)
        self.assertEqual((self.calls, self.manager._cancelled_ids), (["a"], set()))

    def test_retry_while_a_queued_track_leaves_its_album(self):
        self.block_the_only_worker()
        a, b = self.add_batch("a", "b")
        self.manager._batch_buffer["b"] = {1: (self.manager.tasks[b], False)}
        self.manager.tasks[b].status = DownloadStatus.EMBEDDING
        self.manager.on_progress = lambda task: task["status"] == "cancelled" and self.manager.retry_task(task["id"])
        self.manager.cancel_task(a)
        self.assertEqual(self.status(b), DownloadStatus.COMPLETED)

    def test_planned_retry_does_not_stop_the_exit(self):
        self.failing.add("a")
        with patch("backend.downloader.Timer") as timer:
            self.assert_status(self.add("a"), DownloadStatus.FAILED)
        self.assertIs(timer.return_value.daemon, True)

    def test_error_text_is_short(self):
        def fail(error):
            def run(*args):
                raise error
            return run

        manager = DownloadManager(self.temp_dir())
        manager._ordered_sources = lambda *a: [
            ("Tidal", fail(requests.Timeout("https://host.example/?key=1"))), ("Deezer", fail(ValueError(" "))),
            ("YouTube", fail(ValueError("proxy: 403 Forbidden for url: https://gw.example/d; end\nTraceback"))),
            ("Amazon", fail(ValueError("failed: HTTPSConnectionPool(host='gw.example', port=443): Max retries"))),
            ("Qobuz", fail(ValueError("https://gw.example: HTTP 403"))),
            ("SoundCloud", fail(ValueError("x" * 200 + " yt-dlp: ERROR: [youtube] a: Video unavailable"))), ("Spotify", fail(ValueError("x" * 500)))]
        task = DownloadTask(id="1", title="t", artist="a", album="b")
        with self.assertRaises(ValueError) as caught:
            manager._download(task, {}, "", None)
        self.assertEqual(str(caught.exception), "Tidal: timeout; Deezer: ValueError; YouTube: proxy: 403 Forbidden end; "
                         "Amazon: failed: Max retries; Qobuz: HTTP 403; SoundCloud: [youtube] a: Video unavailable; "
                         f"Spotify: {'x' * 120}")
        manager._ordered_sources = lambda *a: []
        with self.assertRaisesRegex(ValueError, "^No source has this track$"):
            manager._download(task, {}, "", None)


class WorkerTests(QueueTestCase):
    def test_clear_completed_keeps_cancel_of_running_task(self):
        self.hold("a")
        a = self.add("a")
        b = self.add("b")
        self.wait_started("a")
        self.assert_status(b, DownloadStatus.COMPLETED)
        self.manager.cancel_task(a)
        self.manager.clear_completed()
        self.assertNotIn(b, self.manager.tasks)
        self.release("a")
        self.assert_status(a, DownloadStatus.CANCELLED)

    def test_clear_completed_drops_ids_of_removed_tasks(self):
        self.manager._ensure_running = lambda: None
        self.manager.cancel_task(self.add("a"))
        self.manager.clear_completed()
        self.assertEqual(self.manager._cancelled_ids, set())

    def test_claimed_task_is_not_claimed_again(self):
        claimed, gate = [], threading.Event()
        self.addCleanup(gate.set)

        def process(task):
            claimed.append(task.id)
            gate.wait(WAIT)

        self.manager._process = process
        ids = [self.add("a"), self.add("b")]
        self.wait_until(lambda: len(claimed) >= 2)
        self.assertEqual(sorted(claimed), sorted(ids))

    def test_exit_finishes_running_task_and_starts_no_queued_one(self):
        root = os.path.dirname(os.path.dirname(sys.modules[DownloadManager.__module__].__file__))
        child = subprocess.run([sys.executable, "-B", "-c", EXIT_SCRIPT, root, self.temp_dir()],
                               capture_output=True, text=True, timeout=8)
        lines = [line for line in child.stderr.splitlines()
                 if line.startswith(("started ", "completed "))]
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(lines, ["started slow", "completed slow"], child.stderr)

    def test_concurrency_reaches_but_never_exceeds_max(self):
        names = [f"t{i}" for i in range(12)]
        self.hold(*names)
        ids = [self.add(n) for n in names]
        self.wait_started(*names[:5])
        self.assertFalse(self.event(self.started, "t5").wait(0.1))
        for name in names:
            self.release(name)
        for task_id in ids:
            self.assert_status(task_id, DownloadStatus.COMPLETED)
        self.assertEqual(self.peak, 5)

    def test_slow_first_task_does_not_delay_others(self):
        self.hold("slow")
        slow = self.add("slow")
        self.wait_started("slow")
        others = [self.add(f"t{i}") for i in range(12)]
        for task_id in others:
            self.assert_status(task_id, DownloadStatus.COMPLETED)
        self.assertNotEqual(self.status(slow), DownloadStatus.COMPLETED)

    def test_each_task_processed_once(self):
        names = [f"t{i}" for i in range(60)]
        run_in_threads(*[lambda part=names[i::4]: [self.add(n) for n in part] for i in range(4)])
        for task_id in list(self.manager.tasks):
            self.assert_status(task_id, DownloadStatus.COMPLETED)
        self.assertEqual(sorted(self.calls), sorted(names))

    def test_task_added_after_queue_went_idle(self):
        self.assert_status(self.add("a"), DownloadStatus.COMPLETED)
        self.wait_until(lambda: not self.manager._workers)
        self.assert_status(self.add("b"), DownloadStatus.COMPLETED)

    def test_task_added_while_workers_stop_is_not_left_behind(self):
        real = self.manager._claim_next_task
        late = []

        def claim():
            task = real()
            if task is None and not late:
                late.append(self.add("late"))
            return task

        self.manager._claim_next_task = claim
        self.add("a")
        self.wait_until(lambda: late)
        self.assert_status(late[0], DownloadStatus.COMPLETED)


class SavedQueueTests(TestCase):
    def setUp(self):
        self.manager = self.offline_manager()

    def put(self, name, **fields):
        self.manager.tasks[name] = DownloadTask(id=name, title=name, **fields)

    def restart(self, saved=None):
        """A new manager that gets the saved tasks through real JSON."""
        saved = json.loads(json.dumps(self.manager.saved_tasks() if saved is None else saved))
        manager = self.offline_manager()
        self.workers = []
        manager._ensure_running = lambda: self.workers.append(1)
        manager.restore_tasks(saved)
        return manager

    def test_which_tasks_a_restart_keeps(self):
        S = DownloadStatus
        cases = {  # name: fields of the task, saved status and batch or None
            "queued": (dict(), ("queued", "b")),
            "resolving": (dict(status=S.RESOLVING), ("active", "b")),
            "downloading": (dict(status=S.DOWNLOADING), ("active", "b")),
            "converting": (dict(status=S.CONVERTING), ("active", "b")),
            "resampling": (dict(status=S.RESAMPLING), ("active", "b")),
            "embedding": (dict(status=S.EMBEDDING), ("active", "b")),
            "failed": (dict(status=S.FAILED, error="boom"), ("failed", "b")),
            "planned retry": (dict(status=S.FAILED, error="boom", retry_at=time.time() + 60), ("queued", "")),
            "completed": (dict(status=S.COMPLETED), None),
            "cancelled": (dict(status=S.CANCELLED), None),
            "stopped, still running": (dict(status=S.DOWNLOADING), None),
            "in the library, waits for its batch": (dict(status=S.EMBEDDING, output_path="/a.flac"), None),
        }
        for name, (fields, _) in cases.items():
            self.put(name, batch_id="b", progress=50.0, **fields)
        self.manager._cancelled_ids.add("stopped, still running")
        saved = {record["id"]: record for record in self.manager.saved_tasks()}
        for name, (_, expected) in cases.items():
            with self.subTest(name):
                record = saved.get(name)
                self.assertEqual(record and (record["status"], record["batch_id"]), expected)
        self.assertEqual((saved["failed"]["error"], saved["planned retry"]["error"]), ("boom", ""))
        self.assertNotIn("progress", saved["downloading"])

    def test_tasks_come_back_as_they_were(self):
        ids = [self.manager.add_track(
            title=f"t{i}", artist="a", album="b", album_artist="c", year="2001", cover_url="u",
            duration_ms=5, track_number=2, total_tracks=3, disc_number=1, total_discs=2,
            batch_id="b", batch_seq=i, requested_source="qobuz", options={"format": "mp3"},
        ) for i in range(3)]
        self.manager.tasks[ids[1]].status = DownloadStatus.FAILED
        self.manager.tasks[ids[1]].error = "boom"
        again = self.restart()
        self.assertEqual(list(again.tasks), ids)
        self.assertEqual(again.tasks, self.manager.tasks)
        # One start for each waiting task. A failed one waits for the Retry button.
        self.assertEqual(len(self.workers), 2)
        self.assertEqual(again.tasks[ids[1]].retry_at, 0)
        self.assertTrue(again.retry_task(ids[1]))

    def test_a_download_that_stops_the_app_ends_after_the_retries(self):
        self.put("a", status=DownloadStatus.DOWNLOADING)
        for attempts in (1, 2):
            self.manager = self.restart()
            task = self.manager.tasks["a"]
            self.assertEqual((task.status, task.attempts), (DownloadStatus.QUEUED, attempts))
            task.status = DownloadStatus.DOWNLOADING
        task = self.restart().tasks["a"]
        self.assertEqual((task.status, task.error, task.retry_at),
                         (DownloadStatus.FAILED, "The app stopped during this download", 0))

    def test_a_broken_record_does_not_drop_the_others(self):
        good = {"id": "ok", "status": "queued", "a field of another version": 1}
        broken = [None, "x", {}, {"id": "a"}, {"id": "", "status": "queued"}, {"id": "b", "status": "new"},
                  {"id": "c", "status": "queued", "options": None},
                  {"id": "d", "status": "active", "attempts": "x"}]
        self.assertEqual(list(self.restart([*broken, good]).tasks), ["ok"])


class TidalParallelTests(TestCase):
    def setUp(self):
        self.tidal = TidalDownloader(api_url="https://original")
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)

    def respond(self, url, **kwargs):
        if "slow" in url:
            self.gate.wait(WAIT)
        return fake_response({"url": url.split("/track/")[0] + "/file"})

    def test_returns_before_slow_gateway_ends(self):
        self.tidal.api_pool = ["https://slow", "https://fast"]
        self.tidal.session.get = self.respond
        start = time.time()
        result = self.tidal._get_download_url_parallel(1, "LOSSLESS")
        self.assertLess(time.time() - start, 1)
        self.assertEqual(result, ("https://fast", "https://fast/file"))
        self.assertEqual(self.tidal.api_url, "https://original")

    def test_does_not_start_pending_gateways(self):
        self.tidal.api_pool = ["https://fast"] + [f"https://slow{i}" for i in range(11)]
        seen = []
        self.tidal.session.get = lambda url, **kw: (seen.append(url), self.respond(url))[1]
        self.tidal._get_download_url_parallel(1, "LOSSLESS")
        self.gate.set()
        time.sleep(0.1)
        self.assertLessEqual(len(seen), 7)


class SourceRefreshTests(TestCase):
    def setUp(self):
        # New provider clients must not contact a gateway.
        self.block_network()
        self.manager = DownloadManager(self.temp_dir())

    def join(self):
        if self.manager._source_refresh_thread:
            self.manager._source_refresh_thread.join(WAIT)

    def test_refreshes_only_an_old_list_and_waits_after_a_failure(self):
        now, hour = 1_000_000, 3600
        cases = [  # seconds later, age of the list, upstream down, fetches
            (0, 5 * hour, False, 0),
            (0, 7 * hour, False, 1),
            (0, -hour, False, 1),
            (0, 7 * hour, True, 1),
            (29 * 60, 7 * hour, False, 0),
            (31 * 60, 7 * hour, False, 1),
        ]
        for later, age, down, fetches in cases:
            with self.subTest(later=later, age=age, down=down), \
                    patch("backend.downloader.time.time", return_value=now + later), \
                    patch("backend.downloader.refresh_registry",
                          side_effect=OSError("https://secret") if down else None) as refresh, \
                    patch.object(self.manager, "reload_provider_clients") as reload, \
                    patch("builtins.print") as output:
                self.manager._sources_at = now + later - age
                self.manager._refresh_old_sources()
                self.join()
                self.assertEqual((refresh.call_count, reload.call_count), (fetches, 0 if down else fetches))
                self.assertNotIn("secret", str(output.call_args_list))

    def test_no_download_waits_for_the_refresh(self):
        self.manager._sources_at = 0
        release = threading.Event()
        with patch("backend.downloader.refresh_registry",
                   side_effect=lambda: release.wait(WAIT)) as refresh, \
                patch.object(self.manager, "reload_provider_clients"):
            self.manager._refresh_old_sources()
            self.manager._refresh_old_sources()
            self.assertTrue(self.manager._source_refresh_thread.is_alive())
            release.set()
            self.join()
        self.assertEqual(refresh.call_count, 1)

    def test_a_worker_refreshes_an_old_list_and_reloads_the_clients(self):
        self.manager._ensure_running = lambda: None
        self.manager._process = lambda task: None
        self.manager.add_track(title="t")
        self.manager._sources_at = 0
        old = self.manager.tidal
        with patch("backend.downloader.refresh_registry") as refresh, \
                patch("backend.downloader.updated_at", return_value=123):
            self.manager._worker()
            self.join()
        self.assertEqual((refresh.call_count, self.manager._sources_at), (1, 123))
        self.assertIsNot(self.manager.tidal, old)


if __name__ == "__main__":
    unittest.main()
