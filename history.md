## 5.7.0-beta.2 — Flat project layout


- Flatten the Python source into root-level modules; remove nested application/domain/infrastructure/desktop package directories.
- Shorten ordinary module, test, workflow, dependency and documentation filenames. Use lowercase names with no underscores and keep ordinary basenames to eight characters or fewer.
- Update every import, test, launcher, workflow path, packaging command and documentation reference together.
- Introduce `ver.py` as the single runtime version source shared by the CLI, engine and desktop app.
- Preserve the v5.6.13 media-processing, SQLite recovery and optimized ADB transfer behaviour; this release is a naming/layout refactor, not a processing rewrite.


## 5.7.0-beta.1 — Desktop testing preview

This is the first desktop testing preview built on the v5.6.13 processing engine.

### Added
- Compact PySide6 desktop interface with Organize, Repair Dates and Android Transfer workflows.
- GUI setup, dry-preview, explicit live confirmation, progress, safe cancellation and completion screens.
- Desktop calls the same preview/live engine functions as the CLI.
- Official publisher component setup for ExifTool and Google Android Platform-Tools.
- Managed, versioned component storage, offline reuse and checksum verification.
- Cross-platform Qt window-construction smoke tests and desktop package launcher.

### Preserved
- v5.6.13 inventory, metadata matching, date resolution, SQLite recovery and ADB transfer algorithms.
- Surplus and unmatched media remain inventoried and eligible for date processing and Android transfer.
- Local Android media is retained unless remote content and timestamp verification succeeds.
- Android transfer completes batch verification before pausing.

### Testing notes
- This is a beta preview. Cross-platform smoke tests and packaged builds are required before considering it stable.
- Test with copies of media and a small Android batch before any large live operation.
- macOS/Linux use the official ExifTool Perl distribution and require a Perl runtime; the Windows command-line executable package includes its runtime.

---

## Unreleased
- Introduce UI-neutral workflow events, user-interaction requests and cooperative cancellation contracts.
- Add cross-platform OS/architecture detection, application-data paths and a shared subprocess runner foundation.
- Add selective, versioned component installation with HTTPS source restrictions, SHA-256 verification, archive-path validation and explicit licence acceptance support.
- Extract the canonical media, metadata, configuration and run-statistics models into `models.py`; keep the existing CLI importing the same definitions.
- Add regression coverage for platform paths, process execution, component installation and model identity.


## 5.6.13
- Remove the duplicate metadata-cache writer so cached media identities remain consistent.
- Verify transferred Android files by SHA-256 in the existing 20-file remote batches; retain local files on mismatch or incomplete verification.
- Add regression tests and Windows/macOS/Linux CI coverage.

## 5.6.12
- Detect and clear a hung Windows ADB-server listener on port 5037 before retrying server startup and device discovery.

## 5.6.11
- Keep the current filename visible during actual transfers, but suppress the current-file detail line during remote verification.

## 5.6.10
- Show the transfer, verification and inter-batch delay phases in the same live progress area.
- Use phase-specific progress and countdown information without displaying a transfer filename during verification.

## 5.6.9
- Include the batch number and verified/removal counts in the single-line batch completion update.

## 5.6.8
- Keep recent activity compact by updating the latest batch result instead of accumulating repeated completion messages.

## 5.6.7
- Consolidate transfer progress, file counts, throughput, ETA and elapsed time in the live-run panel.
- Keep the active batch and transfer progress together in one compact view.

## 5.6.6
- Replace sampled Rich time-remaining estimates with elapsed/completed-based ETA and explicit transfer throughput.
- Keep ETA, rate and elapsed time stable in the live progress display.

## 5.6.5
- Add an Android-only inventory snapshot so transfer planning skips unrelated Takeout CSV, JSON and archive metadata work.
- Verify transferred files in batches rather than requiring a separate remote verification call for each file.

## 5.6.4
- Show the active Android filename, extension and file size in the live transfer progress panel.

## 5.6.3
- Refine progress-state handling across the Android transfer workflow.

## 5.6.2
- Preflight Android destinations in 20-file ADB batches, collecting remote existence, size and hash information without one inspection round-trip per file.
- Reuse the batch results when deciding which files need transfer.

## 5.6.1
- Add progress feedback for root-folder discovery and media path-signature checks.
- Improve dashboard label updates and metadata-match progress reporting.

## 5.6.0
- Add ADB connection-loss detection, server restart/reconnect attempts and remote file inspection/verification.
- Batch Android media-scan requests and keep elapsed-time display updating during long operations.

