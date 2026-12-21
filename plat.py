"""Cross-platform identity and application-data paths."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Mapping, Optional


@dataclass(frozen=True, slots=True)
class PlatformTarget:
    system: str
    architecture: str

    @property
    def key(self) -> str:
        return f"{self.system}-{self.architecture}"


def detect_platform(system: Optional[str] = None, machine: Optional[str] = None) -> PlatformTarget:
    """Return a normalized OS/CPU target; arguments make detection testable."""
    raw_system = (system or sys.platform).strip().lower()
    if raw_system.startswith("win"):
        normalized_system = "windows"
    elif raw_system in {"darwin", "mac", "macos"}:
        normalized_system = "macos"
    elif raw_system.startswith("linux"):
        normalized_system = "linux"
    else:
        normalized_system = raw_system.replace(" ", "-") or "unknown"

    raw_arch = (machine or _machine_name()).strip().lower().replace("-", "_")
    aliases = {
        "amd64": "x86_64",
        "x64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "arm64",
        "aarch64": "arm64",
        "i386": "x86",
        "i486": "x86",
        "i586": "x86",
        "i686": "x86",
        "x86": "x86",
        "armv7l": "armv7",
        "armv7": "armv7",
    }
    return PlatformTarget(normalized_system, aliases.get(raw_arch, raw_arch or "unknown"))


def _machine_name() -> str:
    try:
        import platform
        return platform.machine()
    except (ImportError, OSError):
        return "unknown"


def application_data_dir(
    app_name: str = "GTMO",
    *,
    target: Optional[PlatformTarget] = None,
    env: Optional[Mapping[str, str]] = None,
    home: Optional[Path] = None,
) -> Path:
    """Return the conventional per-user data directory without creating it."""
    if not app_name or app_name in {".", ".."} or any(char in app_name for char in "/\\"):
        raise ValueError("app_name must be a single directory name")
    target = target or detect_platform()
    variables = os.environ if env is None else env
    user_home = Path(home).expanduser() if home is not None else Path.home()

    if target.system == "windows":
        base = variables.get("LOCALAPPDATA") or variables.get("APPDATA")
        return (Path(base).expanduser() if base else user_home / "AppData" / "Local") / app_name
    if target.system == "macos":
        return user_home / "Library" / "Application Support" / app_name
    if target.system == "linux":
        xdg = variables.get("XDG_DATA_HOME")
        if xdg:
            candidate = Path(xdg).expanduser()
            if PurePosixPath(xdg).is_absolute():
                return candidate / app_name
        return user_home / ".local" / "share" / app_name
    raise ValueError(f"Unsupported operating system: {target.system}")


def executable_name(name: str, target: Optional[PlatformTarget] = None) -> str:
    """Apply the Windows executable suffix without altering other platforms."""
    target = target or detect_platform()
    if target.system == "windows" and not name.lower().endswith(".exe"):
        return f"{name}.exe"
    return name
