"""Build the compact single-file Windows desktop release."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"


def main() -> int:
    if os.name != "nt":
        raise SystemExit("The standalone GTMO.exe must be built on Windows.")

    dist = ROOT / "dist"
    work = ROOT / "build" / "pyinstaller"
    dist.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="gtmo-build-") as temp:
        launcher = Path(temp) / "gtmo_launcher.py"
        launcher.write_text(
            "from gtmo.app import main\\n\\nif __name__ == '__main__':\\n    raise SystemExit(main())\\n",
            encoding="utf-8",
        )
        command = [
            sys.executable, "-m", "PyInstaller",
            "--clean", "--noconfirm", "--onefile", "--windowed",
            "--name", "GTMO",
            "--paths", str(SRC),
            "--distpath", str(dist),
            "--workpath", str(work),
            "--specpath", str(work),
            "--add-data", f"{ROOT / 'NOTICE.md'};licenses",
            str(launcher),
        ]
        print("Building the single-file GTMO.exe…", flush=True)
        subprocess.run(command, cwd=ROOT, check=True)

    executable = dist / "GTMO.exe"
    if not executable.is_file() or executable.stat().st_size < 10_000_000:
        raise RuntimeError("PyInstaller did not produce a complete standalone GTMO.exe.")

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
