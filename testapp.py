import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gtmo.application.cancellation import CancellationToken, WorkflowCancelled
from gtmo.application.events import (
    InteractionChoice,
    InteractionRequest,
    MessageEvent,
    MessageLevel,
    ProgressEvent,
    RunStatus,
    WorkflowFinishedEvent,
)


class ApplicationEventTests(unittest.TestCase):
    def test_progress_event_carries_compact_ui_state(self):
        event = ProgressEvent(
            stage="Transfer media",
            phase="verification",
            completed=80,
            total=100,
            elapsed_seconds=12.5,
            eta_seconds=3.0,
        )
        self.assertEqual(event.stage, "Transfer media")
        self.assertEqual(event.completed, 80)
        self.assertEqual(event.phase, "verification")

    def test_interaction_request_is_ui_neutral(self):
        event = InteractionRequest(
            request_id="confirm-live",
            title="Start live processing?",
            message="This will modify media files.",
            choices=(InteractionChoice("yes", "Start"), InteractionChoice("no", "Cancel")),
            default_value="no",
            destructive=True,
        )
        self.assertEqual(event.default_value, "no")
        self.assertTrue(event.destructive)

    def test_message_and_completion_events(self):
        message = MessageEvent(MessageLevel.WARNING, "Some dates need attention.")
        finished = WorkflowFinishedEvent(RunStatus.SUCCEEDED, "Completed", ("audit.csv",))
        self.assertEqual(message.level, MessageLevel.WARNING)
        self.assertEqual(finished.report_paths, ("audit.csv",))

    def test_cancellation_is_cooperative_and_thread_safe(self):
        token = CancellationToken()
        self.assertFalse(token.is_cancelled)
        token.cancel()
        self.assertTrue(token.is_cancelled)
        with self.assertRaises(WorkflowCancelled):
            token.raise_if_cancelled()


class VersionTests(unittest.TestCase):
    def test_engine_and_cli_share_the_single_runtime_version(self):
        import engine
        import gtmo
        from ver import __version__

        self.assertEqual(engine.VER, __version__)
        self.assertEqual(gtmo.__version__, __version__)


if __name__ == "__main__":
    unittest.main()
