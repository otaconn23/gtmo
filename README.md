# GTMO

**Google Takeout Media Organizer**

[![Tests](https://github.com/otaconn23/gtmo/actions/workflows/tests.yml/badge.svg)](https://github.com/otaconn23/gtmo/actions/workflows/tests.yml)

GTMO helps preserve, organize, repair and transfer media from Google Photos Takeout exports. It reconciles Takeout media with Google's metadata while keeping every discovered media file accounted for—including unmatched and surplus files.

> **Development status:** The current application is the v5.6.13 Python CLI. The shared application package and cross-platform desktop application are under active development. Desktop installers and automatic prerequisite management are not available yet.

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

## Current CLI

The current entry point is `gtmo.py`. Run it with Python 3.10 or newer:

```bash
python gtmo.py
```

Python's standard ZIP support is available for archive handling. ExifTool is required for embedded metadata operations, and Android Platform Tools (ADB) are required for Android transfers. 7-Zip is optional where the built-in ZIP path covers the archive.

The existing command-line application is retained while the package extraction and desktop work proceed. Cross-platform behaviour is being tested; the project should not yet be treated as a finished, supported three-platform desktop release.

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
