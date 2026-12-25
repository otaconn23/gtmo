# GTMO

**Media Organizer & Date Repair**

GTMO organizes, repairs and transfers photo and video collections. Google Takeout is one supported source, not a requirement: GTMO can also work directly on an existing media folder.

> **Development status:** v5.7.0-beta.5 refines the application architecture, reduces the Windows executable footprint and adds a native Linux build while retaining the existing workflows. Test with copies and small batches before using it on a full collection.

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

## Desktop app (Windows and Linux)

The release provides a native single-file application for Windows x64 (`GTMO.exe`) and Linux x86_64 (`GTMO-linux-x86_64`). Each includes the Python and Qt runtime. ExifTool and Android Debug Bridge are downloaded from their official publishers, verified and cached automatically by GTMO when a workflow first needs them. They are stored in GTMO's application-data area, not beside the executable, and you do not have to install or manage them yourself. An internet connection is required the first time each component is needed; later runs reuse the verified local copy.

PyInstaller extracts the executable's internal runtime to a private temporary location automatically when it starts. On Linux, make the downloaded file executable with `chmod +x GTMO-linux-x86_64` and launch it with `./GTMO-linux-x86_64`.

For development:

    python -m pip install -e .
    python run.py

Run the command-line interface with python -m gtmo. Build the native single-file application on the current platform (Windows or Linux) with:

    python -m pip install -e ".[build]"
    python build.py

Supported desktop platforms are Windows x64 and Linux x86_64. macOS is not a supported target.

## Project structure

The Python package lives in gtmo/. The engine coordinates shared media workflows; takeout.py owns archive inventory and extraction; cli.py owns terminal interaction; app.py owns the compact desktop interface; android.py contains ADB transport; reports.py writes inventory/audit reports; tools.py handles ExifTool, 7-Zip and managed components. Tests are in tests/, documentation is in docs/, and GitHub automation is in .github/workflows/. The repository root is reserved for the project overview, build configuration, build script, notices and Git configuration.

The desktop launcher is run.py. The runtime version has one source: gtmo.__version__ in gtmo/__init__.py.

## Development checks

    python -m unittest discover -s tests -p "test_*.py" -v
    python -m compileall -q gtmo tests build.py run.py

GitHub Actions runs regression and desktop tests on Windows and Ubuntu with Python 3.10–3.13. Native single-file builds are checked on both platforms.

## Documentation

- Architecture: docs/architecture.md
- Desktop interface: docs/gui.md
- Version history: docs/CHANGELOG.md
- Third-party notices: NOTICE.md
