# GTMO

**Media Organizer & Date Repair**

GTMO helps organize, repair and transfer photo and video collections. Google Takeout is one supported source, not a requirement: GTMO can also work directly on an existing folder of media.

> **Development status:** v5.7.0-beta.3 introduces a general existing-folder workflow, a simpler root-level source layout and a single-file Windows executable. Test with copies and small batches before using it on a full collection.

## Choose what you are working with

The desktop app begins with two source choices:

- **Google Takeout export** — inventory ZIP archives, rebuild album folders, reconcile Google Photos metadata and preserve every discovered media file.
- **Existing photo/video folder** — select any folder and scan its supported media. A Takeout export or `metadata.csv` is not required.

Both workflows share the same date-resolution and metadata-writing engine wherever their operations overlap.

## Workflows

### Google Takeout export
- Inventory single and multipart Takeout ZIP exports.
- Resume interrupted extraction using validated manifests and SQLite recovery state.
- Match `metadata.csv` records without dropping media that has no CSV match.
- Derive album folders from Takeout paths and handle filename collisions safely.
- Resolve capture dates from CSV metadata, filenames, JSON sidecars and embedded tags.
- Archive JSON sidecars separately and produce accounting/audit reports.

### Existing photo/video folder
- Scan supported photo and video formats recursively in the selected folder.
- Use a matching `metadata.csv` when one is available, but never require it.
- Resolve dates from reference CSV data, filenames, associated JSON sidecars and embedded media tags.
- Preview date changes before writing metadata or synchronizing filesystem timestamps.
- Do not extract archives, flatten folders or reorganize the collection.

### Transfer to Android
- Preview eligible media, destinations and conflicts.
- Use batched ADB preflight, transfer, remote verification and media-scanner requests.
- Retain local files unless remote verification succeeds.
- Recover from recognized ADB connection failures without silently discarding local media.

## Safety and accounting

- **Every discovered media file matters.** Unmatched or surplus Takeout media remains inventoried and eligible for date processing and transfer; it is not treated as disposable orphan data.
- SQLite is the authoritative processing and recovery store.
- Preview is performed before live changes.
- JSON archival is independent of date correction.
- Android transfer does not run unrelated date-repair work.
- A local transfer source is deleted only after successful remote verification.
- Reports retain the counts and outcomes needed to investigate discrepancies.

## Windows desktop app

The release download is a single `GTMO.exe`. It contains the Python and Qt runtime plus the verified Windows ExifTool and Android Debug Bridge components needed by the workflows. There is no ZIP to extract and no adjacent dependency folder to keep beside the executable.

PyInstaller unpacks its internal runtime resources to a private temporary location when the EXE starts. This is automatic and does not create an install folder you need to manage. Startup can be slightly slower than a folder-based application.

For development:

```bash
python -m pip install -r deps.txt
python app.py
```

Build the self-contained Windows executable on Windows:

```bash
python build.py
```

The build retrieves the required tools from their official publishers, verifies the published checksums and embeds the selected files into the EXE. Keep the included third-party notices with any redistribution.

The current downloadable beta is Windows x64. macOS and Linux executables are not included yet. The original command-line entry point remains available as `python gtmo.py`.

## Desktop interface

The delivered desktop application uses PySide6 / Qt Widgets and remains intentionally compact:

- One small, native-looking utility window.
- Two radio-button choices for the source type.
- A folder picker and separate Android transfer action.
- Workflow-specific setup, preview, progress and completion views.
- No tabs, permanent sidebar or always-visible log panels.
- The GUI and CLI use the same processing engine.

## Project layout and versioning

All seven production scripts live directly in the repository root: `gtmo.py`, `app.py`, `data.py`, `store.py`, `tools.py`, `events.py` and `ver.py`. Tests and project notes are also root-level. GitHub Actions workflows remain under the required `.github/workflows` path.

Runtime version information has one source: `ver.py`. The CLI, desktop application and processing engine read the same value. Every published build receives a matching immutable Git tag and version-history entry; existing release tags are never rewritten.

## Development

Run the regression suite:

```bash
python -m unittest discover -s . -p "test*.py" -v
```

Compile the application:

```bash
python -m compileall -q .
```

GitHub Actions runs the regression suite across Windows, macOS and Ubuntu with Python 3.10–3.13. Qt window-construction tests run on all three platforms. The packaged one-file executable is built and tested on Windows x64.

Project notes:
- [Project layout and versioning](arch.md)
- [Desktop interface design](gui.md)
- [Version history](history.md)
- [Third-party software notices](notice.md)
