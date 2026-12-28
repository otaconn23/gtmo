## Unreleased — Smaller Windows executable

- Keep Windows distribution as one standalone `GTMO.exe`; no installer, adjacent runtime folder or second download is required.
- Remove the unused Qt software-OpenGL runtime and optional Qt plugins from the Windows package while retaining the Windows GUI and offscreen test platforms.
- Reduce the measured Windows executable from 41.04 MiB to 31.86 MiB (22.36%) without changing media-processing code or runtime dependencies.

## 5.7.0-beta.5 — Leaner processing architecture

- Move interactive CLI prompts, menu routing and terminal summaries into `gtmo/cli.py`.
- Move ZIP inventory, manifest caching, album indexing, archive verification and resumable extraction into `gtmo/takeout.py`; keep shared media/repair orchestration in the engine.
- Move the startup recovery/target-structure diagnostic into the CLI adapter, leaving inventory and SQLite recovery operations in the engine.
- Move ADB command execution, host-server recovery, remote inspection and batched verification into `gtmo/android.py`; preserve engine-owned transfer plans, workflow sequencing and SQLite checkpoints.
- Move inventory accounting, unified audit exports and workflow report generation into `gtmo/reports.py`.
- Move the optional album reconciliation utility and its report out of the engine; reuse the shared album-key normalization.
- Move ExifTool and 7-Zip protocols and implementations into `gtmo/tools.py` alongside platform discovery and verified external-component management.
- Keep one shared media-processing engine for the GUI and CLI; preserve Google Takeout, ordinary-folder date repair, surplus-media accounting, preview/live validation and verified-before-delete Android safety.
- Remove macOS-specific platform helpers and keep Windows/Linux as the only supported desktop targets.
- Add focused regression tests for atomic Takeout extraction, flattened album indexing, SQLite checkpoint recovery and same-device ADB reconnect handling.
- Add a post-merge cleanup workflow that deletes the two temporary development branches, leaving `main` as the sole branch.
- Remove the redundant event framework, unused subprocess wrapper and obsolete Android helper functions.
- Share one terminal dashboard lifecycle across Takeout, date repair and Android CLI workflows.
- Share a single subprocess runner between ExifTool and 7-Zip, and consolidate CLI integer prompts into one validator.

## 5.7.0-beta.4 — Leaner package and Windows/Linux builds

- Move the application package to the repository root as gtmo/, removing the unnecessary src/ wrapper; group regression and desktop tests under tests/ and project notes under docs/.
- Replace the full PySide6 distribution with PySide6 Essentials, which supplies the QtCore, QtGui and QtWidgets modules used by the interface.
- Stop embedding the large ExifTool and Android Platform-Tools distributions in every executable. The desktop app downloads, verifies and caches these components automatically when first needed.
- Provide one native executable per supported platform; no adjacent dependency folder or manual tool installation is required.
- Consolidate the previous ten test scripts into four grouped test modules and add Windows and Linux native build checks to CI.
- Preserve the shared processing engine, SQLite recovery, Takeout and ordinary-folder workflows, and existing ADB transfer implementation.
- Add a single `run.py` desktop launcher shared by source runs and PyInstaller builds; keep `python -m gtmo` for CLI use.
- Move the ExifTool and 7-Zip interfaces and implementations into `gtmo/tools.py`, keeping external-process adapters together.
- Build and publish native Windows x64 and Linux x86_64 executables; remove macOS from CI.
- Remove unused event/subprocess abstractions and obsolete Android helpers, consolidate duplicate imports, and share one terminal-dashboard lifecycle across workflows.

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

