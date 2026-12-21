"""Launch the GTMO Qt desktop application."""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from ver import __version__

from window import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("GTMO")
    app.setOrganizationName("GTMO")
    app.setApplicationVersion(__version__)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
