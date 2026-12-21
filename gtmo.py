#!/usr/bin/env python3
"""GTMO compatibility launcher.

The application engine now lives in the importable gtmo package. Public and
legacy module symbols are re-exported here so existing imports continue to
resolve while the command-line entry point remains unchanged.
"""

from pathlib import Path
import sys

_SOURCE_PACKAGE = Path(__file__).resolve().parent / "src"
if str(_SOURCE_PACKAGE) not in sys.path:
    sys.path.insert(0, str(_SOURCE_PACKAGE))

import gtmo.engine as _engine

globals().update({
    name: value
    for name, value in vars(_engine).items()
    if not name.startswith("__")
})

if __name__ == "__main__":
    try:
        _engine.main()
    except KeyboardInterrupt:
        print("\n  Interrupted by user.")
    finally:
        _engine.pause_before_exit()
