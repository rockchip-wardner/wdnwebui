#!/usr/bin/env python3
"""HF 传输内核的回归 —— 分页 / 端点切换 / 快速失败 / 元数据降级 / 并发。

背景：2026-12-03 下载 ``wardner/Lite-Avatar`` 卡死，两个独立缺陷叠加 ——
(1) tree API 每页只给 1000 条（``limit`` 再大也回 400）而本仓有 6340 个
文件，老代码只取第一页 ⇒ 顶层 worker manifest 和 ``.rknn`` 权重一个都下不到；
(2) 镜像回源失败时对**部分**文件稳定回 503，老代码只认 4xx ⇒ 报成光秃秃的
「curl rc=22」，且一个文件要重试 12 次（约 5 分钟）才放弃。

本脚本用**本地假端点**复刻这些行为（不联网、不碰真模型）：tree API 分页 +
``Link: rel="next"`` 游标、``resolve`` 相对 redirect、部分文件 503 / 404。

断言：A 分页取全 + 游标 origin 改写；B/C 端点故障切换并播报；D 404 快速失败
（请求 ≤ 2 次）；E 纯元数据降级；F 5xx 可识别；G 大文件先走 + 小文件并发；
H ``resolve-cache`` 直链及其回退；I 端点健康度判据；J SDK 的 ``HF_ENDPOINT``
不影响下载层。

跑法：``.venv/bin/python scripts/verify_hf_transfer.py``
"""
from __future__ import annotations

import collections
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.core.compute import hf_transfer as xfer  # noqa: E402

_FAILED: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> bool:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {label}")
    if not ok:
        if detail:
            print(f"       {detail}")
        _FAILED.append(label)
    return ok


