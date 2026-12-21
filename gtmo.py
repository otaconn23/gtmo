#!/usr/bin/env python3
"""GTMO — Google Takeout Media Organizer (v4.0).

Unpacks Google Takeout ZIP archives (via 7-Zip or Python zipfile), generates a
manifest (JSON, CSV entries table, and readable summary text), reads manifest.csv
back in and builds a unified list.csv ledger with attention items floated to the
top, flattens media into album folders with duplicate handling, resolves true
capture dates from GPTK CSV / filename / JSON sidecars / embedded EXIF tags,
stamps metadata only when missing or differing, and syncs OS timestamps.

Album names are derived dynamically from the Takeout archive path structure —
nothing is hardcoded.

Ground-up reliability-focused rebuild combining the strongest v2.14 and v3.0 workflows with:
- Typed dataclasses for all data structures
- Protocol-based tool abstraction (7-Zip, ExifTool)
- Pipeline stages as focused functions with dependency injection
- Parallel execution for hashing, EXIF read/write, date resolution
- Structured logging with documented error codes
- Safe ZIP extraction and run-scoped staging cleanup
- Deterministic duplicate handling
- Reversible JSON sidecar archiving to ./json
- Interactive CLI with prompts (no flags required)
"""

from __future__ import annotations

import csv
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Protocol



def walk(root: Path, topdown: bool = True):
    """Path-based os.walk with deterministic ordering (Python 3.10+)."""
    for base, dirs, files in os.walk(root, topdown=topdown):
        dirs.sort(key=str.lower)
        files.sort(key=str.lower)
        yield Path(base), dirs, files


def safe_member_path(name: str) -> Optional[Path]:
    """Reject absolute, drive-qualified, traversal, and empty ZIP member paths."""
    raw = name.replace("\\", "/")
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return None
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return Path(*parts)

# ═══════════════════════════════════════════════════════════════════════════
# CONSTANTS & ENUMS
# ═══════════════════════════════════════════════════════════════════════════

APP, VER = "GTMO — Google Takeout Media Organizer", "4.0.0"
SUB = "Unpacks Takeout exports, flattens folders, stamps true dates, and cleans duplicates."

MNF_JSON = "manifest.json"
MNF_CSV = "manifest.csv"
MNF_TXT = "manifest_summary.txt"
LIST_CSV = "list.csv"
DEFAULT_LOG_NAME = "log.txt"

