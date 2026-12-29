"""Per-instance inference queue, duty cycle, consumer attribution, and lease tracking."""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import logging
import os
import threading
import time
import uuid
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

LOG = logging.getLogger("compute_usage")


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
        return v if v > 0 else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        v = int(raw)
        return v if v > 0 else default
    except ValueError:
        return default


DUTY_WINDOW_S: float = _env_float("WDN_DUTY_WINDOW_S", 30.0)
LEASE_TTL_S: float = _env_float("WDN_USAGE_LEASE_TTL_S", 18.0)
IDLE_EXIT_SECONDS: float = _env_float("WDN_APP_IDLE_EXIT_S", 300.0)
DEFAULT_QUEUE_MAX_PENDING: int = _env_int("WDN_INFER_QUEUE_MAX", 16)
DEFAULT_QUEUE_WAIT_TIMEOUT_S: float = _env_float("WDN_INFER_QUEUE_WAIT_S", 120.0)
MAX_CONSECUTIVE_LOCAL: int = _env_int("WDN_INFER_LOCAL_BURST", 3)

InstKey = Tuple[str, int, int]  # (model_id, npu_index, replica)


class InferQueueError(RuntimeError):
    """Base error raised by the per-instance inference task queue."""


class InferQueueFullError(InferQueueError):
    """Raised when an instance's pending inference queue reached capacity."""


class InferQueueTimeoutError(InferQueueError):
    """Raised when a task waited too long in the queue before execution."""


class InferQueueCancelledError(InferQueueError):
    """Raised when the caller disconnected or instance stopped while queued."""


# Caller App Attribution (HTTP ContextVar + stack/module fallback)
_HTTP_CALLER_APP: contextvars.ContextVar[Tuple[str, str]] = contextvars.ContextVar(
    "wdn_http_caller_app", default=("", "")
)
_ACTIVE_SLOTS_CV: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "wdn_active_infer_slots", default=frozenset()
)

_BUILTIN_APP_TITLES: Dict[str, str] = {
    "tts": "语音生成",
    "text-chat": "文本对话",
    "content-review": "图文内容审查",
    "web-translate": "网页翻译",
    "qwen3-asr": "语音识别",
    "audiobook": "有声书生成",
    "digital-human": "数字人",
    "media-generator": "图像生成",
    "image-editor": "图像编辑",
    "usb-hid": "电脑控制",
    "video-detection": "音视频检测",
    "audio-analysis": "音视频检测",
    "video-target-detection": "视频目标检测",
    "video-target-localization": "视频任意目标定位",
    "video-depth": "视频深度估计",
    "video-retrieval": "视频内容检索",
    "class-analyzer": "课堂分析",
    "im-bridge": "微信桥接",
}

_API_PREFIX_MAP: Dict[str, Tuple[str, str]] = {}
_APP_TITLES_CACHE: Dict[str, str] = dict(_BUILTIN_APP_TITLES)
_APP_CACHE_BUILT = False
_APP_CACHE_LOCK = threading.Lock()


def _ensure_app_catalog() -> None:
    global _APP_CACHE_BUILT
    if _APP_CACHE_BUILT:
        return
    with _APP_CACHE_LOCK:
        if _APP_CACHE_BUILT:
            return
        try:
            from app.core.manifest import discover as discover_cards
            for m in discover_cards():
                aid = str(getattr(m, "id", "") or "").strip()
                title = str(getattr(m, "title", "") or _BUILTIN_APP_TITLES.get(aid, aid)).strip()
                if not aid:
                    continue
                _APP_TITLES_CACHE[aid] = title
                _API_PREFIX_MAP[f"/api/{aid}"] = (aid, title)
                pref = str(getattr(m, "api_prefix", "") or "").strip().rstrip("/")
                if pref:
                    _API_PREFIX_MAP[pref] = (aid, title)
        except Exception:  # noqa: BLE001
            pass
        for aid, title in _BUILTIN_APP_TITLES.items():
            _APP_TITLES_CACHE.setdefault(aid, title)
            _API_PREFIX_MAP.setdefault(f"/api/{aid}", (aid, title))
        # Extra route aliases used by cards / bridges
        _API_PREFIX_MAP.setdefault("/api/audio", ("video-detection", "音视频检测"))
        _API_PREFIX_MAP.setdefault("/api/video/search", ("video-retrieval", "视频内容检索"))
        _API_PREFIX_MAP.setdefault("/api/depth", ("video-depth", "视频深度估计"))
        _API_PREFIX_MAP.setdefault("/api/im-bridge", ("im-bridge", "微信桥接"))
        _API_PREFIX_MAP.setdefault("/api/chat", ("text-chat", "文本对话"))
        _APP_CACHE_BUILT = True


def get_app_title(app_id: str) -> str:
    aid = (app_id or "").strip()
    if not aid:
        return ""
    _ensure_app_catalog()
    return _APP_TITLES_CACHE.get(aid, aid)


def app_id_from_api_path(path: str) -> Tuple[str, str]:
    p = (path or "").strip()
    if not p.startswith("/api/"):
        return ("", "")
    _ensure_app_catalog()
    # Match longest prefix first (e.g. /api/video/search before /api/video)
    best: Tuple[str, str] = ("", "")
    best_len = -1
    for pref, pair in _API_PREFIX_MAP.items():
        if p == pref or p.startswith(pref + "/"):
            if len(pref) > best_len:
                best = pair
                best_len = len(pref)
    return best