# --------------------------------------------------------------------------- #
# 假的 HF 端点
# --------------------------------------------------------------------------- #
class FakeHF:
    """一个假的 HF 端点（tree 分页 / 相对 redirect / 503 / 404）。"""

    def __init__(self, files: dict[str, int], *, lfs: set[str] | None = None,
                 fail_paths: set[str] | None = None,
                 missing_paths: set[str] | None = None,
                 direct_missing_paths: set[str] | None = None,
                 page_size: int = 2,
                 repo: str = "wardner/Fake") -> None:
        self.files = dict(files)
        self.lfs = set(lfs or ())
        self.fail_paths = set(fail_paths or ())
        self.missing_paths = set(missing_paths or ())
        self.direct_missing_paths = set(direct_missing_paths or ())
        self.page_size = page_size
        self.repo = repo
        self.sha = "testsha"
        self.hits: collections.Counter = collections.Counter()
        self.inflight = 0
        self.max_inflight = 0
        self.order: list[str] = []
        self._server = None
        self._thread = None
        self.port = 0

    # ---- 生命周期 ---- #
    def start(self) -> "FakeHF":
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):  # noqa: D102
                pass

            def _send(self, code: int, body: bytes = b"",
                      headers: dict[str, str] | None = None) -> None:
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD" and body:
                    self.wfile.write(body)

            def _route(self) -> None:
                from urllib.parse import parse_qs, urlsplit
                parts = urlsplit(self.path)
                path = parts.path
                query = parse_qs(parts.query)

                # 记录**同时在飞**的请求数 —— 用来断言小文件确实并发
                fake.inflight += 1
                fake.max_inflight = max(fake.max_inflight, fake.inflight)
                try:
                    self._route_inner(path, query)
                finally:
                    fake.inflight -= 1

            def _route_inner(self, path: str, query: dict) -> None:
                if path.startswith(f"/{fake.repo}/resolve/main/"):
                    fake.order.append(path.rsplit("/", 1)[-1])

                # --- tree API（分页）--- #
                if path == f"/api/models/{fake.repo}/tree/main":
                    fake.hits["tree"] += 1
                    page = int(query.get("cursor", ["1"])[0])
                    names = sorted(fake.files)
                    chunk = names[(page - 1) * fake.page_size: page * fake.page_size]
                    entries = []
                    for name in chunk:
                        entry = {"type": "file", "path": name,
                                 "size": fake.files[name]}
                        if name in fake.lfs:
                            entry["lfs"] = {"size": fake.files[name], "oid": "x"}
                        entries.append(entry)
                    headers = {}
                    if page * fake.page_size < len(names):
                        # ⚠️ 游标 URL 写的是**上游自己的** host（真实情形：
                        #    走代理时 Link 里是 https://huggingface.co/...）
                        #    ⇒ 客户端必须改写成当前端点。
                        headers["Link"] = (
                            f"<https://upstream.invalid/api/models/{fake.repo}"
                            f"/tree/main?recursive=true&limit={fake.page_size}"
                            f"&cursor={page + 1}>; rel=\"next\""
                        )
                    self._send(200, json.dumps(entries).encode(), headers)
                    return

                # --- resolve（相对 redirect，镜像的真实行为）--- #
                prefix = f"/{fake.repo}/resolve/main/"
                if path.startswith(prefix):
                    name = path[len(prefix):]
                    fake.hits[f"resolve:{name}"] += 1
                    if name in fake.missing_paths:
                        self._send(404, b"not found")
                        return
                    if name in fake.fail_paths:
                        self._send(503, b"upstream fetch failed")
                        return
                    # 相对 redirect —— 镜像就是这么给的
                    self._send(307, b"", {
                        "Location": f"/api/resolve-cache/models/{fake.repo}/main/{name}"
                    })
                    return

                # --- 模型信息（取 commit sha，用于拼 resolve-cache 直链）--- #
                if path == f"/api/models/{fake.repo}":
                    fake.hits["info"] += 1
                    self._send(200, json.dumps({"sha": fake.sha}).encode())
                    return

                # --- resolve-cache（真正的内容）--- #
                cache_prefix = f"/api/resolve-cache/models/{fake.repo}/main/"
                direct_prefix = f"/api/resolve-cache/models/{fake.repo}/{fake.sha}/"
                if path.startswith(direct_prefix):
                    name = path[len(direct_prefix):]
                    fake.hits[f"direct:{name}"] += 1
                    fake.order.append(name)
                    if name in fake.direct_missing_paths:
                        # 直链形态不存在（服务端改了路径）⇒ 404，
                        # 客户端应退回标准路径
                        self._send(404, b"no such direct path")
                        return
                    # ⚠️ 直链是同一份内容的别名 ⇒ 失败/缺失语义必须与
                    #    标准路径一致，否则测出来的行为是假的。
                    if name in fake.missing_paths:
                        self._send(404, b"not found")
                        return
                    if name in fake.fail_paths:
                        self._send(503, b"upstream fetch failed")
                        return
                    size = fake.files.get(name, 0)
                    body = bytes([65 + (i % 26) for i in range(size)])
                    self._send(200, body)
                    return
                if path.startswith(cache_prefix):
                    name = path[len(cache_prefix):]
                    fake.hits[f"cache:{name}"] += 1
                    if name in fake.fail_paths:
                        self._send(503, b"upstream fetch failed")
                        return
                    size = fake.files.get(name, 0)
                    body = bytes([65 + (i % 26) for i in range(size)])
                    rng = self.headers.get("Range")
                    if rng and rng.startswith("bytes="):
                        start = int(rng.split("=", 1)[1].split("-", 1)[0] or 0)
                        if start >= size:
                            self._send(416, b"")
                            return
                        body = body[start:]
                        self._send(206, body, {
                            "Content-Range": f"bytes {start}-{size - 1}/{size}"
                        })
                        return
                    self._send(200, body)
                    return

                # --- SHA256SUMS --- #
                if path == f"/{fake.repo}/resolve/main/SHA256SUMS":
                    fake.hits["sha256sums"] += 1
                    self._send(200, b"")
                    return

                self._send(200, b"ok")

            do_GET = _route
            do_HEAD = _route

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        # curl 断开连接时 http.server 会往 stderr 吐一整段 traceback ——
        # 那是**预期**的（我们就是在测连接被掐），别干扰回归输出。
        self._server.handle_error = lambda *_a, **_k: None
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"


# --------------------------------------------------------------------------- #
# 测试
# --------------------------------------------------------------------------- #
def test_pagination(tmp: Path) -> None:
    """A + B：分页取全 + 游标 origin 改写。"""
    files = {f"file_{i:02d}.txt": 8 for i in range(5)}
    files["lite-avatar.json"] = 32   # 模拟「落在第二页的 worker manifest」
    fake = FakeHF(files, page_size=2).start()
    try:
        detail = xfer.repo_tree_detail(fake.repo, endpoint=fake.base)
        check(len(detail) == len(files),
              "A1 分页取到全部文件（跨页不丢）",
              f"期望 {len(files)}，实际 {len(detail)}")
        check("lite-avatar.json" in detail,
              "A2 第二页独有的 worker manifest 在清单里",
              f"实际清单: {sorted(detail)}")
        check(fake.hits["tree"] == 3,
              "A3 翻页次数正确（2 + 2 + 1 → 3 次请求）",
              f"实际 {fake.hits['tree']}")
        # Link 头里的 host 是 upstream.invalid —— 改写后必须仍打到本机
        check(fake.hits["tree"] >= 3,
              "B 游标 URL 的 origin 被改写到当前端点（没跟着 Link 跑偏）")
    finally:
        fake.stop()


