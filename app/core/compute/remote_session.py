"""Cross-board HTTPS inference session implementing wdnai.LLMSession over /api/cluster/infer/*."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import socket
import struct
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from app.core.thinking import effective_thinking

LOG = logging.getLogger("compute_remote")

DEFAULT_INFER_TIMEOUT_S = 150.0
DEFAULT_CONTROL_TIMEOUT_S = 15.0
STREAM_READ_TIMEOUT_S = 45.0  # server emits ping every ~10s during long runs
CONNECT_TIMEOUT_S = 5.0

#: Allowlist of ``call_op`` verbs forwarded over HTTPS to a peer board.
ALLOWED_REMOTE_OPS = frozenset({
    "count_tokens",
    "set_thinking_mode",
    "reset",
    "avatar_release",
    "register_speaker",
    "unregister_speaker",
    "list_user_speakers",
})


# Target ID addressing
@dataclass(frozen=True)
class TargetSpec:
    """Parsed inference target (local instance, remote peer instance, or bare model)."""
    is_remote: Optional[bool]  # True = peer::, False = local::, None = bare model_id
    node_id: str
    model_id: str
    npu_index: Optional[int]
    replica: Optional[int]

    @property
    def raw_model_id(self) -> str:
        return self.model_id

    @property
    def kind(self) -> str:
        if self.is_remote is True:
            return "peer"
        if self.is_remote is False:
            return "local"
        return "plain"


def make_local_target_id(model_id: str, npu_index: int = -1, replica: int = 0) -> str:
    return f"local::{model_id}::{int(npu_index)}::{int(replica)}"


def make_peer_target_id(
    node_id: str, model_id: str, npu_index: int = -1, replica: int = 0,
) -> str:
    return f"peer::{node_id}::{model_id}::{int(npu_index)}::{int(replica)}"


def _parse_opt_int(raw: str) -> Optional[int]:
    raw = raw.strip()
    if not raw or raw.lower() in ("none", "null", "auto"):
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def parse_target_id(raw: Optional[str]) -> Optional[TargetSpec]:
    """Parse ``target_id`` or legacy ``model_id`` string into :class:`TargetSpec`.

    Accepted forms:
      * ``""`` / ``None`` -> ``None`` (auto-pick)
      * ``"peer::<node_id>::<model_id>[::<npu>[::<replica>]]"``
      * ``"local::<model_id>[::<npu>[::<replica>]]"``
      * ``"<model_id>"`` (legacy bare model id)
    """
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.startswith("peer::"):
        parts = s.split("::")
        if len(parts) < 3 or not parts[1].strip() or not parts[2].strip():
            return None
        node_id = parts[1].strip()
        model_id = parts[2].strip()
        npu = _parse_opt_int(parts[3]) if len(parts) >= 4 else None
        rep = _parse_opt_int(parts[4]) if len(parts) >= 5 else None
        return TargetSpec(
            is_remote=True,
            node_id=node_id,
            model_id=model_id,
            npu_index=npu,
            replica=rep,
        )
    if s.startswith("local::"):
        parts = s.split("::")
        if len(parts) < 2 or not parts[1].strip():
            return None
        model_id = parts[1].strip()
        npu = _parse_opt_int(parts[2]) if len(parts) >= 3 else None
        rep = _parse_opt_int(parts[3]) if len(parts) >= 4 else None
        return TargetSpec(
            is_remote=False,
            node_id="",
            model_id=model_id,
            npu_index=npu,
            replica=rep,
        )
    return TargetSpec(
        is_remote=None,
        node_id="",
        model_id=s,
        npu_index=None,
        replica=None,
    )


# HTTP Attachment Codecs (no /dev/shm paths across machines)
def _pack_video_frames(frames: List[bytes]) -> bytes:
    out = bytearray(struct.pack("<I", len(frames)))
    for f in frames:
        b = bytes(f)
        out += struct.pack("<I", len(b))
        out += b
    return bytes(out)


def _unpack_video_frames(blob: bytes) -> List[bytes]:
    if len(blob) < 4:
        return []
    n = struct.unpack_from("<I", blob, 0)[0]
    out: List[bytes] = []
    off = 4
    for _ in range(n):
        if off + 4 > len(blob):
            break
        ln = struct.unpack_from("<I", blob, off)[0]
        off += 4
        if off + ln > len(blob):
            break
        out.append(blob[off:off + ln])
        off += ln
    return out


def _encode_image_ndarray(arr: np.ndarray, *, lossless: bool = False, quality: int = 94) -> Dict[str, Any]:
    import cv2

    img = np.asarray(arr)
    use_png = lossless or (img.ndim == 3 and img.shape[2] == 4)
    if use_png:
        ok, buf = cv2.imencode(".png", img)
        mime = "image/png"
    else:
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        mime = "image/jpeg"
    if not ok:
        raise RuntimeError("cv2.imencode failed for remote HTTPS image attachment")
    return {
        "kind": "image",
        "mime_type": mime,
        "data_b64": base64.b64encode(buf.tobytes()).decode("ascii"),
    }


def _decode_image_b64(data_b64: str) -> Optional[np.ndarray]:
    import cv2

    raw = base64.b64decode(data_b64)
    arr = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
    if arr is None:
        return None
    if arr.ndim == 2:
        arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    return arr


def encode_http_attachments(
    attachments: Any, *, lossless_images: bool = False, image_quality: int = 94,
) -> List[Dict[str, Any]]:
    """Serialize ``wdnai`` attachments into JSON-safe dicts for HTTPS transport."""
    if attachments is None:
        return []
    if not isinstance(attachments, (list, tuple)):
        attachments = [attachments]

    from wdnai.attachment import (
        Attachment, AudioAttachment, ImageAttachment, TextAttachment,
    )

    out: List[Dict[str, Any]] = []
    for item in attachments:
        if isinstance(item, ImageAttachment):
            for img in item.images:
                out.append(_encode_image_ndarray(img, lossless=lossless_images, quality=image_quality))
        elif isinstance(item, TextAttachment):
            out.append({"kind": "text", "text": item.text or ""})
        elif isinstance(item, AudioAttachment):
            mime = getattr(item, "mime_type", "audio/wav") or "audio/wav"
            out.append({
                "kind": "audio",
                "mime_type": mime,
                "data_b64": base64.b64encode(bytes(item.data)).decode("ascii"),
            })
        elif isinstance(item, Attachment):
            if getattr(item, "images", None):
                for img in item.images:
                    out.append(_encode_image_ndarray(img, lossless=lossless_images, quality=image_quality))
            elif getattr(item, "text", None) is not None:
                out.append({"kind": "text", "text": str(item.text)})
            elif getattr(item, "data", None) is not None:
                mime = getattr(item, "mime_type", "audio/wav") or "audio/wav"
                out.append({
                    "kind": "audio",
                    "mime_type": mime,
                    "data_b64": base64.b64encode(bytes(item.data)).decode("ascii"),
                })
        elif isinstance(item, np.ndarray):
            out.append(_encode_image_ndarray(item, lossless=lossless_images, quality=image_quality))
        elif isinstance(item, (bytes, bytearray)):
            out.append({
                "kind": "audio",
                "mime_type": "audio/wav",
                "data_b64": base64.b64encode(bytes(item)).decode("ascii"),
            })
        elif isinstance(item, str):
            out.append({"kind": "text", "text": item})
        else:
            out.append({"kind": "text", "text": str(item)})
    return out


def decode_http_attachments(entries: Any) -> List[Any]:
    """Reconstruct ``wdnai`` attachment objects on the receiving board."""
    if not entries:
        return []
    from wdnai.attachment import AudioAttachment, ImageAttachment, TextAttachment

    out: List[Any] = []
    for entry in (entries if isinstance(entries, list) else [entries]):
        if isinstance(entry, str):
            out.append(TextAttachment(entry))
            continue
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "").lower()
        if kind == "text" or (not kind and entry.get("text") is not None):
            out.append(TextAttachment(str(entry.get("text") or "")))
        elif kind == "audio" and entry.get("data_b64"):
            raw = base64.b64decode(entry["data_b64"])
            out.append(AudioAttachment(raw, mime_type=str(entry.get("mime_type") or "audio/wav")))
        elif (kind == "image" or not kind) and entry.get("data_b64"):
            arr = _decode_image_b64(entry["data_b64"])
            if arr is not None:
                out.append(ImageAttachment(arr))
    return out


def encode_http_attachments_out(att_out: Any) -> List[Dict[str, Any]]:
    """Serialize ``attachments_out`` (images, audio, text, video) over HTTPS."""
    if not att_out:
        return []
    from wdnai.attachment import (
        AudioAttachment, ImageAttachment, TextAttachment, VideoAttachment,
    )

    out: List[Dict[str, Any]] = []
    for item in att_out:
        if isinstance(item, ImageAttachment):
            for img in item.images:
                out.append(_encode_image_ndarray(img, lossless=True))
        elif isinstance(item, TextAttachment):
            out.append({"kind": "text", "text": item.text or ""})
        elif isinstance(item, VideoAttachment):
            blob = _pack_video_frames(list(item.frames))
            out.append({
                "kind": "video",
                "data_b64": base64.b64encode(blob).decode("ascii"),
                "fps": float(getattr(item, "fps", 0.0) or 0.0),
                "width": int(getattr(item, "width", 0) or 0),
                "height": int(getattr(item, "height", 0) or 0),
                "n_frames": len(item.frames),
            })
        elif isinstance(item, AudioAttachment) or getattr(item, "data", None) is not None:
            data = getattr(item, "data", None)
            if data is not None:
                out.append({
                    "kind": "audio",
                    "mime_type": str(getattr(item, "mime_type", "audio/wav") or "audio/wav"),
                    "data_b64": base64.b64encode(bytes(data)).decode("ascii"),
                })
    return out


def decode_http_attachments_out(entries: Any) -> List[Any]:
    """Reconstruct ``attachments_out`` on the caller board."""
    if not entries:
        return []
    from wdnai.attachment import (
        AudioAttachment, ImageAttachment, TextAttachment, VideoAttachment,
    )

    out: List[Any] = []
    for entry in (entries if isinstance(entries, list) else [entries]):
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "").lower()
        if kind == "text" or (not kind and entry.get("text") is not None):
            out.append(TextAttachment(str(entry.get("text") or "")))
        elif kind == "video" and entry.get("data_b64"):
            raw = base64.b64decode(entry["data_b64"])
            frames = _unpack_video_frames(raw)
            if frames:
                out.append(VideoAttachment(
                    frames,
                    fps=float(entry.get("fps", 0.0) or 0.0),
                    width=int(entry.get("width", 0) or 0),
                    height=int(entry.get("height", 0) or 0),
                ))
        elif kind == "audio" and entry.get("data_b64"):
            raw = base64.b64decode(entry["data_b64"])
            out.append(AudioAttachment(raw, mime_type=str(entry.get("mime_type") or "audio/wav")))
        elif kind == "image" and entry.get("data_b64"):
            arr = _decode_image_b64(entry["data_b64"])
            if arr is not None:
                out.append(ImageAttachment(arr))
    return out


# ModelSpec resolution for remote models (even if not installed locally!)
_REMOTE_SPEC_CACHE: Dict[Tuple[str, str], Any] = {}
_REMOTE_SPEC_LOCK = threading.Lock()


_PURE_SPEC_FACTORY_MAP: Dict[str, str] = {
    "locate_anything": "_locate_anything_spec",
    "LocateAnything-3b": "_locate_anything_spec",
    "qwen3_5_vl_4b": "_qwen3_5_vl_spec",
    "qwen3.5-vl-4b": "_qwen3_5_vl_spec",
    "qwen3_5_vl_9b": "_qwen3_5_vl_9b_spec",
    "qwen3.5-vl-9b": "_qwen3_5_vl_9b_spec",
    "qwen3_vl_4b": "_qwen3vl_4b_spec",
    "qwen3-vl-4b": "_qwen3vl_4b_spec",
    "qwen3_vl_2b": "_qwen3vl_spec",
    "qwen2_5_vl_7b": "_qwen2_5vl_7b_spec",
    "qwen2_5_vl_3b": "_qwen2_5vl_spec",
    "depth_anything_v3": "_depth_anything_v3_spec",
    "DepthAnythingV3": "_depth_anything_v3_spec",
    "hy_mt_1_5": "_hy_mt_1_5_spec",
    "hy-mt-1-5": "_hy_mt_1_5_spec",
    "qwen3_4b": "_qwen3_4b_spec",
    "qwen3_1_7b": "_qwen3_spec",
    "qwen2_5_0_5b": "_qwen2_5_spec",
}

_FALLBACK_KIND_MAP: Dict[str, Tuple[str, str]] = {
    "qwenimage21": ("image", "qwen-image-2.1"),
    "qwen_image_21_512": ("image", "qwen-image-2.1"),
    "qwen3-tts": ("tts", "qwen3-tts"),
    "qwen3_tts": ("tts", "qwen3-tts"),
    "higgs-tts": ("higgs_tts", "higgs-v3"),
    "higgs_tts": ("higgs_tts", "higgs-v3"),
    "qwen3-asr": ("asr", "qwen3-asr"),
    "qwen3_asr": ("asr", "qwen3-asr"),
    "qwen2.5-omni-3b": ("omni", "qwen2.5-omni-3b"),
    "qwen_2_5_omni_3b": ("omni", "qwen2.5-omni-3b"),
    "qwen3-vl-embedding-2b": ("vlm_embed", "qwen3-vl-embedding-2b"),
    "qwen3_vl_embedding": ("vlm_embed", "qwen3-vl-embedding-2b"),
    "lite-avatar": ("avatar", "lite-avatar"),
    "lite_avatar": ("avatar", "lite-avatar"),
    "intern-decision-4b": ("decision", "intern-decision-4b"),
    "intern_decision_4b": ("decision", "intern-decision-4b"),
    "intern-decision-0.8b": ("decision", "intern-decision-0.8b"),
    "intern_decision_0_8b": ("decision", "intern-decision-0.8b"),
}


def build_remote_model_spec(model_id: str, spec_factory: str = "") -> Any:
    """Resolve a ``wdnai.ModelSpec`` for a model running on a remote peer.

    Works even when the caller board does NOT have the model weights installed
    on its own disk:
    1. Prefer local ``build_model_spec(model_id)`` if this board also has the
       model manifest & weights installed.
    2. Otherwise invoke the pure, file-free ``wdnai.model._*_spec()`` builder
       matching ``spec_factory`` or ``model_id`` (preserves exact ``kind``,
       ``chat_template``, ``max_context_len``, ``image_size``, and sampling
       options without checking local disk paths).
    3. Try ``wdnai.SystemLanguageModel.<spec_factory>()`` if it does not
       require local weight files.
    4. Final fallback: ``ModelSpec(name=model_id, kind=..., variant=...)``.
    """
    sf = (spec_factory or "").strip()
    cache_key = (model_id, sf)
    with _REMOTE_SPEC_LOCK:
        cached = _REMOTE_SPEC_CACHE.get(cache_key)
        if cached is not None:
            return cached

    spec = None
    try:
        from app.core.compute.workers import build_model_spec
        spec = build_model_spec(model_id)
    except Exception:  # noqa: BLE001
        spec = None

    if spec is None:
        pure_fn_name = _PURE_SPEC_FACTORY_MAP.get(sf) or _PURE_SPEC_FACTORY_MAP.get(model_id)
        if pure_fn_name:
            try:
                from wdnai import model as _wdnai_model
                fn = getattr(_wdnai_model, pure_fn_name, None)
                if callable(fn):
                    spec = fn()
            except Exception as e:  # noqa: BLE001
                LOG.debug("build_remote_model_spec(%s) pure builder %s failed: %s",
                          model_id, pure_fn_name, e)

    if spec is None and sf:
        try:
            from wdnai import SystemLanguageModel
            factory = getattr(SystemLanguageModel, sf, None)
            if callable(factory):
                spec = factory()
        except Exception as e:  # noqa: BLE001
            LOG.debug("build_remote_model_spec(%s, %s) factory failed: %s",
                      model_id, sf, e)

    if spec is None:
        from wdnai.model import ModelSpec
        kind, variant = (
            _FALLBACK_KIND_MAP.get(sf)
            or _FALLBACK_KIND_MAP.get(model_id)
            or ("llm", "remote")
        )
        spec = ModelSpec(name=model_id, kind=kind, variant=variant)

    with _REMOTE_SPEC_LOCK:
        _REMOTE_SPEC_CACHE[cache_key] = spec
    return spec


# RemoteHTTPSession (wdnai.LLMSession subclass)
def _get_llm_session_base():
    from wdnai.session import LLMSession
    return LLMSession


class RemoteHTTPSession(_get_llm_session_base()):
    """A :class:`wdnai.LLMSession` that executes inference on a remote LAN board
    over ``wdn-cluster`` HTTPS (``/api/cluster/infer/*``).

    Drop-in replacement for ``wdndds.LLMRPCSession``: supports ``respond``
    (with ``generating=``, ``tools=``, ``history=``, ``on_delta=``, and live
    ``tts_pcm_socket_path`` PCM streaming), ``embed_text``, ``embed_video``,
    ``render_avatar``, ``release_avatar``, ``call_op``, ``reset``, ``stop``,
    and ``close``.
    """

    def __init__(
        self,
        *,
        cluster: Any,
        node_id: str,
        model_id: str,
        npu_index: Optional[int] = None,
        replica: int = 0,
        device_name: str = "",
        peer_ip: str = "",
        spec_factory: str = "",
        infer_timeout_s: float = DEFAULT_INFER_TIMEOUT_S,
        control_timeout_s: float = DEFAULT_CONTROL_TIMEOUT_S,
    ) -> None:
        spec = build_remote_model_spec(model_id, spec_factory=spec_factory)
        super().__init__(spec, npu=None, device_id=None)
        self._cluster = cluster
        self.node_id = str(node_id)
        self.model_id = str(model_id)
        self.npu_index = npu_index
        self.replica = int(replica or 0)
        self.device_name = device_name or node_id
        self.peer_ip = peer_ip or ""
        self.is_remote = True
        self.target_id = make_peer_target_id(
            self.node_id, self.model_id,
            self.npu_index if self.npu_index is not None else -1,
            self.replica,
        )
        self.service_name = f"https://{self.device_name}@{self.peer_ip}/{self.model_id}"
        self._infer_timeout_s = max(30.0, float(infer_timeout_s or DEFAULT_INFER_TIMEOUT_S))
        self._control_timeout_s = max(5.0, float(control_timeout_s or DEFAULT_CONTROL_TIMEOUT_S))
        self._closed = False
        self.last_perf: Dict[str, Any] = {}
        self._inflight = 0
        self._active_stream_id: str = ""
        self._state_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix=f"wdn-http-infer-{model_id[:16]}",
        )

    def _base_url(self) -> str:
        return self._cluster.get_peer_base_url(self.node_id)

    def _http(self):
        return self._cluster.infer_http

    def _target_body(self, caller: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if caller is None:
            try:
                from app.core.compute.usage import resolve_local_caller_meta
                caller = resolve_local_caller_meta()
            except Exception:  # noqa: BLE001
                caller = {}
        return {
            "model_id": self.model_id,
            "npu_index": self.npu_index,
            "replica": self.replica,
            "caller": caller,
        }

    # respond() thinking-mode enforcement (matches proxy.py)
    async def respond(self, prompt: Any = None, *args: Any, **kwargs: Any) -> Any:
        desired = effective_thinking(kwargs.get("enable_thinking", False))
        kwargs["enable_thinking"] = desired
        return await super().respond(prompt, *args, **kwargs)

    # Core transport seam
    async def _dispatch(
        self,
        prompt: str,
        attachments: List[Any],
        *,
        on_delta: Optional[Callable[[str], None]] = None,
        **overrides: Any,
    ) -> Tuple[str, List[Any]]:
        if self._closed:
            raise RuntimeError("remote session is closed")

        opts = dict(overrides)
        # If caller asked for streaming TTS PCM via a local AF_UNIX socket,
        # never send that local path to the peer — instead ask the peer to
        # stream audio_chunk NDJSON frames and bridge them into our local socket.
        local_pcm_sock_path = opts.pop("tts_pcm_socket_path", None)
        if not isinstance(local_pcm_sock_path, str):
            local_pcm_sock_path = None
        stream_audio = bool(local_pcm_sock_path)

        # Strip caller-local filesystem paths and non-JSON-serializable callbacks
        # so remote workers return images/audio via HTTPS attachments_out instead
        # of writing to the remote board's local filesystem.
        opts.pop("output_dir", None)
        opts.pop("on_audio_chunk", None)
        opts.pop("on_step", None)

        from app.core.compute.usage import get_usage_manager, resolve_local_caller_meta
        caller_meta = resolve_local_caller_meta()
        caller_app = str(caller_meta.get("app_id") or "")
        usage = get_usage_manager()

        stream_id = uuid.uuid4().hex[:16]
        payload = {
            **self._target_body(caller=caller_meta),
            "prompt": prompt,
            "attachments": encode_http_attachments(attachments),
            "options": opts,
            "stream": bool(on_delta is not None),
            "stream_audio": stream_audio,
            "stream_id": stream_id,
            "timeout_s": self._infer_timeout_s,
        }

        with self._state_lock:
            self._inflight += 1
            self._active_stream_id = stream_id
        if caller_app and caller_app != "system":
            usage.record_app_infer_start(caller_app)
        self.last_perf = {}
        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                self._executor,
                lambda: self._dispatch_sync(
                    payload,
                    on_delta=on_delta,
                    local_pcm_sock_path=local_pcm_sock_path,
                ),
            )
        finally:
            if caller_app and caller_app != "system":
                usage.record_app_infer_end(caller_app)
            with self._state_lock:
                self._inflight = max(0, self._inflight - 1)
                if self._active_stream_id == stream_id:
                    self._active_stream_id = ""

    def _dispatch_sync(
        self,
        payload: Dict[str, Any],
        *,
        on_delta: Optional[Callable[[str], None]],
        local_pcm_sock_path: Optional[str],
    ) -> Tuple[str, List[Any]]:
        url = f"{self._base_url()}/api/cluster/infer/dispatch"
        pcm_sock: Optional[socket.socket] = None
        if local_pcm_sock_path:
            try:
                pcm_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                pcm_sock.settimeout(2.0)
                pcm_sock.connect(local_pcm_sock_path)
            except Exception as e:  # noqa: BLE001
                LOG.debug("remote TTS local pcm socket connect failed (%s): %s",
                          local_pcm_sock_path, e)
                if pcm_sock is not None:
                    try:
                        pcm_sock.close()
                    except Exception:  # noqa: BLE001
                        pass
                    pcm_sock = None

        t0 = time.monotonic()
        try:
            with self._http().post(
                url,
                json=payload,
                stream=True,
                timeout=(CONNECT_TIMEOUT_S, max(STREAM_READ_TIMEOUT_S, self._infer_timeout_s + 15.0)),
            ) as resp:
                if not resp.ok:
                    detail = self._extract_http_error(resp)
                    raise RuntimeError(
                        f"远端推理失败 ({self.device_name}@{self.peer_ip}, HTTP {resp.status_code}): {detail}"
                    )

                ctype = (resp.headers.get("content-type") or "").lower()
                if "ndjson" in ctype:
                    return self._consume_ndjson(resp, on_delta=on_delta, pcm_sock=pcm_sock, t0=t0)

                data = resp.json()
                return self._parse_dispatch_result(data)
        except RuntimeError:
            raise
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                f"远端推理连接失败 ({self.device_name}@{self.peer_ip} · {self.model_id}): {e}"
            ) from e
        finally:
            if pcm_sock is not None:
                try:
                    pcm_sock.close()
                except Exception:  # noqa: BLE001
                    pass

    def _consume_ndjson(
        self,
        resp: Any,
        *,
        on_delta: Optional[Callable[[str], None]],
        pcm_sock: Optional[socket.socket],
        t0: float,
    ) -> Tuple[str, List[Any]]:
        final_data: Optional[Dict[str, Any]] = None
        for raw_line in resp.iter_lines(chunk_size=1024, decode_unicode=True):
            if not raw_line:
                continue
            try:
                ev = json.loads(raw_line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            ev_type = ev.get("type")
            if ev_type == "ping":
                if (time.monotonic() - t0) > (self._infer_timeout_s + 30.0):
                    raise RuntimeError(
                        f"远端推理超时 ({self.device_name}@{self.peer_ip} · {self.model_id})"
                    )
                continue
            if ev_type == "delta":
                delta = ev.get("text")
                if on_delta is not None and isinstance(delta, str) and delta:
                    try:
                        on_delta(delta)
                    except Exception:  # noqa: BLE001
                        LOG.debug("remote on_delta raised", exc_info=True)
                continue
            if ev_type == "audio_chunk":
                b64 = ev.get("data_b64")
                if pcm_sock is not None and isinstance(b64, str) and b64:
                    try:
                        pcm_sock.sendall(base64.b64decode(b64))
                    except Exception:  # noqa: BLE001
                        pass
                continue
            if ev_type == "error":
                raise RuntimeError(
                    f"远端模型错误 ({self.device_name}@{self.peer_ip} · {self.model_id}): "
                    f"{ev.get('error', 'unknown')}"
                )
            if ev_type == "done":
                final_data = ev
                break

        if final_data is None:
            raise RuntimeError(
                f"远端推理流意外中断 ({self.device_name}@{self.peer_ip} · {self.model_id})"
            )
        return self._parse_dispatch_result(final_data)

    def _parse_dispatch_result(self, data: Dict[str, Any]) -> Tuple[str, List[Any]]:
        if not isinstance(data, dict):
            raise RuntimeError(f"远端推理返回格式非法: {data!r:.120}")
        if data.get("status") == "error":
            raise RuntimeError(
                f"远端模型错误 ({self.device_name}@{self.peer_ip} · {self.model_id}): "
                f"{data.get('error', 'unknown')}"
            )
        perf = data.get("perf")
        self.last_perf = {
            str(k): v for k, v in perf.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        } if isinstance(perf, dict) else {}
        if data.get("stopped"):
            raise RuntimeError(
                f"RemoteHTTPSession[{self.device_name}@{self.peer_ip}/{self.model_id}]: generation stopped"
            )
        text = str(data.get("text") or "")
        atts_out = decode_http_attachments_out(data.get("attachments_out"))
        return text, atts_out

    @staticmethod
    def _extract_http_error(resp: Any) -> str:
        try:
            body = resp.json()
            if isinstance(body, dict):
                return str(body.get("detail") or body.get("error") or body)
            return str(body)
        except Exception:  # noqa: BLE001
            return (resp.text or "").strip()[:300] or f"HTTP {resp.status_code}"

    # Embedding / Avatar / Control ops
    def embed_text(self, text: str) -> np.ndarray:
        from app.core.compute.usage import get_usage_manager, resolve_local_caller_meta
        caller_meta = resolve_local_caller_meta()
        caller_app = str(caller_meta.get("app_id") or "")
        usage = get_usage_manager()
        url = f"{self._base_url()}/api/cluster/infer/embed-text"
        if caller_app and caller_app != "system":
            usage.record_app_infer_start(caller_app)
        try:
            try:
                resp = self._http().post(
                    url,
                    json={**self._target_body(caller=caller_meta), "text": str(text or "")},
                    timeout=(CONNECT_TIMEOUT_S, self._infer_timeout_s),
                )
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(
                    f"远端 embed_text 连接失败 ({self.device_name}@{self.peer_ip}): {e}"
                ) from e
            if not resp.ok:
                raise RuntimeError(
                    f"远端 embed_text 失败 ({self.device_name}@{self.peer_ip}): "
                    f"{self._extract_http_error(resp)}"
                )
            data = resp.json()
            if data.get("status") == "error":
                raise RuntimeError(f"远端 embed_text 错误: {data.get('error')}")
            return np.asarray(data.get("vec") or [], dtype=np.float32).reshape(-1)
        finally:
            if caller_app and caller_app != "system":
                usage.record_app_infer_end(caller_app)

    def embed_video(self, frames: List[np.ndarray], prompt: str = "") -> np.ndarray:
        from app.core.compute.usage import get_usage_manager, resolve_local_caller_meta
        caller_meta = resolve_local_caller_meta()
        caller_app = str(caller_meta.get("app_id") or "")
        usage = get_usage_manager()
        encoded: List[Any] = []
        for f in frames:
            if isinstance(f, str):
                encoded.append({"kind": "image", "mime_type": "image/jpeg", "data_b64": f})
            else:
                encoded.append(_encode_image_ndarray(np.asarray(f), lossless=False, quality=92))
        url = f"{self._base_url()}/api/cluster/infer/embed-video"
        if caller_app and caller_app != "system":
            usage.record_app_infer_start(caller_app)
        try:
            try:
                resp = self._http().post(
                    url,
                    json={
                        **self._target_body(caller=caller_meta),
                        "frames": encoded,
                        "prompt": str(prompt or ""),
                    },
                    timeout=(CONNECT_TIMEOUT_S, self._infer_timeout_s),
                )
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(
                    f"远端 embed_video 连接失败 ({self.device_name}@{self.peer_ip}): {e}"
                ) from e
            if not resp.ok:
                raise RuntimeError(
                    f"远端 embed_video 失败 ({self.device_name}@{self.peer_ip}): "
                    f"{self._extract_http_error(resp)}"
                )
            data = resp.json()
            if data.get("status") == "error":
                raise RuntimeError(f"远端 embed_video 错误: {data.get('error')}")
            return np.asarray(data.get("vec") or [], dtype=np.float32).reshape(-1)
        finally:
            if caller_app and caller_app != "system":
                usage.record_app_infer_end(caller_app)

    def render_avatar(
        self,
        audio: bytes,
        *,
        avatar_id: str,
        fps: int = 30,
        stride: float = 1.0,
        sample_rate: int = 16000,
        n_channels: int = 1,
        sample_width: int = 2,
        out_dir: Optional[str] = None,
        frame_offset: int = 0,
        tail_pad: bool = True,
        release_after: bool = False,
        timeout_ms: Optional[int] = None,
    ):
        from wdnai.attachment import VideoAttachment

        timeout_s = (
            max(10.0, timeout_ms / 1000.0)
            if timeout_ms is not None
            else self._infer_timeout_s
        )
        from app.core.compute.usage import get_usage_manager, resolve_local_caller_meta
        caller_meta = resolve_local_caller_meta()
        caller_app = str(caller_meta.get("app_id") or "")
        usage = get_usage_manager()
        url = f"{self._base_url()}/api/cluster/infer/avatar-render"
        body = {
            **self._target_body(caller=caller_meta),
            "audio_b64": base64.b64encode(bytes(audio)).decode("ascii"),
            "avatar_id": avatar_id,
            "fps": int(fps),
            "stride": float(stride),
            "sample_rate": int(sample_rate),
            "n_channels": int(n_channels),
            "sample_width": int(sample_width),
            "frame_offset": int(frame_offset),
            "tail_pad": bool(tail_pad),
            "release_after": bool(release_after),
        }
        with self._state_lock:
            self._inflight += 1
        if caller_app and caller_app != "system":
            usage.record_app_infer_start(caller_app)
        try:
            resp = self._http().post(
                url,
                json=body,
                timeout=(CONNECT_TIMEOUT_S, timeout_s),
            )
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                f"远端数字人渲染连接失败 ({self.device_name}@{self.peer_ip}): {e}"
            ) from e
        finally:
            if caller_app and caller_app != "system":
                usage.record_app_infer_end(caller_app)
            with self._state_lock:
                self._inflight = max(0, self._inflight - 1)

        if not resp.ok:
            raise RuntimeError(
                f"远端数字人渲染失败 ({self.device_name}@{self.peer_ip}): "
                f"{self._extract_http_error(resp)}"
            )
        data = resp.json()
        if data.get("status") == "error":
            raise RuntimeError(f"远端数字人渲染错误: {data.get('error')}")

        summary = data.get("summary") or {}
        video_dict = data.get("video")
        video = None
        if isinstance(video_dict, dict) and video_dict.get("data_b64"):
            frames = _unpack_video_frames(base64.b64decode(video_dict["data_b64"]))
            if out_dir and frames:
                # Write received JPEG frames into the caller's local out_dir
                # matching digital_human's {:05d}.jpg naming convention.
                os.makedirs(out_dir, exist_ok=True)
                for idx, jpg in enumerate(frames):
                    dst = os.path.join(out_dir, f"{int(frame_offset) + idx:05d}.jpg")
                    tmp = dst + ".part.jpg"
                    with open(tmp, "wb") as fh:
                        fh.write(jpg)
                    os.replace(tmp, dst)
            if frames:
                video = VideoAttachment(
                    frames,
                    fps=float(video_dict.get("fps", fps) or fps),
                    width=int(video_dict.get("width", 0) or 0),
                    height=int(video_dict.get("height", 0) or 0),
                )
        if video is None and not out_dir:
            raise RuntimeError("远端数字人渲染未返回视频帧序列")
        return summary, video

    def release_avatar(self, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
        reply = self.call_op("avatar_release", {}, timeout_ms=timeout_ms, idempotent=True)
        text = reply.get("text") or ""
        try:
            return json.loads(text) if text else reply
        except ValueError:
            return {"raw": text}

    def call_op(
        self,
        op: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        timeout_ms: Optional[int] = None,
        idempotent: bool = True,
    ) -> Dict[str, Any]:
        del idempotent
        timeout_s = (
            max(5.0, timeout_ms / 1000.0)
            if timeout_ms is not None
            else self._control_timeout_s
        )
        url = f"{self._base_url()}/api/cluster/infer/op"
        try:
            resp = self._http().post(
                url,
                json={**self._target_body(), "op": op, "payload": dict(payload or {})},
                timeout=(CONNECT_TIMEOUT_S, timeout_s),
            )
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                f"远端 op={op} 连接失败 ({self.device_name}@{self.peer_ip}): {e}"
            ) from e
        if not resp.ok:
            raise RuntimeError(
                f"远端 op={op} 失败 ({self.device_name}@{self.peer_ip}): "
                f"{self._extract_http_error(resp)}"
            )
        data = resp.json()
        if isinstance(data, dict) and data.get("status") == "error":
            raise RuntimeError(
                f"远端 op={op} 错误 ({self.device_name}@{self.peer_ip}): "
                f"{data.get('error', 'unknown')}"
            )
        return data if isinstance(data, dict) else {"status": "ok", "result": data}

    def reset(self) -> None:
        try:
            self.call_op("reset", {}, timeout_ms=int(self._control_timeout_s * 1000))
        except Exception as e:  # noqa: BLE001
            LOG.debug("remote reset(%s) failed: %s", self.target_id, e)

    def stop(self) -> None:
        with self._state_lock:
            stream_id = self._active_stream_id
        try:
            url = f"{self._base_url()}/api/cluster/infer/stop"
            self._http().post(
                url,
                json={**self._target_body(), "stream_id": stream_id},
                timeout=(2.0, 5.0),
            )
        except Exception as e:  # noqa: BLE001
            LOG.debug("remote stop(%s) failed: %s", self.target_id, e)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._executor.shutdown(wait=False)
        except Exception:  # noqa: BLE001
            pass
