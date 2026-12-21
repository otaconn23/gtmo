# GTMO

**Google Takeout Media Organizer**

GTMO organizes Google Takeout exports, corrects media dates, accounts for unmatched media and transfers prepared files to Android for Google Photos.

## What it does

- Inspects single and multipart Takeout ZIP archives and caches validated manifests.
- Resumes interrupted extraction using SQLite recovery state and per-entry validation.
- Matches `metadata.csv` records without excluding unmatched or surplus media from inventory and processing.
- Resolves capture dates from Takeout metadata, filenames, JSON sidecars and embedded tags.
- Flattens media into dynamically derived album folders with collision-safe duplicate handling.
- Applies supported photo/video metadata and synchronizes filesystem timestamps where supported.
- Archives JSON sidecars separately and produces audit/accounting reports.
- Provides Full Takeout, Date Repair and Android transfer workflows with preview and validation.
- Transfers media to Android using batched ADB operations, remote verification, progress/ETA and connection recovery.

## Current application

The current baseline is **GTMO 5.6.13**, a Python command-line application. The existing CLI remains supported while the project evolves toward a compact cross-platform Qt desktop application.

The planned desktop interface is intentionally small: three primary workflows (Organize Google Takeout, Repair Media Dates, Transfer to Android), a secondary Settings view, and focused setup, preview, progress and completion screens. It will not use a tab-heavy dashboard.

See:
- [Desktop UI design](docs/gui-design.md)
- [Architecture and delivery plan](docs/architecture.md)

## Safety and data integrity

- Preview and dry-run before live processing.
- SQLite is the authoritative processing and recovery store.
- All discovered media remains accounted for, including unmatched/surplus files.
- JSON archival is separate from date correction.
- Android source files are retained unless remote transfer verification succeeds.
- Recovery and audit information support troubleshooting and continuation.

## Current CLI requirements

- Windows, macOS or Linux with Python 3.10 or newer (platform-specific behaviour is still being validated).
- ExifTool for embedded metadata operations.
- Android Platform Tools (ADB) for Android transfers.
- Python's ZIP support is used as a fallback when 7-Zip is unavailable.
- Rich is optional; a plain-console display remains available.

Run `gtmo.py` with Python. GTMO prompts for the relevant source folders, metadata file, workflow and transfer settings. Use preview/dry-run modes before changing media.

## Planned desktop distribution

The target is a self-contained application for Windows, macOS and Linux. The application runtime and Qt dependencies will be packaged with GTMO. External tools will be retrieved selectively from their official publishers, verified, and managed by GTMO so users do not need to install or configure prerequisites manually. Previously installed verified components will remain available for offline use.

This is a development target, not a claim that desktop installers or automatic component management are available in the current CLI release.

## Development

The active application baseline is `gtmo.py`; its version is defined in `APP, VER`. Regression tests are in `tests/`. CI compiles the application and runs tests on Windows, macOS and Linux across supported Python versions.

Release history is in [CHANGELOG.md](CHANGELOG.md).
