# Project layout and versioning

## Repository layout

The Python application is deliberately kept flat. All application modules sit at the repository root; no nested `src`, package or feature directories are used.

| File | Responsibility |
|---|---|
| `gtmo.py` | Original command-line entry point and compatibility exports |
| `engine.py` | Shared workflows, inventory, date repair and Android transfer |
| `models.py` | Canonical media, metadata, configuration and run models |
| `dates.py` | Capture-date parsing |
| `match.py` | Metadata reconciliation and filename identity |
| `sidecar.py` | JSON sidecar naming rules |
| `store.py` | SQLite state and recovery store |
| `cancel.py`, `events.py` | Cooperative cancellation and UI-neutral events |
| `plat.py`, `process.py` | Platform detection and subprocess execution |
| `comps.py`, `publish.py` | Verified external-component installation and official publisher discovery |
| `window.py`, `app.py` | Qt desktop window and application entry point |
| `ver.py` | Single runtime version source |

Regression and desktop smoke tests are root-level `test*.py` modules. Project notes are root-level Markdown files. GitHub Actions workflows remain under `.github/workflows`, which is a fixed GitHub requirement.

## Naming rules

Ordinary filenames use lowercase letters and short descriptive names, without underscores. The basename is no longer than eight characters where practical. The standard repository exceptions are `README.md`, `.gitignore`, and GitHub's required `.github/workflows` directory.

Do not create a second source tree, duplicate module, compatibility copy, or nested package just to group a feature. Keep cohesive responsibilities in the existing flat modules.

## Versioning

`ver.py` is the only source of the runtime version:

- Engine recovery metadata uses the value imported from `ver.py`.
- The Qt application window reports the same value to the operating system.
- The CLI exposes the same value through its compatibility module.
- Release notes and the version history use the same SemVer prerelease label.

Each release has a matching immutable Git tag, such as `v5.7.0-beta.2`. Never move or overwrite a previously published tag or release. A change after publication receives a new prerelease identifier and its own history entry.

## Shared engine and compatibility

The desktop app and CLI both call `engine.py`. UI handlers must not duplicate inventory, date resolution, SQLite, metadata writing or ADB transfer logic. `gtmo.py` preserves the original CLI entry point and exposes engine symbols so existing integrations and regression tests can continue to patch the same functions.

The current engine is intentionally kept as one connected workflow module. Further separation should happen only when a boundary is cohesive and the regression suite demonstrates that behaviour is unchanged.

## Safety and performance invariants

- SQLite remains the authoritative processing and recovery store.
- Every discovered media file remains accounted for, including unmatched and surplus Takeout media.
- JSON archival remains independent of date correction.
- Android-only transfer does not run unrelated date repair.
- ADB preflight, push, verification and media scanning remain batched.
- Local Android sources are deleted only after successful remote verification.
- On disconnect, mismatch or incomplete verification, retain the local source.

## Development and release

Install the desktop development dependencies with `python -m pip install -r deps.txt`.

Run all regression and GUI tests with:

```bash
python -m unittest discover -s . -p "test*.py" -v
```

Run the CLI with `python gtmo.py`. Run the Qt desktop app with `python app.py`.

The release workflow builds the Windows x64 application, reruns the complete test suite, packages it with PyInstaller and publishes a prerelease only after the build succeeds.
