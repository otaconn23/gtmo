import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

try:
    from PySide6.QtWidgets import QApplication
    from gtmo.desktop.window import MainWindow
    QT_AVAILABLE = True
except ImportError:
    QT_AVAILABLE = False


@unittest.skipUnless(QT_AVAILABLE, "PySide6 is installed only in the desktop build job")
class DesktopWindowSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def test_home_and_each_setup_page_construct(self):
        window = MainWindow()
        try:
            self.assertEqual(window.windowTitle(), "GTMO")
            self.assertGreaterEqual(window.minimumWidth(), 390)
            self.assertGreaterEqual(window.minimumHeight(), 330)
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
