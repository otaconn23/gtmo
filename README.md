# GTMO

**Google Takeout Media Organizer**

GTMO organizes Google Takeout exports, corrects media dates, accounts for unmatched media and transfers prepared files to Android for Google Photos.

## Features

- Inspect single and multipart ZIP archives; cache validated manifests.
- Resume interrupted extraction using SQLite recovery state and per-entry validation.
- Match `metadata.csv` records to media without excluding unmatched or surplus files from inventory and processing.
- Resolve capture dates from Takeout metadata, filenames, JSON sidecars and embedded tags.
- Flatten media into dynamically derived album folders with collision-safe duplicate handling.
- Apply supported photo/video metadata and synchronize filesystem timestamps.
- Archive JSON sidecars separately and produce audit/accounting reports.
- Run Full Takeout and Date Repair workflows, with dry-run and validation steps.
- Transfer selected media to Android with grouped destination preflight, batched remote verification, progress/ETA and ADB recovery.

## Requirements

- Windows and Python 3.10 or newer.
- ExifTool for embedded metadata reads and writes.
- Android Platform Tools (ADB) for Android transfers.
- 7-Zip is optional; Python ZIP support is available as a fallback.
- Rich is optional; GTMO retains a plain-console progress display when Rich is unavailable.

## Running

Run `gtmo.py` with Python. GTMO prompts for the relevant source folders, metadata file, workflow and transfer settings. Use dry-run/preview modes before making changes to media.

## Development

The active application is `gtmo.py`. Its version is defined once in `APP, VER`. The concise release history is in [CHANGELOG.md](CHANGELOG.md); Git commit history records each reconstructed development step. No historical source-snapshot folder is maintained.
