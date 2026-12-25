<div align="center">

# GTMO

**Organize media · Repair dates · Transfer to Android**

A compact desktop utility for Google Photos exports and existing photo and video folders.

[**Download**](https://github.com/otaconn23/gtmo/releases) · [How it works](#how-it-works) · [Changelog](docs/CHANGELOG.md)

![Status](https://img.shields.io/badge/status-beta-d69b35)

</div>

## Choose a workflow

GTMO has two separate workflows. Choose the one that matches the media you want to work with.

### 1. Google Takeout export

Choose this option to organize a Google Photos export downloaded through Google Takeout.

1. Download your Google Photos library from [Google Takeout](https://takeout.google.com/).
2. Keep all numbered ZIP parts together in one folder. GTMO can read the archives directly, so you do not need to extract them first.
3. Export a reference `metadata.csv` using [Google Photos Toolkit (GPTK)](https://github.com/xob0t/Google-Photos-Toolkit). Save the file in the same folder as the Takeout ZIP files.

**GPTK setup:** Install the [Tampermonkey browser extension](https://www.tampermonkey.net/), then install the [GPTK userscript](https://github.com/xob0t/Google-Photos-Toolkit). Open Google Photos, run the metadata export and save the resulting `metadata.csv` beside your Takeout archives.

**What this workflow does**

- Inventories the Takeout archives, media files and JSON sidecars.
- Matches media with available Google Photos reference data.
- Extracts media and rebuilds album folders.
- Resolves and repairs dates using reference data, sidecars, filenames and embedded metadata.
- Keeps unmatched and additional media in the inventory and processing workflow.

Keep the original Takeout ZIP files as your backup.

### 2. Existing photo/video folder

Choose this option when your photos and videos are already in a folder on your computer and you want to scan or repair dates without processing a Google Takeout export.

Select the folder containing the media you want to scan.

- No Takeout export or reference `metadata.csv` is required.
- An optional reference `metadata.csv` and JSON sidecars can improve date matching when available.
- GTMO scans supported photo and video formats, including files in subfolders.
- GTMO repairs dates while keeping your existing folder structure.

**Limitations:** This workflow does not extract Takeout archives, rebuild Google Photos albums or recreate missing media. When no reliable capture date can be determined, GTMO reports the file as unresolved rather than assigning a guessed date.

## Transfer to Android

Transfer to Android is a separate action. It is not a third source workflow. Choose a folder or album, connect your Android device and select the destination.

- Preview the files and destination conflicts before transferring.
- Transfer media in batches using Android Debug Bridge (ADB).
- Verify files on the device.
- Keep local originals when transfer verification fails.

## How it works

For date repair, GTMO uses a shared processing pipeline:

1. **Inventory** supported media, archives and sidecars.
2. **Match** files with available reference records and metadata.
3. **Resolve dates** using the available evidence.
4. **Repair** supported media dates and verify the changes.
5. **Sync timestamps** with the resolved capture dates.

The Google Takeout workflow also extracts media and rebuilds album folders. The existing-folder workflow leaves the folder structure in place.

## Download and run

[**Download GTMO from GitHub Releases**](https://github.com/otaconn23/gtmo/releases)

Download the build listed for your platform. GTMO is distributed as a single application file with its Python and Qt runtime included.

ExifTool and Android Platform-Tools are obtained from their official publishers when a workflow first needs them. GTMO verifies the downloads and caches the tools for later use. The first use of a workflow that needs one of these tools requires an internet connection. ADB setup also requires acceptance of the applicable Android SDK licence terms.

GTMO is currently in beta. Keep your original media and Takeout archives until you have reviewed the results.

## First run

1. Launch GTMO.
2. Choose **1. Google Takeout export** or **2. Existing photo/video folder**.
3. Select the source folder.
4. Review the preview, planned changes and unresolved items.
5. Start the operation after checking the preview.

## Developer

Requires Python 3.10 or later.

```bash
python -m pip install -e .
python run.py
```

[Desktop guide](docs/gui.md) · [Architecture](docs/architecture.md) · [Changelog](docs/CHANGELOG.md) · [Third-party notices](NOTICE.md)