## 5.5.0
- Introduce stable `mediaKey`/`dedupKey` identities and separate media accounting from Google Photos metadata matching.
- Account for additional/unmatched media and associated, archived and unassociated JSON sidecars.

## 5.4.0
- Advance the SQLite schema to version 5 while preserving existing state.
- Split ExifTool writes using a command-length budget to avoid Windows CreateProcess limits.

## 5.3.10
- Persist operation outcomes by final output path so verified work can be reused even after staging sources disappear.
- Track changed, already-correct, reused, unresolved and failed date outcomes.

## 5.3.9
- Use CRC32 plus a stable stat signature for immutable JSON sidecars instead of redundant SHA-256 reads.
- Add centralized staging cleanup.

## 5.3.8
- Refine archive reconciliation so only validated reused outputs contribute to the existing-output count.

## 5.3.7
- Add collision-aware JSON sidecar aliases to improve matching when sidecar names overlap.

## 5.3.6
- Add a flattened-album index and use metadata CSV expected sizes during matching.

## 5.3.5
- Resolve album identity from directory components to improve matching of flattened media.

## 5.3.3
- Improve final-output index lookup and derive album keys consistently from archive members.

## 5.3.2
- Extract ZIP members atomically and validate cached outputs using file fingerprints and ExifTool media checks.

## 5.3.0
- Add a final-output index and stronger worklist-to-manifest matching.

## 5.2.5
- Introduce SQLite `StateStore` for persistent manifests, worklists, operation records and recovery metadata.
- Add migration/promotion helpers for existing manifest and worklist data.

## 5.2.4
- Count only media files in archive/folder manifest progress; JSON and other entries remain inventoried without inflating the media total.

## 5.2.3
- Cache validated ZIP manifests using archive fingerprints and entry digests to reuse unchanged inventories.

## 5.2.1
- Add an optional pause before exit so users can review final results and messages.

## 5.2.0
- Add persistent run-recovery checkpoints, target-structure assessment and grouped Takeout archive handling.
- Add ZIP-member validation to support safer resumable extraction.

## 5.0.2
- Add discovery and selection of flattened album folders as Android transfer sources.

## 5.0.1
- Add explicit comparison and snapshot helpers for embedded date fields and filesystem timestamp alignment.

## 5.0.0
- Add Android/ADB transfer with device selection, destination and cutoff planning, preview/live execution and transfer reporting.
- Add remote destination checks, timestamp handling and Android media-scan requests.

## 4.8.0
- Introduce reusable operation blocks and workflow recipes for Full Takeout and Date Repair.
- Separate discovery, extraction, date resolution, metadata writing, verification and reporting into composable stages.

## 4.7.0
- Add a dedicated Date Repair workflow with preview plans, validation, summaries and repair reports.

## 4.6.0
- Detect and consolidate identical metadata inventories to avoid repeated processing of equivalent CSV inputs.

## 4.4.0
- Add the live Rich dashboard and a shared runner for progress-aware workflows.

## 4.3.0
- Add structured metadata records/accounting, archive discovery, legacy metadata loading and run-plan validation.

## 4.0.0
- Add safer ZIP member-path handling and run-scoped staging cleanup.

## 3.0.0
- Rebuild the v2.14 application around typed models, tool protocols and focused pipeline stages.
- Add parallel hashing/date work, batched EXIF operations and structured error reporting.

## 2.14.0
- Integrate archive manifests, metadata matching, album-aware media organization and date correction into GTMO.
- Add JSON/CSV/text manifests, an attention-first work list, CSV verification and manifest-only mode.
- Normalize the source release label `v2.14` to SemVer `2.14.0`.

## 0.4.0
- Add Google Photos Takeout CSV matching and `takenAt` timezone-offset date resolution.
- Add album-aware flattening, selectable duplicate handling, a rename ledger and CSV verification.

## 0.3.0
- Replace the PowerShell entrypoints with the first Python processing implementation.
- Add dry-run/live modes, archive extraction, media/date discovery, JSON sidecar lookup, ExifTool metadata writes and filesystem-date synchronization.

## 0.2.0
- Add a configurable PowerShell processing workflow with dry-run modes, optional video metadata writes, persistent ExifTool sessions, parallel work and batched writes.

## 0.1.0
- Add the initial Quota flattening utility with collision-safe renaming, progress reporting and empty-directory cleanup.