PHOTO_EXTS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif",
    ".tif", ".tiff", ".bmp", ".dng", ".cr2", ".nef", ".arw",
}
VIDEO_EXTS = {
    ".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".webm", ".wmv",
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

# Error codes written to skip log
ERR_NO_DATE = 1      # no csv / filename / json / exif date
ERR_FLATTEN = 4      # move / rename failure
ERR_SYNC = 5         # metadata or OS timestamp failure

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

@dataclass(frozen=True)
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
    path: Path
    orig_path: Path
    rel_path: str
    name: str
    stem: str
    ext: str
    album: Optional[str]
    size: Optional[int]
    sha256: Optional[str] = None
    is_duplicate: bool = False
    capture_dt: Optional[datetime] = None
    date_source: Optional[str] = None
    error_code: int = 0
    flattened_ok: bool = True
    synced_ok: bool = True
    sidecar_path: Optional[Path] = None

    @property
    def media_type(self) -> str:
        if self.ext.lower() in PHOTO_EXTS:
            return MediaType.PHOTO
        if self.ext.lower() in VIDEO_EXTS:
            return MediaType.VIDEO
        return MediaType.OTHER

    @property
    def norm_path(self) -> str:
        return str(self.path.resolve()).lower()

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
    takeouts: int = 0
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

@dataclass(frozen=True)
class Config:
    target_dir: Path
    exiftool_path: Optional[Path] = None
    sevenzip_path: Optional[Path] = None
    duplicate_mode: int = DuplicateMode.RENAME
    write_video_metadata: bool = False
    log_mode: str = "all"
    log_path: Optional[Path] = None
    dry_run: bool = False
    workers: int = field(default_factory=lambda: min(8, (os.cpu_count() or 4)))
    chunk_size: int = 200
    hash_chunk_mb: int = 1
    album_filter: Optional[str] = None
    move_json: bool = True

    @property
    def manifest_json(self) -> Path:
        return self.target_dir / MNF_JSON

    @property
    def manifest_csv(self) -> Path:
        return self.target_dir / MNF_CSV

    @property
    def manifest_txt(self) -> Path:
        return self.target_dir / MNF_TXT

    @property
    def list_csv(self) -> Path:
        return self.target_dir / LIST_CSV

    @property
    def default_log(self) -> Path:
        return self.target_dir / DEFAULT_LOG_NAME

# ═══════════════════════════════════════════════════════════════════════════
# TOOL PROTOCOLS & IMPLEMENTATIONS
# ═══════════════════════════════════════════════════════════════════════════

class SevenZip(Protocol):
    def list_archive(self, archive: Path) -> list[dict]: ...
    def extract(self, archive: Path, dest: Path) -> bool: ...

class ExifTool(Protocol):
    def read_dates(self, paths: list[Path]) -> dict[str, datetime]: ...
    def write_dates(self, items: list[tuple[Path, datetime]], is_video: bool) -> set[str]: ...


@dataclass
class SevenZipImpl:
    exe: Path
    create_no_window: bool = True

    def _run(self, args: list[str]) -> subprocess.CompletedProcess:
        flags = subprocess.CREATE_NO_WINDOW if (self.create_no_window and os.name == "nt") else 0
        return subprocess.run(
            [str(self.exe), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=flags
        )

    def list_archive(self, archive: Path) -> list[dict]:
        proc = self._run(["l", "-slt", str(archive)])
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or f"7z exit {proc.returncode}")
        parsed, cur = [], {}
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                if cur and cur.get("Folder") != "+" and cur.get("Path"):
                    parsed.append(cur)
                cur = {}
                continue
            if " = " in line:
                k, v = line.split(" = ", 1)
                cur[k.strip()] = v.strip()
        if cur and cur.get("Folder") != "+" and cur.get("Path"):
            parsed.append(cur)
        return parsed

    def extract(self, archive: Path, dest: Path) -> bool:
        proc = self._run(["x", "-y", f"-o{dest}", str(archive)])
        return proc.returncode == 0


@dataclass
class ExifToolImpl:
    exe: Path
    chunk_size: int = 200
    create_no_window: bool = True

    def _run(self, args: list[str]) -> subprocess.CompletedProcess:
        flags = subprocess.CREATE_NO_WINDOW if (self.create_no_window and os.name == "nt") else 0
        return subprocess.run(
            [str(self.exe), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=flags
        )

    @staticmethod
    def _parse_dt(val: Optional[str]) -> Optional[datetime]:
        if not val:
            return None
        s = str(val).strip()
        if not s or s.startswith("0000:00:00"):
            return None
        s_clean = re.sub(r"([+-]\d{2}:?\d{2}|Z)$", "", s).strip()
        for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S",
                    "%Y:%m:%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(s_clean[:19], fmt[:19])
            except ValueError:
                continue
        return None

    def read_dates(self, paths: list[Path]) -> dict[str, datetime]:
        result = {}
        if not paths:
            return result
        tags = ["DateTimeOriginal", "CreateDate", "MediaCreateDate", "TrackCreateDate"]
        key_map = {str(p.resolve()).lower(): p for p in paths}
        for i in range(0, len(paths), self.chunk_size):
            chunk = paths[i:i + self.chunk_size]
            proc = self._run(["-j", "-fast2", *[f"-{t}" for t in tags], *[str(p) for p in chunk]])
            if not proc.stdout:
                continue
            try:
                rows = json.loads(proc.stdout)
                for row in rows:
                    src = row.get("SourceFile")
                    if not src:
                        continue
                    key = src.lower()
                    if key not in key_map:
                        continue
                    for tag in tags:
                        if dt := self._parse_dt(row.get(tag)):
                            result[key] = dt
                            break
            except json.JSONDecodeError:
                continue
        return result

    def write_dates(self, items: list[tuple[Path, datetime]], is_video: bool) -> set[str]:
        failed = set()
        if not items:
            return failed
        for path, dt in items:
            dt_str = dt.strftime("%Y:%m:%d %H:%M:%S")
            if is_video:
                args = [
                    "-m", "-overwrite_original",
                    f"-CreateDate={dt_str}", f"-ModifyDate={dt_str}",
                    f"-MediaCreateDate={dt_str}", f"-MediaModifyDate={dt_str}",
                    f"-TrackCreateDate={dt_str}", f"-TrackModifyDate={dt_str}",
                    str(path),
                ]
            else:
                args = [
                    "-m", "-overwrite_original",
                    f"-DateTimeOriginal={dt_str}", f"-CreateDate={dt_str}",
                    f"-ModifyDate={dt_str}", str(path),
                ]
            proc = self._run(args)
            if proc.returncode != 0:
                failed.add(str(path.resolve()).lower())
        return failed

# ═══════════════════════════════════════════════════════════════════════════
# UTILITY FUNCTIONS
# ═══════════════════════════════════════════════════════════════════════════

def detect_album(target_dir: Path, file_path: Path) -> Optional[str]:
    """Derive album folder name from path relative to target.

    Nothing is hardcoded — album names come from the actual Takeout archive
    folder structure. We strip _stage_*, takeout*, and "Google Photos"
    prefixes, then use the first remaining path segment as the album.
    """
    try:
        rel = file_path.resolve().relative_to(target_dir.resolve())
    except ValueError:
        return None
    parts = [p for p in rel.parts if p and p != "."]
    if not parts:
        return None
    if parts[0].lower().startswith("_stage_"):
        parts = parts[1:]
    if parts and (parts[0].lower() == "takeout" or parts[0].lower().startswith("takeout-")):
        parts = parts[1:]
    if parts and parts[0].lower() == "google photos":
        parts = parts[1:]
    if len(parts) >= 2:
        if len(parts) >= 3 and parts[-2].lower() == "duplicates":
            return parts[-3]
        return parts[0]
    return None


def unique_dest(dest_dir: Path, filename: str) -> Path:
    """Return a non-colliding destination path inside dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    cand = dest_dir / filename
    if not cand.exists():
        return cand
    stem, ext = Path(filename).stem, Path(filename).suffix
    idx = 1
    while True:
        alt = dest_dir / f"{stem}_{idx}{ext}"
        if not alt.exists():
            return alt
        idx += 1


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


def read_json_date(json_path: Path) -> Optional[datetime]:
    """Read photoTakenTime (or creationTime) from a Google Takeout JSON sidecar."""
    try:
        with json_path.open("r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
        for key in ("photoTakenTime", "creationTime"):
            obj = data.get(key)
            if isinstance(obj, dict) and obj.get("timestamp") is not None:
                ts = float(obj["timestamp"])
                if ts > 0:
                    return datetime.fromtimestamp(ts)
    except Exception:
        return None
    return None


def sync_os_timestamps(path: Path, dt: datetime) -> bool:
    """Set file system timestamps (mtime/atime + Windows creation time) to capture date."""
    try:
        local_dt = dt.astimezone() if dt.tzinfo else dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        ts = local_dt.timestamp()
        os.utime(path, (ts, ts))
        if os.name == "nt":
            import ctypes
            utc_dt = local_dt.astimezone(timezone.utc).replace(tzinfo=None)
            ft_epoch = datetime(1601, 1, 1)
            hundred_ns = max(0, int((utc_dt - ft_epoch).total_seconds() * 10_000_000))
            low = hundred_ns & 0xFFFFFFFF
            high = (hundred_ns >> 32) & 0xFFFFFFFF

            class FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

            handle = ctypes.windll.kernel32.CreateFileW(str(path), 256, 7, None, 3, 128, None)
            if handle and handle != -1:
                try:
                    c_ft = FILETIME(low, high)
                    ctypes.windll.kernel32.SetFileTime(handle, ctypes.byref(c_ft), None, ctypes.byref(c_ft))
                finally:
                    ctypes.windll.kernel32.CloseHandle(handle)
        return True
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════════════════
# PIPELINE STAGES
# ═══════════════════════════════════════════════════════════════════════════

# ----- Stage 1: Manifest -----

def build_manifest(config: Config, sevenzip: Optional[SevenZip] = None) -> tuple[ManifestSummary, list[ManifestEntry]]:
    entries = []
    archive_stats = []

    for entry in sorted(config.target_dir.iterdir(), key=lambda x: x.name.lower()):
        if entry.is_file() and entry.suffix.lower() == ".zip":
            used_7z = False
            if sevenzip:
                try:
                    blocks = sevenzip.list_archive(entry)
                    sizes = [int(b["Size"]) for b in blocks if b.get("Size", "").isdigit()]
                    archive_stats.append({
                        "archive": entry.name, "tool": "7z -slt",
                        "archive_bytes": entry.stat().st_size,
                        "file_count": len(blocks), "uncompressed_bytes": sum(sizes),
                    })
                    for b in blocks:
                        safe = safe_member_path(b["Path"])
                        if safe is None:
                            continue
                        nm = safe.as_posix()
                        ps = list(safe.parts)
                        fn = ps[-1] if ps else nm
                        ext = Path(fn).suffix.lower()
                        sz = int(b["Size"]) if b.get("Size", "").isdigit() else None
                        album = detect_album(config.target_dir, config.target_dir / Path(*ps)) if len(ps) > 1 else None
                        entries.append(ManifestEntry(
                            src="zip", archive=entry.name, path=nm, name=fn, ext=ext,
                            size=sz, modified=b.get("Modified"), crc=b.get("CRC"),
                            album=album, is_json=(ext == ".json"),
                        ))
                    used_7z = True
                except Exception as e:
                    print(f"  7z manifest fallback for {entry.name}: {e}")

            if not used_7z:
                try:
                    with zipfile.ZipFile(entry, "r") as zf:
                        infos = [inf for inf in zf.infolist() if not inf.is_dir()]
                        archive_stats.append({
                            "archive": entry.name, "tool": "zipfile",
                            "archive_bytes": entry.stat().st_size,
                            "file_count": len(infos), "uncompressed_bytes": sum(inf.file_size for inf in infos),
                        })
                        for inf in infos:
                            safe = safe_member_path(inf.filename)
                            if safe is None:
                                continue
                            nm = safe.as_posix()
                            ps = list(safe.parts)
                            fn = ps[-1] if ps else nm
                            ext = Path(fn).suffix.lower()
                            album = detect_album(config.target_dir, config.target_dir / Path(*ps)) if len(ps) > 1 else None
                            entries.append(ManifestEntry(
                                src="zip", archive=entry.name, path=nm, name=fn, ext=ext,
                                size=inf.file_size,
                                modified=f"{inf.date_time[0]:04d}-{inf.date_time[1]:02d}-{inf.date_time[2]:02d} "
                                         f"{inf.date_time[3]:02d}:{inf.date_time[4]:02d}:{inf.date_time[5]:02d}",
                                crc=f"{inf.CRC:08X}", album=album, is_json=(ext == ".json"),
                            ))
                except Exception as e:
                    archive_stats.append({"archive": entry.name, "error": str(e)})

        elif entry.is_dir():
            low = entry.name.lower()
            if not low.startswith("_stage_") and (low == "takeout" or low.startswith("takeout-")):
                for dp, _, fs in walk(entry):
                    for fn in fs:
                        fp = dp / fn
                        rel = fp.relative_to(config.target_dir).as_posix()
                        ext = Path(fn).suffix.lower()
                        st = fp.stat()
                        mod_str = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                        album = detect_album(config.target_dir, fp)
                        entries.append(ManifestEntry(
                            src="folder", archive=entry.name, path=rel, name=fn, ext=ext,
                            size=st.st_size, modified=mod_str, crc=None,
                            album=album, is_json=(ext == ".json"),
                        ))

    ext_c = Counter(e.ext or "<none>" for e in entries)
    alb_m = Counter(e.album or "<ROOT>" for e in entries if not e.is_json)
    alb_j = Counter(e.album or "<ROOT>" for e in entries if e.is_json)
    j_pat = Counter()
    cols = defaultdict(list)
    j_ex, m_ex = [], []

    for e in entries:
        cols[e.name.lower()].append({"path": e.path, "size": e.size, "album": e.album})
        if e.is_json:
            if len(j_ex) < 40:
                j_ex.append(e.path)
            low = e.name.lower()
            if ".supplemental-metadata" in low:
                j_pat[low[low.index(".supplemental-metadata"):]] += 1
            elif low.endswith(".json"):
                parts = e.name.split(".")
                j_pat[("." + ".".join(parts[-2:]) if len(parts) >= 3 else ".json").lower()] += 1
        else:
            if len(m_ex) < 40:
                m_ex.append(e.path)

    rep_f = {k: v for k, v in cols.items() if len(v) > 1}

    summary = ManifestSummary(
        target_dir=config.target_dir.resolve(),
        archives=archive_stats,
        total_entries=len(entries),
        total_media=sum(1 for e in entries if not e.is_json),
        total_json=sum(1 for e in entries if e.is_json),
        extensions=dict(ext_c.most_common()),
        json_patterns=dict(j_pat.most_common()),
        albums_media=dict(alb_m.most_common()),
        albums_json=dict(alb_j.most_common()),
        repeated_filename_count=len(rep_f),
        sample_repeated_filenames=dict(sorted(rep_f.items(), key=lambda kv: len(kv[1]), reverse=True)[:15]),
        sample_json_paths=j_ex,
        sample_media_paths=m_ex,
    )
    return summary, entries


def write_manifest_files(config: Config, summary: ManifestSummary, entries: list[ManifestEntry]) -> None:
    with config.manifest_json.open("w", encoding="utf-8") as f:
        json.dump({
            "summary": summary.__dict__,
            "entries": [e.__dict__ for e in entries],
        }, f, indent=2, ensure_ascii=False, default=str)

    with config.manifest_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "src", "archive", "path", "name", "ext", "size", "modified", "crc", "album", "is_json"
        ])
        writer.writeheader()
        for e in entries:
            writer.writerow({
                k: ("" if getattr(e, k) is None else getattr(e, k))
                for k in ["src", "archive", "path", "name", "ext", "size", "modified", "crc", "album", "is_json"]
            })

    lines = [
        f"Target: {summary.target_dir}",
        f"Entries: {summary.total_entries:,} | Media: {summary.total_media:,} | "
        f"JSON: {summary.total_json:,} | Repeated: {summary.repeated_filename_count:,}",
        "", "[Archives]",
    ]
    for z in summary.archives:
        if "error" in z:
            lines.append(f"  {z.get('archive')}: ERROR -> {z.get('error')}")
        else:
            lines.append(
                f"  {z.get('archive')} ({z.get('tool', '?')}): "
                f"{z.get('file_count', 0):,} items | "
                f"zip={z.get('archive_bytes', 0):,} | raw={z.get('uncompressed_bytes', 0):,}"
            )
    lines.extend(["", "[Extensions]", "  " + ", ".join(f"{k}={v:,}" for k, v in summary.extensions.items())])
    lines.extend(["", "[JSON Patterns]", "  " + ", ".join(f"{k}={v:,}" for k, v in summary.json_patterns.items())])
    lines.extend(["", "[Albums - Media]", "  " + ", ".join(f"{k}={v:,}" for k, v in summary.albums_media.items())])
    lines.extend(["", "[Albums - JSON]", "  " + ", ".join(f"{k}={v:,}" for k, v in summary.albums_json.items())])
    lines.extend(["", "[Sample Repeated Filenames]"])
    for rep_name, occs in summary.sample_repeated_filenames.items():
        loc_str = "; ".join(f"{o.get('album') or '<root>'} ({o.get('size')}B)" for o in occs)
        lines.append(f"  {rep_name}: {loc_str}")
    lines.extend(["", "[Sample Media Paths]"] + [f"  {p}" for p in summary.sample_media_paths[:25]])
    lines.extend(["", "[Sample JSON Paths]"] + [f"  {p}" for p in summary.sample_json_paths[:25]])

    config.manifest_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")


def read_manifest_csv(path: Path) -> list[ManifestEntry]:
    rows = []
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            sz_raw = (r.get("size") or "").strip()
            sz = int(sz_raw) if sz_raw.isdigit() else None
            is_j = str(r.get("is_json") or "").strip().lower() in ("true", "1", "yes")
            rows.append(ManifestEntry(
                src=r.get("src", "").strip(),
                archive=r.get("archive", "").strip(),
                path=r.get("path", "").strip(),
                name=r.get("name", "").strip(),
                ext=r.get("ext", "").strip().lower(),
                size=sz,
                modified=r.get("modified", "").strip(),
                crc=r.get("crc", "").strip().upper(),
                album=r.get("album", "").strip() or None,
                is_json=is_j,
            ))
    return rows


# ----- Stage 2: GPTK CSV Index -----

def load_csv_index(config: Config, extra_roots: list[Path] = None) -> tuple[dict[str, list[tuple[datetime, Optional[int], str]]], int]:
    by_name = defaultdict(list)
    csv_files = []
    roots = [config.target_dir] + (extra_roots or [])
    seen_roots = set()
    seen_files = set()

    for r in roots:
        rk = str(r.resolve()).lower()
        if not rk or rk in seen_roots or not r.exists():
            continue
        seen_roots.add(rk)
        for dp, _, fs in walk(r):
            for fn in fs:
                low = fn.lower()
                if low in ("manifest.csv", "list.csv"):
                    continue
                if low == "metadata.csv" or (low.endswith(".csv") and "metadata" in low):
                    fp = dp / fn
                    fk = str(fp.resolve()).lower()
                    if fk not in seen_files:
                        seen_files.add(fk)
                        csv_files.append(fp)

    total_rows = 0
    for cp in sorted(csv_files):
        try:
            with cp.open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
                for row in csv.DictReader(f):
                    fn = (row.get("fileName") or row.get("filename") or row.get("name") or "").strip()
                    taken_raw = (
                        row.get("takenAt") or row.get("photoTakenTime") or row.get("creationTime") or ""
                    ).strip()
                    if not fn or not taken_raw:
                        continue
                    dt = parse_taken_dt(taken_raw, row.get("timezoneOffsetMs"))
                    if dt is None:
                        continue
                    sz_raw = (row.get("sizeBytes") or row.get("size") or "").strip()
                    sz = int(sz_raw) if sz_raw.isdigit() else None
                    by_name[fn.lower()].append((dt, sz, row.get("sourceAlbumTitle") or row.get("albumTitle") or ""))
                    total_rows += 1
        except Exception as e:
            print(f"  CSV read warning ({cp.name}): {e}")

    return by_name, total_rows


def lookup_csv_date(
    csv_map: dict[str, list[tuple[datetime, Optional[int], str]]],
    name: str,
    size: Optional[int] = None,
    album: Optional[str] = None,
) -> Optional[datetime]:
    """Best-effort timestamp lookup from CSV index: exact size → album → closest size → first."""
    if not csv_map or not name:
        return None
    candidates = csv_map.get(name.lower())
    if not candidates:
        return None
    if size is not None:
        exact = [dt for dt, c_sz, _ in candidates if c_sz == size]
        if exact:
            return exact[0]
    if album:
        alb_low = album.lower()
        alb_matches = [(dt, c_sz) for dt, c_sz, alb in candidates if alb and alb.lower() == alb_low]
        if alb_matches:
            if size is not None:
                with_sz = [(abs(c_sz - size), dt) for dt, c_sz in alb_matches if c_sz is not None]
                if with_sz:
                    return min(with_sz, key=lambda x: x[0])[1]
            return alb_matches[0][0]
    if size is not None:
        with_sz = [(abs(c_sz - size), dt) for dt, c_sz, _ in candidates if c_sz is not None]
        if with_sz:
            return min(with_sz, key=lambda x: x[0])[1]
    return candidates[0][0]


# ----- Stage 3: Extract -----

def extract_archives(config: Config, sevenzip: Optional[SevenZip], archives: list[Path]) -> list[Path]:
    """Safely extract selected ZIP members into run-owned staging folders."""
    staging_dirs = []
    album_filter = config.album_filter.strip().casefold() if config.album_filter else None
    for idx, archive in enumerate(archives):
        tag = re.sub(r"[^A-Za-z0-9._-]+", "_", archive.stem)[:60]
        stage = config.target_dir / f"_stage_{tag}_{os.getpid()}_{idx}"
        stage.mkdir(parents=True, exist_ok=False)
        staging_dirs.append(stage)
        try:
            with zipfile.ZipFile(archive) as zf:
                for member in zf.infolist():
                    rel = safe_member_path(member.filename)
                    if member.is_dir() or rel is None:
                        if not member.is_dir() and rel is None:
                            print(f"  Skipping unsafe ZIP path: {archive.name} :: {member.filename}")
                        continue
                    if album_filter:
                        parts = rel.parts
                        i = 0
                        while i < len(parts) and (parts[i].casefold() in ("takeout", "google photos") or parts[i].casefold().startswith("takeout-")):
                            i += 1
                        if i >= len(parts) or parts[i].strip().casefold() != album_filter:
                            continue
                    dest = stage / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    # Do not follow a pre-existing symlink inside staging.
                    if any(parent.is_symlink() for parent in (dest, *dest.parents) if parent != stage.parent):
                        raise RuntimeError(f"Symlink encountered in staging path: {dest}")
                    with zf.open(member) as src, dest.open("xb") as out:
                        shutil.copyfileobj(src, out, 1024 * 1024)
        except Exception as exc:
            print(f"  Extraction warning ({archive.name}): {exc}")
    return staging_dirs


def cleanup_staging(config: Config, staging_dirs: list[Path]) -> None:
    root = config.target_dir.resolve()
    for stage in staging_dirs:
        try:
            resolved = stage.resolve()
            if resolved.parent == root and stage.name.startswith("_stage_"):
                shutil.rmtree(stage, ignore_errors=True)
        except OSError as exc:
            print(f"  Staging cleanup warning ({stage.name}): {exc}")


# ----- Stage 4: Discover Media & Hash -----

def discover_media(config: Config, scan_roots: list[Path]) -> tuple[list[MediaItem], int]:
    items = []
    json_count = 0
    target_norm = str(config.target_dir.resolve()).lower()
    album_filter = config.album_filter.strip().lower() if config.album_filter else None
    for root in scan_roots:
        for dp, dirs, fs in walk(root):
            dirs[:] = [d for d in dirs if d.casefold() not in ("duplicates", "json")]
            for fn in fs:
                ext = Path(fn).suffix.lower()
                if ext == ".json":
                    json_count += 1
                    continue
                if ext not in MEDIA_EXTS:
                    continue
                fp = dp / fn
                try:
                    sz = fp.stat().st_size
                except OSError:
                    sz = None
                try:
                    rel = fp.relative_to(config.target_dir).as_posix()
                except ValueError:
                    rel = fn
                album = detect_album(config.target_dir, fp)
                if album_filter and (album or "").strip().casefold() != album_filter:
                    continue
                item = MediaItem(
                    path=fp, orig_path=fp, rel_path=rel, name=fn,
                    stem=Path(fn).stem, ext=ext, album=album, size=sz,
                )
                items.append(item)
    return items, json_count


def hash_same_size(items: list[MediaItem], workers: int, chunk_mb: int) -> dict[str, MediaItem]:
    """Hash only same-size candidates; deterministic first path wins."""
    groups = defaultdict(list)
    for item in items:
        if item.size is not None:
            groups[item.size].append(item)
    candidates = sorted((it for group in groups.values() if len(group) > 1 for it in group),
                        key=lambda it: str(it.path).casefold())
    if not candidates:
        return {}
    def digest(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(max(1, chunk_mb) * 1024 * 1024), b""):
                h.update(block)
        return h.hexdigest()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(lambda item: (item, digest(item.path)), candidates))
    first = {}
    for item, value in results:
        item.sha256 = value
        if value in first:
            item.is_duplicate = True
        else:
            first[value] = item
    return first


# ----- Stage 5: JSON Sidecar Index -----

class JSONIndex:
    """Indexes .json files by directory and album for fast sidecar lookup."""

    def __init__(self, target_dir: Path, roots: list[Path]):
        self.target_dir = target_dir
        self.by_dir: dict[str, list[Path]] = defaultdict(list)
        self.by_album: dict[str, list[Path]] = defaultdict(list)
        seen = set()
        for r in roots:
            rk = str(r.resolve()).lower()
            if rk in seen or not r.exists():
                continue
            seen.add(rk)
            for dp, dirs, fs in walk(r):
                dirs[:] = [d for d in dirs if d.casefold() != "json" and d.casefold() != "duplicates"]
                dp_norm = str(dp.resolve()).lower()
                album = (detect_album(target_dir, dp) or "").lower()
                for fn in fs:
                    if fn.lower().endswith(".json"):
                        fp = dp / fn
                        self.by_dir[dp_norm].append(fp)
                        if album:
                            self.by_album[album].append(fp)

    def _match(self, candidates: list[Path], media_path: Path) -> Optional[Path]:
        if not candidates:
            return None
        fn = media_path.name
        by_low = {p.name.lower(): p for p in candidates}
        for cand in _candidate_sidecar_names(fn):
            if cand in by_low:
                return by_low[cand]
        stem_low = Path(fn).stem.lower()
        if len(stem_low) >= 12:
            pref = stem_low[:24]
            for c_low, p in by_low.items():
                if c_low.startswith(pref):
                    return p
        return None

    def find(self, media_path: Path, album: Optional[str], orig_path: Optional[Path] = None) -> Optional[Path]:
        for candidate in (media_path, orig_path):
            if candidate:
                d = str(candidate.parent.resolve()).lower()
                if hit := self._match(self.by_dir.get(d, []), candidate):
                    return hit
        alb_key = (album or detect_album(self.target_dir, orig_path or media_path) or "").lower()
        if alb_key and (hit := self._match(self.by_album.get(alb_key, []), orig_path or media_path)):
            return hit
        return None


# ----- Stage 6: Flatten -----

def flatten_items(config: Config, items: list[MediaItem], dup_mode: int) -> tuple[int, int, int, int]:
    """Move nested media into album folders at target root with duplicate handling.

    Returns (kept, dups_dir, dups_del, renamed).
    """
    kept = dups_dir = dups_del = renamed = 0
    nested = [it for it in items if str(it.path.parent.resolve()).lower() != str(config.target_dir.resolve()).lower()]
    for it in nested:
        if not it.path.exists():
            it.flattened_ok = False
            it.error_code = ERR_FLATTEN
            continue
        target_album = it.album or "Unsorted"
        dest_folder = config.target_dir / target_album
        if it.is_duplicate:
            if dup_mode == DuplicateMode.DUPLICATES_FOLDER:
                dest_folder = dest_folder / "Duplicates"
            elif dup_mode == DuplicateMode.DELETE:
                try:
                    it.path.unlink()
                    dups_del += 1
                    it.path = Path("")
                    continue
                except Exception:
                    it.flattened_ok = False
                    it.error_code = ERR_FLATTEN
                    continue
        dest_path = unique_dest(dest_folder, it.name)
        if dest_path.name != it.name:
            renamed += 1
        try:
            shutil.move(str(it.path), str(dest_path))
            it.path = dest_path
            if it.is_duplicate and dup_mode == DuplicateMode.DUPLICATES_FOLDER:
                dups_dir += 1
            else:
                kept += 1
        except Exception:
            it.flattened_ok = False
            it.error_code = ERR_FLATTEN

    # Prune empty folders (except target root and staging dirs)
    for dp, _, _ in walk(config.target_dir, topdown=False):
        dp_norm = str(dp.resolve()).lower()
        if dp_norm == str(config.target_dir.resolve()).lower() or dp.name.casefold() == "json":
            continue
        if any(dp_norm.startswith(str(s.resolve()).lower()) for s in config.target_dir.glob("_stage_*")):
            continue
        try:
            if not any(dp.iterdir()):
                dp.rmdir()
        except OSError:
            pass
    return kept, dups_dir, dups_del, renamed


# ----- Stage 7: Date Resolution -----

def resolve_dates(
    items: list[MediaItem],
    csv_map: dict,
    json_index: JSONIndex,
    exiftool: Optional[ExifTool],
) -> tuple[int, int, int, int, int]:
    """Resolve capture dates in priority order: CSV → filename → JSON → EXIF.

    Returns (from_csv, from_fn, from_json, from_exif, unresolved).
    """
    from_csv = from_fn = from_json = from_exif = unresolved = 0
    need_json = []
    need_exif = []

    for it in items:
        dt = lookup_csv_date(csv_map, it.name, it.size, it.album)
        if dt:
            it.capture_dt = dt
            it.date_source = DateSource.CSV
            from_csv += 1
            continue
        dt = extract_filename_date(it.name)
        if dt:
            it.capture_dt = dt
            it.date_source = DateSource.FILENAME
            from_fn += 1
            continue
        need_json.append(it)

    for it in need_json:
        jp = json_index.find(it.path, it.album, it.orig_path)
        it.sidecar_path = jp
        dt = read_json_date(jp) if jp else None
        if dt:
            it.capture_dt = dt
            it.date_source = DateSource.JSON
            from_json += 1
        else:
            need_exif.append(it)

    if need_exif and exiftool:
        paths = [it.path for it in need_exif]
        exif_map = exiftool.read_dates(paths)
        for it in need_exif:
            dt = exif_map.get(str(it.path.resolve()).lower())
            if dt:
                it.capture_dt = dt
                it.date_source = DateSource.EXIF
                from_exif += 1
            else:
                unresolved += 1
                if it.error_code == 0:
                    it.error_code = ERR_NO_DATE
    else:
        for it in need_exif:
            unresolved += 1
            if it.error_code == 0:
                it.error_code = ERR_NO_DATE

    return from_csv, from_fn, from_json, from_exif, unresolved


# ----- Stage 8: Stamp & Sync -----

def write_metadata(items: list[MediaItem], exiftool: ExifTool, write_video: bool) -> set[str]:
    """Write resolved dates to media files via ExifTool. Returns set of failed normalized paths."""
    photos = [(it.path, it.capture_dt) for it in items
              if it.capture_dt and it.media_type == MediaType.PHOTO]
    videos = [(it.path, it.capture_dt) for it in items
              if it.capture_dt and it.media_type == MediaType.VIDEO and write_video]
    failed_p = exiftool.write_dates(photos, is_video=False)
    failed_v = exiftool.write_dates(videos, is_video=True) if write_video else set()
    return failed_p | failed_v


def sync_and_cleanup(resolved: list[MediaItem], failed_paths: set[str], json_index: JSONIndex,
                     target_dir: Path, move_json: bool = True) -> tuple[int, int]:
    """Sync OS dates; archive matching JSON sidecars only after successful sync."""
    synced = moved = 0
    json_dir = target_dir / "json"
    for item in resolved:
        if not item.capture_dt or not item.path.exists():
            continue
        key = str(item.path.resolve()).casefold()
        if key in failed_paths:
            item.synced_ok = False
            item.error_code = item.error_code or ERR_SYNC
            continue
        if not sync_os_timestamps(item.path, item.capture_dt):
            item.synced_ok = False
            item.error_code = item.error_code or ERR_SYNC
            continue
        synced += 1
        if move_json:
            sidecar = json_index.find(item.path, item.album, item.orig_path)
            if sidecar and sidecar.exists():
                try:
                    json_dir.mkdir(parents=True, exist_ok=True)
                    dest = unique_dest(json_dir, sidecar.name)
                    shutil.move(str(sidecar), str(dest))
                    moved += 1
                except OSError as exc:
                    print(f"  JSON move warning ({sidecar.name}): {exc}")
    return synced, moved


# ----- Stage 9: List.csv -----

def build_list_rows(manifest_rows: list[ManifestEntry], csv_map: dict, album_filter: Optional[str] = None) -> list[ListRow]:
    """Build list.csv rows from manifest + CSV index, floating attention items first."""
    norm_filter = album_filter.strip().lower() if album_filter else None
    media = [r for r in manifest_rows if not r.is_json and (r.ext or "").lower() in MEDIA_EXTS]
    if norm_filter:
        media = [r for r in media if (r.album or "").strip().lower() == norm_filter]
    rows = []
    for idx, m in enumerate(media, 1):
        name = m.name or ""
        ext = (m.ext or "").lower()
        album = m.album or "Unsorted"
        archive = m.archive or ""
        rel_path = m.path or ""
        sz = m.size
        crc = m.crc or ""
        target_dt = None
        date_source = ""
        notes = []

        dt_csv = lookup_csv_date(csv_map, name, sz, album)
        if dt_csv:
            target_dt = dt_csv
            date_source = "csv"
        else:
            dt_fn = extract_filename_date(name)
            if dt_fn:
                target_dt = dt_fn
                date_source = "fn"

        if target_dt is None:
            date_source = "json_pending"
            notes.append("awaiting_json_or_exif")
        elif not target_dt:
            notes.append("no_csv_or_fn_date")

        needs_attn = target_dt is None or date_source == "json_pending"
        status = "needs_check" if target_dt else "missing_date"
        rows.append(ListRow(
            item_id=idx, needs_attention=needs_attn, status=status,
            date_source=date_source, target_date=target_dt, current_date=target_dt,
            name=name, ext=ext, album=album, archive=archive, rel_path=rel_path,
            size=sz, crc=crc, notes=";".join(notes),
        ))
    rows.sort(key=lambda r: (0 if r.needs_attention else 1, r.item_id))
    return rows


def write_list_csv(config: Config, rows: list[ListRow]) -> None:
    with config.list_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "item_id", "needs_attention", "status", "date_source", "target_date",
            "current_date", "name", "ext", "album", "archive", "rel_path",
            "staged_path", "sidecar_path", "size", "crc", "notes",
        ])
        writer.writeheader()
        for r in rows:
            writer.writerow({
                "item_id": r.item_id,
                "needs_attention": "yes" if r.needs_attention else "no",
                "status": r.status,
                "date_source": r.date_source,
                "target_date": r.target_date.strftime("%Y:%m:%d %H:%M:%S") if r.target_date else "",
                "current_date": r.current_date.strftime("%Y:%m:%d %H:%M:%S") if r.current_date else "",
                "name": r.name, "ext": r.ext, "album": r.album, "archive": r.archive,
                "rel_path": r.rel_path, "staged_path": r.staged_path,
                "sidecar_path": r.sidecar_path,
                "size": "" if r.size is None else str(r.size),
                "crc": r.crc, "notes": r.notes,
            })


def update_list_csv(config: Config, items: list[MediaItem], rows: list[ListRow]) -> None:
    """Backfill staged_path, sidecar_path, dates, and final status into list.csv rows."""
    by_rel = {it.rel_path.lower(): it for it in items if it.rel_path}
    by_alb_name = defaultdict(list)
    for it in items:
        key = ((it.album or "").lower(), it.name.lower())
        by_alb_name[key].append(it)

    for r in rows:
        it = by_rel.get(r.rel_path.lower())
        if not it:
            key = (r.album.lower(), r.name.lower())
            if by_alb_name.get(key):
                it = by_alb_name[key].pop(0)
        if it:
            r.staged_path = str(it.path) if it.path else ""
            r.sidecar_path = str(it.sidecar_path) if it.sidecar_path else ""
            if it.capture_dt:
                r.target_date = it.capture_dt
                r.current_date = it.capture_dt
                r.date_source = it.date_source or r.date_source
            if it.error_code:
                r.status = f"err_{it.error_code}"
                r.needs_attention = True
            elif not it.path:
                r.status = "dup_removed"
            elif it.is_duplicate and DuplicateMode.DUPLICATES_FOLDER:
                r.status = "dup_folder"
            else:
                r.status = "done"
    rows.sort(key=lambda r: (0 if r.needs_attention else 1, r.item_id))
    write_list_csv(config, rows)


# ----- Logging -----

def write_log(config: Config, stats: RunStats, items: list[MediaItem], label: str) -> None:
    if config.log_mode == "none":
        return
    log_path = config.log_path or config.default_log
    logged = [it for it in items if it.error_code != 0]
    home = Path.home()
    lines = [
        f"ts={datetime.now().strftime('%Y-%m-%dT%H:%M:%S')} | mode={label} | "
        f"dir={config.target_dir} | skipped={stats.skipped} | logged={len(logged)}",
        "key: 1=no date | 4=flatten err | 5=sync err (dup mode 2 moves dups to Duplicates\\)",
    ]
    for it in logged:
        code = f"{it.error_code:04d}"
        disp = str(it.path or it.orig_path)
        rel = disp.replace(str(home), "~") if disp.startswith(str(home)) else disp
        sz_kb = f"{(it.size or 0) // 1024:,} KB" if it.size else "? KB"
        lines.append(f"{code} | {rel} | {sz_kb}")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def print_summary(config: Config, stats: RunStats, label: str) -> None:
    print(f"\n  ▸ Summary ({label}):")
    for k, v in [
        ("Target folder", str(config.target_dir)),
        ("ZIP archives", f"{stats.zips:,}"),
        ("Takeout folders", f"{stats.takeouts:,}"),
        ("Root media", f"{stats.root_media:,}"),
        ("Nested media", f"{stats.nested_media:,}"),
        ("JSON sidecars", f"{stats.jsons:,}"),
        ("Flattened & kept", f"{stats.kept:,}"),
        ("Duplicates in folder", f"{stats.dups_dir:,}"),
        ("Duplicates removed", f"{stats.dups_del:,}"),
        ("Renamed collisions", f"{stats.renamed:,}"),
        ("Empty folders pruned", f"{stats.pruned:,}"),
        ("From GPTK CSV", f"{stats.from_csv:,}"),
        ("From filename", f"{stats.from_fn:,}"),
        ("From JSON", f"{stats.from_json:,}"),
        ("From embedded tags", f"{stats.from_exif:,}"),
        ("Unresolved", f"{stats.unresolved:,}"),
        ("Synced OS dates", f"{stats.synced:,}"),
        ("Cleaned JSONs", f"{stats.cleaned_jsons:,}"),
        ("Skipped", f"{stats.skipped:,}"),
        ("Work list CSV", str(config.list_csv)),
        ("Skip log", str(config.log_path) if config.log_mode != "none" else "disabled"),
    ]:
        print(f"    • {k:<22}: {v}")


# ═══════════════════════════════════════════════════════════════════════════
# ORCHESTRATION
# ═══════════════════════════════════════════════════════════════════════════

def discover_sources(target_dir: Path) -> tuple[list[Path], list[Path]]:
    zips, takeouts = [], []
    for entry in sorted(target_dir.iterdir(), key=lambda x: x.name.lower()):
        if entry.is_file() and entry.suffix.lower() == ".zip":
            zips.append(entry)
        elif entry.is_dir():
            low = entry.name.lower()
            if not low.startswith("_stage_") and (low == "takeout" or low.startswith("takeout-")):
                takeouts.append(entry)
    return zips, takeouts


def run_pass(config: Config, stats: RunStats, is_dry: bool) -> None:
    """Execute a single pass: manifest → list.csv → extract → index/hash → flatten/dedup → dates → stamp."""
    label = "DRY" if is_dry else "LIVE"
    print(f"\n  ▸ {label} RUN — unpacking, flattening, resolving dates & stamping")

    sevenzip = SevenZipImpl(config.sevenzip_path) if config.sevenzip_path else None
    if not is_dry:
        summary, manifest_rows = build_manifest(config, sevenzip)
        write_manifest_files(config, summary, manifest_rows)
        manifest_rows = read_manifest_csv(config.manifest_csv)
    else:
        summary, entries = build_manifest(config, sevenzip)
        write_manifest_files(config, summary, entries)
        manifest_rows = read_manifest_csv(config.manifest_csv)

    zips, takeouts = discover_sources(config.target_dir)
    stats.zips, stats.takeouts = len(zips), len(takeouts)

    csv_map, csv_rows = load_csv_index(config)
    if csv_rows:
        print(f"  Loaded GPTK CSV dates for {csv_rows:,} rows")

    list_rows = build_list_rows(manifest_rows, csv_map, album_filter=config.album_filter)
    write_list_csv(config, list_rows)
    stats.needs_attn = sum(1 for r in list_rows if r.needs_attention)
    print(f"  Built list.csv ({len(list_rows):,} items, {stats.needs_attn:,} need attention)")

    if is_dry:
        stats.jsons = sum(1 for r in manifest_rows if r.is_json)
        stats.unresolved = sum(1 for r in list_rows if not r.target_date)
        stats.skipped = stats.unresolved
        return

    staging_dirs = extract_archives(config, sevenzip, zips)

    csv_map, csv_rows = load_csv_index(config, staging_dirs)
    if csv_rows:
        print(f"  Indexed GPTK CSV dates across {csv_rows:,} rows")

    scan_roots = [config.target_dir] + staging_dirs
    items, json_count = discover_media(config, scan_roots)
    stats.jsons = json_count
    stats.root_media = sum(1 for it in items if str(it.path.parent.resolve()).lower() == str(config.target_dir.resolve()).lower())
    stats.nested_media = len(items) - stats.root_media

    hash_same_size(items, config.workers, config.hash_chunk_mb)

    kept, dups_dir, dups_del, renamed = flatten_items(config, items, config.duplicate_mode)
    stats.kept, stats.dups_dir, stats.dups_del, stats.renamed = kept, dups_dir, dups_del, renamed

    json_index = JSONIndex(config.target_dir, scan_roots)
    exiftool = ExifToolImpl(config.exiftool_path) if config.exiftool_path else None

    active = [it for it in items if it.path and it.flattened_ok]
    stats.from_csv, stats.from_fn, stats.from_json, stats.from_exif, stats.unresolved = resolve_dates(
        active, csv_map, json_index, exiftool
    )

    resolved = [it for it in active if it.capture_dt is not None]
    if exiftool and resolved:
        failed_all = write_metadata(resolved, exiftool, config.write_video_metadata)
    else:
        failed_all = set()

    stats.synced, stats.cleaned_jsons = sync_and_cleanup(resolved, failed_all, json_index, config.target_dir, config.move_json)
    cleanup_staging(config, staging_dirs)

    update_list_csv(config, items, list_rows)
    stats.skipped = sum(1 for it in items if it.error_code != 0)

    # Final stats report for album-filtered runs
    if config.album_filter:
        resolved_items = [it for it in items if it.capture_dt is not None]
        unresolved_items = [it for it in items if it.capture_dt is None]
        total = len(items)
        dated = len(resolved_items)
        undated = len(unresolved_items)
        if resolved_items:
            oldest = min(it.capture_dt for it in resolved_items)
            newest = max(it.capture_dt for it in resolved_items)
        else:
            oldest = newest = None
        print(f"\n  ▸ ALBUM REPORT — {config.album_filter}")
        print(f"    Total media:      {total:,}")
        print(f"    Dated:            {dated:,}")
        print(f"    Without date:     {undated:,}")
        if oldest:
            print(f"    Oldest date:      {oldest.strftime('%Y-%m-%d %H:%M:%S')}")
            print(f"    Newest date:      {newest.strftime('%Y-%m-%d %H:%M:%S')}")
        out_folder = config.target_dir / config.album_filter
        if out_folder.exists():
            files = [f for f in out_folder.iterdir() if f.is_file() and f.suffix.lower() != ".json"]
            print(f"    Files in folder:  {len(files):,}  ({out_folder})")


# ═══════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════

def resolve_tool_path(
    candidates: list[str], env_var: str, default: Optional[Path], tool_type: str
) -> Optional[Path]:
    if env_val := os.environ.get(env_var):
        p = Path(env_val).expanduser()
        if p.is_file():
            return p
        if p.is_dir():
            for c in candidates:
                fp = p / c
                if fp.is_file():
                    return fp
    for c in candidates:
        if found := shutil.which(c):
            return Path(found)
    if default:
        d = default.expanduser()
        if d.is_file():
            return d
        if d.is_dir():
            for c in candidates:
                fp = d / c
                if fp.is_file():
                    return fp
    return None


def find_exiftool() -> Optional[Path]:
    return resolve_tool_path(
        ["exiftool.exe", "exiftool"], "EXIFTOOL_PATH",
        Path.home() / "Downloads" / "exiftool", "exiftool"
    )


def find_7zip() -> Optional[Path]:
    return resolve_tool_path(
        ["7z.exe", "7za.exe", "7z"], "SEVENZIP_PATH",
        Path(r"C:\Program Files\7-Zip") if os.name == "nt" else Path("/usr/bin/7z"),
        "7z"
    )


def prompt_target(default_target: Path) -> Path:
    """Use the script folder by default; allow an existing folder to be selected."""
    shown_def = str(default_target).replace(str(Path.home()), "$HOME")
    while True:
        try:
            raw = input(f"  ? Target folder [Enter = script folder: {shown_def}]: ").strip()
        except KeyboardInterrupt:
            print("\nCancelled.")
            sys.exit(0)
        if not raw:
            return default_target.resolve()

        chosen = Path(raw).expanduser()
        if not chosen.is_absolute():
            chosen = default_target / chosen
        chosen = chosen.resolve()
        if chosen.is_dir():
            return chosen
        print(f"  Folder not found or not a directory: {chosen}")


def prompt_path(label: str, default_path: Optional[Path], tool_type: Optional[str] = None) -> Optional[Path]:
    """Interactive prompt for an executable path."""
    shown_def = str(default_path).replace(str(Path.home()), "$HOME") if default_path else "(none)"
    try:
        raw = input(f"  ? {label} [{shown_def}]: ").strip()
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(0)
    chosen = Path(raw).expanduser().resolve() if raw else default_path

    if tool_type == "exiftool":
        if chosen and chosen.is_file():
            return chosen
        if chosen and chosen.is_dir():
            for fn in ("exiftool.exe", "exiftool"):
                fp = chosen / fn
                if fp.is_file():
                    return fp
        found = find_tool(["exiftool.exe", "exiftool"], "EXIFTOOL_PATH")
        if found:
            return found
        print(f"  ExifTool not found at '{chosen}', continuing without it.")
        return None

    if tool_type == "7z":
        if chosen and chosen.is_file():
            return chosen
        if chosen and chosen.is_dir():
            for fn in ("7z.exe", "7za.exe", "7z"):
                fp = chosen / fn
                if fp.is_file():
                    return fp
        found = find_tool(["7z.exe", "7za.exe", "7z"], "SEVENZIP_PATH")
        if found:
            return found
        print(f"  7-Zip not found at '{chosen}', using Python zipfile fallback.")
        return None

    return chosen


def prompt_int(label: str, default: int, choices: str) -> int:
    """Interactive prompt for an integer choice."""
    try:
        raw = input(f"  ? {label} [{default}]: ").strip()
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(0)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"  Invalid choice '{raw}', using default {default}.")
        return default


def prompt_bool(label: str, default: bool = True) -> bool:
    """Interactive yes/no prompt."""
    try:
        raw = input(f"  ? {label} [{'Y/n' if default else 'y/N'}: ").strip()
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(0)
    if not raw:
        return default
    return raw.lower() in ("y", "yes", "true", "1")


def prompt_log(default_log: Path) -> tuple[str, Optional[Path]]:
    """Interactive prompt for log mode."""
    shown_def = str(default_log).replace(str(Path.home()), "$HOME")
    try:
        raw = input(
            f"  ? Log skipped files [(Y)All [default]; (N)No; (#)Specify] "
            f"[File: {shown_def}]: "
        ).strip()
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(0)
    if raw.lower() in ("n", "no"):
        return "none", None
    if raw and raw.lower() not in ("y", "yes"):
        return "custom", Path(raw).expanduser().resolve()
    return "all", default_log


def prompt_dups() -> int:
    """Interactive prompt for duplicate handling mode."""
    print("  Dups:")
    print("    [1] Keep and rename [*_1, *_2, etc] (default)")
    print("    [2] Duplicates folder in each album")
    print("    [3] Delete duplicates")
    return prompt_int("choice", 1, "1/2/3")


def find_tool(candidates: list[str], env_var: str) -> Optional[Path]:
    """Locate an executable on PATH or via environment variable."""
    if env_var:
        ev = os.environ.get(env_var)
        if ev:
            ex = Path(ev).expanduser()
            if ex.is_file():
                return ex
            if ex.is_dir():
                for c in candidates:
                    fp = ex / c
                    if fp.is_file():
                        return fp
    for c in candidates:
        if found := shutil.which(c):
            return Path(found)
    return None


def enable_vt():
    """Enable ANSI colors and cursor/line escape sequences on Windows consoles."""
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            for std_id in (-11, -12):
                h = k32.GetStdHandle(std_id)
                mode = ctypes.c_uint32()
                if k32.GetConsoleMode(h, ctypes.byref(mode)):
                    k32.SetConsoleMode(h, mode.value | 0x0004)
        except Exception:
            pass


def _norm_album(album: str) -> str:
    """Normalize album name for matching: strip trailing (N) suffixes and whitespace."""
    if not album:
        return ""
    import re as _re
    return _re.sub(r"\s*\(\d+\)\s*$", "", album).strip().lower()


def reconcile_albums(config: Config, sevenzip: Optional[SevenZip] = None, album_filter: Optional[str] = None) -> None:
    """Reconcile GPTK CSV metadata against manifest — no extraction needed.
    
    Compares: for each CSV entry (filename + size + album), check if manifest
    contains a matching media file. Reports matched, missing (in CSV but not manifest),
    and extra (in manifest but not CSV).
    
    If album_filter is given, only entries for that album are checked.
    """
    print("\n  ▸ RECONCILE — verifying Takeout contains all GPTK album photos")
    if album_filter:
        print(f"    Album filter: {album_filter}")
    raw_filter = album_filter.strip().lower() if album_filter else None
    
    # Build manifest (reads ZIPs, no extraction)
    summary, manifest_entries = build_manifest(config, sevenzip)
    write_manifest_files(config, summary, manifest_entries)
    
    # Load CSV index
    csv_map, csv_rows = load_csv_index(config)
    if not csv_rows:
        print("  No GPTK metadata.csv found — nothing to reconcile")
        return
    
    # Build lookup: manifest media files by (album, name, size)
    manifest_media = {}
    for e in manifest_entries:
        if not e.is_json and e.ext.lower() in MEDIA_EXTS:
            alb_key = _norm_album(e.album or "")
            if raw_filter and e.album.strip().lower() != raw_filter:
                continue
            key = (alb_key, e.name.lower(), e.size)
            manifest_media.setdefault(key, []).append(e)

    # Reconcile
    matched = []
    missing = []  # in CSV but not in manifest

    for (name_lower, entries) in csv_map.items():
        for dt, sz, album in entries:
            alb_key = _norm_album(album or "")
            if raw_filter and album.strip().lower() != raw_filter:
                continue
            key = (alb_key, name_lower, sz)
            candidates = manifest_media.get(key)
            if candidates:
                matched.append((candidates.pop(0), dt, album))
                if not candidates:
                    del manifest_media[key]
            else:
                missing.append((name_lower, sz, dt, album))
    
    # Remaining manifest_media are "extra" — in Takeout but not in CSV
    extra = [e for candidates in manifest_media.values() for e in candidates]
    
    # Report
    print(f"\n  Results:")
    print(f"    Matched:     {len(matched):,}")
    print(f"    Missing:     {len(missing):,}  (in CSV, NOT in Takeout)")
    print(f"    Extra:       {len(extra):,}  (in Takeout, NOT in CSV)")
    
    if missing:
        print(f"\n  ⚠ MISSING FROM TAKEOUT ({len(missing)}):")
        for name, sz, dt, album in missing[:20]:
            print(f"    {name}  ({sz or 0} bytes, album={album or 'None'}, date={dt})")
        if len(missing) > 20:
            print(f"    ... and {len(missing) - 20} more")
    
    if extra:
        print(f"\n  ℹ EXTRA IN TAKEOUT ({len(extra)}):")
        for e in extra[:20]:
            print(f"    {e.name}  ({e.size or 0} bytes, album={e.album or 'None'})")
        if len(extra) > 20:
            print(f"    ... and {len(extra) - 20} more")
    
    # Write reconciliation report
    report_name = f"reconcile_report_{album_filter.replace(' ', '_').replace('(', '').replace(')', '')}.txt" if album_filter else "reconcile_report.txt"
    report_path = config.target_dir / report_name
    lines = [
        f"Reconciliation Report — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Target: {config.target_dir}",
        f"Matched: {len(matched)}, Missing: {len(missing)}, Extra: {len(extra)}",
        "",
        "MISSING (in GPTK CSV, not in Takeout):",
    ]
    for name, sz, dt, album in missing:
        lines.append(f"  {name} | {sz or 0} bytes | {album or 'None'} | {dt}")
    lines.append("")
    lines.append("EXTRA (in Takeout, not in GPTK CSV):")
    for e in extra:
        lines.append(f"  {e.name} | {e.size or 0} bytes | {e.album or 'None'} | {e.path}")
    report_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n  Report written to: {report_path}")


def main() -> None:
    """Interactive CLI workflow for GTMO."""
    enable_vt()
    print(f"\n  ▸ {APP} {VER}")
    print(f"  {SUB}\n")

    home = Path.home()
    # Resolve from this file, not the shell's working directory. This also works
    # when launched from a shortcut, another terminal folder, or a file manager.
    def_target = Path(__file__).resolve().parent
    def_exif = find_tool(["exiftool.exe", "exiftool"], "EXIFTOOL_PATH") or home / "Downloads" / "exiftool"
    def_7z = (
        find_tool(["7z.exe", "7za.exe", "7z"], "SEVENZIP_PATH")
        or (Path(r"C:\Program Files\7-Zip") if os.name == "nt" else Path("/usr/bin/7z"))
    )

    target_dir = prompt_target(def_target)
    exiftool_path = prompt_path("ExifTool", def_exif, tool_type="exiftool")
    sevenzip_path = prompt_path("7-Zip", def_7z, tool_type="7z")

    print("\n  Mode:")
    print("    [1] Dry then live (default)")
    print("    [2] Live run only")
    print("    [3] Dry run only")
    print("    [4] Verify CSV")
    print("    [5] Generate manifest only")
    print("    [6] Reconcile albums (CSV vs manifest, no extraction)")
    print("    [7] Process single album (flatten, date, stamp — no extraction of others)")
    mode = prompt_int("choice", 1, "1/2/3/4/5/6/7")

    if mode == 4:
        csv_map, total = load_csv_index(Config(target_dir=target_dir))
        print(f"Parsed {total:,} dated entries across {len(csv_map):,} filenames")
        for k, v in list(csv_map.items())[:10]:
            dt, sz, alb = v[0]
            print(f"  {k} -> {dt} ({sz or 0} bytes, album={alb or 'None'})")
        return

    if mode == 5:
        sevenzip = SevenZipImpl(sevenzip_path) if sevenzip_path else None
        summary, entries = build_manifest(Config(target_dir=target_dir), sevenzip)
        write_manifest_files(Config(target_dir=target_dir), summary, entries)
        print(f"Manifest written to {target_dir}")
        return

    if mode == 6:
        sevenzip = SevenZipImpl(sevenzip_path) if sevenzip_path else None
        alb = input(f"  ? Reconcile specific album [Enter for all]: ").strip() or None
        reconcile_albums(Config(target_dir=target_dir), sevenzip, album_filter=alb)
        return

    if mode == 7:
        alb = input(f"  ? Album name to process (e.g. Quota (2)): ").strip()
        if not alb:
            print("  No album specified — cancelled.")
            return
        log_mode, log_path = prompt_log(target_dir / DEFAULT_LOG_NAME)
        dup_mode = prompt_dups()
        video_meta = prompt_bool("Embed video metadata (slower)?", default=False)
        move_json = prompt_bool("Move successfully applied JSON sidecars into a ./json folder?", default=True)
        cfg = Config(
            target_dir=target_dir,
            exiftool_path=exiftool_path,
            sevenzip_path=sevenzip_path,
            duplicate_mode=dup_mode,
            write_video_metadata=video_meta,
            log_mode=log_mode,
            log_path=log_path,
            workers=min(8, (os.cpu_count() or 4)),
            album_filter=alb,
            move_json=move_json,
        )
        stats = RunStats()
        run_pass(cfg, stats, is_dry=False)
        write_log(cfg, stats, [], "LIVE")
        return

    log_mode, log_path = prompt_log(target_dir / DEFAULT_LOG_NAME)
    dup_mode = prompt_dups()
    video_meta = prompt_bool("Embed video metadata (slower)?", default=False)
    move_json = prompt_bool("Move successfully applied JSON sidecars into a ./json folder?", default=True)

    cfg = Config(
        target_dir=target_dir,
        exiftool_path=exiftool_path,
        sevenzip_path=sevenzip_path,
        duplicate_mode=dup_mode,
        write_video_metadata=video_meta,
        move_json=move_json,
        log_mode=log_mode,
        log_path=log_path,
        workers=min(8, (os.cpu_count() or 4)),
    )

    stats = RunStats()

    if mode in (1, 3):
        run_pass(cfg, stats, is_dry=True)
        write_log(cfg, stats, [], "DRY")
        print_summary(cfg, stats, "DRY")

    if mode in (1, 2):
        run_pass(cfg, stats, is_dry=False)
        write_log(cfg, stats, [], "LIVE")
        print_summary(cfg, stats, "LIVE")


if __name__ == "__main__":
    main()
