#!/usr/bin/env python3
# coding=utf-8
"""造「配音导出逐行对齐」回归用的**短**中文对谈素材。

为什么要单独造一份
==================

配音导出是一条**重链路**（识别 → 逐行翻译 → TTS → 烧字幕 → 重封装）⇒
拿 145 秒的素材跑一次要好几分钟 ⇒ 回归迭代太慢。

⇒ 这里从 ``asr_zh_seek_test.mp4``（145 秒真实中文对谈）里截前
**40 秒**，重新编成一份小文件（同样的音轨内容 + 同样的画面）。

⚠️ **必须是真对谈** —— 之前踩过的坑：截到的是**风声段** ⇒ 模型 40 轮
只转出「有风。」三个字 ⇒ 字幕类回归全红。

产物
====

``/userdata/assets/uploads/asr_zh_line_align_test.mp4``（约 40 秒）

跑法
====

.. code-block:: text

    <wdnwebui>/.venv/bin/python scripts/make_asr_line_align_clip.py
"""
from __future__ import annotations

import argparse
import sys
from fractions import Fraction
from pathlib import Path

_SRC = Path("/userdata/assets/uploads/asr_zh_seek_test.mp4")
_DST = Path("/userdata/assets/uploads/asr_zh_line_align_test.mp4")
_SECONDS = 40.0


def build(src: Path, dst: Path, seconds: float = _SECONDS) -> int:
    """截前 ``seconds`` 秒 ⇒ 重新编码成一个同规格的小 mp4。"""
    import av  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    dst.parent.mkdir(parents=True, exist_ok=True)
    inp = av.open(str(src))
    try:
        vs = inp.streams.video[0]
        as_ = inp.streams.audio[0]
        rate = int(as_.rate or 16000)
        width = int(vs.codec_context.width or 320)
        height = int(vs.codec_context.height or 240)
        # ⚠️ ``rate`` 必须是 ``Fraction``（PyAV 不吃 float）。
        fps = vs.average_rate or Fraction(1, 1)

        out = av.open(str(dst), mode="w")
        vstream = out.add_stream("libx264", rate=fps)
        vstream.width = width
        vstream.height = height
        vstream.pix_fmt = "yuv420p"
        vstream.options = {"crf": "28", "preset": "veryfast"}
        vstream.time_base = vs.time_base
        astream = out.add_stream("aac", rate=rate)
        astream.layout = "mono"

        # ---- 音频：解出来直接重编（源就是 16 kHz 单声道） ---------- #
        resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)
        samples = []
        total = 0
        limit = int(rate * seconds)
        for frame in inp.decode(audio=0):
            for item in resampler.resample(frame):
                arr = item.to_ndarray().reshape(-1)
                samples.append(arr)
                total += arr.shape[0]
                if total >= limit:
                    break
            if total >= limit:
                break
        pcm = np.concatenate(samples)[:limit].astype("<i2")

        af = av.AudioFrame.from_ndarray(pcm.reshape(1, -1), format="s16",
                                       layout="mono")
        af.sample_rate = rate
        af.pts = 0
        for pkt in astream.encode(af):
            out.mux(pkt)
        for pkt in astream.encode(None):
            out.mux(pkt)

        # ---- 画面：原样重编（保持与音轨同步） ------------------------ #
        inp.seek(0)
        for frame in inp.decode(video=0):
            t = float(frame.pts * frame.time_base) if frame.pts is not None else 0
            if t >= seconds:
                break
            frame.pts = int(t / frame.time_base)
            frame.time_base = vs.time_base
            for pkt in vstream.encode(frame):
                out.mux(pkt)
        for pkt in vstream.encode(None):
            out.mux(pkt)
        out.close()
    finally:
        inp.close()
    return dst.stat().st_size


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(_SRC))
    ap.add_argument("--dst", default=str(_DST))
    ap.add_argument("--seconds", type=float, default=_SECONDS)
    args = ap.parse_args(argv)
    src = Path(args.src)
    if not src.is_file():
        print("找不到源素材: {}".format(src), file=sys.stderr)
        return 1
    size = build(src, Path(args.dst), args.seconds)
    print("wrote {} ({} bytes, {:.0f}s)".format(args.dst, size, args.seconds))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
