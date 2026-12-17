"""Build speech segments and synthesize announcements with local Piper TTS."""

from __future__ import annotations

import ipaddress
import json
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path

from .engine import Announcement
from .network import WIRED, WIRELESS


class SpeechError(RuntimeError):
    pass


_DIGITS = ("零", "幺", "二", "三", "四", "五", "六", "七", "八", "九")


def _spoken_octets(ip: str) -> list[str]:
    addr = ipaddress.IPv4Address(ip)
    return [
        "".join(_DIGITS[int(ch)] for ch in part)
        for part in str(addr).split(".")
    ]


def _ordinal(value: int) -> str:
    digits = "零一二三四五六七八九"
    if value < 10:
        return digits[value]
    if value == 10:
        return "十"
    if value < 20:
        return "十" + digits[value - 10]
    if value < 100:
        tens, ones = divmod(value, 10)
        return digits[tens] + "十" + (digits[ones] if ones else "")
    return str(value)


@dataclass(frozen=True)
class TtsSegment:
    text: str
    length_scale: float
    asset_path: str | None = None


def build_tts_segments(
    announcement: Announcement,
    *,
    base_length_scale: float = 1.0,
    nine_slowdown: float = 2.0,
    nine_dot_asset: str | None = None,
    dian_asset: str | None = None,
) -> tuple[TtsSegment, ...]:
    """Split address tokens; merge standalone 九+点 into the natural asset."""
    if announcement.prompt:
        return (
            TtsSegment("未获取到网络地址。", base_length_scale),
            TtsSegment("请检查网络配置。", base_length_scale),
        )
    segments: list[TtsSegment] = []
    for item in announcement.items:
        label = "有线" if item.kind == WIRED else "无线"
        prefix = (
            f"第{_ordinal(item.ordinal)}张{label}网络地址是"
            if item.total > 1
            else f"{label}网络地址是"
        )
        octets = _spoken_octets(item.ip)
        tokens = [f"{prefix}{octets[0]}"]
        for octet in octets[1:]:
            tokens.extend(("点", octet))

        index = 0
        while index < len(tokens):
            token = tokens[index]
            if (
                token == "九"
                and index + 1 < len(tokens)
                and tokens[index + 1] == "点"
                and nine_dot_asset
            ):
                segments.append(
                    TtsSegment("九点。", base_length_scale, nine_dot_asset)
                )
                index += 2
                continue
            if token == "点":
                segments.append(TtsSegment("点。", base_length_scale, dian_asset))
            else:
                scale = (
                    base_length_scale * nine_slowdown
                    if token == "九"
                    else base_length_scale
                )
                segments.append(TtsSegment(f"{token}。", scale))
            index += 1
    return tuple(segments)


class PiperTtsSpeech:
    """Synthesize each segment locally and join with fixed PCM silence."""

    def __init__(
        self,
        *,
        tts_bin: str,
        model: str,
        model_config: str,
        length_scale: float = 1.0,
        timeout_seconds: float = 30.0,
        sentence_pause_seconds: float = 0.30,
        nine_slowdown: float = 2.0,
        nine_dot_asset: str | None = None,
        dian_asset: str | None = None,
    ) -> None:
        self.tts_bin = tts_bin
        self.python = Path(tts_bin).with_name("python")
        self.model = model
        self.model_config = model_config
        self.length_scale = length_scale
        self.timeout_seconds = timeout_seconds
        self.sentence_pause_seconds = sentence_pause_seconds
        self.nine_slowdown = nine_slowdown
        self.nine_dot_asset = nine_dot_asset
        self.dian_asset = dian_asset

    def write_wav(self, announcement: Announcement, path: Path) -> None:
        worker = Path(__file__).with_name("tts_worker.py")
        required = [
            ("合成环境", self.tts_bin),
            ("合成环境", self.python),
            ("语音模型", self.model),
            ("模型配置", self.model_config),
            ("合成辅助程序", worker),
        ]
        if self.nine_dot_asset:
            required.append(("九点语音素材", self.nine_dot_asset))
        if self.dian_asset:
            required.append(("点字语音素材", self.dian_asset))
        for label, filename in required:
            if not Path(filename).is_file():
                raise SpeechError(f"{label}不存在: {filename}")

        segments = build_tts_segments(
            announcement,
            base_length_scale=self.length_scale,
            nine_slowdown=self.nine_slowdown,
            nine_dot_asset=self.nine_dot_asset,
            dian_asset=self.dian_asset,
        )
        out = Path(path)
        try:
            out.unlink(missing_ok=True)
        except OSError as exc:
            raise SpeechError(f"无法清理临时音频 {out}: {exc}") from exc

        payload = {
            "model": self.model,
            "model_config": self.model_config,
            "out": str(out),
            "pause_seconds": self.sentence_pause_seconds,
            "segments": [
                {
                    "text": segment.text,
                    "length_scale": segment.length_scale,
                    "asset_path": segment.asset_path,
                }
                for segment in segments
            ],
        }
        try:
            proc = subprocess.run(
                [str(self.python), str(worker)],
                input=json.dumps(payload, ensure_ascii=False),
                text=True,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise SpeechError("分段语音合成超时") from exc
        except OSError as exc:
            raise SpeechError(f"无法启动语音合成: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise SpeechError(f"分段语音合成失败: {detail or proc.returncode}")
        try:
            with wave.open(str(out), "rb") as wav:
                if wav.getnchannels() != 1 or wav.getnframes() <= 0:
                    raise SpeechError("语音合成输出为空或声道数异常")
        except (OSError, wave.Error) as exc:
            raise SpeechError(f"语音合成没有产出有效 WAV: {exc}") from exc
