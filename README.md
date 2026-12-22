# GTMO

**Media Organizer & Date Repair**

GTMO organizes, repairs and transfers photo and video collections. Google Takeout is one supported source, not a requirement: GTMO can also work directly on an existing media folder.

> **Development status:** v5.7.0-beta.3 adds the existing-folder workflow, a compact desktop interface and a single-file Windows executable. Test with copies and small batches before using it on a full collection.

## Choose a source

- **Google Takeout export** — inventory ZIP archives, rebuild album folders, reconcile Google Photos metadata and preserve every discovered media file.
- **Existing photo/video folder** — scan and date-repair an ordinary folder without requiring Takeout archives or metadata.csv.

Both workflows share the same date-resolution and metadata-writing engine wherever their operations overlap.

## Workflows

### Google Takeout
- Inventory single and multipart Takeout ZIP exports.
- Resume interrupted extraction using validated manifests and SQLite recovery state.
- Match metadata.csv records without dropping unmatched media.
- Derive album folders from Takeout paths and handle filename collisions safely.
- Resolve capture dates from CSV metadata, filenames, JSON sidecars and embedded tags.
- Archive JSON sidecars separately and produce accounting/audit reports.

### Existing media folders
- Recursively scan supported photo and video formats.
- Use a matching metadata.csv when available, but never require it.
- Resolve dates from reference CSV data, filenames, JSON sidecars and embedded tags.
- Preview date changes before writing metadata or synchronizing filesystem timestamps.
- Do not extract archives, flatten folders or reorganize the collection.

### Android transfer
- Preview eligible media, destinations and conflicts.
- Use batched ADB preflight, transfer, remote verification and media-scanner requests.
- Retain local files unless remote verification succeeds.
- Recover from recognized ADB connection failures without silently discarding local media.

## Safety and accounting

- Every discovered media file remains accounted for, including unmatched and surplus Takeout media.
- SQLite is the authoritative processing and recovery store.
- Preview precedes live changes.
- JSON archival is independent of date correction.
- Android transfer does not run unrelated date-repair work.
- A local source is deleted only after successful remote verification.

## Windows desktop app

The release is a single GTMO.exe. It bundles the Python and Qt runtime plus verified Windows ExifTool and Android Debug Bridge components. There is no ZIP to extract or adjacent dependency folder to manage.

PyInstaller extracts bundled resources to a private temporary location automatically when the executable starts.

For development:

    python -m pip install -e .
    python -m gtmo.app

Run the command-line interface with python -m gtmo. Build the Windows executable on Windows with:

    python -m pip install -e ".[build]"
    python build.py

The current downloadable beta is Windows x64. macOS and Linux executables are not included yet.

## Project structure

Application modules live in src/gtmo/. Tests are in tests/, project documentation is in docs/, and GitHub automation is in .github/workflows/. The repository root is reserved for the project overview, build configuration, build script, notices and Git configuration.

The runtime version has one source: gtmo.__version__ in src/gtmo/__init__.py.

## Development checks

    python -m unittest discover -s tests -p "test_*.py" -v
    python -m compileall -q src tests build.py

GitHub Actions runs regression and desktop tests across Windows, macOS and Ubuntu with Python 3.10–3.13. The standalone one-file executable is built on Windows x64.

## Documentation

- Architecture: docs/architecture.md
- Desktop interface: docs/gui.md
- Version history: docs/CHANGELOG.md
- Third-party notices: NOTICE.md
