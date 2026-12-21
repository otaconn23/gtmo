"""Operating-system and external-tool infrastructure for GTMO."""

from .platform import PlatformTarget, application_data_dir, detect_platform

__all__ = ["PlatformTarget", "application_data_dir", "detect_platform"]
