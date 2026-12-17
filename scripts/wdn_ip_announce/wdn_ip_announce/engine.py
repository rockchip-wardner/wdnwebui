"""Pure state machine for boot and address-change announcements."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .network import Endpoint, WIRED, WIRELESS


@dataclass(frozen=True)
class SpeechItem:
    kind: str
    ifname: str
    ip: str
    ordinal: int
    total: int


@dataclass(frozen=True)
class Announcement:
    items: tuple[SpeechItem, ...]
    prompt: bool
    reason: str


def _speech_items(
    snapshot: tuple[Endpoint, ...],
    chosen: Iterable[str] | None = None,
) -> tuple[SpeechItem, ...]:
    chosen_names = None if chosen is None else set(chosen)
    result: list[SpeechItem] = []
    for kind in (WIRED, WIRELESS):
        group = [e for e in snapshot if e.kind == kind]
        total = len(group)
        for index, endpoint in enumerate(group, start=1):
            if chosen_names is not None and endpoint.ifname not in chosen_names:
                continue
            result.append(
                SpeechItem(
                    kind=endpoint.kind,
                    ifname=endpoint.ifname,
                    ip=endpoint.ip,
                    ordinal=index,
                    total=total,
                )
            )
    return tuple(result)


class AnnouncementEngine:
    def __init__(
        self,
        *,
        start_time: float,
        stability_seconds: float = 4.0,
        collection_seconds: float = 8.0,
        boot_deadline_seconds: float = 25.0,
    ) -> None:
        self.start_time = start_time
        self.stability_seconds = stability_seconds
        self.collection_seconds = collection_seconds
        self.boot_deadline_seconds = boot_deadline_seconds

        self.boot_done = False
        self.candidate: tuple[Endpoint, ...] | None = None
        self.candidate_since = start_time
        self.first_ip_at: float | None = None
        self.last_snapshot: dict[str, Endpoint] = {}

    def observe(
        self,
        snapshot: tuple[Endpoint, ...],
        now: float,
    ) -> Announcement | None:
        if self.candidate is None:
            self.candidate = snapshot
            self.candidate_since = now if snapshot else self.start_time
        elif snapshot != self.candidate:
            self.candidate = snapshot
            self.candidate_since = now
        if self.first_ip_at is None and snapshot:
            self.first_ip_at = now

        stable = (now - self.candidate_since) >= self.stability_seconds
        if not stable:
            return None

        if not self.boot_done:
            has_ip = bool(self.candidate)
            collection_done = (
                self.first_ip_at is not None
                and now - self.first_ip_at >= self.collection_seconds
            )
            deadline_done = now - self.start_time >= self.boot_deadline_seconds
            if has_ip and (collection_done or deadline_done):
                return self._finish_boot(self.candidate, "boot-addresses")
            if not has_ip and deadline_done:
                return self._finish_boot(self.candidate, "boot-no-network")
            return None

        return self._handle_running(self.candidate)

    def _finish_boot(
        self,
        snapshot: tuple[Endpoint, ...],
        reason: str,
    ) -> Announcement:
        self.boot_done = True
        self.last_snapshot = {e.ifname: e for e in snapshot}
        if snapshot:
            return Announcement(_speech_items(snapshot), False, reason)
        return Announcement((), True, reason)

    def _handle_running(self, snapshot: tuple[Endpoint, ...]) -> Announcement | None:
        new = {e.ifname: e for e in snapshot}
        old = self.last_snapshot
        if new == old:
            return None

        self.last_snapshot = new
        if not new:
            return Announcement((), True, "network-lost")
        if not old:
            return Announcement(_speech_items(snapshot), False, "network-back")
        changed = [e for e in snapshot if old.get(e.ifname) != e]
        if not changed:
            return None
        return Announcement(
            _speech_items(snapshot, (e.ifname for e in changed)),
            False,
            "address-changed",
        )

    def manual(self, snapshot: tuple[Endpoint, ...]) -> Announcement:
        """Announce now without resetting pending debounce timers."""
        announcement = (
            Announcement(_speech_items(snapshot), False, "manual")
            if snapshot
            else Announcement((), True, "manual")
        )
        self.boot_done = True
        if self.candidate == snapshot:
            self.last_snapshot = {e.ifname: e for e in snapshot}
        elif not self.candidate:
            self.last_snapshot = {}
        return announcement