def set_http_caller_app(app_id: str, app_title: str = "") -> contextvars.Token:
    aid = (app_id or "").strip()
    title = (app_title or "").strip() or (get_app_title(aid) if aid else "")
    return _HTTP_CALLER_APP.set((aid, title))


def reset_http_caller_app(token: contextvars.Token) -> None:
    try:
        _HTTP_CALLER_APP.reset(token)
    except Exception:  # noqa: BLE001
        pass


_MODULE_TO_APP: Tuple[Tuple[str, str], ...] = (
    (".cards.tts.", "tts"),
    (".cards.text_chat.", "text-chat"),
    (".cards.content_review.", "content-review"),
    (".cards.web_translate.", "web-translate"),
    (".cards.qwen3_asr.", "qwen3-asr"),
    (".cards.audiobook.", "audiobook"),
    (".cards.media_generator.", "media-generator"),
    (".cards.image_editor.", "image-editor"),
    (".cards.usb_hid.", "usb-hid"),
    (".cards.class_analyzer.", "class-analyzer"),
    (".cards.audio_analysis.", "video-detection"),
    (".cards.video_detection.", "video-detection"),
    (".cards.video_target_detection.", "video-target-detection"),
    (".cards.video_target_localization.", "video-target-localization"),
    (".cards.video_depth.", "video-depth"),
    (".cards.video_retrieval.", "video-retrieval"),
    ("app.apps.digital_human.", "digital-human"),
    ("app.core.depth.", "video-depth"),
    ("app.core.video.search", "video-retrieval"),
    ("app.core.audio.multi_session", "video-detection"),
    ("app.core.translate.", "web-translate"),
    ("app.system.im_bridge.", "im-bridge"),
)

_GEN_CLS_TO_APP: Dict[str, str] = {
    "VLMDoc": "video-detection",
    "TargetDoc": "video-target-detection",
    "LocatorDoc": "video-target-localization",
}


def resolve_caller_app() -> Tuple[str, str]:
    """Infer ``(app_id, app_title)`` for the current inference call.

    Order:
      1. FastAPI request ContextVar (covers direct sync/async app endpoints)
      2. Shallow stack walk over module names / WdnaiDetector generating_cls
         (covers all background worker threads: TTS, video loops, ASR, audiobook)
      3. Empty tuple if triggered by internal system / unknown caller.
    """
    aid, title = _HTTP_CALLER_APP.get()
    if aid:
        return (aid, title or get_app_title(aid))

    frame = inspect.currentframe()
    try:
        depth = 0
        f = frame.f_back if frame is not None else None
        while f is not None and depth < 32:
            mod = str(f.f_globals.get("__name__") or "")
            if mod == "app.core.llm.detector_base":
                self_obj = f.f_locals.get("self")
                gcls = getattr(self_obj, "_generating_cls", None) if self_obj is not None else None
                gname = getattr(gcls, "__name__", "") if gcls is not None else ""
                mapped = _GEN_CLS_TO_APP.get(gname)
                if mapped:
                    return (mapped, get_app_title(mapped))
            for needle, mapped_id in _MODULE_TO_APP:
                if needle in mod:
                    return (mapped_id, get_app_title(mapped_id))
            f = f.f_back
            depth += 1
    except Exception:  # noqa: BLE001
        pass
    finally:
        del frame
    return ("", "")


def resolve_local_caller_meta(app_id: str = "", app_title: str = "") -> Dict[str, Any]:
    """Build caller descriptor dict representing THIS board and calling app."""
    aid = (app_id or "").strip()
    title = (app_title or "").strip()
    if not aid:
        aid, title = resolve_caller_app()
    if aid and not title:
        title = get_app_title(aid)

    node_id = ""
    device_name = ""
    peer_ip = ""
    try:
        from app.core.compute.cluster import peek_cluster_manager
        cm = peek_cluster_manager()
        if cm is not None:
            node_id = str(cm.node_id() if callable(cm.node_id) else cm.node_id)
            device_name = str(cm.device_name() if callable(cm.device_name) else cm.device_name)
            peer_ip = str(cm.local_ip() if callable(cm.local_ip) else cm.local_ip)
    except Exception:  # noqa: BLE001
        pass
    if not device_name:
        try:
            from app.core.compute.registry import _read_device_name
            device_name = _read_device_name()
        except Exception:  # noqa: BLE001
            import socket
            device_name = socket.gethostname()

    return {
        "node_id": node_id or "local",
        "device_name": device_name or "本机",
        "peer_ip": peer_ip or "",
        "app_id": aid or "system",
        "app_title": title or (get_app_title(aid) if aid else "系统推理"),
        "is_remote": False,
    }


def normalize_inst_key(
    model_id: str,
    npu_index: Optional[int] = None,
    replica: Optional[int] = None,
) -> InstKey:
    npu = -1 if npu_index is None else int(npu_index)
    rep = 0 if replica is None else int(replica)
    return (str(model_id or "").strip(), npu, rep)


# Per-instance Queue Ticket & Lease Records
@dataclass
class _QueueTicket:
    ticket_id: str
    is_remote: bool
    node_id: str
    caller: Dict[str, Any]
    enqueued_mono: float
    cancel_event: Optional[threading.Event] = None
    granted: bool = False
    cancelled: bool = False
    aborted_reason: str = ""


@dataclass
class _LeaseRecord:
    node_id: str
    device_name: str
    peer_ip: str
    client_id: str
    app_id: str
    app_title: str
    is_remote: bool
    expires_mono: float