def test_failover(tmp: Path) -> None:
    """C：主端点连续 503 ⇒ 切到备用端点。"""
    good_files = {"a.txt": 8, "b.txt": 8}
    bad = FakeHF(good_files, fail_paths={"a.txt", "b.txt"}).start()
    good = FakeHF(good_files).start()
    old_primary, old_fallbacks = xfer.HF_ENDPOINT, xfer.HF_FALLBACK_ENDPOINTS
    try:
        xfer.HF_ENDPOINT = bad.base
        xfer.HF_FALLBACK_ENDPOINTS = (good.base,)
        xfer._ENDPOINT_PROBE_CACHE.clear()

        events = []
        ok, detail = xfer.download_repo(
            "wardner/Fake", tmp / "failover",
            on_event=lambda kind, **f: events.append((kind, f)),
        )
        check(ok, "C1 端点故障时任务仍成功", detail)
        # ⚠️ 503 发生在 **resolve 步**（镜像连重定向都给不出）⇒
        #    计数要算 resolve 的失败，不是 cache 的。
        check(bad.hits["resolve:a.txt"] >= 1,
              "C2 先在坏端点上试过（触发切换）",
              f"坏端点命中: {dict(bad.hits)}")
        check(good.hits["cache:a.txt"] >= 1,
              "C3 切到备用端点后下成功",
              f"好端点命中: {dict(good.hits)}")
        check(any(k == "notice" and "切换到" in str(f.get("text", ""))
                  for k, f in events),
              "C4 切换动作有事件播报（前端能看到）")
    finally:
        xfer.HF_ENDPOINT, xfer.HF_FALLBACK_ENDPOINTS = old_primary, old_fallbacks
        xfer._ENDPOINT_PROBE_CACHE.clear()
        bad.stop()
        good.stop()


def test_404_fail_fast(tmp: Path) -> None:
    """D：404 立刻放弃，不再重试 12 次。"""
    files = {"here.txt": 8}
    fake = FakeHF(files, missing_paths={"here.txt"}).start()
    old_primary, old_fallbacks = xfer.HF_ENDPOINT, xfer.HF_FALLBACK_ENDPOINTS
    try:
        xfer.HF_ENDPOINT = fake.base
        xfer.HF_FALLBACK_ENDPOINTS = ()
        xfer._ENDPOINT_PROBE_CACHE.clear()
        ok, detail = xfer.download_repo("wardner/Fake", tmp / "missing")
        check(not ok, "D1 404 让任务失败（没有静默放过）")
        check(fake.hits["resolve:here.txt"] <= 2,
              "D2 404 不再重试 12 次（快速失败）",
              f"实际请求 {fake.hits['resolve:here.txt']} 次")
    finally:
        xfer.HF_ENDPOINT, xfer.HF_FALLBACK_ENDPOINTS = old_primary, old_fallbacks
        xfer._ENDPOINT_PROBE_CACHE.clear()
        fake.stop()


def test_optional_metadata(tmp: Path) -> None:
    """E：``.gitattributes`` 下不到 ⇒ 任务仍然成功。"""
    files = {".gitattributes": 16, "real.bin": 8}
    fake = FakeHF(files, fail_paths={".gitattributes"}).start()
    old_primary, old_fallbacks = xfer.HF_ENDPOINT, xfer.HF_FALLBACK_ENDPOINTS
    try:
        xfer.HF_ENDPOINT = fake.base
        xfer.HF_FALLBACK_ENDPOINTS = ()
        xfer._ENDPOINT_PROBE_CACHE.clear()
        ok, detail = xfer.download_repo("wardner/Fake", tmp / "optional")
        check(ok, "E1 纯元数据失败不拖垮任务", detail)
        check((tmp / "optional" / "real.bin").exists(),
              "E2 其它文件照常下完")
    finally:
        xfer.HF_ENDPOINT, xfer.HF_FALLBACK_ENDPOINTS = old_primary, old_fallbacks
        xfer._ENDPOINT_PROBE_CACHE.clear()
        fake.stop()


