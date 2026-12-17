"""Long-running daemon: poll addresses, decide, and play latest announcement."""

from __future__ import annotations

import logging
import os
import signal
import socket
import stat
import tempfile
import threading
import time
from pathlib import Path

from .audio import AudioUnavailable, PlaybackError, PipeWireAudio
from .config import Config
from .engine import Announcement, AnnouncementEngine
from .network import Endpoint, NetworkReadError, read_snapshot
from .speech import PiperTtsSpeech, SpeechError

LOG = logging.getLogger(__name__)


def describe(announcement: Announcement) -> str:
    if announcement.prompt:
        return f"无网络提示 ({announcement.reason})"
    return "，".join(
        f"{item.kind}:{item.ifname}={item.ip}"
        for item in announcement.items
    ) + f" ({announcement.reason})"


class PlayerThread(threading.Thread):
    """Single playback worker; newest pending announcement replaces older ones."""

    def __init__(
        self,
        speech: PiperTtsSpeech,
        audio: PipeWireAudio,
        work_dir: Path,
    ) -> None:
        super().__init__(name="announce-player", daemon=True)
        self.speech = speech
        self.audio = audio
        self.work_dir = Path(work_dir)
        self._condition = threading.Condition()
        self._pending: Announcement | None = None
        self._stopped = False

    def submit(self, announcement: Announcement) -> None:
        with self._condition:
            self._pending = announcement
            self._condition.notify()

    def stop(self) -> None:
        with self._condition:
            self._stopped = True
            self._condition.notify_all()

    def _next(self) -> Announcement | None:
        with self._condition:
            while self._pending is None and not self._stopped:
                self._condition.wait()
            if self._stopped:
                return None
            announcement = self._pending
            self._pending = None
            return announcement

    def _requeue_after_failure(self, announcement: Announcement, delay: float) -> None:
        with self._condition:
            if self._stopped:
                return
            if self._pending is not None:
                return
            self._pending = announcement
            self._condition.wait(timeout=delay)

    def run(self) -> None:
        retry_delay = 2.0
        while True:
            announcement = self._next()
            if announcement is None:
                return
            tmp_path: Path | None = None
            try:
                self.work_dir.mkdir(parents=True, exist_ok=True)
                fd, name = tempfile.mkstemp(
                    prefix="announce-", suffix=".wav", dir=self.work_dir
                )
                os.close(fd)
                tmp_path = Path(name)
                self.speech.write_wav(announcement, tmp_path)
                LOG.info("开始播报: %s", describe(announcement))
                self.audio.play(tmp_path)
                LOG.info("播报完成: %s", describe(announcement))
                retry_delay = 2.0
            except SpeechError as exc:
                LOG.error("语音素材无效，丢弃本次播报: %s", exc)
                retry_delay = 2.0
            except (AudioUnavailable, PlaybackError) as exc:
                LOG.warning("音频暂不可用，%.0f 秒后重试: %s", retry_delay, exc)
                self._requeue_after_failure(announcement, retry_delay)
                retry_delay = min(retry_delay * 2.0, 30.0)
            except Exception:
                LOG.exception("播报线程异常")
                self._requeue_after_failure(announcement, retry_delay)
                retry_delay = min(retry_delay * 2.0, 30.0)
            finally:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        LOG.warning("临时音频删除失败: %s", tmp_path)


class AnnouncerDaemon:
    def __init__(self, config: Config) -> None:
        self.config = config
        self._stop = threading.Event()
        self._control_socket: socket.socket | None = None
        self._player: PlayerThread | None = None

    def _bind_control(self) -> None:
        path = Path(self.config.control_socket)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            mode = path.lstat().st_mode
            if not stat.S_ISSOCK(mode):
                raise RuntimeError(f"控制路径已存在但不是 socket: {path}")
            path.unlink()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.bind(str(path))
        os.chmod(path, 0o600)
        sock.setblocking(False)
        self._control_socket = sock

    def _close_control(self) -> None:
        if self._control_socket is not None:
            try:
                self._control_socket.close()
            finally:
                self._control_socket = None
            try:
                Path(self.config.control_socket).unlink(missing_ok=True)
            except OSError:
                pass

    def _install_signals(self) -> None:
        def stop_handler(signum: int, _frame: object) -> None:
            self._stop.set()

        signal.signal(signal.SIGTERM, stop_handler)
        signal.signal(signal.SIGINT, stop_handler)

    def _drain_control(self, engine: AnnouncementEngine, current: tuple[Endpoint, ...]) -> None:
        if self._control_socket is None or self._player is None:
            return
        while True:
            try:
                message = self._control_socket.recv(1024)
            except BlockingIOError:
                return
            except OSError:
                return
            if message.strip() == b"replay":
                announcement = engine.manual(current)
                LOG.info("收到手动重播请求: %s", describe(announcement))
                self._player.submit(announcement)

    def run(self) -> int:
        speech = PiperTtsSpeech(
            tts_bin=self.config.tts_bin,
            model=self.config.tts_model,
            model_config=self.config.tts_model_config,
            length_scale=self.config.tts_length_scale,
            timeout_seconds=self.config.tts_timeout_seconds,
            sentence_pause_seconds=self.config.tts_sentence_pause_seconds,
            nine_slowdown=self.config.tts_nine_slowdown,
            nine_dot_asset=self.config.tts_nine_dot_asset,
            dian_asset=self.config.tts_dian_asset,
        )
        audio = PipeWireAudio(
            sink_pattern=self.config.sink_pattern,
            volume_floor=self.config.volume_floor,
            runtime_dir=self.config.audio_runtime_dir,
        )
        self._player = PlayerThread(speech, audio, Path(self.config.work_dir))
        engine = AnnouncementEngine(
            start_time=time.monotonic(),
            stability_seconds=self.config.stability_seconds,
            collection_seconds=self.config.collection_seconds,
            boot_deadline_seconds=self.config.boot_deadline_seconds,
        )
        self._bind_control()
        self._install_signals()
        self._player.start()

        LOG.info(
            "服务启动: 语音=本地合成 poll=%.1fs stable=%.1fs collect=%.1fs "
            "deadline=%.1fs sink=%s",
            self.config.poll_seconds,
            self.config.stability_seconds,
            self.config.collection_seconds,
            self.config.boot_deadline_seconds,
            self.config.sink_pattern,
        )

        current: tuple[Endpoint, ...] = ()
        next_poll = 0.0
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                if now >= next_poll:
                    next_poll = now + self.config.poll_seconds
                    try:
                        snapshot = read_snapshot(
                            excludes=self.config.exclude_interfaces,
                            extras=self.config.extra_interfaces,
                        )
                    except NetworkReadError as exc:
                        LOG.warning("读取网络状态失败，保留上次快照: %s", exc)
                    else:
                        current = snapshot
                        announcement = engine.observe(snapshot, time.monotonic())
                        if announcement is not None:
                            LOG.info("网络状态决定: %s", describe(announcement))
                            self._player.submit(announcement)
                self._drain_control(engine, current)
                self._stop.wait(min(0.2, self.config.poll_seconds))
        finally:
            self._player.stop()
            self._player.join(timeout=3.0)
            self._close_control()
            LOG.info("服务停止")
        return 0
