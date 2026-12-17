import tempfile
import threading
import time
import unittest
from pathlib import Path

from wdn_ip_announce.audio import PlaybackError
from wdn_ip_announce.daemon import PlayerThread
from wdn_ip_announce.engine import Announcement


class FakeSpeech:
    def write_wav(self, announcement, path):
        Path(path).write_text(announcement.reason, encoding="utf-8")


class FakeAudio:
    def __init__(self):
        self.calls = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.done = threading.Event()

    def play(self, path):
        self.calls.append(Path(path).read_text(encoding="utf-8"))
        self.started.set()
        self.release.wait(3)
        if len(self.calls) >= 2:
            self.done.set()


class FailFirstAudio(FakeAudio):
    def __init__(self):
        super().__init__()
        self.done = threading.Event()

    def play(self, path):
        self.calls.append(Path(path).read_text(encoding="utf-8"))
        if len(self.calls) == 1:
            self.started.set()
            self.release.wait(3)
            raise PlaybackError("first fails")
        self.done.set()


class PlayerQueueTest(unittest.TestCase):
    def test_newer_pending_is_not_delayed_by_previous_failure_backoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = FailFirstAudio()
            player = PlayerThread(FakeSpeech(), audio, Path(tmp))
            player.start()
            player.submit(Announcement((), True, "first"))
            self.assertTrue(audio.started.wait(2))
            player.submit(Announcement((), True, "newer"))
            audio.release.set()
            self.assertTrue(audio.done.wait(0.5))
            player.stop()
            player.join(1)
            self.assertEqual(audio.calls, ["first", "newer"])

    def test_latest_pending_replaces_intermediate_while_playing(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = FakeAudio()
            player = PlayerThread(FakeSpeech(), audio, Path(tmp))
            player.start()
            first = Announcement((), True, "first")
            player.submit(first)
            self.assertTrue(audio.started.wait(2))
            player.submit(Announcement((), True, "middle"))
            player.submit(Announcement((), True, "last"))
            audio.release.set()
            self.assertTrue(audio.done.wait(2))
            player.stop()
            player.join(2)
            self.assertEqual(audio.calls, ["first", "last"])


if __name__ == "__main__":
    unittest.main()
