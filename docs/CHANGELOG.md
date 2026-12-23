## 5.7.0-beta.4 — Leaner package and Windows/Linux builds

- Move the application package to the repository root as gtmo/, removing the unnecessary src/ wrapper; group regression and desktop tests under tests/ and project notes under docs/.
- Replace the full PySide6 distribution with PySide6 Essentials, which supplies the QtCore, QtGui and QtWidgets modules used by the interface.
- Stop embedding the large ExifTool and Android Platform-Tools distributions in every executable. The desktop app downloads, verifies and caches these components automatically when first needed.
- Provide one native executable per supported platform; no adjacent dependency folder or manual tool installation is required.
- Consolidate the previous ten test scripts into four grouped test modules and add Windows and Linux native build checks to CI.
- Preserve the shared processing engine, SQLite recovery, Takeout and ordinary-folder workflows, and existing ADB transfer implementation.
- Add a single `run.py` desktop launcher shared by source runs and PyInstaller builds; keep `python -m gtmo` for CLI use.
- Move terminal prompts and the interactive CLI workflow into `gtmo/cli.py`, leaving `gtmo/engine.py` as the shared processing layer.
- Move ADB command execution, device recovery, remote inspection and batch verification into `gtmo/android.py`; keep workflow orchestration and recovery state in the shared engine.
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

