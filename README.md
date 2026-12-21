# GTMO

Google Takeout Media Organizer.

GTMO processes Google Takeout media, resolves capture dates, organizes media into album folders, handles duplicates and synchronizes metadata and filesystem dates.

## Current development stage

The current Python workflow supports:
- Google Takeout CSV date matching, including timezone offsets
- Filename, JSON sidecar and embedded metadata date sources
- ZIP extraction and staged media processing
- Album-aware flattening and duplicate policies
- ExifTool metadata writes and filesystem date synchronization
- Rename ledger, CSV verification and dry-run/live modes

## Requirements

- Windows
- Python 3.10+
- ExifTool for embedded metadata operations and writes
- 7-Zip when available; Python ZIP support is also included

## Version and changes

The current version is defined once in `gtmo.py` as `APP_VERSION`. Release notes are maintained in [CHANGELOG.md](CHANGELOG.md).
