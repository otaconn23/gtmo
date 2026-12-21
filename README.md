# GTMO

**Google Takeout Media Organizer**

GTMO organizes Google Takeout exports, resolves capture dates, preserves album structure, handles duplicates and prepares media metadata for reliable use in Google Photos.

## Current capabilities

- Inspect ZIP archives and generate JSON, CSV and text manifests.
- Build a unified work list with attention items surfaced.
- Match Google Takeout metadata CSV rows to local media.
- Resolve dates from CSV metadata, filenames, JSON sidecars and embedded tags.
- Flatten media into dynamically derived album folders.
- Apply configurable duplicate handling and collision-safe renaming.
- Write supported EXIF/video metadata and synchronize filesystem dates.
- Run a dry run, live processing, CSV verification or manifest-only workflow.

## Requirements

- Windows
- Python 3.10+
- ExifTool for embedded metadata and write operations
- 7-Zip is used when available; Python ZIP support is also included

## Development

The active application is `gtmo.py`. Its version is defined once in `APP, VER`. Release notes are maintained in [CHANGELOG.md](CHANGELOG.md). The commit history records the evolution of the working application; superseded source files are not copied into a separate archive directory.
