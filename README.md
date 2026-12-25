<div align="center">

# GTMO

**Organize media · Repair dates · Transfer to Android**

A compact desktop tool for Google Photos exports and existing photo/video folders

[**Download**](https://github.com/otaconn23/gtmo/releases) · [How it works](#how-it-works) · [Changelog](docs/CHANGELOG.md)

![Status](https://img.shields.io/badge/status-beta-d69b35)

</div>

## Choose a workflow

| Google Takeout | Existing media folder |
|---|---|
| Organize an export and restore dates | Scan and repair dates in a folder you already have |
| Rebuild album folders | Keep the existing folder structure |
| Match files with Google Photos metadata | Use available file metadata, sidecars and filenames |

## What you need

### Google Takeout

1. Download **Google Photos** from [Google Takeout](https://takeout.google.com/)
2. Keep every ZIP part together in one folder
3. Export a reference `metadata.csv` using [Google Photos Toolkit (GPTK)](https://github.com/xob0t/Google-Photos-Toolkit)

**GPTK setup:** install the [Tampermonkey browser extension](https://www.tampermonkey.net/), install the [GPTK userscript](https://github.com/xob0t/Google-Photos-Toolkit), open Google Photos and use GPTK's metadata export. Save `metadata.csv` in the same folder as the Takeout ZIP files.

Keep the original ZIP files as your backup. GTMO can read the archives directly; you do not need to extract them first.

### Existing photo/video folder

Select the folder containing the media you want to scan

- No Takeout export or `metadata.csv` required
- A reference `metadata.csv` and JSON sidecars can improve date matching when available
- GTMO scans supported photo and video formats, including subfolders

**Limitations:** this workflow repairs dates; it does not extract ZIPs, rebuild Google Photos albums or recreate missing media. It cannot determine a reliable capture date when no usable date source exists. Unresolved files are reported rather than assigned a guessed date.

## How it works

1. **Inventory** — find media, archives and sidecars
2. **Match** — connect files to CSV records and JSON sidecars when available
3. **Resolve dates** — use reference data, filenames and embedded metadata
4. **Repair** — write and verify supported media dates
5. **Sync** — update filesystem timestamps

Takeout processing also extracts media and rebuilds album folders. Existing-folder processing leaves your folder structure in place.

## Transfer to Android

Choose **Transfer to Android** to send a folder or album to a connected Android device

- Preview files and conflicts
- Transfer in batches
- Verify files on the device
- Keep local originals if verification fails

## Download and run

[**Download the latest release**](https://github.com/otaconn23/gtmo/releases)

GTMO is in beta. Download availability varies by release and platform. The desktop build includes its Python and Qt runtime. ExifTool and Android Debug Bridge are downloaded from their official publishers, verified and managed by GTMO when needed.

## First run

1. Choose a workflow
2. Select its source folder
3. Review the preview and unresolved items
4. Run when the planned changes look right

Keep your original media and Takeout archives until you have checked the results.

## Developer

Requires Python 3.10+

```bash
python -m pip install -e .
python run.py
```

[Desktop guide](docs/gui.md) · [Architecture](docs/architecture.md) · [Changelog](docs/CHANGELOG.md) · [Third-party notices](NOTICE.md)
