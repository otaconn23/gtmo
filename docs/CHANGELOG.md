## 5.7.0-beta.3 — General media folders and single-file Windows app

- Add a source selector for Google Takeout exports and existing photo/video folders.
- Allow existing folders to be date-repaired without Takeout ZIP files or a required `metadata.csv`.
- Reuse the existing recursive media inventory and shared date-resolution, embedded metadata verification and filesystem timestamp pipeline.
- Make folder-repair reports describe ordinary media folders rather than presenting missing Takeout reconciliation as an error.
- Consolidate production code into seven root-level scripts: `gtmo.py`, `app.py`, `data.py`, `store.py`, `tools.py`, `events.py` and `ver.py`.
- Build a single-file Windows `GTMO.exe` with the Python/Qt runtime and verified ExifTool/ADB components embedded; publish the executable directly instead of a ZIP archive.
- Keep the original processing engine shared by the GUI and CLI and preserve the v5.6.13 media-processing and ADB safety invariants.

## 5.7.0-beta.2 — Flat project layout

- Flatten the Python source into root-level modules; remove nested application/domain/infrastructure/desktop package directories.
- Shorten ordinary module, test, workflow, dependency and documentation filenames. Use lowercase names with no underscores and keep ordinary basenames to eight characters or fewer.
- Update every import, test, launcher, workflow path, packaging command and documentation reference together.
- Introduce `ver.py` as the single runtime version source shared by the CLI, engine and desktop app.
- Preserve the v5.6.13 media-processing, SQLite recovery and optimized ADB transfer behaviour; this release is a naming/layout refactor, not a processing rewrite.

