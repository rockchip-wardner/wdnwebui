import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wdn_ip_announce.audio import PipeWireAudio, Sink, VolumeState


class FakeVolumeAudio(PipeWireAudio):
    def __init__(self, initial, user_change=None):
        super().__init__(sink_pattern="es8388", volume_floor=0.7)
        self.state = initial
        self.user_change = user_change
        self.calls = []

    def find_sink(self):
        return Sink(57, "alsa_output.test-es8388.sink")

    def _read_volume(self, sink):
        return self.state

    def _set_volume(self, sink, volume):
        self.calls.append(("volume", round(volume, 2)))
        self.state = VolumeState(volume, self.state.muted)

    def _set_mute(self, sink, muted):
        self.calls.append(("mute", muted))
        self.state = VolumeState(self.state.volume, muted)

    def _run(self, argv, **kwargs):
        self.calls.append(("run", argv[0]))
        if self.user_change:
            self.state = self.user_change
        return mock.Mock(returncode=0, stdout="", stderr="")


class VolumePolicyTest(unittest.TestCase):
    def _play(self, audio):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "a.wav"
            wav.write_bytes(b"x")
            audio.play(wav)

    def test_muted_low_volume_is_raised_then_restored(self):
        audio = FakeVolumeAudio(VolumeState(0.4, True))
        self._play(audio)
        self.assertEqual(
            audio.calls,
            [
                ("mute", False),
                ("volume", 0.7),
                ("run", "pw-play"),
                ("volume", 0.4),
                ("mute", True),
            ],
        )

    def test_manual_volume_change_during_playback_is_not_overwritten(self):
        audio = FakeVolumeAudio(VolumeState(0.4, False), VolumeState(0.9, False))
        self._play(audio)
        self.assertEqual(audio.state, VolumeState(0.9, False))
        self.assertEqual(audio.calls[-1], ("run", "pw-play"))

    def test_volume_already_high_is_untouched(self):
        audio = FakeVolumeAudio(VolumeState(0.85, False))
        self._play(audio)
        self.assertEqual(audio.calls, [("run", "pw-play")])


if __name__ == "__main__":
    unittest.main()
