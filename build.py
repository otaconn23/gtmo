"""Build the single-file Windows desktop release with verified official tools."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from gtmo.tools import OfficialComponentProvider


ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"


def _add(command: list[str], option: str, source: Path, destination: str) -> None:
    if not source.exists():
        raise RuntimeError(f"Required bundled component is missing: {source}")
    command.extend((option, f"{source};{destination}"))


def main() -> int:
    if os.name != "nt":
        raise SystemExit("The standalone GTMO.exe must be built on Windows.")

    dist = ROOT / "dist"
    work = ROOT / "build" / "pyinstaller"
    dist.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="gtmo-build-") as temp:
        provider = OfficialComponentProvider(root=Path(temp) / "components", allow_system=False)
        print("Downloading and verifying the official ExifTool package…", flush=True)
        exiftool = provider.ensure_exiftool()
        exif_files = exiftool.parent / "exiftool_files"

        print("Downloading and verifying Android Platform-Tools…", flush=True)
        adb = provider.ensure_adb(license_accepted=True)
        adb_api = adb.parent / "AdbWinApi.dll"
        adb_usb = adb.parent / "AdbWinUsbApi.dll"
        adb_notice = adb.parent / "NOTICE.txt"

        for required in (exif_files, adb, adb_api, adb_usb, adb_notice):
            if not required.exists():
                raise RuntimeError(f"Required bundled component is missing: {required}")

        command = [
            sys.executable, "-m", "PyInstaller",
            "--clean", "--noconfirm", "--onefile", "--windowed",
            "--name", "GTMO",
            "--paths", str(SRC),
            "--distpath", str(dist),
            "--workpath", str(work),
            "--specpath", str(work),
        ]
        _add(command, "--add-binary", exiftool, "tools")
        _add(command, "--add-data", exif_files, "tools/exiftool_files")
        _add(command, "--add-binary", adb, "tools/platform-tools")
        _add(command, "--add-binary", adb_api, "tools/platform-tools")
        _add(command, "--add-binary", adb_usb, "tools/platform-tools")
        _add(command, "--add-data", adb_notice, "licenses")
        _add(command, "--add-data", ROOT / "NOTICE.md", "licenses")
        launcher = Path(temp) / "gtmo_launcher.py"
        launcher.write_text(
            "from gtmo.app import main\n\nif __name__ == '__main__':\n    raise SystemExit(main())\n",
            encoding="utf-8",
        )
        command.append(str(launcher))

        print("Building the single-file GTMO.exe…", flush=True)
        subprocess.run(command, cwd=ROOT, check=True)

    executable = dist / "GTMO.exe"
    if not executable.is_file() or executable.stat().st_size < 10_000_000:
        raise RuntimeError("PyInstaller did not produce a complete standalone GTMO.exe.")

    hasher = hashlib.sha256()
    with executable.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    digest = hasher.hexdigest()
    print(f"Built: {executable}")
    print(f"Size: {executable.stat().st_size:,} bytes")
    print(f"SHA-256: {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
