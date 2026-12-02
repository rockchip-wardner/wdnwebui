#!/usr/bin/env python3
"""回归：拖动进度条后「重开识别」能不能把**上一轮**真的停掉。

⚠️ **这是真机回归，不占 NPU** —— 用假的 session / 假的解码器驱动
``_AsrManager`` 的真实状态机。

用户实测症状（2026-12-02）
==========================

「含音轨的视频」+「实时翻译」⇒ 来回拖动进度条 ⇒ 状态**一直亮着**、
视频不播、不翻译。

根因假设
========

``_AsrManager._cancel`` 是**整个管理器共用一个**的布尔量：

* ``stop()`` 把它置 ``True``；
* ``transcribe_stream()``（每一次新的识别，含拖动后重开）把它**重置成
  ``False``**。

⇒ 于是「停掉旧的那轮、马上开新的一轮」时，**旧的那轮被复活了**：

1. ``stop()`` → ``_cancel = True``；
2. 前端紧接着 ``POST /transcribe`` → 新一轮 → ``_cancel = False``；
3. 旧线程正好**不在 RPC 里**（在解码下一块音频 —— 大文件解码很慢，
   这个窗口很宽）⇒ 它下一轮循环 ``if self._cancel: break`` 读到的是
   ``False`` ⇒ **它不退出**；
4. 旧线程**继续跑**（还占着 ``_ASR_RPC_LOCK``）⇒ 新一轮的线程
   **堵在锁上** ⇒ 新一轮**一条轮次都产不出来**；
5. ⇒ 状态永远停在「识别中」、没有新轮次 ⇒ 没有字幕、没有译文；
   而且旧线程还在啃剩下的音频 ⇒ CPU 被占满 ⇒ 视频取流被拖慢。

⇒ 本脚本要证明的就是第 3~4 步。

跑法::

    .venv/bin/python scripts/verify_asr_seek_restart.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Dict

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
for _p in ("/userdata/wdnwebui/.venv/src/wdnapps-audio-chat/src",):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.core.audio.decode import MediaPcmChunk  # noqa: E402

from wdnapps_audio_chat.cards.qwen3_asr.service import _AsrManager  # noqa: E402

#: 假的解码耗时（秒 / 块）—— 模拟「大文件解码很慢」⇒ 线程大部分时间
#: **不在 RPC 里** ⇒ 正好落在那个窗口里。
DECODE_DELAY = 0.05
#: 假的 RPC 耗时（秒 / 块）。
RPC_DELAY = 0.02
#: 一块音频多少秒。
CHUNK_SEC = 1.0

_PASS = 0
_FAIL = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  ok   {name}")
    else:
        _FAIL += 1
        print(f"  FAIL {name} {extra}")


class FakeSession:
    """假的 RPC session —— 复刻 SDK 的 delta 形状（见 ``backends/asr.py``）。

    ⚠️ **记下每一次 RPC 是哪一次识别发起的** —— 靠 ``asr_stream_id``
    （管理器的格式是 ``file-<请求号>#<段号>``）⇒ 断言才能分辨
    「这些轮次是**新一轮**产的」还是「**僵尸线程**还在产的」。
    """

    def __init__(self) -> None:
        self.stop_calls = 0
        self.calls = 0
        self.lock = threading.Lock()
        self._round = 0
        #: 每次 RPC 归属的请求号 → 调用次数。
        self.by_rid: Dict[int, int] = {}

    @staticmethod
    def _rid_of(stream_id: str) -> int:
        try:
            return int(str(stream_id).split("#")[0].split("-")[-1])
        except Exception:  # noqa: BLE001
            return -1

    async def respond(self, **kwargs) -> str:
        on_delta = kwargs.get("on_delta")
        rid = self._rid_of(kwargs.get("asr_stream_id", ""))
        with self.lock:
            self.calls += 1
            self._round += 1
            n = self._round
            self.by_rid[rid] = self.by_rid.get(rid, 0) + 1
        time.sleep(RPC_DELAY)
        # ⇒ **像 SDK 那样投递一轮 delta**（否则一条轮次都不会有 ⇒
        #    「新的一轮能不能产出轮次」这条断言根本没法测）。
        if on_delta is not None:
            payload = json.dumps({
                "type": "asr_round",
                "round": n,
                "chunk_start_sec": float(n - 1),
                "chunk_samples": 16000,
                "committed": "第%d轮。" % n,
                "unfixed": "第%d轮。" % n,
                "language": "Chinese",
            }, ensure_ascii=False)
            on_delta(payload)
        return "language Chinese\n测试文本。"

    def stop(self) -> None:
        self.stop_calls += 1


def _chunks(n: int):
    """假的解码器 —— 每块之间睡 DECODE_DELAY（模拟慢解码）。"""
    rate, ch, width = 16000, 1, 2
    pcm = b"\x00\x00" * int(rate * CHUNK_SEC)
    for i in range(n):
        time.sleep(DECODE_DELAY)
        yield MediaPcmChunk(
            pcm=pcm, sample_rate=rate, n_channels=ch, sample_width=width,
            origin="container", source_name="fake.mp4", total_sec=n * CHUNK_SEC,
            origin_sec=0.0, media_start_sec=i * CHUNK_SEC,
        )


def main() -> int:
    print("=" * 72)
    print("回归：拖动进度条 ⇒ 重开识别 ⇒ 上一轮有没有被真的停掉")
    print("=" * 72)

    mgr = _AsrManager()
    sess = FakeSession()

    def _fake_select():
        # ⚠️ **要像真的 ``_select_session`` 一样把 ``_session`` 记上** ——
        #    ``stop()`` 就是靠它去打断在飞的 RPC 的。
        mgr._session = sess
        mgr._model_id = "fake-model"
        return ("fake-model", sess)

    mgr._select_session = _fake_select  # type: ignore[method-assign]

    # ---- 第一轮 ---------------------------------------------------- #
    rid1 = mgr.transcribe_stream(lambda: _chunks(400), append=False,
                                 start_sec=0.0, source_info={"kind": "video"})
    print(f"  第一轮 rid={rid1}")
    time.sleep(0.5)
    check("第一轮跑起来了", mgr.snapshot()["busy"])

    # ---- 模拟「拖动进度条」：停 → 立刻重开 ------------------------- #
    # ⚠️ **这里必须复刻前端的顺序**：``POST /stop`` 之后**紧接着**
    #    ``POST /transcribe``（前端只等「后端不忙了」，而 ``stop()``
    #    会**立刻**把状态置成 stopped ⇒ 前端几乎马上就发下一次请求）。
    t_stop = time.time()
    mgr.stop(reason="internal")
    rid2 = mgr.transcribe_stream(lambda: _chunks(400), append=True,
                                 start_sec=120.0, source_info={"kind": "video"})
    print(f"  重开 rid={rid2}（停+重开共花了 {time.time()-t_stop:.2f}s）")

    # ---- 等新一轮**真的接管** ---------------------------------------- #
    # ⚠️ **不能只看「轮次数 > 0」** —— 旧的那一轮（僵尸）也在产轮次 ⇒
    #    那会把「僵尸在跑」误判成「新的一轮在跑」。
    # ⇒ 判据 = **RPC 是哪一次识别发起的**（``asr_stream_id`` 里的请求号）。
    deadline = time.time() + 8.0
    while time.time() < deadline:
        if sess.by_rid.get(rid2, 0) > 0:
            break
        time.sleep(0.1)

    # ---- 再观察一会儿：看「谁还在发 RPC」 ---------------------------- #
    time.sleep(1.5)
    served_a = dict(sess.by_rid)
    rounds_a = len(mgr.rounds())
    time.sleep(1.5)
    served_b = dict(sess.by_rid)
    rounds_b = len(mgr.rounds())

    alive = [t.name for t in threading.enumerate()
             if t.name.startswith("qwen3-asr-stream")]
    snap = mgr.snapshot()
    print(f"  各请求号的 RPC 次数 = {served_b}")
    print(f"  还在跑的 ASR 线程 = {alive}")
    print(f"  快照 = state={snap['state']} busy={snap['busy']} "
          f"rid={snap['current_request_id']} rounds={snap['round_count']}")
    print(f"  fake session 的 respond 次数 = {sess.calls} / stop 次数 = "
          f"{sess.stop_calls}")

    # ---- 断言 ------------------------------------------------------ #
    # ① 旧的那一轮必须真的停掉（不能有第二个线程还活着）。
    check("旧的那一轮真的退出了（只剩一个 ASR 线程）",
          len(alive) <= 1, f"threads={alive}")
    # ② **新的一轮必须真的在跑** —— 判据是「RPC 是哪一次识别发起的」
    #    （靠 ``asr_stream_id`` 里的请求号）⇒ 不能把**僵尸线程**产的
    #    轮次误当成新的一轮的。
    check("重开的那一轮真的在发 RPC（不是僵尸在发）",
          served_b.get(rid2, 0) > 0, f"by_rid={served_b}")
    # ③ 旧的那一轮**不许**再发 RPC（僵尸的特征）—— 看的是**增量**。
    old_growth = served_b.get(rid1, 0) - served_a.get(rid1, 0)
    check("旧的那一轮不再发 RPC（没有僵尸线程）",
          old_growth == 0, f"旧请求又发了 {old_growth} 次 by_rid={served_b}")
    # ④ 轮次要**持续增长**（否则就是「状态一直亮着但什么都没产出」）。
    check("轮次在持续增长（有进展，不是卡住）",
          rounds_b > rounds_a, f"{rounds_a} → {rounds_b}")

    # ---- 收尾：把还活着的线程停掉 ---------------------------------- #
    mgr.stop(reason="user")
    time.sleep(1.0)
    mgr.stop(reason="user")

    print("-" * 72)
    print(f"通过 {_PASS} / 失败 {_FAIL}")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
