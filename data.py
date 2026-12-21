"""Shared media models, date rules, metadata matching and sidecar naming."""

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

import re
from datetime import datetime, timedelta, timezone
from typing import Optional


def parse_taken_dt(raw_val: str, offset_ms: Optional[str] = None) -> Optional[datetime]:
    """Parse ISO/Takeout timestamp string plus optional millisecond timezone offset."""
    if not raw_val:
        return None
    s = str(raw_val).strip()
    if not s:
        return None
    dt = None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if offset_ms and str(offset_ms).strip() not in ("", "None", "null"):
        try:
            ms = float(str(offset_ms).strip())
            td = timedelta(milliseconds=ms)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone(td)).replace(tzinfo=None)
            else:
                dt = dt + td
        except ValueError:
            pass
    elif dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


_FN_PATTERNS = [
    re.compile(r"(?<!\d)(20\d{2}|19\d{2})[-_]?([01]\d)[-_]?([0-3]\d)[-_T ]?([0-2]\d)[:_-]?([0-5]\d)[:_-]?([0-5]\d)(?!\d)"),
    re.compile(r"(?<!\d)(20\d{2})[-_]([01]\d)[-_]([0-3]\d)(?!\d)"),
    re.compile(r"(?:IMG|VID|PXL|MVIMG|SNAP|WA|SCREENSHOT)[-_]?(20\d{2}|19\d{2})([01]\d)([0-3]\d)", re.I),
]

def extract_filename_date(name: str) -> Optional[datetime]:
    """Extract a capture date from common photo/video filename conventions."""
    for pat in _FN_PATTERNS:
        m = pat.search(name)
        if not m:
            continue
        g = m.groups()
        try:
            yr, mo, dy = int(g[0]), int(g[1]), int(g[2])
            hr = int(g[3]) if len(g) > 3 else 12
            mi = int(g[4]) if len(g) > 4 else 0
            se = int(g[5]) if len(g) > 5 else 0
            if 1970 <= yr <= 2100 and 1 <= mo <= 12 and 1 <= dy <= 31:
                return datetime(yr, mo, dy, hr, mi, se)
        except (ValueError, IndexError):
            continue
    return None

import re
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Optional

def _album_key(value: Optional[str]) -> str:
    return re.sub(r"\s*\(\d+\)\s*$", "", (value or "")).strip().casefold()


def _filename_aliases(name: str) -> tuple[str, ...]:
    """Safe aliases for Takeout's collision suffixes and apostrophe sanitization."""
    base = PurePosixPath((name or "").replace("\\", "/")).name
    path = Path(base)
    stem = re.sub(r"\s*\(\d+\)$", "", path.stem).casefold()
    suffix = path.suffix.casefold()
    base = f"{stem}{suffix}"
    # Takeout/Windows may replace apostrophes with underscores. These aliases are
    # only accepted downstream when album and original source size also agree.
    values = [base]
    values.extend((base.replace("’", "_").replace("‘", "_").replace("'", "_"),
                   base.replace("_", "'").replace("’", "'").replace("‘", "'")))
    return tuple(dict.fromkeys(value for value in values if value))


def _item_csv_identity(item: MediaItem) -> tuple[str, Optional[int]]:
    return item.source_name or item.name, item.source_size if item.source_size is not None else item.size


def metadata_unique_count(records: list[MetadataRecord]) -> int:
    """Count unique Google Photos media IDs; fall back to row count for older CSVs."""
    keys = {record.media_key for record in records if record.media_key}
    return len(keys) + sum(1 for record in records if not record.media_key) if keys else len(records)


def lookup_csv_match(
    csv_map: dict[str, list[tuple[Optional[datetime], Optional[int], str]]],
    name: str,
    size: Optional[int] = None,
    album: Optional[str] = None,
) -> tuple[Optional[datetime], str, str]:
    """Match exact names first; use collision aliases only with unique album+size evidence."""
    exact = csv_map.get((name or "").casefold(), [])
    album_key = _album_key(album)

    def result(candidate, method: str, force_warning: str = ""):
        dt, csv_size, csv_album = candidate
        warnings = [force_warning] if force_warning else []
        if size is not None and csv_size is not None and size != csv_size:
            warnings.append(f"file size differs (source {size:,}; CSV {csv_size:,} bytes)")
        if album_key and csv_album and _album_key(csv_album) != album_key:
            warnings.append(f"album differs (media '{album or ''}'; CSV '{csv_album}')")
        if dt is None:
            return None, f"{method}_without_date", "; ".join(warnings)
        return dt, method, "; ".join(warnings)

    if len(exact) == 1:
        return result(exact[0], "unique_filename")
    if exact:
        album_matches = [row for row in exact if album_key and _album_key(row[2]) == album_key]
        pool = album_matches or exact
        sized = [row for row in pool if size is not None and row[1] == size]
        if len(sized) == 1:
            return result(sized[0], "filename+album+size" if album_matches else "filename+size")
        if len(album_matches) == 1:
            return result(album_matches[0], "filename+album")
        return None, "ambiguous", "multiple CSV rows share this filename; album/size did not uniquely identify one"

    # Do not let a generated '(1)' name or apostrophe substitution steal a row
    # based on name alone. It must have the original ZIP size and matching album.
    aliases = set(_filename_aliases(name))
    alias_rows = list({(row[0], row[1], row[2]): row for key in aliases for row in csv_map.get(key, [])}.values())
    if alias_rows and size is not None:
        if album_key:
            alias_rows = [row for row in alias_rows if _album_key(row[2]) == album_key]
        sized = [row for row in alias_rows if row[1] == size]
        unique = {(row[0], row[1], row[2]): row for row in sized}
        if len(unique) == 1:
            return result(next(iter(unique.values())), "collision_alias+album+size")
        if sized:
            return None, "ambiguous", "collision alias matched multiple CSV records with the same source size"
    return None, "no_filename_match", ""


def lookup_csv_date(
    csv_map: dict[str, list[tuple[Optional[datetime], Optional[int], str]]],
    name: str,
    size: Optional[int] = None,
    album: Optional[str] = None,
) -> Optional[datetime]:
    """Compatibility wrapper used by manifest/list generation."""
    return lookup_csv_match(csv_map, name, size, album)[0]

import re
from pathlib import Path


_CANDIDATE_SUFFIXES = (
    ".supplemental-metadata.json",
    ".supplemental-metadata(1).json",
    ".supplemental-metadata(2).json",
    ".supplemental-metadata(3).json",
    ".json",
)

def _candidate_sidecar_names(media_name: str) -> list[str]:
    """Generate candidate JSON sidecar names (exact, numbered, edit/collage/frame variants)."""
    fn = Path(media_name).name
    stem = Path(fn).stem
    fn_low = fn.lower()
    stem_low = stem.lower()
    cands = []
    for suf in _CANDIDATE_SUFFIXES:
        cands.append(fn_low + suf)
        cands.append(stem_low + suf)
    trimmed = re.sub(r"\(\d+\)$", "", stem_low)
    stripped = re.sub(r"[-_](?:edited|collage|photo_frame|~\d+)$", "", stem_low, flags=re.I)
    for alt in (trimmed, stripped):
        if alt and alt != stem_low:
            alt_fn = f"{alt}{Path(fn).suffix.lower()}"
            for suf in _CANDIDATE_SUFFIXES:
                cands.append(alt_fn + suf)
    seen = set()
    return [c for c in cands if not (c in seen or seen.add(c))]

