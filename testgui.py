import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

try:
    from PySide6.QtWidgets import QApplication
except ImportError:
    QT_AVAILABLE = False
else:
    from app import MainWindow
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


if __name__ == "__main__":
    unittest.main()
