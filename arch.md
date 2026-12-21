# Project layout and versioning

## Repository layout

All seven production Python scripts sit directly in the Git root. Responsibilities are consolidated into cohesive files rather than split into many tiny modules.

| File | Responsibility |
|---|---|
| `gtmo.py` | Shared processing engine, Takeout workflows, folder date repair, Android transfer and CLI entry point |
| `app.py` | Complete Qt desktop interface and application entry point |
| `data.py` | Media/domain models, date parsing, metadata matching and JSON sidecar naming |
| `store.py` | SQLite processing state, operation records and recovery |
| `tools.py` | Platform paths, subprocess execution, verified ExifTool/ADB installation and bundled-tool discovery |
| `events.py` | Cooperative cancellation and UI-neutral workflow events |
| `ver.py` | Single runtime version source |

Root-level `test*.py` files cover regression and desktop behaviour. Project notes and build/licensing files also remain at the root. GitHub Actions workflows stay under `.github/workflows`, a fixed GitHub convention.

## Naming rules

Ordinary filenames use lowercase letters, no underscores and short descriptive basenames of eight characters or fewer. Standard exceptions are `README.md`, `.gitignore`, and GitHub's required `.github/workflows` directory.

Do not add nested source packages or tiny modules for one or two helpers. Keep the processing engine shared and cohesive. Split a production responsibility only when doing so clearly improves maintainability without duplicating workflow behaviour.

## Versioning

`ver.py` is the only source of the runtime version. The CLI, desktop application and recovery metadata all read the same value.

Each release has a matching immutable Git tag, such as `v5.7.0-beta.3`. Never move or overwrite a published tag or release. A later change receives a new prerelease identifier and its own history entry.

## Shared processing engine

`gtmo.py` is the sole owner of media inventory, Takeout extraction/organization, date resolution, metadata writing and verification, filesystem timestamp synchronization, SQLite checkpoints and ADB transfer. The CLI entry point and Qt desktop adapter call the same functions. The UI must not implement a second version of any processing stage.

The two source workflows are:

- **Google Takeout export:** archive inventory, metadata reconciliation, extraction, album organization, date processing and reports.
- **Existing photo/video folder:** recursive media inventory and date processing without extraction or flattening. A reference `metadata.csv` is optional; filenames, JSON sidecars and embedded tags remain date sources.

Both workflows share the same date and metadata pipeline where appropriate. Android transfer remains a separate operation and does not trigger unrelated date repair.

## Single-file Windows release

`build.py` stages the Windows third-party tools from official publisher archives, verifies upstream checksums, and builds one `GTMO.exe` using PyInstaller's one-file mode. Python, Qt, ExifTool, its support files, ADB and its required Windows support files are embedded.

PyInstaller extracts bundled files automatically into its private temporary runtime directory when the application starts. Users do not need to install Python, unpack a ZIP or manage a folder beside the EXE. The build includes third-party licence notices; see `notice.md`.

The release is built on Windows x64. A one-file bundle has a modest startup extraction cost compared with a folder-based build.

## Safety and performance invariants

- SQLite remains the authoritative processing and recovery store.
- Every discovered media file remains accounted for, including unmatched and surplus Takeout media.
- A normal media folder does not require Takeout archives or `metadata.csv`.
- JSON archival remains independent of date correction.
- Android-only transfer does not run unrelated date repair.
- ADB preflight, push, verification and media scanning remain batched.
- Local Android sources are deleted only after successful remote verification.
- On disconnect, mismatch or incomplete verification, retain the local source.

## Development and release

Install development dependencies with `python -m pip install -r deps.txt`.

Run regression and GUI tests with:

```bash
python -m unittest discover -s . -p "test*.py" -v
```

Run the CLI with `python gtmo.py`; run the desktop app with `python app.py`; build the standalone Windows release with `python build.py`.
