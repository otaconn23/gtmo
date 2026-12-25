<div align="center">

# GTMO

**Organize media. Repair dates. Transfer to Android.**

One focused desktop utility for Google Takeout exports and everyday photo/video folders.

[**Download GTMO**](https://github.com/otaconn23/gtmo/releases) · [Documentation](docs/gui.md) · [Changelog](docs/CHANGELOG.md)

![Platforms](https://img.shields.io/badge/platform-Windows%20%7C%20Linux-526579)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB)
![Status](https://img.shields.io/badge/status-Beta-d69b35)

</div>

## Choose what you're working with

| Google Takeout export | Existing media folder |
|---|---|
| Organize an export, rebuild album folders and reconcile Google Photos metadata. | Scan and repair an ordinary photo/video folder. No Takeout export or `metadata.csv` required. |
| Inventory ZIP parts, resume extraction and account for every discovered media file. | Resolve dates from filenames, sidecars, reference CSV data and embedded metadata. |

Both workflows share the same date-resolution and metadata-writing engine.

## Transfer to Android

Send photos and videos to a connected Android device using ADB.

- Preview the transfer scope, destination and conflicts.
- Transfer and verify files in batches.
- Keep local originals unless remote verification succeeds.

Android transfer is a separate workflow; it does not run unrelated date-repair work.

## Download

**[Get GTMO from GitHub Releases →](https://github.com/otaconn23/gtmo/releases)**

GTMO is currently in beta. Each release page lists the downloads available for that version and platform. Windows x64 and Linux x86_64 are the supported desktop targets; older beta releases may not include both builds.

The desktop app is distributed as a single executable with its Python and Qt runtime. ExifTool and Android Debug Bridge are downloaded from their official publishers, verified and cached automatically when first needed. An internet connection is required for the first download of each component.

On Linux, make the downloaded file executable before launching it:

```bash
chmod +x GTMO-linux-x86_64
./GTMO-linux-x86_64
```

## Before your first run

GTMO can make changes to media metadata and transfer files. Start with a copy of a small collection:

1. Choose **Google Takeout export** or **Existing photo/video folder**.
2. Select the source folder.
3. Review the preview, planned changes and unresolved items.
4. Run the workflow only when the preview looks right.

Keep your original media and Takeout export until you have checked the results.

## Safety

- Every discovered Takeout media file stays accounted for, including unmatched and surplus files.
- Preview changes before live processing.
- SQLite stores processing and recovery state.
- JSON sidecar archival is separate from date correction.
- Local files are retained when Android transfer verification fails.

## Run from source

Requires Python 3.10 or newer.

```bash
python -m pip install -e .
python run.py
```

To use the command-line interface:

```bash
python -m gtmo
```

To build a native executable on Windows or Linux:

```bash
python -m pip install -e ".[build]"
python build.py
```

## Project documentation

- [Desktop interface](docs/gui.md)
- [Architecture and project structure](docs/architecture.md)
- [Version history](docs/CHANGELOG.md)
- [Third-party notices](NOTICE.md)
