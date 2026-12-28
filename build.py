"""Build the native single-file GTMO desktop application."""

from __future__ import annotations

import hashlib
import os
import platform
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
SYSTEM = platform.system().lower()
if SYSTEM not in {"windows", "linux"}:
    raise SystemExit("GTMO desktop builds are supported on Windows and Linux.")
EXECUTABLE_NAME = "GTMO.exe" if SYSTEM == "windows" else f"GTMO-linux-{platform.machine().lower()}"


def main() -> int:
    dist = ROOT / "dist"
    work = ROOT / "build" / "pyinstaller"
    dist.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)

    if SYSTEM == "windows":
        command = [
            sys.executable, "-m", "PyInstaller",
            "--clean", "--noconfirm",
            "--distpath", str(dist),
            "--workpath", str(work),
            str(ROOT / "GTMO.spec"),
        ]
    else:
        command = [
            sys.executable, "-m", "PyInstaller",
            "--clean", "--noconfirm", "--onefile", "--windowed",
            "--name", EXECUTABLE_NAME.removesuffix(".exe"),
            "--paths", str(ROOT),
            "--distpath", str(dist),
            "--workpath", str(work),
            "--specpath", str(work),
            "--add-data", f"{ROOT / 'NOTICE.md'}{os.pathsep}licenses",
            str(ROOT / "run.py"),
        ]
    print(f"Building {EXECUTABLE_NAME}…", flush=True)
    subprocess.run(command, cwd=ROOT, check=True)

    executable = dist / EXECUTABLE_NAME
    if not executable.is_file() or executable.stat().st_size < 10_000_000:
        raise RuntimeError(f"PyInstaller did not produce a complete native executable: {EXECUTABLE_NAME}.")

    if SYSTEM == "linux":
        executable.chmod(executable.stat().st_mode | 0o111)

    hasher = hashlib.sha256()
    with executable.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    print(f"Built: {executable}")
    print(f"Size: {executable.stat().st_size:,} bytes")
    print(f"SHA-256: {hasher.hexdigest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
