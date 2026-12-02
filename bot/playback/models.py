import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from bot.models import StreamDescriptor, TrackReference


class LoopMode(StrEnum):
    OFF = "off"
    TRACK = "track"
    QUEUE = "queue"


class SessionState(StrEnum):
    IDLE = "idle"
    OPENING = "opening"
    PLAYING = "playing"
    PAUSED = "paused"
    WAITING = "waiting"
    ENDED = "ended"
    DRAINING = "draining"


@dataclass
class QueueItem:
    track: TrackReference
    requested_by_id: int
    requested_by_name: str
    item_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    added_at: float = field(default_factory=time.time)
    attempts: int = 0


@dataclass
class ActivePlayback:
    item: QueueItem
    generation: int
    base_position: float = 0.0
    started_at: float | None = None
    paused_at: float | None = None
    paused_total: float = 0.0
    resource_released: bool = False
    start_paused: bool = False
    slot_acquired: bool = False

    def position(self, now: float) -> float:
        if self.started_at is None:
            return self.base_position
        end = self.paused_at if self.paused_at is not None else now
        return self.base_position + max(0.0, end - self.started_at - self.paused_total)


@dataclass(frozen=True)
class OperationResult:
    ok: bool
    message: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SessionEvent:
    type: str
    message: str = ""
    item: QueueItem | None = None
    generation: int | None = None
    data: dict[str, Any] = field(default_factory=dict)


class VoiceDriver(Protocol):
    def set_end_callback(self, callback: Callable[[int, Exception | None], None]) -> None: ...

    async def connect(self) -> None: ...

    async def play(
        self,
        stream: StreamDescriptor,
        generation: int,
        seek_seconds: float,
        volume: int,
    ) -> None: ...

    def pause(self) -> bool: ...

    def resume(self) -> bool: ...

    def set_volume(self, volume: int) -> None: ...

    async def stop(self) -> None: ...

    async def disconnect(self) -> None: ...