# Per-instance Tracker + Fair Priority Bounded Queue
def _consumer_sort_key(c: Dict[str, Any]) -> Tuple[int, int, str, str]:
    return (
        0 if c["inferring"] else (1 if c["queue_count"] > 0 else 2),
        0 if not c["is_remote"] else 1,
        (c["device_name"] or "").lower(),
        (c["app_title"] or "").lower(),
    )


class _InstanceState:
    def __init__(self, key: InstKey, max_pending: int = DEFAULT_QUEUE_MAX_PENDING) -> None:
        self.key = key
        self.max_pending = max(1, int(max_pending))
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)

        self.running_ticket: Optional[_QueueTicket] = None
        self.local_q: deque[_QueueTicket] = deque()
        self.remote_qs: "OrderedDict[str, deque[_QueueTicket]]" = OrderedDict()
        self.consecutive_local: int = 0

        self.intervals: deque[Tuple[float, float]] = deque()
        self.active_start_mono: Optional[float] = None
        self.active_runs: Dict[str, Dict[str, Any]] = {}

        self.leases: Dict[Tuple[str, str, str], _LeaseRecord] = {}
        self.last_consumer_sig: str = ""

    def _pending_count_locked(self) -> int:
        return len(self.local_q) + sum(len(q) for q in self.remote_qs.values())

    def _purge_cancelled_locked(self) -> None:
        if self.local_q:
            kept: deque[_QueueTicket] = deque()
            for t in self.local_q:
                if t.cancelled or (t.cancel_event is not None and t.cancel_event.is_set()):
                    t.cancelled = True
                else:
                    kept.append(t)
            self.local_q = kept
        for nid in list(self.remote_qs.keys()):
            q = self.remote_qs[nid]
            kept_r: deque[_QueueTicket] = deque()
            for t in q:
                if t.cancelled or (t.cancel_event is not None and t.cancel_event.is_set()):
                    t.cancelled = True
                else:
                    kept_r.append(t)
            if kept_r:
                self.remote_qs[nid] = kept_r
            else:
                self.remote_qs.pop(nid, None)

    def _pick_next_locked(self) -> Optional[_QueueTicket]:
        """Select next runnable ticket: local-priority (up to 3:1) + remote RR."""
        self._purge_cancelled_locked()
        has_local = bool(self.local_q)
        has_remote = bool(self.remote_qs)
        if not has_local and not has_remote:
            return None

        use_remote = False
        if not has_local:
            use_remote = True
        elif has_remote and self.consecutive_local >= MAX_CONSECUTIVE_LOCAL:
            use_remote = True

        if not use_remote:
            ticket = self.local_q.popleft()
            self.consecutive_local += 1
            return ticket

        # Fair round-robin across remote nodes
        nid, q = self.remote_qs.popitem(last=False)
        ticket = q.popleft()
        if q:
            self.remote_qs[nid] = q
        self.consecutive_local = 0
        return ticket

    def _remove_ticket_locked(self, ticket: _QueueTicket) -> None:
        ticket.cancelled = True
        if not ticket.is_remote:
            try:
                self.local_q.remove(ticket)
            except ValueError:
                pass
        else:
            q = self.remote_qs.get(ticket.node_id)
            if q is not None:
                try:
                    q.remove(ticket)
                except ValueError:
                    pass
                if not q:
                    self.remote_qs.pop(ticket.node_id, None)

    def prune_leases_locked(self, now_mono: float) -> bool:
        removed = False
        for k, rec in list(self.leases.items()):
            if rec.expires_mono <= now_mono:
                self.leases.pop(k, None)
                removed = True
        return removed

    def prune_intervals_locked(self, now_mono: float) -> None:
        cutoff = now_mono - DUTY_WINDOW_S
        while self.intervals and self.intervals[0][1] <= cutoff:
            self.intervals.popleft()

    def compute_busy_pct_locked(self, now_mono: float) -> int:
        self.prune_intervals_locked(now_mono)
        win_start = now_mono - DUTY_WINDOW_S
        busy_s = 0.0
        for s, e in self.intervals:
            a = s if s > win_start else win_start
            b = e if e < now_mono else now_mono
            if b > a:
                busy_s += (b - a)
        if self.active_start_mono is not None:
            a = self.active_start_mono if self.active_start_mono > win_start else win_start
            if now_mono > a:
                busy_s += (now_mono - a)
        pct = int(round((busy_s / DUTY_WINDOW_S) * 100.0))
        if pct == 0 and self.active_start_mono is not None:
            pct = 1
        return max(0, min(100, pct))

    def snapshot_locked(self, now_mono: float) -> Dict[str, Any]:
        self.prune_leases_locked(now_mono)
        self._purge_cancelled_locked()
        busy_pct = self.compute_busy_pct_locked(now_mono)
        in_flight = 1 if self.active_runs else 0
        queue_depth = self._pending_count_locked()

        # Merge consumers keyed by (node_id, app_id)
        merged: Dict[Tuple[str, str], Dict[str, Any]] = {}

        def _ensure_entry(
            node_id: str,
            device_name: str,
            peer_ip: str,
            app_id: str,
            app_title: str,
            is_remote: bool,
        ) -> Dict[str, Any]:
            k = (node_id or "local", app_id or "system")
            cur = merged.get(k)
            if cur is None:
                cur = {
                    "node_id": node_id or "local",
                    "device_name": device_name or ("远端设备" if is_remote else "本机"),
                    "peer_ip": peer_ip or "",
                    "app_id": app_id or "system",
                    "app_title": app_title or get_app_title(app_id) or "系统推理",
                    "is_remote": bool(is_remote),
                    "inferring": False,
                    "selected": False,
                    "queue_count": 0,
                }
                merged[k] = cur
            else:
                if device_name and cur["device_name"] in ("", "本机", "远端设备"):
                    cur["device_name"] = device_name
                if peer_ip and not cur["peer_ip"]:
                    cur["peer_ip"] = peer_ip
                if app_title and cur["app_title"] in ("", cur["app_id"]):
                    cur["app_title"] = app_title
            return cur

        for run in self.active_runs.values():
            e = _ensure_entry(
                str(run.get("node_id") or ""),
                str(run.get("device_name") or ""),
                str(run.get("peer_ip") or ""),
                str(run.get("app_id") or ""),
                str(run.get("app_title") or ""),
                bool(run.get("is_remote")),
            )
            e["inferring"] = True

        for t in list(self.local_q):
            c = t.caller
            e = _ensure_entry(
                str(c.get("node_id") or ""),
                str(c.get("device_name") or ""),
                str(c.get("peer_ip") or ""),
                str(c.get("app_id") or ""),
                str(c.get("app_title") or ""),
                False,
            )
            e["queue_count"] += 1

        for q in list(self.remote_qs.values()):
            for t in list(q):
                c = t.caller
                e = _ensure_entry(
                    str(c.get("node_id") or t.node_id),
                    str(c.get("device_name") or ""),
                    str(c.get("peer_ip") or ""),
                    str(c.get("app_id") or ""),
                    str(c.get("app_title") or ""),
                    True,
                )
                e["queue_count"] += 1

        for rec in self.leases.values():
            e = _ensure_entry(
                rec.node_id,
                rec.device_name,
                rec.peer_ip,
                rec.app_id,
                rec.app_title,
                rec.is_remote,
            )
            e["selected"] = True

        consumers = sorted(merged.values(), key=_consumer_sort_key)
        return {
            "busy_pct": busy_pct,
            "in_flight": in_flight,
            "queue_depth": queue_depth,
            "consumers": consumers,
        }

    def consumer_sig_locked(self, now_mono: float) -> str:
        snap = self.snapshot_locked(now_mono)
        parts = [
            f"{c['node_id']}|{c['app_id']}|{int(c['inferring'])}|{int(c['selected'])}|{c['queue_count']}"
            for c in snap["consumers"]
        ]
        return ";".join(parts)


class ComputeUsageManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._states: Dict[InstKey, _InstanceState] = {}
        self._tls = threading.local()

        self._outbound_lock = threading.Lock()
        self._outbound_peer_leases: Dict[Tuple[str, str], Set[Tuple[str, str, int, int]]] = {}
        self._outbound_pool = ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="wdn-lease-fwd"
        )

        self._app_lock = threading.Lock()
        self._app_inflight: Dict[str, int] = {}
        self._app_last_infer_mono: Dict[str, float] = {}
        self._app_last_infer_wall: Dict[str, float] = {}
        self._client_app_entered: Dict[Tuple[str, str], float] = {}

        self._stop_evt = threading.Event()
        self._reaper = threading.Thread(
            target=self._reaper_loop, name="wdn-usage-reaper", daemon=True
        )
        self._reaper.start()

    def _notify_cluster(self, reason: str) -> None:
        try:
            from app.core.compute.cluster import peek_cluster_manager
            cm = peek_cluster_manager()
            if cm is not None:
                cm.notify_state_changed(reason)
        except Exception:  # noqa: BLE001
            pass

    def _get_state(self, key: InstKey, create: bool = True) -> Optional[_InstanceState]:
        with self._lock:
            st = self._states.get(key)
            if st is None and create:
                st = _InstanceState(key)
                self._states[key] = st
            return st

    def _matching_states(
        self,
        model_id: str,
        npu_index: Optional[int] = None,
        replica: Optional[int] = None,
    ) -> List[_InstanceState]:
        mid = str(model_id or "").strip()
        with self._lock:
            out: List[_InstanceState] = []
            for k, st in self._states.items():
                if k[0] != mid:
                    continue
                if npu_index is not None and k[1] != int(npu_index):
                    continue
                if replica is not None and k[2] != int(replica):
                    continue
                out.append(st)
            return out

    def _reaper_loop(self) -> None:
        while not self._stop_evt.is_set():
            self._stop_evt.wait(3.0)
            if self._stop_evt.is_set():
                break
            now_mono = time.monotonic()
            changed = False
            with self._lock:
                states = list(self._states.values())
            for st in states:
                with st.lock:
                    if st.prune_leases_locked(now_mono):
                        new_sig = st.consumer_sig_locked(now_mono)
                        if new_sig != st.last_consumer_sig:
                            st.last_consumer_sig = new_sig
                            changed = True
            if changed:
                self._notify_cluster("usage_lease_expired")

    # Thread-local + ContextVar re-entrancy tracking
    def _held_keys(self) -> Set[InstKey]:
        s = getattr(self._tls, "held_keys", None)
        if s is None:
            s = set()
            self._tls.held_keys = s
        return s

    def is_holding_slot(
        self,
        model_id: str,
        npu_index: Optional[int] = None,
        replica: Optional[int] = None,
    ) -> bool:
        key = normalize_inst_key(model_id, npu_index, replica)
        held_all = set(self._held_keys()) | set(_ACTIVE_SLOTS_CV.get())
        if key in held_all:
            return True
        return any(k[0] == key[0] and (key[1] == -1 or k[1] == key[1]) for k in held_all)

    # Per-instance Inference Task Queue + Duty Cycle (Sync & Async)
    def _acquire_slot_blocking(
        self,
        key: InstKey,
        *,
        is_remote: bool,
        caller_info: Dict[str, Any],
        cancel_event: Optional[threading.Event],
        wait_timeout_s: float,
    ) -> Dict[str, Any]:
        st = self._get_state(key, create=True)
        assert st is not None
        ticket = _QueueTicket(
            ticket_id=uuid.uuid4().hex[:12],
            is_remote=bool(is_remote),
            node_id=str(caller_info.get("node_id") or ("remote" if is_remote else "local")),
            caller=caller_info,
            enqueued_mono=time.monotonic(),
            cancel_event=cancel_event,
        )

        notify_queued = False
        notify_start = False
        wait_s = 0.0
        with st.cond:
            st._purge_cancelled_locked()
            if st.running_ticket is None and st._pending_count_locked() == 0:
                st.running_ticket = ticket
                ticket.granted = True
                if not ticket.is_remote:
                    st.consecutive_local = min(MAX_CONSECUTIVE_LOCAL, st.consecutive_local + 1)
                else:
                    st.consecutive_local = 0
            else:
                pending = st._pending_count_locked()
                if pending >= st.max_pending:
                    raise InferQueueFullError(
                        f"模型 {key[0]} 算力任务队列已满（当前排队 {pending}/{st.max_pending} 个），"
                        "请稍后重试或切换其他闲置算力"
                    )
                if not ticket.is_remote:
                    st.local_q.append(ticket)
                else:
                    q = st.remote_qs.get(ticket.node_id)
                    if q is None:
                        q = deque()
                        st.remote_qs[ticket.node_id] = q
                    q.append(ticket)
                now_m = time.monotonic()
                sig = st.consumer_sig_locked(now_m)
                if sig != st.last_consumer_sig:
                    st.last_consumer_sig = sig
                    notify_queued = True

            if notify_queued:
                try:
                    self._outbound_pool.submit(self._notify_cluster, "infer_queued")
                except Exception:  # noqa: BLE001
                    pass

            deadline = ticket.enqueued_mono + max(5.0, float(wait_timeout_s or DEFAULT_QUEUE_WAIT_TIMEOUT_S))
            while not ticket.granted:
                if ticket.aborted_reason:
                    raise InferQueueCancelledError(ticket.aborted_reason)
                if cancel_event is not None and cancel_event.is_set():
                    st._remove_ticket_locked(ticket)
                    raise InferQueueCancelledError("调用方已断开连接，排队任务已取消")
                rem = deadline - time.monotonic()
                if rem <= 0:
                    st._remove_ticket_locked(ticket)
                    raise InferQueueTimeoutError(
                        f"模型 {key[0]} 排队等待超时（>{int(wait_timeout_s)}s），当前算力繁忙"
                    )
                st.cond.wait(timeout=min(0.4, rem))

            start_mono = time.monotonic()
            wait_s = max(0.0, start_mono - ticket.enqueued_mono)
            st.active_start_mono = start_mono
            st.active_runs[ticket.ticket_id] = {
                **caller_info,
                "started_mono": start_mono,
            }
            sig_after = st.consumer_sig_locked(start_mono)
            if sig_after != st.last_consumer_sig:
                st.last_consumer_sig = sig_after
                notify_start = True

        if notify_start:
            self._notify_cluster("infer_started")

        local_app_id = "" if is_remote else str(caller_info.get("app_id") or "")
        if local_app_id and local_app_id != "system":
            self.record_app_infer_start(local_app_id)

        return {
            "reentrant": False,
            "wait_s": wait_s,
            "ticket_id": ticket.ticket_id,
            "_key": key,
            "_state": st,
            "_ticket": ticket,
            "_local_app_id": local_app_id,
        }

    def _release_slot_handle(self, handle: Dict[str, Any]) -> None:
        if handle.get("reentrant"):
            return
        local_app_id = str(handle.get("_local_app_id") or "")
        if local_app_id and local_app_id != "system":
            self.record_app_infer_end(local_app_id)
        st: _InstanceState = handle["_state"]
        ticket: _QueueTicket = handle["_ticket"]
        end_mono = time.monotonic()
        notify_exit = False
        with st.cond:
            st.active_runs.pop(ticket.ticket_id, None)
            if st.active_start_mono is not None and not st.active_runs:
                st.intervals.append((st.active_start_mono, end_mono))
                st.prune_intervals_locked(end_mono)
                st.active_start_mono = None
            if st.running_ticket is ticket:
                nxt = st._pick_next_locked()
                if nxt is not None:
                    nxt.granted = True
                    st.running_ticket = nxt
                else:
                    st.running_ticket = None
                st.cond.notify_all()
            sig_done = st.consumer_sig_locked(end_mono)
            if sig_done != st.last_consumer_sig:
                st.last_consumer_sig = sig_done
                notify_exit = True
        if notify_exit:
            self._notify_cluster("infer_finished")

    def _normalize_caller(
        self,
        caller: Optional[Dict[str, Any]],
        is_remote: bool,
    ) -> Dict[str, Any]:
        if caller is None:
            return resolve_local_caller_meta()
        aid = str(caller.get("app_id") or "").strip()
        title = str(caller.get("app_title") or "").strip()
        return {
            "node_id": str(caller.get("node_id") or ("remote" if is_remote else "local")),
            "device_name": str(caller.get("device_name") or ("远端设备" if is_remote else "本机")),
            "peer_ip": str(caller.get("peer_ip") or ""),
            "app_id": aid or "system",
            "app_title": title or (get_app_title(aid) if aid else "系统推理"),
            "is_remote": bool(is_remote),
        }

    @contextlib.contextmanager
    def infer_slot(
        self,
        model_id: str,
        npu_index: Optional[int] = None,
        replica: Optional[int] = None,
        *,
        is_remote: bool = False,
        caller: Optional[Dict[str, Any]] = None,
        cancel_event: Optional[threading.Event] = None,
        wait_timeout_s: float = DEFAULT_QUEUE_WAIT_TIMEOUT_S,
    ) -> Iterator[Dict[str, Any]]:
        """Sync context manager acquiring exclusive NPU slot via fair queue."""
        key = normalize_inst_key(model_id, npu_index, replica)
        if self.is_holding_slot(key[0], key[1], key[2]):
            yield {"reentrant": True, "wait_s": 0.0}
            return
        caller_info = self._normalize_caller(caller, is_remote)
        handle = self._acquire_slot_blocking(
            key,
            is_remote=is_remote,
            caller_info=caller_info,
            cancel_event=cancel_event,
            wait_timeout_s=wait_timeout_s,
        )
        held = self._held_keys()
        held.add(key)
        cv_tok = _ACTIVE_SLOTS_CV.set(_ACTIVE_SLOTS_CV.get() | {key})
        try:
            yield handle
        finally:
            held.discard(key)
            _ACTIVE_SLOTS_CV.reset(cv_tok)
            self._release_slot_handle(handle)

    @contextlib.asynccontextmanager
    async def async_infer_slot(
        self,
        model_id: str,
        npu_index: Optional[int] = None,
        replica: Optional[int] = None,
        *,
        is_remote: bool = False,
        caller: Optional[Dict[str, Any]] = None,
        cancel_event: Optional[threading.Event] = None,
        wait_timeout_s: float = DEFAULT_QUEUE_WAIT_TIMEOUT_S,
    ):
        """Async context manager acquiring NPU slot without blocking event loop."""
        key = normalize_inst_key(model_id, npu_index, replica)
        if self.is_holding_slot(key[0], key[1], key[2]):
            yield {"reentrant": True, "wait_s": 0.0}
            return
        # Resolve caller BEFORE jumping to worker thread (preserves ContextVar & stack)
        caller_info = self._normalize_caller(caller, is_remote)
        handle = await asyncio.to_thread(
            self._acquire_slot_blocking,
            key,
            is_remote=is_remote,
            caller_info=caller_info,
            cancel_event=cancel_event,
            wait_timeout_s=wait_timeout_s,
        )
        cv_tok = _ACTIVE_SLOTS_CV.set(_ACTIVE_SLOTS_CV.get() | {key})
        try:
            yield handle
        finally:
            _ACTIVE_SLOTS_CV.reset(cv_tok)
            self._release_slot_handle(handle)

    # Selection Leases (Local + Peer Inbound / Outbound Forwarding)
    def update_lease(
        self,
        *,
        node_id: str,
        device_name: str,
        peer_ip: str,
        client_id: str,
        app_id: str,
        app_title: str,
        targets: List[Tuple[str, int, int]],
        is_remote: bool,
        ttl_s: float = LEASE_TTL_S,
    ) -> None:
        """Replace leases owned by ``(node_id, client_id, app_id)`` on THIS board."""
        nid = str(node_id or "local").strip() or "local"
        cid = str(client_id or "").strip()
        aid = str(app_id or "").strip()
        if not cid or not aid:
            return
        title = (app_title or "").strip() or get_app_title(aid)
        now_mono = time.monotonic()
        exp = now_mono + max(5.0, float(ttl_s or LEASE_TTL_S))
        lease_key = (nid, cid, aid)
        wanted: Set[InstKey] = {
            normalize_inst_key(m, n, r) for (m, n, r) in (targets or []) if m
        }

        changed = False
        # Remove lease from instances no longer in wanted
        with self._lock:
            all_states = list(self._states.items())
        for k, st in all_states:
            if k not in wanted:
                with st.lock:
                    if lease_key in st.leases:
                        st.leases.pop(lease_key, None)
                        sig = st.consumer_sig_locked(now_mono)
                        if sig != st.last_consumer_sig:
                            st.last_consumer_sig = sig
                            changed = True

        # Upsert leases for wanted instances
        for k in wanted:
            st = self._get_state(k, create=True)
            assert st is not None
            with st.lock:
                st.leases[lease_key] = _LeaseRecord(
                    node_id=nid,
                    device_name=device_name or ("远端设备" if is_remote else "本机"),
                    peer_ip=peer_ip or "",
                    client_id=cid,
                    app_id=aid,
                    app_title=title,
                    is_remote=bool(is_remote),
                    expires_mono=exp,
                )
                sig = st.consumer_sig_locked(now_mono)
                if sig != st.last_consumer_sig:
                    st.last_consumer_sig = sig
                    changed = True

        if changed:
            self._notify_cluster("usage_lease_updated")

    def release_lease(
        self,
        *,
        node_id: str,
        client_id: str,
        app_id: Optional[str] = None,
    ) -> None:
        """Remove all leases owned by ``(node_id, client_id[, app_id])`` on THIS board."""
        nid = str(node_id or "local").strip() or "local"
        cid = str(client_id or "").strip()
        aid = (app_id or "").strip() if app_id else ""
        if not cid:
            return
        now_mono = time.monotonic()
        changed = False
        with self._lock:
            states = list(self._states.values())
        for st in states:
            with st.lock:
                removed = False
                for lk in list(st.leases.keys()):
                    if lk[0] == nid and lk[1] == cid and (not aid or lk[2] == aid):
                        st.leases.pop(lk, None)
                        removed = True
                if removed:
                    sig = st.consumer_sig_locked(now_mono)
                    if sig != st.last_consumer_sig:
                        st.last_consumer_sig = sig
                        changed = True
        if changed:
            self._notify_cluster("usage_lease_released")

    def _forward_peer_lease_async(
        self,
        peer_node_id: str,
        *,
        action: str,
        payload: Dict[str, Any],
    ) -> None:
        def _send() -> None:
            try:
                from app.core.compute.cluster import peek_cluster_manager
                cm = peek_cluster_manager()
                if cm is None:
                    return
                base = cm.get_peer_base_url(peer_node_id)
                url = f"{base}/api/cluster/usage/lease"
                if action == "delete":
                    cm.infer_http.delete(url, json=payload, timeout=(1.5, 3.0))
                else:
                    cm.infer_http.post(url, json=payload, timeout=(1.5, 3.0))
            except Exception as e:  # noqa: BLE001
                LOG.debug("forward peer lease (%s -> %s) failed: %s", action, peer_node_id, e)

        try:
            self._outbound_pool.submit(_send)
        except Exception:  # noqa: BLE001
            pass

    def handle_browser_heartbeat(
        self,
        *,
        client_id: str,
        app_id: str,
        app_title: str = "",
        targets: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Process a browser tab's usage heartbeat on THIS board.

        Splits ``targets`` (``local::...`` / ``peer::<node_id>::...``) into:
          * local leases stored in THIS board's usage manager, and
          * remote leases forwarded to the owning peer board(s).
        Returns the app's idle timer status for Requirement #5.
        """
        from app.core.compute.remote_session import parse_target_id

        cid = str(client_id or "").strip()
        aid = str(app_id or "").strip()
        title = (app_title or "").strip() or get_app_title(aid)
        if cid and aid:
            self.note_app_entered(cid, aid)

        local_meta = resolve_local_caller_meta(aid, title)
        local_targets: List[Tuple[str, int, int]] = []
        peer_targets_by_node: Dict[str, List[Tuple[str, int, int]]] = {}
        new_outbound: Set[Tuple[str, str, int, int]] = set()

        for raw in (targets or []):
            spec = parse_target_id(str(raw or ""))
            if spec is None or not spec.model_id:
                continue
            npu = -1 if spec.npu_index is None else int(spec.npu_index)
            rep = 0 if spec.replica is None else int(spec.replica)
            if spec.is_remote is True and spec.node_id:
                peer_targets_by_node.setdefault(spec.node_id, []).append(
                    (spec.model_id, npu, rep)
                )
                new_outbound.add((spec.node_id, spec.model_id, npu, rep))
            elif spec.is_remote is False:
                local_targets.append((spec.model_id, npu, rep))

        # 1. Update local leases on THIS board
        if cid and aid:
            self.update_lease(
                node_id=local_meta["node_id"],
                device_name=local_meta["device_name"],
                peer_ip=local_meta["peer_ip"],
                client_id=cid,
                app_id=aid,
                app_title=title,
                targets=local_targets,
                is_remote=False,
            )

            # 2. Forward remote leases to peer boards & release dropped peers
            key = (cid, aid)
            with self._outbound_lock:
                prev_outbound = self._outbound_peer_leases.get(key, set())
                prev_nodes = {x[0] for x in prev_outbound}
                if new_outbound:
                    self._outbound_peer_leases[key] = new_outbound
                else:
                    self._outbound_peer_leases.pop(key, None)

            for pnid, tlist in peer_targets_by_node.items():
                self._forward_peer_lease_async(
                    pnid,
                    action="post",
                    payload={
                        "node_id": local_meta["node_id"],
                        "device_name": local_meta["device_name"],
                        "peer_ip": local_meta["peer_ip"],
                        "client_id": cid,
                        "app_id": aid,
                        "app_title": title,
                        "targets": [
                            {"model_id": m, "npu_index": n, "replica": r}
                            for (m, n, r) in tlist
                        ],
                    },
                )
            for dropped_node in prev_nodes - set(peer_targets_by_node.keys()):
                self._forward_peer_lease_async(
                    dropped_node,
                    action="delete",
                    payload={
                        "node_id": local_meta["node_id"],
                        "client_id": cid,
                        "app_id": aid,
                    },
                )

        return self.get_app_idle_status(cid, aid)

    def handle_browser_release(
        self,
        *,
        client_id: str,
        app_id: Optional[str] = None,
    ) -> None:
        """Immediately release local & outbound remote leases for a browser tab."""
        cid = str(client_id or "").strip()
        aid = (app_id or "").strip() if app_id else ""
        if not cid:
            return
        local_meta = resolve_local_caller_meta(aid)
        self.release_lease(
            node_id=local_meta["node_id"],
            client_id=cid,
            app_id=aid or None,
        )
        # Clear entered timestamp for this client+app so re-entry starts fresh 5-min timer
        with self._app_lock:
            for k in list(self._client_app_entered.keys()):
                if k[0] == cid and (not aid or k[1] == aid):
                    self._client_app_entered.pop(k, None)

        to_release: List[Tuple[str, str]] = []
        with self._outbound_lock:
            for k in list(self._outbound_peer_leases.keys()):
                if k[0] == cid and (not aid or k[1] == aid):
                    items = self._outbound_peer_leases.pop(k, set())
                    for pnid in {x[0] for x in items}:
                        to_release.append((pnid, k[1]))
        for pnid, rel_aid in to_release:
            self._forward_peer_lease_async(
                pnid,
                action="delete",
                payload={
                    "node_id": local_meta["node_id"],
                    "client_id": cid,
                    "app_id": rel_aid,
                },
            )

    # Per-app Inference Activity (Requirement #5: 5-min idle auto-exit)
    def note_app_entered(self, client_id: str, app_id: str) -> None:
        if not client_id or not app_id:
            return
        with self._app_lock:
            self._client_app_entered.setdefault((client_id, app_id), time.monotonic())

    def record_app_infer_start(self, app_id: str) -> None:
        aid = (app_id or "").strip()
        if not aid or aid == "system":
            return
        now_m = time.monotonic()
        now_w = time.time()
        with self._app_lock:
            self._app_inflight[aid] = self._app_inflight.get(aid, 0) + 1
            self._app_last_infer_mono[aid] = now_m
            self._app_last_infer_wall[aid] = now_w

    def record_app_infer_end(self, app_id: str) -> None:
        aid = (app_id or "").strip()
        if not aid or aid == "system":
            return
        now_m = time.monotonic()
        now_w = time.time()
        with self._app_lock:
            cur = self._app_inflight.get(aid, 0)
            self._app_inflight[aid] = max(0, cur - 1)
            self._app_last_infer_mono[aid] = now_m
            self._app_last_infer_wall[aid] = now_w

    def get_app_idle_status(self, client_id: str, app_id: str) -> Dict[str, Any]:
        aid = (app_id or "").strip()
        now_m = time.monotonic()
        with self._app_lock:
            in_flight = int(self._app_inflight.get(aid, 0)) if aid else 0
            last_infer_m = self._app_last_infer_mono.get(aid, 0.0) if aid else 0.0
            last_infer_w = self._app_last_infer_wall.get(aid, 0.0) if aid else 0.0
            entered_m = self._client_app_entered.get((client_id, aid), now_m) if (client_id and aid) else now_m
        anchor = max(entered_m, last_infer_m)
        idle_s = 0.0 if in_flight > 0 else max(0.0, now_m - anchor)
        return {
            "ok": True,
            "app_id": aid,
            "in_flight": in_flight,
            "last_infer_at": last_infer_w,
            "idle_seconds": round(idle_s, 1),
            "idle_limit_seconds": IDLE_EXIT_SECONDS,
            "should_exit": (in_flight == 0 and idle_s >= IDLE_EXIT_SECONDS),
        }

    # Snapshots, Remote-Close Protection, and Instance Cleanup
    def instance_stats(
        self,
        model_id: str,
        npu_index: Optional[int] = None,
        replica: Optional[int] = None,
    ) -> Dict[str, Any]:
        key = normalize_inst_key(model_id, npu_index, replica)
        st = self._get_state(key, create=False)
        if st is None:
            return {"busy_pct": 0, "in_flight": 0, "queue_depth": 0, "consumers": []}
        now_m = time.monotonic()
        with st.lock:
            return st.snapshot_locked(now_m)

    def model_summary(
        self,
        model_id: str,
        npu_index: Optional[int] = None,
        replica: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Aggregate busyness & consumers across matching local instances of ``model_id``."""
        states = self._matching_states(model_id, npu_index=npu_index, replica=replica)
        if not states:
            return {"busy_pct": 0, "in_flight": 0, "queue_depth": 0, "consumers": []}
        now_m = time.monotonic()
        max_busy = 0
        total_inflight = 0
        total_queue = 0
        merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for st in states:
            with st.lock:
                sn = st.snapshot_locked(now_m)
            max_busy = max(max_busy, int(sn["busy_pct"]))
            total_inflight += int(sn["in_flight"])
            total_queue += int(sn["queue_depth"])
            for c in sn["consumers"]:
                k = (c["node_id"], c["app_id"])
                cur = merged.get(k)
                if cur is None:
                    merged[k] = dict(c)
                else:
                    cur["inferring"] = cur["inferring"] or c["inferring"]
                    cur["selected"] = cur["selected"] or c["selected"]
                    cur["queue_count"] = int(cur.get("queue_count") or 0) + int(c.get("queue_count") or 0)
        consumers = sorted(merged.values(), key=_consumer_sort_key)
        return {
            "busy_pct": max_busy,
            "in_flight": total_inflight,
            "queue_depth": total_queue,
            "consumers": consumers,
        }

    def model_consumers(
        self,
        model_id: str,
        npu_index: Optional[int] = None,
        replica: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        return self.model_summary(
            model_id, npu_index=npu_index, replica=replica
        )["consumers"]

    def clear_instance(
        self,
        model_id: str,
        npu_index: Optional[int] = None,
        replica: Optional[int] = None,
    ) -> None:
        states = self._matching_states(model_id, npu_index=npu_index, replica=replica)
        for st in states:
            with st.cond:
                for t in list(st.local_q):
                    t.aborted_reason = f"模型 {st.key[0]} 已被关闭"
                st.local_q.clear()
                for q in list(st.remote_qs.values()):
                    for t in list(q):
                        t.aborted_reason = f"模型 {st.key[0]} 已被关闭"
                st.remote_qs.clear()
                st.leases.clear()
                st.intervals.clear()
                st.active_start_mono = None
                st.active_runs.clear()
                st.last_consumer_sig = ""
                st.cond.notify_all()
            with self._lock:
                self._states.pop(st.key, None)


_MANAGER: Optional[ComputeUsageManager] = None
_MANAGER_LOCK = threading.Lock()


def get_usage_manager() -> ComputeUsageManager:
    global _MANAGER
    if _MANAGER is None:
        with _MANAGER_LOCK:
            if _MANAGER is None:
                _MANAGER = ComputeUsageManager()
    return _MANAGER
