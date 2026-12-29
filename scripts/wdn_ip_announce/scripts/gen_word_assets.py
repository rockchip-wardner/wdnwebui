#!/usr/bin/env python3
"""Build dian.wav and nine_dot.wav from natural word context."""

from __future__ import annotations

import argparse
import array
import io
import math
import sys
import wave
from pathlib import Path


def _import_piper():
    try:
        from piper_tts import PiperVoice, SynthesisConfig
    except ImportError:
        from piper import PiperVoice, SynthesisConfig
    return PiperVoice, SynthesisConfig


def synthesize(voice, text: str, scale: float) -> tuple[int, array.array]:
    _, SynthesisConfig = _import_piper()

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_out:
        voice.synthesize_wav(
            text,
            wav_out,
            syn_config=SynthesisConfig(
                length_scale=scale,
                noise_scale=0.667,
                noise_w_scale=0.8,
                normalize_audio=True,
                sentence_silence=0.0,
            ),
        )
    buffer.seek(0)
    with wave.open(buffer, "rb") as wav_in:
        if (
            wav_in.getnchannels() != 1
            or wav_in.getsampwidth() != 2
            or wav_in.getframerate() != 22050
        ):
            raise RuntimeError("需要 22050 Hz 单声道 16 位 WAV")
        rate = wav_in.getframerate()
        samples = array.array("h")
        samples.frombytes(wav_in.readframes(wav_in.getnframes()))
    return rate, samples


def frame_rms(samples: array.array, start: int, length: int) -> float:
    chunk = samples[start : start + length]
    return math.sqrt(sum(x * x for x in chunk) / max(1, len(chunk)))


def active_bounds(samples: array.array, rate: int) -> tuple[int, int]:
    step = max(1, int(rate * 0.01))
    active = [
        index
        for index in range(0, len(samples), step)
        if frame_rms(samples, index, step) > 200
    ]
    if not active:
        raise RuntimeError("合成结果没有有效语音")
    return active[0], min(len(samples), active[-1] + step)


def find_boundary(samples: array.array, rate: int, start: int, end: int) -> int:
    step = max(1, int(rate * 0.01))
    low = start + int(rate * 0.08)
    high = min(end, start + int(rate * 0.35))
    return min(
        range(low, max(low + step, high), step),
        key=lambda pos: frame_rms(samples, pos, step),
    )


def fade(samples: array.array, rate: int) -> array.array:
    result = array.array("h", samples)
    count = min(int(rate * 0.006), len(result) // 4)
    for index in range(count):
        factor = index / count
        result[index] = round(result[index] * factor)
        result[-1 - index] = round(result[-1 - index] * factor)
    return result


def save(path: Path, parts: list[array.array], rate: int, pause: float) -> None:
    gap = array.array("h", [0]) * round(rate * pause)
    pcm = array.array("h", [0]) * int(rate * 0.040)
    for index, part in enumerate(parts):
        if index:
            pcm.extend(gap)
        pcm.extend(part)
    pcm.extend(array.array("h", [0]) * int(rate * 0.060))
    if sys.byteorder != "little":
        pcm.byteswap()
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav_out:
        wav_out.setnchannels(1)
        wav_out.setsampwidth(2)
        wav_out.setframerate(rate)
        wav_out.writeframes(pcm.tobytes())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--model-config", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--pause", type=float, default=0.30)
    args = parser.parse_args()

    PiperVoice, _ = _import_piper()

    voice = PiperVoice.load(
        args.model,
        config_path=args.model_config,
        download_dir=args.model.parent,
    )

    rate, samples = synthesize(voice, "点击。", 1.4)
    start, end = active_bounds(samples, rate)
    boundary = find_boundary(samples, rate, start, end)
    save(args.out_dir / "dian.wav", [fade(samples[start:boundary], rate)], rate, 0)

    rate, samples = synthesize(voice, "九点。", 2.6)
    start, end = active_bounds(samples, rate)
    boundary = find_boundary(samples, rate, start, end)
    save(
        args.out_dir / "nine_dot.wav",
        [
            fade(samples[start:boundary], rate),
            fade(samples[boundary:end], rate),
        ],
        rate,
        args.pause,
    )
    print(f"已生成 {args.out_dir}/dian.wav 和 nine_dot.wav")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
