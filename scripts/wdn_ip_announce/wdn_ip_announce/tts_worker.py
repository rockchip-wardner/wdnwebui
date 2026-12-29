#!/usr/bin/env python3
"""Synthesize segments with Piper and join them with fixed PCM silence."""

from __future__ import annotations

import array
import io
import json
import math
import os
import sys
import wave
from pathlib import Path


def _import_piper():
    try:
        from piper_tts import PiperVoice, SynthesisConfig
    except ImportError:
        from piper import PiperVoice, SynthesisConfig
    return PiperVoice, SynthesisConfig


def _configure_offline_hf_cache(model_path: Path) -> None:
    """Point transformers at the shared read-only cache inside the TTS root."""
    hf_cache = model_path.parent.parent / "hf-cache"
    if hf_cache.is_dir():
        os.environ.setdefault("HF_HOME", str(hf_cache))
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")


def read_wav(source) -> tuple[tuple[int, int, int], bytes]:
    with wave.open(source, "rb") as wav:
        header = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
        return header, wav.readframes(wav.getnframes())


def trim_silence(frames: bytes, channels: int, sample_width: int, rate: int) -> bytes:
    if sample_width != 2 or not frames:
        return frames
    samples = array.array("h")
    samples.frombytes(frames)
    if sys.byteorder != "little":
        samples.byteswap()
    total = len(samples) // channels
    step = max(1, int(rate * 0.01))

    def rms(start_frame: int) -> float:
        start = start_frame * channels
        end = min(len(samples), start + step * channels)
        chunk = samples[start:end]
        return math.sqrt(sum(x * x for x in chunk) / max(1, len(chunk)))

    first = 0
    while first < total and rms(first) < 150:
        first += step
    last = total
    while last > first:
        start = max(first, last - step)
        if rms(start) >= 150:
            break
        last = start
    if last <= first:
        return frames
    trimmed = samples[first * channels : last * channels]
    fade = min(int(rate * 0.005) * channels, max(1, len(trimmed) // 4))
    for index in range(fade):
        factor = index / fade
        trimmed[index] = round(trimmed[index] * factor)
        trimmed[-1 - index] = round(trimmed[-1 - index] * factor)
    if sys.byteorder != "little":
        trimmed.byteswap()
    return trimmed.tobytes()


def main() -> int:
    request = json.load(sys.stdin)
    segments = request["segments"]
    if not segments:
        raise RuntimeError("没有待合成片段")
    out_path = Path(request["out"])
    pause_seconds = float(request.get("pause_seconds", 0.30))
    if pause_seconds < 0:
        raise RuntimeError("pause_seconds 不能为负")

    model_path = Path(request["model"])
    config_path = Path(request["model_config"])
    _configure_offline_hf_cache(model_path)
    PiperVoice, SynthesisConfig = _import_piper()
    voice = PiperVoice.load(
        model_path,
        config_path=config_path,
        download_dir=model_path.parent,
    )

    header: tuple[int, int, int] | None = None
    chunks: list[bytes] = []
    for segment in segments:
        asset_path = segment.get("asset_path")
        if asset_path:
            current, frames = read_wav(str(asset_path))
        else:
            buffer = io.BytesIO()
            config = SynthesisConfig(
                length_scale=float(segment["length_scale"]),
                noise_scale=float(request.get("noise_scale", 0.667)),
                noise_w_scale=float(request.get("noise_w_scale", 0.8)),
                normalize_audio=True,
                sentence_silence=0.0,
            )
            with wave.open(buffer, "wb") as wav_out:
                voice.synthesize_wav(segment["text"], wav_out, syn_config=config)
            buffer.seek(0)
            current, frames = read_wav(buffer)
        if not frames:
            raise RuntimeError("片段合成结果为空")
        if header is None:
            header = current
        elif current != header:
            raise RuntimeError("片段之间的 WAV 格式不一致")
        chunks.append(
            trim_silence(frames, current[0], current[1], current[2])
        )

    assert header is not None
    channels, sample_width, rate = header
    silence = b"\x00" * (
        round(rate * pause_seconds) * channels * sample_width
    )
    pcm = silence.join(chunks)
    with wave.open(str(out_path), "wb") as wav_out:
        wav_out.setnchannels(channels)
        wav_out.setsampwidth(sample_width)
        wav_out.setframerate(rate)
        wav_out.writeframes(pcm)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
