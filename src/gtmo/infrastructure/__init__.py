"""Operating-system and external-tool infrastructure for GTMO."""

from .platform import PlatformTarget, application_data_dir, detect_platform
from .storage import StateStore

__all__ = ["PlatformTarget", "StateStore", "application_data_dir", "detect_platform"]
