"""Runtime configuration defaults and JSON loading."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .network import DEFAULT_EXCLUDES


@dataclass(frozen=True)
class Config:
    stability_seconds: float = 4.0
    collection_seconds: float = 8.0
    boot_deadline_seconds: float = 25.0
    poll_seconds: float = 2.0
    sink_pattern: str = r"^alsa_output\..*es8388.*sink$"
    volume_floor: float = 0.7
    audio_runtime_dir: str = "/run/user/1000"
    work_dir: str = "/run/wdn-ip-announce"
    control_socket: str = "/run/wdn-ip-announce/control.sock"
    tts_bin: str = "/opt/wdn-ip-announce-tts/venv/bin/piper"
    tts_model: str = "/opt/wdn-ip-announce-tts/models/zh_CN-huayan-medium.onnx"
    tts_model_config: str = (
        "/opt/wdn-ip-announce-tts/models/zh_CN-huayan-medium.onnx.json"
    )
    tts_length_scale: float = 1.0
    tts_timeout_seconds: float = 30.0
    tts_sentence_pause_seconds: float = 0.30
    tts_nine_slowdown: float = 2.0
    tts_nine_dot_asset: str = (
        "/opt/wdn-ip-announce-tts/assets/nine_dot.wav"
    )
    tts_dian_asset: str = "/opt/wdn-ip-announce-tts/assets/dian.wav"
    extra_interfaces: tuple[str, ...] = ()
    exclude_interfaces: tuple[str, ...] = DEFAULT_EXCLUDES


def load_config(path: str | None) -> Config:
    if not path:
        return Config()
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("配置文件顶层必须是 JSON 对象")
    allowed = set(Config.__dataclass_fields__)
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"未知配置项: {', '.join(sorted(unknown))}")
    data = dict(raw)
    if "extra_interfaces" in data:
        data["extra_interfaces"] = tuple(str(x) for x in data["extra_interfaces"])
    if "exclude_interfaces" in data:
        data["exclude_interfaces"] = tuple(str(x) for x in data["exclude_interfaces"])
    config = Config(**data)
    if config.stability_seconds < 0 or config.boot_deadline_seconds <= 0:
        raise ValueError("时间参数必须为非负数，截止时间必须大于 0")
    if not (0.0 <= config.volume_floor <= 1.0):
        raise ValueError("volume_floor 必须在 0 与 1 之间")
    if config.poll_seconds <= 0:
        raise ValueError("poll_seconds 必须大于 0")
    if config.tts_length_scale <= 0 or config.tts_timeout_seconds <= 0:
        raise ValueError("TTS 语速系数和超时必须大于 0")
    if config.tts_sentence_pause_seconds < 0:
        raise ValueError("TTS 点后停顿不能为负")
    if config.tts_nine_slowdown < 1.0:
        raise ValueError("TTS 数字九放慢倍数不能小于 1")
    return config
