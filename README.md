# GTMO

**Google Takeout Media Organizer**

[![Tests](https://github.com/otaconn23/gtmo/actions/workflows/tests.yml/badge.svg)](https://github.com/otaconn23/gtmo/actions/workflows/tests.yml)

GTMO helps preserve, organize, repair and transfer media from Google Photos Takeout exports. It reconciles Takeout media with Google's metadata while keeping every discovered media file accounted for—including unmatched and surplus files.

> **Development status:** v5.7.0-beta.1 is the first desktop testing preview. It introduces a compact PySide6 interface while retaining the v5.6.13 media-processing and ADB workflow logic. Treat this as a beta: test with copies and small batches before using it on a full collection.

## Workflows

### Organize Google Takeout
- Inventory single and multipart Takeout ZIP exports.
- Resume interrupted extraction using validated manifests and SQLite recovery state.
- Match `metadata.csv` records without dropping media that has no CSV match.
- Derive album folders from Takeout paths and handle filename collisions safely.
- Resolve capture dates from CSV metadata, filenames, JSON sidecars and embedded tags.
- Archive JSON sidecars separately and produce accounting/audit reports.

### Repair media dates
- Preview existing media and planned date changes before live repair.
- Read and resolve embedded dates, write supported metadata fields, verify writes and synchronize filesystem timestamps where supported.
- Reuse recorded work where it remains valid instead of repeating completed operations.

### Transfer to Android
- Preview eligible media, destinations and conflicts.
- Use batched ADB preflight, transfer, remote verification and media-scanner requests.
- Retain local files unless remote verification succeeds.
- Recover from recognized ADB connection failures without silently discarding local media.

## Safety and accounting

- **Every discovered media file matters.** Unmatched or surplus Takeout media remains inventoried and eligible for date processing and transfer; it is not treated as disposable orphan data.
- SQLite is the authoritative processing and recovery store.
- Preview/dry-run is available before live changes.
- JSON archival is independent of date correction.
- Android transfer does not run unrelated date-repair work.
- A local transfer source is deleted only after successful remote verification.
- Reports retain the counts and outcomes needed to investigate discrepancies.

## Desktop beta

Launch the desktop application with the bundled `GTMO` executable. For development:

```bash
python -m pip install -r requirements-desktop.txt
python src/desktop_launcher.py
```

The GUI uses the same engine workflow functions as the CLI. GTMO manages ExifTool and Android Platform-Tools from official publisher metadata, verifies each downloaded archive, installs only required files into the per-user application-data directory and reuses cached versions offline. Google Platform-Tools downloads require a one-time licence acknowledgement.

On macOS/Linux the official ExifTool Perl distribution requires a Perl runtime. The Windows ExifTool command-line executable package includes its runtime. Python ZIP support is used for Takeout archives; 7-Zip is not a normal prerequisite.

The original command-line entry point remains available as `python gtmo.py`. The first 5.7.0 beta download is a Windows x64 package; it is published as a GitHub prerelease only after the Windows regression suite, Qt smoke tests and packaging step succeed.

## Desktop direction

The planned desktop interface uses PySide6 / Qt Widgets and is intentionally compact:

- One small, approximately 420 × 380 px home window.
- Three primary workflow choices and secondary Settings.
- Workflow-specific setup, preview, progress and completion views in the same window.
- No tabs, permanent sidebar or always-visible log panels.
- The GUI and CLI use the same workflows, domain models, state store and transfer implementation.

The distribution goal is a self-contained application. GTMO's own runtime and Qt dependencies will be packaged with it. External tools will be obtained from their official publishers, and only the required files for the detected OS, architecture and selected workflow will be installed. Downloads must be verified and known-good versions retained for offline use.

These are development goals, not features to assume are already delivered.

## Development

Run the regression suite:

```bash
python -m unittest discover -s tests -v
```

Compile the current CLI:

```bash
python -m py_compile gtmo.py
```

GitHub Actions runs the test suite across Windows, macOS and Ubuntu with Python 3.10–3.13. Passing CI is a prerequisite for calling cross-platform compatibility verified.

Project notes:
- [Architecture and delivery plan](docs/architecture.md)
- [Compact desktop UI design](docs/gui-design.md)
- [Changelog](CHANGELOG.md)

## Release approach

The 5.7.0 milestone is focused on separating the existing engine into reusable application, domain and infrastructure modules while preserving the CLI and its existing behaviour. The Qt interface and self-contained application packages will follow once the shared engine boundaries are stable and tested.
