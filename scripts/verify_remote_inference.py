#!/usr/bin/env python3
"""Unit tests for cross-board HTTPS inference (remote_session.py & compute endpoints).

Runs locally without needing NPU hardware or live boards.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Import directly without requiring wdnai installed on host workstation by stubbing if absent
try:
    import wdnai  # noqa: F401
except ImportError:
    import types

    class _FakeLLMSession:
        def __init__(self, spec=None, **kw):
            self.spec = spec
            self.history = []

        def reset(self):
            self.history = []

        def stop(self):
            pass

        def close(self):
            pass

    class _FakeAttachment:
        def __init__(self, data: Any, kind: str = "image", meta: Any = None):
            self.data = data
            self.kind = kind
            self.meta = meta

    class _FakeModelSpec:
        def __init__(self, name="test", kind="llm", max_context_len=4096):
            self.name = name
            self.kind = kind
            self.max_context_len = max_context_len

    class _FakeSLM:
        @staticmethod
        def qwen3_5_vl_4b():
            return _FakeModelSpec("qwen3.5-vl-4b", "vlm")

    fake_wdnai = types.ModuleType("wdnai")
    fake_wdnai.LLMSession = _FakeLLMSession
    fake_wdnai.Attachment = _FakeAttachment
    fake_wdnai.ModelSpec = _FakeModelSpec
    fake_wdnai.SystemLanguageModel = _FakeSLM
    sys.modules["wdnai"] = fake_wdnai

import requests

from app.core.compute.remote_session import (
    RemoteHTTPSession,
    decode_http_attachments,
    decode_http_attachments_out,
    encode_http_attachments,
    encode_http_attachments_out,
    make_local_target_id,
    make_peer_target_id,
    parse_target_id,
)


def test_target_ids():
    loc = make_local_target_id("qwen3.5-vl-4b", 1, 2)
    assert loc == "local::qwen3.5-vl-4b::1::2", loc
    p_loc = parse_target_id(loc)
    assert p_loc.kind == "local"
    assert p_loc.model_id == "qwen3.5-vl-4b"
    assert p_loc.npu_index == 1
    assert p_loc.replica == 2

    peer = make_peer_target_id("91ba79329c761731", "LocateAnything-3b", 0, 1)
    assert peer == "peer::91ba79329c761731::LocateAnything-3b::0::1", peer
    p_peer = parse_target_id(peer)
    assert p_peer.kind == "peer"
    assert p_peer.node_id == "91ba79329c761731"
    assert p_peer.model_id == "LocateAnything-3b"
    assert p_peer.npu_index == 0
    assert p_peer.replica == 1

    plain = parse_target_id("qwen3-tts")
    assert plain.kind == "plain"
    assert plain.model_id == "qwen3-tts"
    print("  [PASS] target_id roundtrip")


def test_attachment_codecs():
    from wdnai.attachment import (
        AudioAttachment,
        ImageAttachment,
        TextAttachment,
        VideoAttachment,
    )

    img = np.zeros((32, 48, 3), dtype=np.uint8)
    img[:, :, 2] = 200
    att_in = [
        TextAttachment("hello text"),
        ImageAttachment(img),
        AudioAttachment(b"RIFF\x00\x00WAVE", mime_type="audio/wav"),
    ]
    wire = encode_http_attachments(att_in)
    assert len(wire) == 3
    decoded = decode_http_attachments(wire)
    assert len(decoded) == 3
    assert decoded[0].kind == "text" and decoded[0].text == "hello text"
    assert decoded[1].kind == "image" and decoded[1].images[0].shape == (32, 48, 3)
    assert decoded[2].kind == "audio" and decoded[2].data == b"RIFF\x00\x00WAVE"

    # Output lossless PNG + WAV bytes + text logits + VideoAttachment
    att_out = [
        ImageAttachment(img),
        AudioAttachment(b"RIFF\x00\x00WAVE", mime_type="audio/wav"),
        TextAttachment('{"yes": 0.9}'),
        VideoAttachment([b"\xff\xd8\xff\xd9", b"\xff\xd8\x00\xd9"], fps=25.0, width=48, height=32),
    ]
    wire_out = encode_http_attachments_out(att_out)
    dec_out = decode_http_attachments_out(wire_out)
    assert len(dec_out) == 4
    assert dec_out[0].kind == "image" and np.array_equal(dec_out[0].images[0], img)
    assert dec_out[1].kind == "audio" and dec_out[1].data == b"RIFF\x00\x00WAVE"
    assert dec_out[2].kind == "text" and dec_out[2].text == '{"yes": 0.9}'
    assert dec_out[3].kind == "video" and len(dec_out[3].frames) == 2 and dec_out[3].fps == 25.0
    print("  [PASS] HTTP attachment codecs (text/image/audio/video/PNG)")


def test_remote_http_session_end_to_end():
    received_reqs: List[Dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            received_reqs.append({"path": self.path, "body": body})

            if self.path == "/api/cluster/infer/dispatch":
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                # Emit ping, deltas, audio_chunk, and done
                self.wfile.write((json.dumps({"type": "ping"}) + "\n").encode())
                self.wfile.write((json.dumps({"type": "delta", "text": "Hel"}) + "\n").encode())
                self.wfile.write((json.dumps({"type": "delta", "text": "lo!"}) + "\n").encode())
                if body.get("stream_audio"):
                    pcm = np.array([0.1, -0.2, 0.3, -0.4], dtype="<f4")
                    hdr = struct.pack("<III", 24000, 1, 4)
                    self.wfile.write((json.dumps({
                        "type": "audio_chunk",
                        "data_b64": base64.b64encode(hdr + pcm.tobytes()).decode("ascii"),
                    }) + "\n").encode())
                self.wfile.write((json.dumps({
                    "type": "done",
                    "text": "Hello!",
                    "attachments_out": [{"kind": "text", "text": "meta"}],
                    "perf": {"ttft_ms": 12.5, "tokens_per_sec": 30.0},
                }) + "\n").encode())
                self.wfile.flush()
                return

            if self.path == "/api/cluster/infer/embed-text":
                self._json(200, {"status": "ok", "vec": [0.5, 0.25, -0.75]})
                return

            if self.path == "/api/cluster/infer/embed-video":
                self._json(200, {"status": "ok", "vec": [1.0, 2.0]})
                return

            if self.path == "/api/cluster/infer/avatar-render":
                from app.core.compute.remote_session import _pack_video_frames
                blob = _pack_video_frames([b"\xff\xd8\xff\xd9"])
                self._json(200, {
                    "status": "ok",
                    "summary": {"num_frames": 1, "fps": 25.0},
                    "video": {
                        "data_b64": base64.b64encode(blob).decode("ascii"),
                        "fps": 25.0,
                        "width": 64,
                        "height": 64,
                    },
                })
                return

            if self.path == "/api/cluster/infer/op":
                self._json(200, {"status": "ok", "reply": {"echo": body.get("op")}})
                return

            if self.path == "/api/cluster/infer/stop":
                self._json(200, {"ok": True})
                return

            self._json(404, {"detail": "not found"})

        def _json(self, status: int, data: dict):
            raw = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        class _FakeCluster:
            def __init__(self, base_url: str):
                self._base = base_url
                self.infer_http = requests.Session()

            def get_peer_base_url(self, nid: str) -> str:
                return self._base

        sess = RemoteHTTPSession(
            cluster=_FakeCluster(f"http://127.0.0.1:{port}"),
            node_id="peer1234",
            device_name="TZnYjPFg",
            peer_ip="127.0.0.1",
            model_id="qwen3.5-vl-4b",
            npu_index=0,
            replica=0,
            spec_factory="qwen3_5_vl_4b",
            infer_timeout_s=30.0,
        )

        # 1. Dispatch with streaming delta + audio UDS bridge + output_dir stripped
        uds_path = f"/tmp/wdn-test-pcm-{os.getpid()}-{time.time_ns()}.sock"
        if os.path.exists(uds_path):
            os.unlink(uds_path)
        uds_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        uds_srv.bind(uds_path)
        uds_srv.listen(1)
        uds_srv.settimeout(5.0)
        got_pcm: List[tuple] = []

        def _read_uds():
            conn, _ = uds_srv.accept()
            with conn:
                hdr = conn.recv(12)
                sr, ch, n = struct.unpack("<III", hdr)
                raw = conn.recv(n * ch * 4)
                got_pcm.append((sr, ch, n, np.frombuffer(raw, dtype="<f4")))

        t_uds = threading.Thread(target=_read_uds, daemon=True)
        t_uds.start()

        deltas: List[str] = []
        text, atts = asyncio.run(sess._dispatch(
            "hi",
            [],
            on_delta=lambda c: deltas.append(c),
            tts_pcm_socket_path=uds_path,
            output_dir="/should/be/stripped",
        ))
        t_uds.join(timeout=3.0)
        uds_srv.close()
        try:
            os.unlink(uds_path)
        except OSError:
            pass

        assert text == "Hello!", text
        assert "".join(deltas) == "Hello!", deltas
        assert len(atts) == 1 and atts[0].text == "meta"
        assert sess.last_perf.get("ttft_ms") == 12.5
        assert len(got_pcm) == 1 and got_pcm[0][0] == 24000 and got_pcm[0][2] == 4
        dispatch_req = [r for r in received_reqs if r["path"] == "/api/cluster/infer/dispatch"][0]
        assert "output_dir" not in dispatch_req["body"]["options"]
        assert "tts_pcm_socket_path" not in dispatch_req["body"]["options"]
        assert dispatch_req["body"]["stream_audio"] is True

        # 2. embed_text & embed_video
        v1 = sess.embed_text("cat")
        assert np.allclose(v1, [0.5, 0.25, -0.75])
        v2 = sess.embed_video([np.zeros((16, 16, 3), dtype=np.uint8)])
        assert np.allclose(v2, [1.0, 2.0])

        # 3. render_avatar writes {:05d}.jpg to out_dir
        with tempfile.TemporaryDirectory() as td:
            summary, video = sess.render_avatar(b"\x00\x00" * 160, avatar_id="av1", out_dir=td)
            assert summary["num_frames"] == 1
            assert video is not None and len(video.frames) == 1
            assert (Path(td) / "00000.jpg").read_bytes() == b"\xff\xd8\xff\xd9"

        # 4. call_op & stop
        op_res = sess.call_op("avatar_release", {"avatar_id": "av1"})
        assert op_res.get("reply") == {"echo": "avatar_release"}
        sess.stop()
        assert any(r["path"] == "/api/cluster/infer/stop" for r in received_reqs)
        print("  [PASS] RemoteHTTPSession dispatch/UDS/embed/avatar/op/stop")
    finally:
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    print("Running verify_remote_inference.py ...")
    test_target_ids()
    test_attachment_codecs()
    test_remote_http_session_end_to_end()
    print("ALL TESTS PASSED")
