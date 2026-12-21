"""Bundled desktop entry point used by PyInstaller."""

from pathlib import Path
import sys

if not getattr(sys, "frozen", False):
    source_root = Path(__file__).resolve().parent / "src"
    sys.path.insert(0, str(source_root))

from gtmo.desktop.app import main


if __name__ == "__main__":
    raise SystemExit(main())
