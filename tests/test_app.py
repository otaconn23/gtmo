import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import sys
import unittest
from pathlib import Path


from gtmo.events import CancellationToken, WorkflowCancelled
from gtmo.events import (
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
        from gtmo import engine
        import gtmo
        __version__ = gtmo.__version__

        self.assertEqual(engine.VER, __version__)
        self.assertEqual(gtmo.__version__, __version__)



import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


try:
    from PySide6.QtWidgets import QApplication
except ImportError:
    QT_AVAILABLE = False
else:
    from gtmo.app import MainWindow
    QT_AVAILABLE = True


@unittest.skipUnless(QT_AVAILABLE, "PySide6 is installed only in the desktop build job")
class DesktopWindowSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def test_source_detection_distinguishes_takeout_markers(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.assertEqual(MainWindow._detect_source_mode(root), "folder")
            (root / "metadata.csv").write_text("title,photoTakenTime\\n", encoding="utf-8")
            self.assertEqual(MainWindow._detect_source_mode(root), "takeout")

    def test_home_and_each_setup_page_construct(self):
        window = MainWindow()
        try:
            self.assertEqual(window.windowTitle(), "GTMO")
            self.assertGreaterEqual(window.minimumWidth(), 390)
            self.assertGreaterEqual(window.minimumHeight(), 330)
            window._build_home()
            self.assertEqual(window._takeout_radio.text(), "Google Takeout export")
            self.assertEqual(window._folder_radio.text(), "Existing photo/video folder")
            for workflow in ("organize", "repair", "android"):
                window._open_setup(workflow)
                self.assertIsNotNone(window.centralWidget())
            window._build_settings()
            self.assertIsNotNone(window.centralWidget())
            window._build_home()
            self.assertIsNotNone(window.centralWidget())
        finally:
            window.close()
            self.app.processEvents()


