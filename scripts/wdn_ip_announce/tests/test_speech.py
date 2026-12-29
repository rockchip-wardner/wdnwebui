import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wdn_ip_announce.engine import Announcement, SpeechItem
from wdn_ip_announce.speech import (
    PiperTtsSpeech,
    SpeechError,
    build_tts_segments,
)
from wdn_ip_announce.tts_worker import _configure_offline_hf_cache


def texts(segments):
    return [segment.text for segment in segments]


class TtsTextTest(unittest.TestCase):
    def test_dot_is_separate_sentence(self):
        announcement = Announcement(
            (SpeechItem("wired", "enP2p33s0", "172.16.9.117", 1, 1),),
            False,
            "test",
        )
        self.assertEqual(
            texts(build_tts_segments(announcement)),
            [
                "有线网络地址是幺七二。",
                "点。",
                "幺六。",
                "点。",
                "九。",
                "点。",
                "幺幺七。",
            ],
        )

    def test_nine_dot_uses_natural_asset(self):
        asset = "/opt/wdn-ip-announce-tts/assets/nine_dot.wav"
        dian = "/opt/wdn-ip-announce-tts/assets/dian.wav"
        announcement = Announcement(
            (SpeechItem("wired", "enP2p33s0", "172.16.9.117", 1, 1),),
            False,
            "test",
        )
        segments = build_tts_segments(
            announcement,
            nine_dot_asset=asset,
            dian_asset=dian,
        )
        self.assertEqual(
            [(s.text, s.asset_path) for s in segments],
            [
                ("有线网络地址是幺七二。", None),
                ("点。", dian),
                ("幺六。", None),
                ("点。", dian),
                ("九点。", asset),
                ("幺幺七。", None),
            ],
        )

    def test_multiple_interfaces_and_ordinals(self):
        announcement = Announcement(
            (
                SpeechItem("wired", "eth0", "10.0.0.2", 1, 2),
                SpeechItem("wired", "eth1", "10.0.0.3", 2, 2),
                SpeechItem("wireless", "wlan0", "192.168.1.25", 1, 1),
            ),
            False,
            "test",
        )
        self.assertEqual(
            "".join(texts(build_tts_segments(announcement))),
            "第一张有线网络地址是幺零。点。零。点。零。点。二。"
            "第二张有线网络地址是幺零。点。零。点。零。点。三。"
            "无线网络地址是幺九二。点。幺六八。点。幺。点。二五。",
        )

    def test_prompt_and_missing_runtime(self):
        self.assertEqual(
            texts(build_tts_segments(Announcement((), True, "test"))),
            ["未获取到网络地址。", "请检查网络配置。"],
        )
        tts = PiperTtsSpeech(
            tts_bin="/nonexistent/piper",
            model="/nonexistent/model.onnx",
            model_config="/nonexistent/model.json",
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SpeechError):
                tts.write_wav(Announcement((), True, "test"), Path(tmp) / "x.wav")

    def test_worker_configures_shared_offline_hf_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = root / "models" / "zh_CN-huayan-medium.onnx"
            hf_cache = root / "hf-cache"
            model.parent.mkdir(parents=True)
            hf_cache.mkdir()
            with mock.patch.dict(os.environ, {}, clear=True):
                _configure_offline_hf_cache(model)
                self.assertEqual(os.environ.get("HF_HOME"), str(hf_cache))
                self.assertEqual(os.environ.get("HF_HUB_OFFLINE"), "1")
                self.assertEqual(os.environ.get("TRANSFORMERS_OFFLINE"), "1")


if __name__ == "__main__":
    unittest.main()