def test_concurrency(tmp: Path) -> None:
    """G：大文件串行先走、小文件并发。"""
    big = "big.rknn"
    files = {big: 5 << 20}          # 5 MiB ⇒ 大文件（> 4 MiB 阈值）
    for i in range(12):
        files[f"small_{i:02d}.jpg"] = 16
    fake = FakeHF(files).start()
    old_primary, old_fallbacks = xfer.HF_ENDPOINT, xfer.HF_FALLBACK_ENDPOINTS
    try:
        xfer.HF_ENDPOINT = fake.base
        xfer.HF_FALLBACK_ENDPOINTS = ()
        xfer._ENDPOINT_PROBE_CACHE.clear()
        ok, detail = xfer.download_repo("wardner/Fake", tmp / "conc")
        check(ok, "G1 大小混合的仓能下完", detail)
        check(fake.max_inflight > 1,
              "G2 小文件确实并发（实测 16 倍提速的关键）",
              f"最大同时在飞请求数 = {fake.max_inflight}")
        # ⚠️ 顺序里第一个是 ``SHA256SUMS`` —— 它在下载循环**之前**就被
        #    抓走了（用来做摘要校验），不算「权重没优先」。
        small_first = next((i for i, n in enumerate(fake.order)
                            if n.startswith("small_")), None)
        big_at = fake.order.index(big) if big in fake.order else -1
        check(big_at >= 0 and (small_first is None or big_at < small_first),
              "G3 大文件先走（权重优先，吃满带宽）",
              f"请求顺序前 3: {fake.order[:3]}")
    finally:
        xfer.HF_ENDPOINT, xfer.HF_FALLBACK_ENDPOINTS = old_primary, old_fallbacks
        xfer._ENDPOINT_PROBE_CACHE.clear()
        fake.stop()


def test_direct_resolve_cache(tmp: Path) -> None:
    """H：``resolve-cache`` 直链 —— 省一次 307；形态失效时自动回退。"""
    files = {"a.txt": 8, "b.txt": 8}
    fake = FakeHF(files, direct_missing_paths={"b.txt"}).start()
    old_primary, old_fallbacks = xfer.HF_ENDPOINT, xfer.HF_FALLBACK_ENDPOINTS
    try:
        xfer.HF_ENDPOINT = fake.base
        xfer.HF_FALLBACK_ENDPOINTS = ()
        xfer._ENDPOINT_PROBE_CACHE.clear()
        ok, detail = xfer.download_repo("wardner/Fake", tmp / "direct")
        check(ok, "H1 直链形态失效的文件能回退到标准路径并下成功", detail)
        check(fake.hits["direct:a.txt"] >= 1,
              "H2 正常文件走 resolve-cache 直链（省一次 307）",
              f"命中: {dict(fake.hits)}")
        check(fake.hits["direct:b.txt"] >= 1 and fake.hits["cache:b.txt"] >= 1,
              "H3 直链 404 后退回标准路径（不误判成「远端没有」）",
              f"命中: {dict(fake.hits)}")
        check((tmp / "direct" / "b.txt").exists(),
              "H4 回退后文件确实落地")
    finally:
        xfer.HF_ENDPOINT, xfer.HF_FALLBACK_ENDPOINTS = old_primary, old_fallbacks
        xfer._ENDPOINT_PROBE_CACHE.clear()
        fake.stop()


