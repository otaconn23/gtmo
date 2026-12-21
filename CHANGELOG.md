# Changelog

## 0.4.0
- Add Google Photos Takeout CSV matching and `takenAt` timezone-offset date resolution.
- Add album-aware flattening, selectable duplicate handling, a rename ledger and CSV verification.
- Consolidate the early Python workflow and expose a single application version.

## 0.3.0
- Replace the PowerShell entrypoints with the first Python processing implementation.
- Add dry-run/live modes, archive extraction, media/date discovery, JSON sidecar lookup, ExifTool metadata writes and filesystem-date synchronization.

## 0.2.0
- Add a configurable PowerShell processing workflow with dry-run modes, optional video metadata writes, persistent ExifTool sessions, parallel work and batched writes.

## 0.1.0
- Add the initial Quota flattening utility with collision-safe renaming, progress reporting and empty-directory cleanup.
