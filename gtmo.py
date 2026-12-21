#!/usr/bin/env python3
"""GTMO compatibility launcher.

The processing engine lives in the root-level engine module. Public and
legacy symbols are re-exported here to preserve the original CLI entry point.
"""

import sys
import types

import engine as _engine
from ver import __version__

class _EngineCompatibilityModule(types.ModuleType):
    """Preserve legacy monkeypatching of re-exported engine functions."""

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        engine = self.__dict__.get("_engine")
        if engine is not None and not name.startswith("_") and hasattr(engine, name):
            setattr(engine, name, value)


globals().update({
    name: value
    for name, value in vars(_engine).items()
    if not name.startswith("__")
})
sys.modules[__name__].__class__ = _EngineCompatibilityModule

if __name__ == "__main__":
    try:
        _engine.main()
    except KeyboardInterrupt:
        print("\n  Interrupted by user.")
    finally:
        _engine.pause_before_exit()