def test_endpoint_health() -> None:
    """I：端点健康度判据。"""
    h = xfer._EndpointHealth()
    # ① 偶发抖动（3 次失败 / 20 次尝试）⇒ **不算不健康**
    for i in range(20):
        h.record(ok=(i % 7 != 0), seconds=1.2)
    check(h.reason() == "",
          "I1 偶发失败不会被误判成「端点坏了」（否则好端点被踢去慢端点）",
          f"reason={h.reason()!r}")
    # ② 持续失败（8/10）⇒ 不健康
    h2 = xfer._EndpointHealth()
    for i in range(10):
        h2.record(ok=(i < 2), seconds=1.2)
    check("失败" in h2.reason(),
          "I2 持续失败会被判为不健康", f"reason={h2.reason()!r}")
    # ③ 慢但成功 ⇒ 不健康（镜像 6~22 s vs 代理 1.2 s）
    h3 = xfer._EndpointHealth()
    for _ in range(20):
        h3.record(ok=True, seconds=14.0)
    check("中位耗时" in h3.reason(),
          "I3 慢端点（成功但很慢）会被判为不健康",
          f"reason={h3.reason()!r}")
    # ④ 健康的快端点
    h4 = xfer._EndpointHealth()
    for _ in range(20):
        h4.record(ok=True, seconds=1.2)
    check(h4.reason() == "",
          "I4 快且稳的端点保持健康", f"reason={h4.reason()!r}")
    # ⑤ 没测过的端点 = 「未知但可接受」，**不能**判成「完美」
    h5 = xfer._EndpointHealth()
    check(h5.reason() == "",
          "I5 没采样的端点是「可接受」而非「最优」",
          f"reason={h5.reason()!r}")
    check(h5.median_seconds() == xfer.HEALTH_MAX_MEDIAN_SECONDS,
          "I6 没采样时耗时按「刚好及格」算（否则会抢走主端点的位置）",
          f"median={h5.median_seconds()}")
    # ⑦ 样本太少时**不能**用耗时判据（服务重启那一下的瞬时抖动会带偏）
    h7 = xfer._EndpointHealth()
    for _ in range(5):
        h7.record(ok=True, seconds=20.0)
    check(h7.reason() == "",
          "I7 样本不足时「慢」不判为不健康（瞬时抖动不该踢掉好端点）",
          f"reason={h7.reason()!r}")
    for _ in range(15):
        h7.record(ok=True, seconds=20.0)
    check("中位耗时" in h7.reason(),
          "I8 样本够了以后「慢」会被判为不健康",
          f"reason={h7.reason()!r}")


def test_sdk_does_not_hijack_endpoint() -> None:
    """J：wdnai SDK 的 ``HF_ENDPOINT`` 副作用**不能**影响下载层 —— 它 import
    时会 ``setdefault`` 成镜像，照着它走代理这条直连通道就形同虚设。"""
    import importlib
    import os

    saved = os.environ.get("HF_ENDPOINT")
    os.environ["HF_ENDPOINT"] = "https://hf-mirror.com/"
    try:
        mod = importlib.reload(importlib.import_module(
            "app.core.compute.hf_transfer"))
        check(mod.HF_ENDPOINT == xfer.LOCAL_SNI_ENDPOINT,
              "J1 SDK 设置的 HF_ENDPOINT 不影响下载层的主端点",
              f"HF_ENDPOINT={mod.HF_ENDPOINT}")
        check(xfer.MIRROR_ENDPOINT in mod.HF_FALLBACK_ENDPOINTS,
              "J2 镜像仍然在端点列表里（作为备用）",
              f"fallbacks={mod.HF_FALLBACK_ENDPOINTS}")
    finally:
        if saved is None:
            os.environ.pop("HF_ENDPOINT", None)
        else:
            os.environ["HF_ENDPOINT"] = saved
        importlib.reload(importlib.import_module(
            "app.core.compute.hf_transfer"))


def test_status_parsing() -> None:
    """F：5xx 必须能认出来。"""
    check(xfer._http_status_of(
        "curl: (22) The requested URL returned error: 503") == 503,
        "F1 503 能被认出来（老代码只认 4xx ⇒ 报成光秃秃的 rc=22）")
    check(xfer._http_status_of(
        "curl: (22) The requested URL returned error: 404") == 404,
        "F2 404 能被认出来")
    check(xfer._http_status_of("curl: (7) Failed to connect") is None,
          "F3 连接层错误不误报状态码")
    check(404 in xfer.PERMANENT_STATUS and 410 in xfer.PERMANENT_STATUS,
          "F4 404/410 被列为「永久失败」")
    check(".gitattributes" in xfer.OPTIONAL_FILES,
          "F5 .gitattributes 被列为纯元数据（可降级）")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="verify-hf-transfer-"))
    try:
        test_pagination(tmp)
        test_failover(tmp)
        test_404_fail_fast(tmp)
        test_optional_metadata(tmp)
        test_concurrency(tmp)
        test_direct_resolve_cache(tmp)
        test_endpoint_health()
        test_sdk_does_not_hijack_endpoint()
        test_status_parsing()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if _FAILED:
        print(f"FAILED: {len(_FAILED)}")
        for label in _FAILED:
            print(f"  - {label}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
