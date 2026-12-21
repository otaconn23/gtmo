"""Canonical GTMO domain types and media classification constants."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

MNF_JSON = "manifest_export.json"
MNF_CSV = "manifest_export.csv"
MNF_TXT = "manifest_export_summary.txt"
STATE_DB_NAME = "state.db"

PHOTO_EXTS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".avif",
    ".tif", ".tiff", ".bmp", ".dng", ".cr2", ".cr3", ".nef", ".nrw",
    ".arw", ".orf", ".raf", ".rw2", ".pef", ".srw", ".3fr", ".ari",
    ".bay", ".cap", ".dcs", ".dcr", ".drf", ".erf", ".fff", ".gpr",
    ".iiq", ".k25", ".kdc", ".mef", ".mos", ".mrw", ".raw", ".rwl",
    ".sr2", ".srf", ".x3f", ".jxl",
}
VIDEO_EXTS = {
    ".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".avi", ".mkv", ".webm",
    ".wmv", ".mpg", ".mpeg", ".mts", ".m2ts", ".ts", ".vob", ".asf",
    ".f4v", ".flv", ".mxf",
}
MEDIA_EXTS = PHOTO_EXTS | VIDEO_EXTS

class MediaType:
    PHOTO = "photo"
    VIDEO = "video"
    OTHER = "other"

class DuplicateMode:
    RENAME = 1
    DUPLICATES_FOLDER = 2
    DELETE = 3

class DateSource:
    CSV = "csv"
    FILENAME = "fn"
    JSON = "json"
    EXIF = "exif"
    UNKNOWN = "unknown"

# Error codes written to skip log. Detailed stage outcomes are also recorded
# independently in reports so one failure never masks another.
ERR_NO_DATE = 1
ERR_FLATTEN = 4
ERR_METADATA_WRITE = 5
ERR_METADATA_VERIFY = 6
ERR_FILESYSTEM_MODIFIED = 7
ERR_WINDOWS_CREATED = 8
ERR_JSON_ARCHIVE = 9
ERR_HASH = 10
ERR_SYNC = ERR_FILESYSTEM_MODIFIED  # compatibility alias

# ═══════════════════════════════════════════════════════════════════════════
# DATA MODELS
# ═══════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class ManifestEntry:
    src: str                    # "zip" | "folder"
    archive: str                # archive/folder name
    path: str                   # relative path within archive
    name: str                   # filename
    ext: str                    # lowercased extension
    size: Optional[int]         # bytes
    modified: Optional[str]     # archive mtime string
    crc: Optional[str]          # CRC32 hex
    album: Optional[str]        # detected album folder (derived from path)
    is_json: bool               # True if .json sidecar

@dataclass
class ListRow:
    item_id: int
    needs_attention: bool
    status: str
    date_source: str
    target_date: Optional[datetime]
    current_date: Optional[datetime]
    name: str
    ext: str
    album: str
    archive: str
    rel_path: str
    staged_path: str = ""
    sidecar_path: str = ""
    size: Optional[int] = None
    crc: Optional[str] = None
    notes: str = ""

@dataclass
class MediaItem:
    """Mutable item tracked through pipeline."""
    path: Optional[Path]
    orig_path: Path
    rel_path: str
    name: str
    stem: str
    ext: str
    album: Optional[str]
    size: Optional[int]
    source_name: Optional[str] = None
    source_size: Optional[int] = None
    source_crc: Optional[str] = None
    sha256: Optional[str] = None
    is_duplicate: bool = False
    capture_dt: Optional[datetime] = None
    date_source: Optional[str] = None
    error_code: int = 0
    flattened_ok: bool = True
    synced_ok: bool = True
    sidecar_path: Optional[Path] = None
    csv_match: str = ""
    csv_warning: str = ""
    sidecar_archived: bool = False
    metadata_write_status: str = "not_attempted"
    metadata_verify_status: str = "not_required"
    embedded_date_after: Optional[datetime] = None
    metadata_write_error: str = ""
    metadata_verify_error: str = ""
    filesystem_modified_status: str = "not_attempted"
    filesystem_created_status: str = "not_applicable"
    filesystem_error: str = ""
    error_detail: str = ""

    @property
    def media_type(self) -> str:
        if self.ext.lower() in PHOTO_EXTS:
            return MediaType.PHOTO
        if self.ext.lower() in VIDEO_EXTS:
            return MediaType.VIDEO
        return MediaType.OTHER

    @property
    def norm_path(self) -> str:
        return os.path.normcase(os.path.abspath(str(self.path))).casefold() if self.path else ""

    @property
    def norm_orig_path(self) -> str:
        return str(self.orig_path.resolve()).lower()

@dataclass
class ManifestSummary:
    target_dir: Path
    archives: list[dict]
    total_entries: int
    total_media: int
    total_json: int
    extensions: dict[str, int]
    json_patterns: dict[str, int]
    albums_media: dict[str, int]
    albums_json: dict[str, int]
    repeated_filename_count: int
    sample_repeated_filenames: dict[str, list[dict]]
    sample_json_paths: list[str]
    sample_media_paths: list[str]

@dataclass
class RunStats:
    zips: int = 0
    source_media: int = 0  # media entries listed in the preflight manifest
    root_media: int = 0
    nested_media: int = 0
    jsons: int = 0
    kept: int = 0
    dups_dir: int = 0
    dups_del: int = 0
    renamed: int = 0
    pruned: int = 0
    from_csv: int = 0
    from_fn: int = 0
    from_json: int = 0
    from_exif: int = 0
    unresolved: int = 0
    synced: int = 0
    cleaned_jsons: int = 0  # JSON sidecars moved to ./json
    skipped: int = 0
    needs_attn: int = 0
    metadata_csv_files: int = 0
    metadata_csv_in_archives: int = 0
    metadata_csv_duplicate_copies: int = 0
    metadata_rows: int = 0
    metadata_unique_records: int = 0
    metadata_dated_rows: int = 0
    additional_media: int = 0
    additional_media_dated: int = 0
    additional_media_failed: int = 0
    additional_media_unresolved: int = 0
    json_associated: int = 0
    json_archived_total: int = 0
    json_unassociated: int = 0
    takeout_groups: int = 0
    missing_takeout_parts: int = 0
    csv_inventory_expected: int = 0
    csv_inventory_correct: int = 0
    csv_inventory_discrepancy: int = 0
    csv_matched: int = 0
    csv_missing: int = 0
    csv_ambiguous: int = 0
    csv_dated: int = 0  # metadata.csv rows whose output date was successfully applied
    csv_expected_dated: int = 0
    csv_correct: int = 0
    csv_discrepancy: int = 0
    csv_missing_dated: int = 0
    csv_ambiguous_dated: int = 0
    csv_other_dated_failure: int = 0
    csv_without_reference_date: int = 0
    output_media: int = 0
    dated_output: int = 0
    date_apply_failed: int = 0
    metadata_written: int = 0
    metadata_unchanged: int = 0
    metadata_write_failed: int = 0
    metadata_verify_failed: int = 0
    filesystem_modified_failed: int = 0
    filesystem_created_failed: int = 0
    successful_changed_by_source: dict[str, int] = field(default_factory=dict)
    successful_changed: int = 0
    already_correct: int = 0
    reused_verified: int = 0
    skipped_unresolved: int = 0
    processing_failed: int = 0

@dataclass(frozen=True)
class MetadataRecord:
    source_file: str
    row_number: int
    name: str
    size: Optional[int]
    album: str
    taken_dt: Optional[datetime]
    media_key: str = ""
    dedup_key: str = ""

@dataclass
class MetadataAccount:
    record: MetadataRecord
    item: Optional[MediaItem]
    match_kind: str
    status: str

@dataclass
class RunPlan:
    manifest_summary: ManifestSummary
    manifest_entries: list[ManifestEntry]
    archives: list[Path]
    archive_signatures: dict[str, tuple[int, int]]
    list_rows: list[ListRow]
    metadata_records: list[MetadataRecord]
    metadata_csv_files: int
    metadata_csv_in_archives: int
    metadata_files: list[Path] = field(default_factory=list)
    metadata_signatures: dict[str, tuple[int, int]] = field(default_factory=dict)
    folder_files: list[Path] = field(default_factory=list)
    folder_signatures: dict[str, tuple[int, int]] = field(default_factory=dict)

@dataclass(frozen=True)
class Config:
    target_dir: Path
    exiftool_path: Optional[Path] = None
    sevenzip_path: Optional[Path] = None
    duplicate_mode: int = DuplicateMode.RENAME
    write_video_metadata: bool = True
    dry_run: bool = False
    workers: int = field(default_factory=lambda: min(8, (os.cpu_count() or 4)))
    chunk_size: int = 500
    hash_chunk_mb: int = 1
    album_filter: Optional[str] = None
    move_json: bool = True

    @property
    def report_dir(self) -> Path:
        """Current output root: the same folder as the separately downloaded metadata.csv."""
        return self.target_dir

    @property
    def state_db(self) -> Path:
        return self.target_dir / STATE_DB_NAME

    @property
    def manifest_json(self) -> Path:
        return self.report_dir / MNF_JSON

    @property
    def manifest_csv(self) -> Path:
        return self.report_dir / MNF_CSV

    @property
    def manifest_txt(self) -> Path:
        return self.report_dir / MNF_TXT
