"""PipeWire playback with temporary unmute and volume-floor handling."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

LOG = logging.getLogger(__name__)


class AudioUnavailable(RuntimeError):
    pass


class PlaybackError(RuntimeError):
    pass


@dataclass(frozen=True)
class Sink:
    node_id: int
    name: str


@dataclass(frozen=True)
class VolumeState:
    volume: float
    muted: bool


class PipeWireAudio:
    def __init__(
        self,
        *,
        sink_pattern: str,
        volume_floor: float = 0.7,
        runtime_dir: str = "/run/user/1000",
    ) -> None:
        self._sink_re = re.compile(sink_pattern)
        self.volume_floor = max(0.0, min(1.0, volume_floor))
        self.runtime_dir = runtime_dir

    @property
    def socket_path(self) -> Path:
        return Path(self.runtime_dir) / "pipewire-0"

    def _run(
        self,
        argv: list[str],
        *,
        timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise AudioUnavailable(f"缺少命令 {argv[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise PlaybackError(f"{argv[0]} 超时") from exc
        except OSError as exc:
            raise AudioUnavailable(f"{argv[0]} 无法执行: {exc}") from exc

    def find_sink(self) -> Sink:
        if not self.socket_path.exists():
            raise AudioUnavailable(f"PipeWire 尚未就绪: {self.socket_path}")
        proc = self._run(["pw-dump"], timeout=8)
        if proc.returncode != 0:
            raise AudioUnavailable(proc.stderr.strip() or "pw-dump 失败")
        try:
            objects = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise AudioUnavailable("pw-dump 返回了无效 JSON") from exc
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            info = obj.get("info")
            if not isinstance(info, dict):
                continue
            props = info.get("props")
            if not isinstance(props, dict):
                continue
            if props.get("media.class") != "Audio/Sink":
                continue
            name = props.get("node.name")
            if not isinstance(name, str) or not self._sink_re.search(name):
                continue
            node_id = obj.get("id")
            if isinstance(node_id, int):
                LOG.debug("选中声卡 %s (id=%s)", name, node_id)
                return Sink(node_id, name)
        raise AudioUnavailable("未找到匹配的内置声卡 sink")

    def _read_volume(self, sink: Sink) -> VolumeState:
        proc = self._run(["wpctl", "get-volume", str(sink.node_id)], timeout=4)
        if proc.returncode != 0:
            raise AudioUnavailable(proc.stderr.strip() or "wpctl get-volume 失败")
        match = re.search(r"Volume:\s*([0-9.]+)", proc.stdout)
        if not match:
            raise AudioUnavailable("无法解析当前音量")
        return VolumeState(float(match.group(1)), "[MUTED]" in proc.stdout)

    def _set_volume(self, sink: Sink, volume: float) -> None:
        proc = self._run(
            ["wpctl", "set-volume", str(sink.node_id), f"{volume:.2f}"],
            timeout=4,
        )
        if proc.returncode != 0:
            raise AudioUnavailable(proc.stderr.strip() or "wpctl set-volume 失败")

    def _set_mute(self, sink: Sink, muted: bool) -> None:
        proc = self._run(
            ["wpctl", "set-mute", str(sink.node_id), "1" if muted else "0"],
            timeout=4,
        )
        if proc.returncode != 0:
            raise AudioUnavailable(proc.stderr.strip() or "wpctl set-mute 失败")

    def play(self, wav_path: Path) -> None:
        sink = self.find_sink()
        original = self._read_volume(sink)
        target_volume = max(original.volume, self.volume_floor)
        changed = original.muted or target_volume > original.volume + 1e-6
        applied = VolumeState(target_volume, False)
        if changed:
            try:
                if original.muted:
                    self._set_mute(sink, False)
                if target_volume > original.volume + 1e-6:
                    self._set_volume(sink, target_volume)
            except AudioUnavailable:
                self._try_restore(sink, original, applied)
                raise

        try:
            proc = self._run(
                ["pw-play", f"--target={sink.name}", str(wav_path)],
                timeout=90,
            )
            if proc.returncode != 0:
                detail = proc.stderr.strip() or proc.stdout.strip() or "未知错误"
                raise PlaybackError(f"pw-play 失败: {detail}")
        finally:
            if changed:
                self._try_restore(sink, original, applied)

    def _try_restore(
        self,
        sink: Sink,
        original: VolumeState,
        applied: VolumeState,
    ) -> None:
        try:
            current = self._read_volume(sink)
        except AudioUnavailable:
            LOG.warning("播报后无法读取音量，未恢复原静音/音量")
            return
        unchanged_by_user = (
            not current.muted
            and abs(current.volume - applied.volume) <= 0.02
        )
        if not unchanged_by_user:
            LOG.info("播报期间音量被手动修改，保留用户的新设置")
            return
        try:
            if abs(original.volume - current.volume) > 1e-6:
                self._set_volume(sink, original.volume)
            if original.muted:
                self._set_mute(sink, True)
        except AudioUnavailable as exc:
            LOG.warning("恢复原音量/静音失败: %s", exc)
