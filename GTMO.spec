# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

from PyInstaller.building.build_main import Analysis, EXE, PYZ
from PyInstaller.building.datastruct import TOC


root = Path(SPECPATH).resolve()

analysis = Analysis(
    [str(root / "run.py")],
    pathex=[str(root)],
    binaries=[],
    datas=[(str(root / "NOTICE.md"), "licenses")],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

retained_plugins = {
    "pyside6/plugins/platforms/qwindows.dll",
    "pyside6/plugins/platforms/qoffscreen.dll",
}


def exclude_optional_qt_binary(destination):
    normalized = destination.replace("\\", "/").casefold()
    if normalized == "pyside6/opengl32sw.dll":
        return True
    if normalized.startswith("pyside6/plugins/"):
        return normalized not in retained_plugins
    return False


analysis.binaries = TOC(
    entry for entry in analysis.binaries
    if not exclude_optional_qt_binary(entry[0])
)

archive = PYZ(analysis.pure)

executable = EXE(
    archive,
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    [],
    name="GTMO",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
