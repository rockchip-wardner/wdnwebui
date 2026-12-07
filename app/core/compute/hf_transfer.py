"""HuggingFace 传输内核 —— **curl 优先、可续传、能自愈**。

为什么不用 ``hf download``
--------------------------
本板上实测（同一文件、同一镜像、只切传输路径）：

* ``hf download`` 默认走 ``hf_xet``（Rust 扩展）：**突发式**（19~52 MB/s
  突刺）但**夹 40s 级停顿**，曾观测到 5 分钟零增长 —— 客户端只能干等。
  ⚠️ **不是体积门槛**：2.27 GiB 的文件也照样一次下成功。
* ``hf download`` + ``HF_HUB_DISABLE_XET=1``：退化成单流 HTTP，平稳但
  没有续传/看门狗，卡死就卡死。
* **curl**：平稳、可 Range 续传、``--speed-limit/--speed-time`` 能识别
  卡死的连接并中止重来。

所以**大批量下载一律走 curl**。另外两条实测结论直接写进本模块的默认行为：

1. **大文件的并发不放大带宽** —— 4 条并发 Range 聚合 6.19 MB/s，和单流峰值
   （8.08 MB/s）同量级。故**大文件只做单流串行**。
   ⚠️ 只对大文件成立（那是**带宽**瓶颈）；**小文件是延迟瓶颈**（每个文件
   1~2.5 s 几乎全是等网络），8 路并发实测 7 倍提速
   ⇒ 本模块按**大小**分流：≤ 4 MiB 走并发池（8 路），> 4 MiB 串行。
2. **速率不由客户端决定** —— 同一条命令重复测量拿到过 1.95 和 8.08 MB/s
   两种全程均值（边缘节点 / 镜像限速状态）。所以本模块**不承诺速率**，
   只保证"不卡死 + 可续传"。

本模块是**纯传输层**：不认识"模型"，只认识"仓库 + 文件 + 字节"。
模型语义（暂存目录、原子改名、进度语义）都在
:mod:`app.core.compute.model_download`。

**多端点**：主端点是本机 SNI 绕行代理（``http://127.0.0.1:8787`` → 真正的
huggingface.co），备用端点是镜像 ``https://hf-mirror.com``。镜像是共享资源，
回源失败时会对部分文件稳定回 503 ⇒ 端点不可接受时自动换路。详见
``docs/HF_SNI_PROXY.md`` §7。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

LOG = logging.getLogger(__name__)

#: 本机 SNI 绕行代理（第一方直连真正的 huggingface.co）。
LOCAL_SNI_ENDPOINT = "http://127.0.0.1:8787"

#: 第三方镜像（hf-mirror 国内可达，但**共享**、会抽风）。
MIRROR_ENDPOINT = "https://hf-mirror.com"

#: 端点优先级 —— **前面的先用**。默认「本机代理 → 镜像」：2026-12-03 在
#: 同一个 6340 文件的仓上实测，代理 1.0~1.5 s/文件且 100% 成功，镜像
#: 6~22 s/文件且对部分文件稳定 503 —— 代理既更快也更稳。
DEFAULT_ENDPOINT_ORDER = (LOCAL_SNI_ENDPOINT, MIRROR_ENDPOINT)

#: 下载层**自己的**端点旋钮（逗号分隔，前面的先用）。
#:
#: ⚠️ **故意不读 ``HF_ENDPOINT``** —— 那是 SDK 的旋钮：wdnai import 时会
#: ``os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com/")``
#: ⇒ 照着它走镜像永远是主端点，代理这条第一方直连通道形同虚设
#: （2026-12-03 实测：全程打在镜像上，1.4 文件/s vs 代理 8~12 文件/s）。
WDNAI_DOWNLOAD_ENDPOINTS: Tuple[str, ...] = tuple(
    ep.strip().rstrip("/")
    for ep in os.environ.get(
        "WDNAI_DOWNLOAD_ENDPOINTS", ",".join(DEFAULT_ENDPOINT_ORDER)).split(",")
    if ep.strip()
) or DEFAULT_ENDPOINT_ORDER

#: 生效的主端点（保留旧名字 —— ``model_download`` 等外部有引用）。
HF_ENDPOINT = WDNAI_DOWNLOAD_ENDPOINTS[0]
#: 备用端点 —— 主端点不可接受时自动切过去。
HF_FALLBACK_ENDPOINTS: Tuple[str, ...] = WDNAI_DOWNLOAD_ENDPOINTS[1:]

#: 端点健康度的采样窗口（只记小文件的取回结果）。
HEALTH_WINDOW = 16

#: 窗口内**中位耗时**超过这个秒数 ⇒ 端点慢得没法用，换路。
#: （镜像小文件实测 6~22 s，代理 1.0~1.5 s。）
HEALTH_MAX_MEDIAN_SECONDS = 8.0

#: 判「端点坏了」的三个门槛：**至少 10 次尝试、至少 5 次失败、失败占比
#: ≥ 2/3**。缺一不可 —— 只看失败次数会被偶发抖动误判（实测把好端点踢去
#: 慢 10 倍的镜像），只看失败率则样本太少时结论不稳。
HEALTH_MIN_FAILURES = 5
HEALTH_MIN_ATTEMPTS = 10
HEALTH_MIN_FAILURE_NUM = 2
HEALTH_MIN_FAILURE_DEN = 3

#: tree API 的分页上限（防跑飞）。6340 个文件 ⇒ 7 页。
MAX_TREE_PAGES = 200

#: **纯元数据**文件（无 sha256 摘要、不参与模型运行）—— 下不到只记警告，
#: 不让整个任务失败（镜像对 ``.gitattributes`` 稳定 503，实测）。
OPTIONAL_FILES = frozenset({".gitattributes", "README.md", "SHA256SUMS"})

#: **永久性** HTTP 状态 —— 重试没有意义，立刻放弃该文件。
PERMANENT_STATUS = frozenset({404, 410})

#: 小文件 / 大文件的分界（字节）—— 依据是**瓶颈类型**：大文件吃带宽
#: （并发不增带宽）⇒ 串行；小文件吃往返延迟 ⇒ 走并发池。
SMALL_FILE_THRESHOLD = 4 << 20

#: 小文件并发数。实测经代理：1 → 0.34、8 → 7.37、16 → 12.55 文件/s。
#: 取 **8**：再往上收益趋平，而真 Hub 会开始回 429 ⇒ 留一半余量。
SMALL_FILE_WORKERS = 8

#: 429 退避时长（**本机代理**专用）：代理直连真 Hub，限流窗口比镜像的
#: 「5 分钟 10000 次」短得多，等 60 s 纯属浪费（实测 45 次 429 拖成几十分钟）。
LOCAL_QUOTA_WAIT_SECONDS = 10

USER_AGENT = "wdnwebui-hf-transfer/1.0"

#: 读盘分块（算 sha256 用）
CHUNK = 4 << 20

#: 速度看门狗 —— 低于 ``SPEED_FLOOR`` 字节/秒且持续 ``SPEED_TIME`` 秒，
#: curl 自己中止（rc=28），由上层重新解析签名 URL 后重连。
SPEED_FLOOR = 100_000
SPEED_TIME = 60

#: 单次 curl 的最长存活时间（兜底，防 --max-time 之外的怪状态）
MAX_TIME = 3600

#: 429 = 镜像配额打爆（5 分钟 10000 次 API 请求）。**不是失败**，要退避。
HTTP_TOO_MANY_REQUESTS = 429


# --------------------------------------------------------------------------- #
# HTTP 小工具
# --------------------------------------------------------------------------- #
def http_get(url: str, timeout: int = 60, method: str = "GET") -> bytes:
    """请求一次并返回响应体（失败抛异常）。"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT},
                                 method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_get_with_headers(url: str, timeout: int = 60) -> Tuple[bytes, Dict[str, str]]:
    """GET 一次并返回 ``(响应体, 响应头)`` —— 分页要读 ``Link`` 头。"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), {k: v for k, v in resp.headers.items()}


def http_get_retry(url: str, *, timeout: int = 60, quota_retries: int = 3,
                   quota_wait: int = 60,
                   on_quota_wait=None) -> bytes:
    """GET + **429 退避重试**。

    镜像的配额是「5 分钟 10000 次请求」—— 一次大文件下载就足以打爆一个
    窗口（实测），所以 429 必须当「等一等」而不是「失败」。
    """
    last: Optional[Exception] = None
    for attempt in range(quota_retries + 1):
        try:
            return http_get(url, timeout=timeout)
        except urllib.error.HTTPError as exc:
            last = exc
            if getattr(exc, "code", None) != HTTP_TOO_MANY_REQUESTS:
                raise
            if on_quota_wait is not None:
                try:
                    on_quota_wait(quota_wait, attempt + 1)
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(quota_wait)
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt >= quota_retries:
                raise
            time.sleep(5)
    raise last if last else RuntimeError("http_get_retry 失败")


def http_get_with_headers_retry(
        url: str, *, timeout: int = 60, quota_retries: int = 3,
        quota_wait: int = 60, on_quota_wait=None) -> Tuple[bytes, Dict[str, str]]:
    """同 :func:`http_get_retry`，但**同时**返回响应头（分页要用）。"""
    last: Optional[Exception] = None
    for attempt in range(quota_retries + 1):
        try:
            return http_get_with_headers(url, timeout=timeout)
        except urllib.error.HTTPError as exc:
            last = exc
            if getattr(exc, "code", None) != HTTP_TOO_MANY_REQUESTS:
                raise
            if on_quota_wait is not None:
                try:
                    on_quota_wait(quota_wait, attempt + 1)
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(quota_wait)
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt >= quota_retries:
                raise
            time.sleep(5)
    raise last if last else RuntimeError("http_get_with_headers_retry 失败")


# --------------------------------------------------------------------------- #
# 端点（主 + 备用）
# --------------------------------------------------------------------------- #
#: 端点探活结果缓存（``{端点: (时刻, 活着)}``）—— 一次下载里
#: :func:`endpoint_candidates` 会被调好几次，每次都探活白多几个 RTT。
_ENDPOINT_PROBE_CACHE: Dict[str, Tuple[float, bool]] = {}
_ENDPOINT_PROBE_TTL = 60


def _endpoint_alive(endpoint: str, timeout: int = 8) -> bool:
    """端点探活（``HEAD`` 根路径，带缓存）。代理没起就别用它 —— 否则每个
    文件都要先撞一遍「连接被拒」。"""
    hit = _ENDPOINT_PROBE_CACHE.get(endpoint)
    now = time.time()
    if hit is not None and now - hit[0] < _ENDPOINT_PROBE_TTL:
        return hit[1]
    alive = _probe_endpoint(endpoint, timeout)
    _ENDPOINT_PROBE_CACHE[endpoint] = (now, alive)
    return alive


def _probe_endpoint(endpoint: str, timeout: int = 8) -> bool:
    try:
        http_get(endpoint.rstrip("/") + "/", timeout=timeout, method="HEAD")
        return True
    except urllib.error.HTTPError:
        # 有 HTTP 应答 = 端口通、代理在跑（哪怕根路径回 4xx）
        return True
    except Exception:  # noqa: BLE001
        return False


def endpoint_candidates(*, probe: bool = True) -> List[str]:
    """可用端点列表 —— 主端点在前，探活通过的备用端点在后（探活失败的直接
    丢掉）。``probe=False`` 只列配置，给不想等网络的调用方用。"""
    out: List[str] = [HF_ENDPOINT]
    for ep in HF_FALLBACK_ENDPOINTS:
        if ep in out:
            continue
        if not probe or _endpoint_alive(ep):
            out.append(ep)
        else:
            LOG.info("备用端点不可用，已跳过: %s", ep)
    return out


def _parse_next_link(link_header: str) -> str:
    """从 ``Link`` 头里取 ``rel="next"`` 的 URL（取不到返回空串）。"""
    if not link_header:
        return ""
    for part in link_header.split(","):
        m = re.match(r"\s*<([^>]+)>\s*;\s*(.+)", part)
        if not m:
            continue
        if re.search(r"""rel\s*=\s*"?next"?\s*$""", m.group(2).strip()):
            return m.group(1)
    return ""


def _rewrite_endpoint(url: str, endpoint: str) -> str:
    """把上游给的 URL 改写成当前端点的形式（只保留 path + query）。

    ⚠️ **必须换 origin**：``Link`` 头里写的是上游自己的 host，照抄就会绕过
    代理 / 镜像，直连那条被掐断的路。
    """
    if not url:
        return ""
    if url.startswith("/"):
        return endpoint.rstrip("/") + url
    parts = urllib.parse.urlsplit(url)
    ep = urllib.parse.urlsplit(endpoint)
    return urllib.parse.urlunsplit(
        (ep.scheme, ep.netloc, parts.path, parts.query, "")
    )


def _no_redirect_opener():
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):  # noqa: D102
            return None

    return urllib.request.build_opener(_NoRedirect)


def _repo_tree_from(endpoint: str, repo: str, *, quota_retries: int,
                    on_quota_wait=None) -> Dict[str, Dict]:
    """从一个端点翻页取回**完整**清单。"""
    out: Dict[str, Dict] = {}
    url = (f"{endpoint.rstrip('/')}/api/models/{repo}/tree/main"
           f"?recursive=true&limit=1000")
    seen: set = set()
    pages = 0
    while pages < MAX_TREE_PAGES:
        body, headers = http_get_with_headers_retry(
            url, quota_retries=quota_retries, on_quota_wait=on_quota_wait)
        data = json.loads(body.decode())
        for entry in data:
            if entry.get("type") != "file":
                continue
            lfs = entry.get("lfs") or {}
            size = entry.get("size")
            if size is None:
                size = lfs.get("size") or 0
            out[str(entry.get("path"))] = {"size": int(size), "lfs": bool(lfs)}
        pages += 1
        nxt = _parse_next_link(headers.get("Link", ""))
        if not nxt:
            break
        nxt = _rewrite_endpoint(nxt, endpoint)
        if nxt in seen:
            break
        seen.add(nxt)
        url = nxt
    if pages >= MAX_TREE_PAGES:
        LOG.warning("tree API 翻页达到上限 %d 页，清单可能不完整", MAX_TREE_PAGES)
    return out


def repo_tree_detail(repo: str, *, quota_retries: int = 3,
                      on_quota_wait=None,
                      endpoint: Optional[str] = None) -> Dict[str, Dict]:
    """远端仓的**完整**文件清单 —— ``{相对路径: {"size": int, "lfs": bool}}``。

    ⚠️ **必须翻页**：tree API 每页最多 1000 条（``limit`` 再大也回 400）。
    实测 ``wardner/Lite-Avatar`` 有 6340 个文件，不翻页就只看得到前 1000 个
    （全在 ``avatars/`` 里），顶层的 worker manifest 和 ``.rknn`` 权重一个都
    下不到。端点按 :func:`endpoint_candidates` 顺序试，主端点 5xx 就换路。
    """
    candidates = [endpoint] if endpoint else endpoint_candidates()
    last_exc: Optional[Exception] = None
    quota_exc: Optional[Exception] = None
    for ep in candidates:
        try:
            return _repo_tree_from(ep, repo, quota_retries=quota_retries,
                                   on_quota_wait=on_quota_wait)
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if getattr(exc, "code", None) == HTTP_TOO_MANY_REQUESTS:
                quota_exc = exc
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
    if quota_exc is not None:
        raise quota_exc
    raise last_exc if last_exc else RuntimeError("取仓库清单失败")


def repo_tree(repo: str, *, quota_retries: int = 3,
              on_quota_wait=None, endpoint: Optional[str] = None) -> Dict[str, int]:
    """远端仓的文件清单 —— ``{相对路径: 字节数}``（兼容旧调用方）。"""
    detail = repo_tree_detail(repo, quota_retries=quota_retries,
                               on_quota_wait=on_quota_wait, endpoint=endpoint)
    return {path: info["size"] for path, info in detail.items()}


def repo_commit_sha(repo: str, *, endpoint: Optional[str] = None) -> str:
    """取仓当前 commit 的 sha（取不到返回空串）—— 用来拼 ``resolve-cache``
    直链，省掉每个文件的一次 307 往返（见 :meth:`_RepoDownloader.fetch`）。"""
    for ep in ([endpoint] if endpoint else endpoint_candidates()):
        try:
            data = json.loads(
                http_get(f"{ep}/api/models/{repo}", timeout=60).decode())
            sha = str(data.get("sha") or "")
            if sha:
                return sha
        except Exception:  # noqa: BLE001 —— 换下一个端点
            continue
    return ""


def resolve_cdn_url(repo: str, path: str, *,
                    endpoint: Optional[str] = None) -> str:
    """取真正的下载 URL。

    LFS 大文件：``resolve`` 返 302 → Location 是带签名的 CDN 直链。
    纯文本小文件（``README.md`` / ``config.json`` …）：``resolve`` 直接 200
    返回内容，**没有** redirect —— 这时要用原始 URL，别返回空串
    （空 URL 喂给 curl 会得到 rc=3 URL malformed）。

    ⚠️ hf-mirror 对小文件给的是**相对** redirect
    （``/api/resolve-cache/models/...``）—— 必须补上站点根，否则 curl
    拿到 ``/api/...`` 直接报 rc=3 URL malformed。
    """
    base = (endpoint or HF_ENDPOINT).rstrip("/")
    plain = f"{base}/{repo}/resolve/main/{path}"
    opener = _no_redirect_opener()
    req = urllib.request.Request(plain, headers={"User-Agent": USER_AGENT})
    try:
        resp = opener.open(req, timeout=30)
        resp.close()
        return plain
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            loc = exc.headers.get("Location", "") or ""
            if loc.startswith("/"):
                loc = base + loc
            return loc or plain
        raise


def parse_sha256sums_text(text: str) -> Dict[str, str]:
    """解析 ``SHA256SUMS`` 文本 → ``{文件名: sha256}``。"""
    out: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            out[parts[1].strip().lstrip("*")] = parts[0].strip()
    return out


def fetch_sha256sums(repo: str, *, endpoint: Optional[str] = None) -> Dict[str, str]:
    """取仓内 ``SHA256SUMS`` → ``{文件名: sha256}``。

    取不到就返回空 dict（下载照做，只是没有权威摘要可校验）。端点按
    :func:`endpoint_candidates` 顺序试。
    """
    candidates = [endpoint] if endpoint else endpoint_candidates()
    for ep in candidates:
        try:
            text = http_get(f"{ep}/{repo}/resolve/main/SHA256SUMS",
                            timeout=60).decode(errors="replace")
            parsed = parse_sha256sums_text(text)
            if parsed:
                return parsed
        except Exception:  # noqa: BLE001 —— 换下一个端点
            continue
    return {}


def sha256_file(path: Path) -> str:
    """文件 sha256（分块读，不吃内存）。"""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def free_bytes(path: Path) -> int:
    """``path`` 所在分区的可用字节数。"""
    try:
        usage = shutil.disk_usage(str(path))
    except OSError:
        return 0
    return int(usage.free)


def dir_size(root: Path) -> int:
    """目录树里所有普通文件的字节总和（跳过 ``.cache``）。"""
    total = 0
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if rel.parts and rel.parts[0] == ".cache":
            continue
        try:
            total += path.stat().st_size
        except OSError:
            continue
    return total


# --------------------------------------------------------------------------- #
# 下载
# --------------------------------------------------------------------------- #
#: 事件回调签名：``on_event(kind, **fields)``。
#: kind ∈ {file_start, file_skip, file_done, retry, quota_wait, notice, error}
EventHook = Optional[Callable[..., None]]


def _emit(on_event: EventHook, kind: str, **fields) -> None:
    if on_event is None:
        return
    try:
        on_event(kind, **fields)
    except Exception:  # noqa: BLE001 —— 回调不该弄坏下载
        pass


def _curl_cmd(url: str, dest: Path, *, resume: bool = True) -> List[str]:
    """curl 命令行。

    * ``-f``：**HTTP 4xx/5xx 时不写 body**。没有它，一次 429 会把
      "We had to rate limit you..." 当成文件内容写进 dest，之后
      ``-C -`` 从错误偏移续传 → 文件永久损坏。
    * ``-C -``：Range 续传（服务器不支持时 curl rc=33，上层会退化成
      全新下载）。
    * ``--speed-limit/--speed-time``：卡死看门狗。

    ⚠️ **不要加 ``--retry`` / ``--retry-all-errors``** ——
    curl 的**内部重试会破坏 ``-C -`` 的续传语义**：内部重试时输出文件被
    截短到某个更小的偏移，于是同一段数据被反复重传。实测（同一个 2.27 GiB
    的文件，``--max-time 5`` 制造中途超时，3 次调用同一个目标文件）：
    带 ``--retry 5`` 只到 89.6 MiB / 每次 55.2 s；去掉后到 127.7 MiB /
    每次 5.0 s，curl 报错 offset 逐次累加零重传。

    重试交给**上层**的循环（``download_repo`` 里的 ``for attempt in range(tries)``）：
    那里每次重试都会**重新解析签名 URL**（CDN 签名会过期，curl 内部重试做不到），
    并且会用 ``-C -`` 从当前文件大小精确续传。
    """
    cmd = [
        "curl", "-sS", "-L", "-f",
        "--speed-limit", str(SPEED_FLOOR), "--speed-time", str(SPEED_TIME),
        "--connect-timeout", "20", "--max-time", str(MAX_TIME),
    ]
    if resume:
        cmd += ["-C", "-"]
    cmd += ["-o", str(dest), url]
    return cmd


def _run_curl(cmd: List[str], log_path: Optional[Path],
              should_cancel: Optional[Callable[[], bool]]) -> Tuple[int, str]:
    """跑一次 curl，返回 (rc, stderr 尾部)。

    ``should_cancel`` 为真时立刻杀掉子进程（返回 rc=-9）。

    ⚠️ **stderr 必须由独立线程读**：``curl -sS`` 在正常下载时**不产生任何
    stderr 输出**，主线程一旦 ``readline()`` 就会一直阻塞到 curl 结束 ——
    取消信号根本传不进去（实测：点了取消，任务还在下到文件结束）。
    所以改成「线程读日志 + 主线程轮询进程状态」。
    """
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    tail: "deque[str]" = deque(maxlen=60)

    def _reader() -> None:
        assert proc.stderr is not None
        try:
            for line in proc.stderr:
                line = line.rstrip("\n")
                tail.append(line)
                if log_path is not None:
                    try:
                        with log_path.open("a") as fh:
                            fh.write(line + "\n")
                    except OSError:
                        pass
        except (ValueError, OSError):
            pass

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                break
            if should_cancel is not None and should_cancel():
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                return -9, "\n".join(tail)
            time.sleep(0.3)
    finally:
        reader.join(timeout=2)
    return proc.returncode, "\n".join(tail)


def _http_status_of(tail: str) -> Optional[int]:
    """从 curl stderr 里认 HTTP 状态码（``-f`` 时会打 ``22 ... 503``）。

    ⚠️ **5xx 也要认** —— 只认 4xx 时，镜像回源失败（503）会被报成光秃秃的
    「curl rc=22」，用户看不出是端点挂了还是文件没了（2026-12-03 实测）。
    """
    for line in reversed(tail.splitlines()):
        for token in line.split():
            if token.isdigit() and len(token) == 3 and token[0] in ("4", "5"):
                return int(token)
    return None


class _EndpointHealth:
    """端点健康度 —— 失败率 + 耗时中位数。

    ⚠️ **不能只看「连续 5xx 次数」**：那个计数会被成功重置 —— 镜像对部分
    文件 503、对另一些 200，成功一插进来就归零 ⇒ 永远不会切换（2026-12-03
    实测：日志里 35 条 503，16 个 curl 全程打在镜像上，一个都没切）。
    """

    def __init__(self) -> None:
        self.attempts = 0
        self.failures = 0
        self.durations: "deque[float]" = deque(maxlen=HEALTH_WINDOW)

    def record(self, ok: bool, seconds: float) -> None:
        self.attempts += 1
        if not ok:
            self.failures += 1
        self.durations.append(seconds)

    def median_seconds(self) -> float:
        if not self.durations:
            # 没样本 = 「未知」，按**刚好及格**算：按 0 算会让没测过的端点永远
            # 最优，当前端点一抖动就被踢过去（实测踩过）。
            return HEALTH_MAX_MEDIAN_SECONDS
        ordered = sorted(self.durations)
        return ordered[len(ordered) // 2]

    def reason(self) -> str:
        """不健康的原因（空串 = **可接受**）。两条判据都要求样本量 —— 样本
        太少时「耗时中位数」极易被瞬时抖动带偏（实测服务重启那一下头几个
        文件都慢，好端点被踢去慢 10 倍的镜像）。"""
        if (self.failures >= HEALTH_MIN_FAILURES
                and self.attempts >= HEALTH_MIN_ATTEMPTS
                and self.failures * HEALTH_MIN_FAILURE_DEN
                >= self.attempts * HEALTH_MIN_FAILURE_NUM):
            return f"{self.failures}/{self.attempts} 次失败"
        if self.attempts >= HEALTH_WINDOW:
            median = self.median_seconds()
            if median > HEALTH_MAX_MEDIAN_SECONDS:
                return f"中位耗时 {median:.1f}s"
        return ""


class _RepoDownloader:
    """一个仓的下载执行器。

    共享三样东西：**端点游标**（主 → 备用）、**失败清单**、**事件回调**
    —— 小文件走线程池并发，所以这三样必须加锁。

    并发的依据：模块 docstring 里「并发不放大带宽」是在**大文件**上测的
    （带宽瓶颈）；而一个仓里几千个**小文件**（Lite-Avatar 6340 个，6000+ 是
    15~19 KB 的 jpg）瓶颈是**往返延迟** —— 8 个文件串行 23.4 s vs 8 路并发
    3.2 s。**大文件仍走串行**（并发无益，还会互相抢带宽）。
    """

    def __init__(self, repo: str, local_dir: Path, *, log_path: Optional[Path],
                 tries: int, on_event: EventHook,
                 should_cancel: Optional[Callable[[], bool]],
                 quota_wait_seconds: int, endpoints: List[str],
                 commit_sha: str = "") -> None:
        self.repo = repo
        self.local_dir = local_dir
        self.log_path = log_path
        self.tries = tries
        self.on_event = on_event
        self.should_cancel = should_cancel
        self.quota_wait_seconds = quota_wait_seconds
        self.endpoints = endpoints
        self.commit_sha = commit_sha
        self.lock = threading.Lock()
        self.ep_index = 0
        self._health: Dict[str, _EndpointHealth] = {
            ep: _EndpointHealth() for ep in endpoints
        }
        self.failures: List[str] = []
        self.warnings: List[str] = []

    # ---- 端点 ---- #
    @property
    def endpoint(self) -> str:
        with self.lock:
            return self.endpoints[self.ep_index]

    def _failover(self, status: Optional[int], path: str) -> bool:
        """当前端点**不可接受**就换一个**可接受**的（**可以往回换**）。

        判据见 :class:`_EndpointHealth`。往回换很重要：一次误判把主端点踢掉
        后，没有回切就只能一路慢到底。
        """
        with self.lock:
            cur_idx = self.ep_index
            cur = self.endpoints[cur_idx]
            reason = self._health[cur].reason()
            if not reason:
                return False          # 当前端点还能用
            target = -1
            for i, ep in enumerate(self.endpoints):
                if i == cur_idx:
                    continue
                if not self._health[ep].reason():
                    target = i        # 找到一个「还能用」的端点
                    break
            if target < 0:
                return False          # 没有更好的了，忍着
            old = cur
            self.ep_index = target
            new = self.endpoints[target]
        LOG.info("端点切换: %s %s → %s", old, reason, new)
        # 同时写进下载日志 —— uvicorn 可能吞掉 app 的 logger（实测），
        # 而下载日志是用户排障必看的地方。
        self._log_line(f"端点切换: {old} {reason} → {new}")
        _emit(self.on_event, "notice", path=path,
              text=f"{old} {reason}，切换到 {new}")
        return True

    def _log_line(self, text: str) -> None:
        if self.log_path is None:
            return
        try:
            with self.log_path.open("a") as fh:
                fh.write(text + "\n")
        except OSError:
            pass

    def _record_outcome(self, endpoint: str, ok: bool, seconds: float,
                        size: int) -> None:
        """记一次取回结果 —— 给端点健康度打点。只有**小文件**进窗口：大文件
        本来就慢（几百 MB 的权重几分钟很正常），混进来会带偏判据。"""
        if size > SMALL_FILE_THRESHOLD:
            return
        with self.lock:
            health = self._health.get(endpoint)
            if health is not None:
                health.record(ok, seconds)

    def _record_failure(self, entry: str) -> None:
        with self.lock:
            self.failures.append(entry)

    def _record_warning(self, entry: str) -> None:
        with self.lock:
            self.warnings.append(entry)

    # ---- 单个文件 ---- #
    def fetch(self, path: str, dest: Path, size: int,
              want: Optional[str], is_lfs: bool) -> None:
        """把一个文件拉到 ``dest``。失败/成功都记在共享清单里。"""
        ok = False
        for attempt in range(self.tries):
            if self.should_cancel is not None and self.should_cancel():
                return

            endpoint = self.endpoint
            # URL 选择：非 LFS + 有 commit sha ⇒ ``resolve-cache`` **直链**（服务端
            # 307 指的就是它，直接打省一次往返，实测 1.9~2.4 s → 1.0~1.5 s）；
            # 它是内部路径形态，服务端一改就 404 ⇒ 下面，对直链的 4xx 一律
            # **退回标准路径**重试。无 sha / LFS / 重试 ⇒ 走 ``resolve_cdn_url``
            # （LFS 签名会过期，每次重试都要重解析）。
            direct = False
            if attempt == 0 and not is_lfs:
                quoted = urllib.parse.quote(path)
                if self.commit_sha:
                    url = (f"{endpoint}/api/resolve-cache/models/{self.repo}/"
                           f"{self.commit_sha}/{quoted}")
                    direct = True
                else:
                    url = f"{endpoint}/{self.repo}/resolve/main/{quoted}"
            else:
                started = time.monotonic()
                try:
                    url = resolve_cdn_url(self.repo, path, endpoint=endpoint)
                except urllib.error.HTTPError as exc:
                    code = getattr(exc, "code", None)
                    if code == HTTP_TOO_MANY_REQUESTS:
                        wait = (LOCAL_QUOTA_WAIT_SECONDS
                                if endpoint == LOCAL_SNI_ENDPOINT
                                else self.quota_wait_seconds)
                        _emit(self.on_event, "quota_wait", path=path,
                              seconds=wait)
                        time.sleep(wait)
                        continue
                    if code in PERMANENT_STATUS:
                        _emit(self.on_event, "error", path=path,
                              text=f"HTTP {code}（文件不存在），不再重试")
                        break
                    if code and code >= 500:
                        # 端点自己都 503 了（连重定向都给不出）⇒ 计入健康度
                        self._record_outcome(endpoint, False,
                                             time.monotonic() - started, size)
                        if self._failover(code, path):
                            continue
                    _emit(self.on_event, "error", path=path,
                          text=f"解析 CDN URL 失败: {exc}")
                    time.sleep(5)
                    continue
                except Exception as exc:  # noqa: BLE001
                    _emit(self.on_event, "error", path=path,
                          text=f"解析 CDN URL 失败: {exc}")
                    time.sleep(5)
                    continue
            if not url:
                _emit(self.on_event, "quota_wait", path=path, seconds=20)
                time.sleep(20)
                continue

            _emit(self.on_event, "file_start", path=path, size=size,
                  attempt=attempt + 1)
            cmd = _curl_cmd(url, dest, resume=dest.exists())
            started = time.monotonic()
            rc, tail = _run_curl(cmd, self.log_path, self.should_cancel)
            elapsed = time.monotonic() - started

            if rc == 0:
                ok = True
                self._record_outcome(endpoint, True, elapsed, size)
                break

            status = _http_status_of(tail)
            if rc == -9:
                return
            if status == HTTP_TOO_MANY_REQUESTS:
                wait = (LOCAL_QUOTA_WAIT_SECONDS
                        if endpoint == LOCAL_SNI_ENDPOINT
                        else self.quota_wait_seconds)
                _emit(self.on_event, "quota_wait", path=path, seconds=wait)
                time.sleep(wait)
                continue
            if status in PERMANENT_STATUS:
                if direct:
                    # 直链形态失效（服务端改了路径）⇒ **退回标准路径**再试，
                    # 别把这个文件误判成「远端没有」。
                    _emit(self.on_event, "retry", path=path,
                          text=f"直链形态失效（HTTP {status}），改走标准路径")
                    continue
                # 文件就是没有 → 再试多少次都一样，立刻放弃
                _emit(self.on_event, "error", path=path,
                      text=f"HTTP {status}（文件不存在），不再重试")
                break
            if rc == 33:
                # 服务器不支持 Range → 退化成全新下载
                _emit(self.on_event, "retry", path=path,
                      text="服务器不支持 Range，改为全新下载")
                try:
                    dest.unlink()
                except OSError:
                    pass
                continue
            if rc == 22 and status == 416:
                # Range Not Satisfiable = 本地已完整
                try:
                    if dest.stat().st_size == size:
                        ok = True
                        break
                except OSError:
                    pass
            if status and status >= 500:
                # 端点侧故障 ⇒ 计入健康度（可能触发换路）
                self._record_outcome(endpoint, False, elapsed, size)
                if self._failover(status, path):
                    continue
            _emit(self.on_event, "retry", path=path,
                  text=f"curl rc={rc}{f' ({status})' if status else ''}，重试")
            # 5xx 是**端点**的问题（镜像回源失败）⇒ 短退避，早点换路；
            # 其它错误按老规矩慢慢退避。
            if status and status >= 500:
                time.sleep(min(2 * (attempt + 1), 10))
            else:
                time.sleep(min(5 * (attempt + 1), 30))

        if not ok:
            if path in OPTIONAL_FILES:
                # 纯元数据 —— 不参与模型运行，不该让整个任务失败
                self._record_warning(path)
                _emit(self.on_event, "notice", path=path,
                      text=f"{path} 没下到（纯元数据，不影响模型运行）")
                return
            self._record_failure(path)
            return

        if want:
            try:
                got = sha256_file(dest)
            except OSError as exc:
                self._record_failure(f"{path}(读盘失败: {exc})")
                return
            if got != want:
                self._record_failure(f"{path}(sha256 不符)")
                _emit(self.on_event, "error", path=path, text="sha256 不符")
                # 摘要不符 → 文件是坏的，删掉让下次重下
                try:
                    dest.unlink()
                except OSError:
                    pass
                return
        _emit(self.on_event, "file_done", path=path, size=size)


def download_repo(repo: str,
                  local_dir: Path,
                  *,
                  log_path: Optional[Path] = None,
                  tries: int = 12,
                  on_event: EventHook = None,
                  should_cancel: Optional[Callable[[], bool]] = None,
                  quota_wait_seconds: int = 60,
                  detail: Optional[Dict[str, Dict]] = None) -> Tuple[bool, str]:
    """把一个远端仓逐文件拉到 ``local_dir``，并用仓内 ``SHA256SUMS`` 校验。

    返回 ``(ok, detail)``。

    * **端点自动故障切换** —— 端点不可接受（失败率 / 耗时，见
      :class:`_EndpointHealth`）就换路；镜像是共享资源，回源失败时会对部分
      文件稳定回 503（2026-12-03 实测），客户端没法预判哪个能下。
    * **大文件串行 / 小文件并发**（见 :class:`_RepoDownloader`）。
    * 每次重试都**重新解析签名 URL**（CDN 签名会过期）。
    * 429 → 退避后重试，**不算失败**；**404/410 快速失败**；**纯元数据文件**
      失败只记警告（不参与模型运行）。
    * 已存在且 sha256 匹配的文件**跳过**；``.cache/huggingface/download/
      *.incomplete`` 分片能对上 sha256 就复用。

    ``tries`` 默认 12：每个失败尝试都要重传剩余部分，大文件代价高。
    ``detail``：调用方已取过清单时传进来，省一次翻页（6340 个文件有 7 页）。
    """
    endpoints = endpoint_candidates()

    if detail is None:
        try:
            detail = repo_tree_detail(repo)
        except urllib.error.HTTPError as exc:
            if getattr(exc, "code", None) == HTTP_TOO_MANY_REQUESTS:
                return False, "镜像配额已耗尽（429），请稍后重试"
            return False, f"取仓库清单失败: {exc}"
        except Exception as exc:  # noqa: BLE001
            return False, f"取仓库清单失败: {exc}"

    sizes = {p: info["size"] for p, info in detail.items()}
    is_lfs = {p: info["lfs"] for p, info in detail.items()}

    # commit sha —— 用来拼 ``resolve-cache`` 直链（每个文件省一次 307）。
    # 取不到不致命：直链拿不到就退回标准路径。
    commit_sha = repo_commit_sha(repo)

    expected = fetch_sha256sums(repo)
    if not expected:
        _emit(on_event, "notice", path="SHA256SUMS",
              text="取不到 SHA256SUMS，本次不做摘要校验")

    local_dir.mkdir(parents=True, exist_ok=True)

    # 复用 hf 留下的 .incomplete 分片
    cache_dir = local_dir / ".cache" / "huggingface" / "download"
    if cache_dir.is_dir():
        for part in list(cache_dir.glob("*.incomplete")):
            digest = part.name.rsplit(".", 2)[-2] if part.name.count(".") >= 2 else ""
            if not digest:
                continue
            for path, sha in expected.items():
                if sha == digest and not (local_dir / path).exists():
                    shutil.move(str(part), str(local_dir / path))
                    _emit(on_event, "notice", path=path, text="复用 .incomplete 分片")
                    break

    dl = _RepoDownloader(
        repo, local_dir, log_path=log_path, tries=tries, on_event=on_event,
        should_cancel=should_cancel, quota_wait_seconds=quota_wait_seconds,
        endpoints=endpoints, commit_sha=commit_sha,
    )

    pending: List[Tuple[str, int, Optional[str], bool]] = []
    for path in sorted(sizes):
        if should_cancel is not None and should_cancel():
            return False, "已取消"
        dest = local_dir / path
        want = expected.get(path)
        size = sizes.get(path, 0)

        # 已完整且摘要对得上 → 跳过
        if dest.exists() and want:
            try:
                if dest.stat().st_size == size and sha256_file(dest) == want:
                    _emit(on_event, "file_skip", path=path, size=size)
                    continue
            except OSError:
                pass
        if dest.exists() and not want:
            # 发布元数据没有权威摘要，但若大小已对得上也跳过
            try:
                if size and dest.stat().st_size == size:
                    _emit(on_event, "file_skip", path=path, size=size)
                    continue
            except OSError:
                pass

        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and not want:
            # 没法校验 → 直接重下，别让 -C - 去续一个可能已完整的文件
            try:
                dest.unlink()
            except OSError:
                pass
        pending.append((path, size, want, is_lfs.get(path, False)))

    # **大文件先走**（串行，吃满带宽）—— 权重是用户真正在等的；
    # 小文件随后并发（延迟瓶颈）。
    big = [p for p in pending if p[1] > SMALL_FILE_THRESHOLD]
    small = [p for p in pending if p[1] <= SMALL_FILE_THRESHOLD]

    for path, size, want, lfs in big:
        if should_cancel is not None and should_cancel():
            return False, "已取消"
        dl.fetch(path, local_dir / path, size, want, lfs)

    if small:
        workers = max(1, min(SMALL_FILE_WORKERS, len(small)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(dl.fetch, path, local_dir / path, size, want, lfs)
                for path, size, want, lfs in small
            ]
            for fut in futures:
                fut.result()
        # ⚠️ 取消必须在这里再判一次 —— 并发阶段里 ``fetch`` 碰到取消直接
        #    return（不记失败），不补这一刀任务会被误报成「下载成功」。
        if should_cancel is not None and should_cancel():
            return False, "已取消"

    if dl.failures:
        return False, f"以下文件下载/校验失败: {dl.failures}"
    if dl.warnings:
        _emit(on_event, "notice", path="",
              text=f"完成，但 {len(dl.warnings)} 个纯元数据文件没下到"
                   f"（不影响模型运行）: {', '.join(dl.warnings[:5])}")
    return True, ""
