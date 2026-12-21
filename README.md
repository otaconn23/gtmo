# GTMO

Google Takeout Media Organizer.

The application is being reconstructed incrementally from its earliest Quota-processing tools. Git commit history is the development record; superseded source files are not retained in a separate snapshots folder.

## Current stage

The early Python processor supports archive extraction, media discovery, filename and JSON-sidecar date resolution, optional embedded metadata reads, ExifTool writes, filesystem-date synchronization, duplicate handling and dry-run/live modes.

## Requirements

- Windows
- Python 3.10+
- ExifTool for embedded metadata operations and writes
- 7-Zip when available; Python ZIP support is also included

## Version and changes

The current version is defined once in `gtmo.py` as `APP_VERSION`. Release notes are maintained in [CHANGELOG.md](CHANGELOG.md).
