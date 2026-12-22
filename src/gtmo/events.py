"""Cancellation and UI-neutral workflow events."""

from __future__ import annotations

from threading import Event


class CancellationToken:
    """Thread-safe cancellation signal checked at safe workflow boundaries."""

    def __init__(self) -> None:
        self._event = Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled:
            raise WorkflowCancelled("The operation was cancelled at a safe checkpoint.")


class WorkflowCancelled(Exception):
    """Raised when a workflow observes cancellation at a safe checkpoint."""

from dataclasses import dataclass
from enum import Enum
from typing import Optional, Protocol, TypeAlias


class MessageLevel(str, Enum):
    INFO = "info"
    SUCCESS = "success"
    WARNING = "warning"
    ERROR = "error"


class RunStatus(str, Enum):
    SUCCEEDED = "succeeded"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ProgressEvent:
    """A snapshot of workflow progress; unknown values remain None."""

    stage: str
    phase: str = ""
    message: str = ""
    completed: Optional[int] = None
    total: Optional[int] = None
    current_item: Optional[str] = None
    elapsed_seconds: Optional[float] = None
    eta_seconds: Optional[float] = None
    items_per_second: Optional[float] = None


@dataclass(frozen=True, slots=True)
class MessageEvent:
    level: MessageLevel
    message: str
    details: Optional[str] = None


@dataclass(frozen=True, slots=True)
class InteractionChoice:
    value: str
    label: str


@dataclass(frozen=True, slots=True)
class InteractionRequest:
    """A workflow decision that must be answered by the active UI adapter."""

    request_id: str
    title: str
    message: str
    choices: tuple[InteractionChoice, ...]
    default_value: Optional[str] = None
    destructive: bool = False


@dataclass(frozen=True, slots=True)
class InteractionResponse:
    request_id: str
    value: str


@dataclass(frozen=True, slots=True)
class WorkflowFinishedEvent:
    status: RunStatus
    summary: str
    report_paths: tuple[str, ...] = ()


RunEvent: TypeAlias = (
    ProgressEvent
    | MessageEvent
    | InteractionRequest
    | WorkflowFinishedEvent
)


class EventHandler(Protocol):
    def __call__(self, event: RunEvent) -> None:
        """Receive one immutable workflow event."""

