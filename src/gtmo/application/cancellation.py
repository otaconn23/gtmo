"""Cooperative cancellation for long-running GTMO workflows."""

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
