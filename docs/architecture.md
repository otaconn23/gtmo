# GTMO project structure

## Repository layout

GTMO uses a small Python package at the repository root in gtmo/. This keeps application modules out of the repository root without creating a deep package hierarchy.

| Location | Responsibility |
|---|---|
| gtmo/engine.py | Shared media workflows, date repair, orchestration and recovery |
| gtmo/takeout.py | ZIP inventory, manifest caching, album indexing and resumable extraction |
| gtmo/app.py | Compact Qt desktop interface |
| gtmo/cli.py | Terminal prompts, startup diagnostics and CLI presentation |
| gtmo/android.py | ADB commands, device recovery, batched remote checks and transfer primitives |
| gtmo/reports.py | Inventory accounting, Takeout reconciliation, unified audit exports and workflow summaries |
| gtmo/data.py | Media models, date parsing, metadata matching and sidecar naming |
| gtmo/store.py | SQLite processing state and recovery |
| gtmo/tools.py | Platform integration, ExifTool/7-Zip adapters and managed external components |
| gtmo/__init__.py | Single runtime version source |
| gtmo/__main__.py | CLI module entry point |
| tests/ | Automated regression and desktop smoke tests |
| docs/ | Architecture, interface and release documentation |
| .github/workflows/ | GitHub Actions CI and release automation |

The root contains the README, build configuration, native build script, desktop launcher, licensing notices and Git configuration.

## Design boundaries

The engine orchestrates media inventory, Takeout archive extraction and album organization, date resolution, metadata writing and verification, filesystem timestamp synchronization, SQLite checkpoints and shared workflow sequencing. Startup recovery diagnostics and terminal summaries are kept in cli.py. The CLI and GUI are adapters over the same engine; neither implements a second processing pipeline. ADB command execution and remote file verification live in android.py; ZIP inventory and extraction live in takeout.py; inventory accounting, Takeout reconciliation and audit/report file generation live in reports.py.

The Takeout and ordinary-folder workflows share date and metadata operations where appropriate. Android transfer remains independent and does not trigger unrelated date repair.

Modules are grouped by responsibility. Avoid creating extra modules for isolated helpers or duplicating shared logic between workflows.

## Versioning

The runtime version is defined once as gtmo.__version__ in gtmo/__init__.py. Build metadata reads that value. Each published release has its own immutable Git tag and matching file in docs/releases/.

## Native desktop builds

build.py builds a native one-file desktop executable with PyInstaller on Windows or Linux. Python and Qt are embedded. ExifTool and Android Debug Bridge are managed separately: GTMO downloads them from their official publishers, verifies them and caches them in the user's application-data directory on first use. This avoids shipping two large external tool distributions inside every application update while keeping installation automatic. PyInstaller extracts those resources automatically into a private temporary runtime directory at launch.

The build uses the Qt Essentials distribution rather than the full PySide6 Addons distribution because the current interface uses QtCore, QtGui and QtWidgets. ExifTool and ADB are not embedded; the desktop app manages their verified downloads and cache. These packaging choices remain covered by Windows and Linux desktop smoke tests. macOS is not a supported target.

## Safety and performance invariants

- SQLite remains the authoritative processing and recovery store.
- Every discovered media file remains accounted for, including unmatched and surplus Takeout media.
- Existing media folders do not require Takeout archives or metadata.csv.
- JSON archival remains independent of date correction.
- Android-only transfer does not run unrelated date repair.
- ADB preflight, push, verification and media scanning remain batched.
- Local Android sources are deleted only after successful remote verification.
- On disconnect, mismatch or incomplete verification, retain the local source.

## Development

    python -m pip install -e .
    python -m unittest discover -s tests -p "test_*.py" -v
    python -m gtmo
    python run.py
    python -m pip install -e ".[build]"
    python build.py
