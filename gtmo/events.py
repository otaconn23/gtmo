"""Shared workflow cancellation exception."""


class WorkflowCancelled(Exception):
    """Raised when a workflow observes cancellation at a safe checkpoint."""

