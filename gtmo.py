#!/usr/bin/env python3
"""GTMO — Google Takeout Media Organizer.

Unpacks Google Takeout ZIP archives (via 7-Zip or Python zipfile), generates a
manifest (JSON, CSV entries table, and readable summary text), reads manifest.csv
back in and builds a unified list.csv ledger with attention items floated to the
top, flattens media into album folders with duplicate handling, resolves true
capture dates from metadata.csv / filename / JSON sidecars / embedded EXIF tags,
stamps metadata only when missing or differing, and syncs OS timestamps.

Album names are derived dynamically from the Takeout archive path structure —
nothing is hardcoded.

Ground-up reliability-focused rebuild combining the strongest v2.14 and v3.0 workflows with:
- Typed dataclasses for all data structures
- Protocol-based tool abstraction (7-Zip, ExifTool)
- Pipeline stages as focused functions with dependency injection
- Parallel hashing, batched EXIF reads, persistent-process metadata writes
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
import io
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
from typing import Callable, Optional, Protocol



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

APP, VER = "GTMO — Google Takeout Media Organizer", "4.7.0"
SUB = "Organizes Takeout exports, repairs capture dates, and accounts for every media file."

MNF_JSON = "manifest.json"
MNF_CSV = "manifest.csv"
MNF_TXT = "manifest_summary.txt"
LIST_CSV = "list.csv"
METADATA_CSV_NAME = "metadata.csv"
REPORT_DIR_NAME = "GTMO_Reports"
DEFAULT_LOG_NAME = "log.txt"
INDENT = "  "
PROGRESS_LABEL_WIDTH = 30

# ANSI terminal styling, restored from the original v2.14 interface.
R, B, D = "\033[0m", "\033[1m", "\033[2m"
C, G, Y, RD, W = "\033[36m", "\033[32m", "\033[33m", "\033[31m", "\033[97m"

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

DASHBOARD = None
PLAIN_MODE = "--plain" in sys.argv


def say(text: str = "", end: str = "\n", flush: bool = False) -> None:
    """Print safely when the terminal encoding cannot represent a glyph."""
    try:
        print(text, end=end, flush=flush)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        print(text.encode(enc, errors="replace").decode(enc, errors="replace"), end=end, flush=flush)


def msg(text: str, kind: str = "info") -> None:
    """Send status to the live dashboard or the traditional console."""
    if DASHBOARD:
        DASHBOARD.message(text, kind)
        return
    icon, colour = {
        "stage": ("▸", C), "success": ("✓", G), "warning": ("▲", Y),
        "error": ("✕", RD), "info": ("•", D),
    }.get(kind, ("•", D))
    say(f"{INDENT}{colour}{icon}{R} {text}")


def pbul(items: list[tuple[str, object]]) -> None:
    """Print aligned key/value summary rows."""
    if not items:
        return
    width = max(len(key) for key, _ in items)
    for key, value in items:
        say(f"{INDENT}{D}•{R} {key:<{width}} : {W}{value}{R}")


def fdur(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


class LiveDashboard:
    """Optional Rich-powered terminal dashboard; pipeline and logs stay unchanged."""
    def __init__(self):
        self.console = self.live = self.progress = None
        self.task_id = None
        self.stage = "Starting"
        self.events = []
        self.completed = []
        self.path = ""
        self.started = time.monotonic()
        self.current = self.total = 0
        self.label = "Preparing"
        self.rich_ok = False

    def __enter__(self):
        if PLAIN_MODE or not getattr(sys.stdout, "isatty", lambda: False)():
            return self
        try:
            from rich.console import Console, Group
            from rich.live import Live
            from rich.panel import Panel
            from rich.table import Table
            from rich.text import Text
            from rich.progress import Progress as RichProgress, BarColumn, TextColumn, TaskProgressColumn, MofNCompleteColumn, TimeRemainingColumn
            self.Console, self.Group, self.Panel, self.Table, self.Text = Console, Group, Panel, Table, Text
            self.console = Console()
            self.progress = RichProgress(
                TextColumn("[bold]{task.description}", table_column=None),
                BarColumn(bar_width=None), TaskProgressColumn(), MofNCompleteColumn(),
                TimeRemainingColumn(), expand=True, console=self.console,
            )
            self.task_id = self.progress.add_task("Waiting for first stage", total=1)
            self.live = Live(self.render(), console=self.console, refresh_per_second=5, transient=False)
            self.live.start()
            self.rich_ok = True
        except ImportError:
            self.rich_ok = False
        return self

    def __exit__(self, *_):
        if self.live:
            self.live.stop()

    def message(self, text: str, kind: str) -> None:
        if kind == "stage":
            self.stage = text
            if " RUN — " in text:
                self.path = text.split(" RUN — ", 1)[1]
        if kind in ("success", "warning", "error"):
            self.events.append((kind, text))
            self.events = self.events[-5:]
        self.refresh()

    def start_progress(self, label: str, total: int) -> None:
        self.label, self.current, self.total = label, 0, max(0, total)
        if self.rich_ok:
            self.progress.update(self.task_id, description=label, total=max(1, total), completed=0)
        self.refresh()

    def update_progress(self, current: int, total: int) -> None:
        self.current, self.total = current, total
        if self.rich_ok:
            self.progress.update(self.task_id, total=max(1, total), completed=current)
        self.refresh()

    def finish_progress(self, label: str) -> None:
        if label:
            self.completed.append(label)
            self.completed = self.completed[-6:]
        self.refresh()

    def refresh(self) -> None:
        if self.live:
            self.live.update(self.render(), refresh=True)

    def render(self):
        if not self.rich_ok:
            return "GTMO running"
        grid = self.Table.grid(expand=True, padding=(0, 1))
        grid.add_column(ratio=1)
        grid.add_column(justify="right")
        grid.add_row(self.Text("GTMO — Google Takeout Media Organizer", style="bold cyan"), self.Text(VER, style="bold"))
        grid.add_row(self.Text(self.stage, style="bold"), self.Text("RUNNING", style="bold green"))
        if self.path:
            grid.add_row(self.Text(self.path, style="dim"), self.Text("", style="dim"))
        elapsed = fdur(time.monotonic() - self.started)
        rate = self.current / max(0.1, time.monotonic() - self.progress_started) if hasattr(self, "progress_started") else 0
        grid.add_row(self.Text(f"{self.current:,} / {self.total:,} · {rate:,.1f} files/s"), self.Text(f"Elapsed {elapsed}", style="dim"))
        event_lines = []
        for kind, value in self.events:
            style = {"success": "green", "warning": "yellow", "error": "bold red"}[kind]
            event_lines.append(self.Text(value, style=style, overflow="ellipsis"))
        events = self.Group(*event_lines) if event_lines else self.Text("No warnings or completed stages yet", style="dim")
        stage_lines = [self.Text(f"✓ {name}", style="green") for name in self.completed]
        stage_lines.append(self.Text(f"● {self.label}", style="bold cyan"))
        stages = self.Group(*stage_lines)
        return self.Group(
            self.Panel(grid, border_style="cyan", title="[bold]GTMO LIVE RUN[/bold]"),
            self.Panel(stages, border_style="green", title="[bold]Processing stages[/bold]"),
            self.Panel(self.progress, border_style="blue", title=f"[bold]{self.label}[/bold]"),
            self.Panel(events, border_style="dim", title="[bold]Recent activity[/bold]"),
        )


class Progress:
    """Compact live progress bar with percent, count, ETA and elapsed time."""
    def __init__(self, label: str, total: int):
        self.label, self.total, self.current = label, max(0, int(total)), 0
        self.started = time.monotonic()
        self.last_draw = 0.0
        self.finished = self.total == 0
        self.is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)()) or os.name == "nt"
        if DASHBOARD:
            DASHBOARD.progress_started = self.started
            DASHBOARD.start_progress(label, self.total)
        elif self.total:
            self.draw(force=True)

    def draw(self, force: bool = False) -> None:
        if DASHBOARD:
            DASHBOARD.update_progress(self.current, self.total)
            return
        now = time.monotonic()
        if not force and now - self.last_draw < 0.05 and self.current < self.total:
            return
        self.last_draw = now
        pct = min(100.0, self.current / self.total * 100) if self.total else (100.0 if self.finished else 0.0)
        elapsed = now - self.started
        eta = fdur(elapsed / self.current * (self.total - self.current)) if 0 < self.current < self.total else ("0s" if self.finished else "--")
        line = (f"{INDENT}{C}▸{R} {W}{self.label[:PROGRESS_LABEL_WIDTH]:<{PROGRESS_LABEL_WIDTH}}{R} "
                f"{G}{pct:5.1f}%{R} {D}({self.current:,}/{self.total:,}){R}  "
                f"{D}ETA{R} {Y}{eta:<6}{R} {D}{fdur(elapsed)}{R}")
        if self.is_tty:
            say("\r" + line + "\x1b[K", end="", flush=True)
        elif force or self.current == self.total:
            say(line, flush=True)

    def step(self, amount: int = 1) -> None:
        if self.total:
            self.current = min(self.total, self.current + amount)
            self.draw()

    def done(self) -> None:
        if not self.total:
            return
        self.current = self.total
        self.finished = True
        self.draw(force=True)
        if DASHBOARD:
            DASHBOARD.finish_progress(self.label)
        elif self.is_tty:
            say("", flush=True)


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

    @property
    def media_type(self) -> str:
        if self.ext.lower() in PHOTO_EXTS:
            return MediaType.PHOTO
        if self.ext.lower() in VIDEO_EXTS:
            return MediaType.VIDEO
        return MediaType.OTHER

    @property
    def norm_path(self) -> str:
        return str(self.path.resolve()).lower() if self.path else ""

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

@dataclass(frozen=True)
class MetadataRecord:
    source_file: str
    row_number: int
    name: str
    size: Optional[int]
    album: str
    taken_dt: Optional[datetime]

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
    chunk_size: int = 500
    hash_chunk_mb: int = 1
    album_filter: Optional[str] = None
    move_json: bool = True

    @property
    def report_dir(self) -> Path:
        return self.target_dir / REPORT_DIR_NAME

    @property
    def manifest_json(self) -> Path:
        return self.report_dir / MNF_JSON

    @property
    def manifest_csv(self) -> Path:
        return self.report_dir / MNF_CSV

    @property
    def manifest_txt(self) -> Path:
        return self.report_dir / MNF_TXT

    @property
    def list_csv(self) -> Path:
        return self.report_dir / LIST_CSV

    @property
    def default_log(self) -> Path:
        return self.report_dir / DEFAULT_LOG_NAME

# ═══════════════════════════════════════════════════════════════════════════
# TOOL PROTOCOLS & IMPLEMENTATIONS
# ═══════════════════════════════════════════════════════════════════════════

class SevenZip(Protocol):
    def list_archive(self, archive: Path) -> list[dict]: ...
    def extract(self, archive: Path, dest: Path) -> bool: ...

class ExifTool(Protocol):
    def read_dates(self, paths: list[Path],
                   on_progress: Optional[Callable[[int], None]] = None) -> dict[str, datetime]: ...
    def write_dates(self, items: list[tuple[Path, datetime]], is_video: bool,
                    on_progress: Optional[Callable[[], None]] = None) -> set[str]: ...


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
    chunk_size: int = 500
    create_no_window: bool = True

    def _run(self, args: list[str]) -> subprocess.CompletedProcess:
        flags = subprocess.CREATE_NO_WINDOW if (self.create_no_window and os.name == "nt") else 0
        return subprocess.run(
            [str(self.exe), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", creationflags=flags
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

    def read_dates(self, paths: list[Path],
                   on_progress: Optional[Callable[[int], None]] = None) -> dict[str, datetime]:
        """Read embedded dates in bounded batches; keys are normalized absolute paths."""
        result = {}
        if not paths:
            return result
        tags = ["DateTimeOriginal", "CreateDate", "MediaCreateDate", "TrackCreateDate"]
        for i in range(0, len(paths), self.chunk_size):
            chunk = paths[i:i + self.chunk_size]
            try:
                proc = self._run(["-j", "-fast2", *[f"-{tag}" for tag in tags], *[str(p) for p in chunk]])
                if proc.stdout:
                    try:
                        for row in json.loads(proc.stdout):
                            src = row.get("SourceFile")
                            if not src:
                                continue
                            key = os.path.normcase(os.path.abspath(src)).casefold()
                            for tag in tags:
                                if dt := self._parse_dt(row.get(tag)):
                                    result[key] = dt
                                    break
                    except (json.JSONDecodeError, TypeError, AttributeError):
                        pass
            except (OSError, subprocess.SubprocessError):
                pass
            finally:
                if on_progress:
                    on_progress(len(chunk))
        return result

    @staticmethod
    def _write_args(path: Path, dt: datetime, is_video: bool) -> list[str]:
        stamp = dt.strftime("%Y:%m:%d %H:%M:%S")
        tags = (["CreateDate", "ModifyDate", "MediaCreateDate", "MediaModifyDate", "TrackCreateDate", "TrackModifyDate"]
                if is_video else ["DateTimeOriginal", "CreateDate", "ModifyDate"])
        return ["-q", "-m", "-overwrite_original", *[f"-{tag}={stamp}" for tag in tags],
                "-echo3", "GTMO_STATUS=${status}", str(path)]

    @staticmethod
    def _path_key(path: Path) -> str:
        return os.path.normcase(os.path.abspath(str(path))).casefold()

    def _write_direct(self, items: list[tuple[Path, datetime]], is_video: bool,
                      on_progress: Optional[Callable[[], None]] = None) -> set[str]:
        """Compatibility fallback for older ExifTool builds or unusual paths."""
        failed = set()
        for path, dt in items:
            args = self._write_args(path, dt, is_video)
            # Direct argv is preferable for the rare POSIX filename containing a newline.
            args = [arg for arg in args if arg not in ("-echo3", "GTMO_STATUS=${status}")]
            try:
                proc = self._run(args)
                if proc.returncode != 0:
                    failed.add(self._path_key(path))
            except (OSError, subprocess.SubprocessError):
                failed.add(self._path_key(path))
            finally:
                if on_progress:
                    on_progress()
        return failed

    def write_dates(self, items: list[tuple[Path, datetime]], is_video: bool,
                    on_progress: Optional[Callable[[], None]] = None) -> set[str]:
        """Batch same-timestamp files while retaining per-file failure accounting.

        Identical capture times share one ExifTool execution. If a grouped write
        reports an error, that group is retried file-by-file to identify failures.
        Multiple group commands are submitted per pipe flush to reduce IPC overhead.
        """
        if not items:
            return set()
        if any("\n" in str(path) or "\r" in str(path) for path, _ in items):
            return self._write_direct(items, is_video, on_progress)

        # Preserve first-seen timestamp order and bound argument-list size.
        grouped = defaultdict(list)
        for path, dt in items:
            grouped[dt.strftime("%Y:%m:%d %H:%M:%S")].append((path, dt))
        groups = []
        limit = max(1, min(self.chunk_size, 100))
        for group in grouped.values():
            groups.extend(group[i:i + limit] for i in range(0, len(group), limit))

        flags = subprocess.CREATE_NO_WINDOW if (self.create_no_window and os.name == "nt") else 0
        failed: set[str] = set()
        proc = None
        done_groups = 0
        pipe_batch = 25
        try:
            proc = subprocess.Popen(
                [str(self.exe), "-charset", "filename=UTF8", "-stay_open", "True", "-@", "-"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=flags,
            )
            for base in range(0, len(groups), pipe_batch):
                batch = groups[base:base + pipe_batch]
                try:
                    payload = []
                    for offset, group in enumerate(batch, 1):
                        path, dt = group[0]
                        command = self._write_args(path, dt, is_video)[:-1]
                        command.extend(str(path) for path, _ in group)
                        payload.extend(command)
                        payload.append(f"-execute{base + offset}")
                    proc.stdin.write("\n".join(payload) + "\n")
                    proc.stdin.flush()
                except (OSError, ValueError, AttributeError):
                    break

                batch_ok = True
                for offset, group in enumerate(batch, 1):
                    index = base + offset
                    status, ready = None, False
                    while True:
                        line = proc.stdout.readline()
                        if not line:
                            batch_ok = False
                            break
                        match = re.search(r"GTMO_STATUS=(-?\d+)", line)
                        if match:
                            status = int(match.group(1))
                        if line.strip() == f"{{ready{index}}}":
                            ready = True
                            break
                    if not ready:
                        batch_ok = False
                        break

                    if status is None or status != 0:
                        failed.update(self._write_direct(group, is_video, on_progress))
                    elif on_progress:
                        for _ in group:
                            on_progress()
                    done_groups += 1
                if not batch_ok:
                    break
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            if proc is not None:
                try:
                    if proc.poll() is None and proc.stdin:
                        proc.stdin.write("-stay_open\nFalse\n")
                        proc.stdin.flush()
                        proc.stdin.close()
                    proc.wait(timeout=15)
                except (OSError, ValueError, subprocess.SubprocessError):
                    try:
                        proc.terminate()
                        proc.wait(timeout=5)
                    except (OSError, subprocess.SubprocessError):
                        proc.kill()
                        proc.wait()
                finally:
                    for stream in (proc.stdin, proc.stdout):
                        if stream and not stream.closed:
                            stream.close()

        # A missing ready marker means the remaining groups are uncertain; retry safely.
        for group in groups[done_groups:]:
            failed.update(self._write_direct(group, is_video, on_progress))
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
                    pb = Progress(f"Manifest {entry.name[:16]}", len(blocks))
                    for b in blocks:
                        pb.step()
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
                    pb.done()
                    used_7z = True
                except Exception as e:
                    msg(f"7-Zip manifest fallback for {entry.name}: {e}", "warning")

            if not used_7z:
                try:
                    with zipfile.ZipFile(entry, "r") as zf:
                        infos = [inf for inf in zf.infolist() if not inf.is_dir()]
                        archive_stats.append({
                            "archive": entry.name, "tool": "zipfile",
                            "archive_bytes": entry.stat().st_size,
                            "file_count": len(infos), "uncompressed_bytes": sum(inf.file_size for inf in infos),
                        })
                        pb = Progress(f"Manifest {entry.name[:16]}", len(infos))
                        for inf in infos:
                            pb.step()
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
                        pb.done()
                except Exception as e:
                    archive_stats.append({"archive": entry.name, "error": str(e)})

        elif entry.is_dir():
            low = entry.name.lower()
            if not low.startswith("_stage_") and (low == "takeout" or low.startswith("takeout-")):
                folder_files = [(dp, fn) for dp, _, fs in walk(entry) for fn in fs]
                pb = Progress(f"Manifest {entry.name[:16]}", len(folder_files))
                for dp, fn in folder_files:
                    pb.step()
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
                pb.done()

    ext_c = Counter(e.ext or "<none>" for e in entries)
    alb_m = Counter(e.album or "<ROOT>" for e in entries if e.ext.casefold() in MEDIA_EXTS)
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
        elif e.ext.casefold() in MEDIA_EXTS:
            if len(m_ex) < 40:
                m_ex.append(e.path)

    rep_f = {k: v for k, v in cols.items() if len(v) > 1}

    summary = ManifestSummary(
        target_dir=config.target_dir.resolve(),
        archives=archive_stats,
        total_entries=len(entries),
        total_media=sum(1 for e in entries if e.ext.casefold() in MEDIA_EXTS),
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
    config.report_dir.mkdir(parents=True, exist_ok=True)
    with config.manifest_json.open("w", encoding="utf-8") as f:
        json.dump({
            "application": APP,
            "version": VER,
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
        f"{APP} {VER}",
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


# ----- Stage 2: metadata.csv Index -----

def _csv_value(row: dict, *names: str) -> str:
    """Get a CSV value case-insensitively, tolerating spaces/underscores."""
    normalized = {re.sub(r"[^a-z0-9]", "", str(k).casefold()): v for k, v in row.items()}
    for name in names:
        key = re.sub(r"[^a-z0-9]", "", name.casefold())
        value = normalized.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def find_metadata_csvs(config: Config, extra_roots: Optional[list[Path]] = None) -> list[Path]:
    """Find the canonical metadata.csv (and numbered/variant copies) safely."""
    roots = [config.target_dir] + (extra_roots or [])
    seen_roots, seen_files, found = set(), set(), []
    for root in roots:
        if not root.exists():
            continue
        root_key = str(root.resolve()).casefold()
        if root_key in seen_roots:
            continue
        seen_roots.add(root_key)
        for dp, dirs, files in walk(root):
            dirs[:] = [d for d in dirs if d.casefold() not in
                       ("gtmo_reports", "json", "duplicates") and
                       (dp.resolve() != config.target_dir.resolve() or not d.casefold().startswith("_stage_"))]
            for filename in files:
                low = filename.casefold()
                # Canonical name is metadata.csv; retain support for Windows copies
                # such as metadata (1).csv and tool-generated metadata_*.csv.
                if not (low == METADATA_CSV_NAME or
                        (low.startswith("metadata") and low.endswith(".csv"))):
                    continue
                path = dp / filename
                key = str(path.resolve()).casefold()
                if key not in seen_files:
                    seen_files.add(key)
                    found.append(path)
    return sorted(found, key=lambda path: str(path).casefold())


def parse_metadata_stream(stream, source_file: str) -> list[MetadataRecord]:
    """Parse metadata.csv media rows without discarding rows that lack dates."""
    records = []
    for row_no, row in enumerate(csv.DictReader(stream), 2):
        filename = _csv_value(row, "fileName", "filename", "name")
        normalized_name = filename.replace("\\", "/").rsplit("/", 1)[-1]
        ext = Path(normalized_name).suffix.casefold()
        if not normalized_name or not ext or ext in {".json", ".csv", ".txt", ".html", ".xml"}:
            continue
        # metadata.csv is the authoritative media inventory; retain uncommon
        # camera/video formats even when they are not in the default extension set.
        MEDIA_EXTS.add(ext)
        raw_date = _csv_value(row, "takenAt", "photoTakenTime", "creationTime", "dateTaken")
        offset = _csv_value(row, "timezoneOffsetMs", "timeZoneOffsetMs")
        taken_dt = parse_taken_dt(raw_date, offset) if raw_date else None
        size_raw = _csv_value(row, "sizeBytes", "size", "fileSize")
        try:
            size = int(float(size_raw)) if size_raw else None
        except (TypeError, ValueError, OverflowError):
            size = None
        album = _csv_value(row, "sourceAlbumTitle", "albumTitle", "album")
        records.append(MetadataRecord(source_file, row_no, normalized_name, size, album, taken_dt))
    return records


def deduplicate_identical_metadata_inventories(
    records: list[MetadataRecord],
) -> tuple[list[MetadataRecord], int]:
    """Drop repeated *whole CSV inventories*, never individual matching rows.

    Google Takeout data may be present both inside an archive and as an
    extracted copy. We only treat two metadata.csv sources as copies when
    their complete row multisets match (filename, size, album, and parsed
    capture date). Partial overlap is deliberately retained because it may
    represent distinct album exports.
    """
    by_source: dict[str, list[MetadataRecord]] = defaultdict(list)
    for record in records:
        by_source[record.source_file].append(record)

    seen_fingerprints: set[tuple] = set()
    kept: list[MetadataRecord] = []
    duplicate_sources = 0
    for source, source_records in by_source.items():
        # A Counter-like sorted tuple preserves repeated rows within one CSV.
        fingerprint = tuple(sorted(
            ((r.name.casefold(), r.size, (r.album or "").strip().casefold(),
              r.taken_dt.isoformat() if r.taken_dt else None)
             for r in source_records),
            key=repr,
        ))
        if fingerprint in seen_fingerprints:
            duplicate_sources += 1
            continue
        seen_fingerprints.add(fingerprint)
        kept.extend(source_records)
    return kept, duplicate_sources


def load_metadata_records(
    config: Config, extra_roots: Optional[list[Path]] = None
) -> tuple[list[MetadataRecord], list[Path]]:
    """Read physical metadata.csv files from the target and selected extra roots."""
    records: list[MetadataRecord] = []
    csv_files = find_metadata_csvs(config, extra_roots)
    for csv_path in csv_files:
        try:
            with csv_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as stream:
                try:
                    source = csv_path.relative_to(config.target_dir).as_posix()
                except ValueError:
                    source = str(csv_path)
                records.extend(parse_metadata_stream(stream, source))
        except (OSError, csv.Error, UnicodeError) as exc:
            msg(f"metadata.csv read warning ({csv_path.name}): {exc}", "warning")
    return records, csv_files


def load_archived_metadata_records(archives: list[Path]) -> tuple[list[MetadataRecord], int]:
    """Read metadata.csv members directly from ZIPs during preflight, without extracting."""
    records, count = [], 0
    for archive in archives:
        try:
            with zipfile.ZipFile(archive, "r") as zf:
                members = [member for member in zf.infolist() if not member.is_dir()
                           and member.filename.replace("\\", "/").rsplit("/", 1)[-1].casefold().startswith("metadata")
                           and member.filename.casefold().endswith(".csv")
                           and safe_member_path(member.filename) is not None]
                for member in members:
                    try:
                        with zf.open(member, "r") as binary:
                            with io.TextIOWrapper(binary, encoding="utf-8-sig", errors="replace", newline="") as stream:
                                source = f"{archive.name}!/{member.filename}"
                                records.extend(parse_metadata_stream(stream, source))
                                count += 1
                    except (OSError, csv.Error, UnicodeError, RuntimeError) as exc:
                        msg(f"metadata.csv read warning ({archive.name} :: {member.filename}): {exc}", "warning")
        except (OSError, zipfile.BadZipFile) as exc:
            msg(f"Cannot read metadata.csv members in {archive.name}: {exc}", "warning")
    return records, count


def index_metadata_records(records: list[MetadataRecord]) -> tuple[dict[str, list[tuple[Optional[datetime], Optional[int], str]]], int]:
    """Index every media row by exact filename; separately count rows with usable dates."""
    by_name = defaultdict(list)
    dated_rows = 0
    for record in records:
        by_name[record.name.casefold()].append((record.taken_dt, record.size, record.album))
        dated_rows += bool(record.taken_dt)
    return by_name, dated_rows


def load_csv_index(config: Config, extra_roots: Optional[list[Path]] = None) -> tuple[dict[str, list[tuple[Optional[datetime], Optional[int], str]]], int]:
    records, _ = load_metadata_records(config, extra_roots)
    return index_metadata_records(records)


def lookup_csv_match(
    csv_map: dict[str, list[tuple[Optional[datetime], Optional[int], str]]],
    name: str,
    size: Optional[int] = None,
    album: Optional[str] = None,
) -> tuple[Optional[datetime], str, str]:
    """Match by filename first; use album/size only when filenames are not unique.

    A unique filename is sufficient to identify its metadata.csv row. Album and
    size disagreements are recorded as warnings, not allowed to discard its date.
    Repeated filenames must be disambiguated rather than taking the first row.
    """
    candidates = csv_map.get((name or "").casefold(), [])
    if not candidates:
        return None, "no_filename_match", ""

    norm = lambda value: re.sub(r"\s*\(\d+\)\s*$", "", (value or "")).strip().casefold()
    album_key = norm(album or "")

    def result(candidate, method: str, force_warning: str = ""):
        dt, csv_size, csv_album = candidate
        warnings = []
        if force_warning:
            warnings.append(force_warning)
        if size is not None and csv_size is not None and size != csv_size:
            warnings.append(f"file size differs (media {size:,}; CSV {csv_size:,} bytes)")
        if album_key and csv_album and norm(csv_album) != album_key:
            warnings.append(f"album differs (media '{album or ''}'; CSV '{csv_album}')")
        if dt is None:
            return None, f"{method}_without_date", "; ".join(warnings)
        return dt, method, "; ".join(warnings)

    # This is the key v4.7 change: one exact filename row wins even if the
    # secondary album or size fields disagree.
    if len(candidates) == 1:
        return result(candidates[0], "unique_filename")

    # Duplicate filenames: prefer a unique album match, then use size to
    # distinguish multiple entries within that album.
    album_matches = [c for c in candidates if album_key and norm(c[2]) == album_key]
    if len(album_matches) == 1:
        return result(album_matches[0], "filename+album")
    if len(album_matches) > 1:
        exact_size = [c for c in album_matches if size is not None and c[1] == size]
        if len(exact_size) == 1:
            return result(exact_size[0], "filename+album+size")
        return None, "ambiguous", "multiple CSV rows share this filename and album; size did not uniquely identify one"

    # No album match: a unique exact size can still identify the row.
    exact_size = [c for c in candidates if size is not None and c[1] == size]
    if len(exact_size) == 1:
        return result(exact_size[0], "filename+size", "no CSV album matched the media album" if album_key else "")
    if len(exact_size) > 1:
        return None, "ambiguous", "multiple CSV rows share this filename and size"
    return None, "ambiguous", "multiple CSV rows share this filename; album/size did not uniquely identify one"


def lookup_csv_date(
    csv_map: dict[str, list[tuple[Optional[datetime], Optional[int], str]]],
    name: str,
    size: Optional[int] = None,
    album: Optional[str] = None,
) -> Optional[datetime]:
    """Compatibility wrapper used by manifest/list generation."""
    return lookup_csv_match(csv_map, name, size, album)[0]


# ----- Stage 3: Extract -----

def extract_archives(config: Config, sevenzip: Optional[SevenZip], archives: list[Path]) -> list[Path]:
    """Safely extract selected ZIP members into run-owned staging folders."""
    staging_dirs = []
    album_filter = config.album_filter.strip().casefold() if config.album_filter else None
    total_members = 0
    for archive in archives:
        try:
            with zipfile.ZipFile(archive) as zf:
                total_members += sum(not member.is_dir() for member in zf.infolist())
        except (OSError, zipfile.BadZipFile):
            pass
    pb = Progress("Extracting archives", total_members)
    for idx, archive in enumerate(archives):
        tag = re.sub(r"[^A-Za-z0-9._-]+", "_", archive.stem)[:60]
        stage = config.target_dir / f"_stage_{tag}_{os.getpid()}_{idx}"
        stage.mkdir(parents=True, exist_ok=False)
        staging_dirs.append(stage)
        try:
            with zipfile.ZipFile(archive) as zf:
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    pb.step()
                    rel = safe_member_path(member.filename)
                    if rel is None:
                        msg(f"Skipping unsafe ZIP path: {archive.name} :: {member.filename}", "warning")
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
            msg(f"Extraction warning ({archive.name}): {exc}", "warning")
    pb.done()
    return staging_dirs


def cleanup_staging(config: Config, staging_dirs: list[Path]) -> None:
    root = config.target_dir.resolve()
    for stage in staging_dirs:
        try:
            resolved = stage.resolve()
            if resolved.parent == root and stage.name.startswith("_stage_"):
                shutil.rmtree(stage, ignore_errors=True)
        except OSError as exc:
            msg(f"Staging cleanup warning ({stage.name}): {exc}", "warning")


# ----- Stage 4: Discover Media & Hash -----

def discover_media(config: Config, scan_roots: list[Path]) -> tuple[list[MediaItem], int]:
    items, json_count = [], 0
    album_filter = config.album_filter.strip().casefold() if config.album_filter else None
    seen_paths = set()
    for root in scan_roots:
        for dp, dirs, files in walk(root):
            dirs[:] = [d for d in dirs if d.casefold() not in ("duplicates", "json", "gtmo_reports") and
                       (dp.resolve() != config.target_dir.resolve() or not d.casefold().startswith("_stage_"))]
            for filename in files:
                ext = Path(filename).suffix.casefold()
                fp = dp / filename
                if ext == ".json":
                    json_count += 1
                    continue
                if ext not in MEDIA_EXTS:
                    continue
                key = str(fp.resolve()).casefold()
                if key in seen_paths:
                    continue
                seen_paths.add(key)
                try:
                    size = fp.stat().st_size
                except OSError:
                    size = None
                try:
                    rel = fp.relative_to(config.target_dir).as_posix()
                except ValueError:
                    rel = filename
                album = detect_album(config.target_dir, fp)
                if album_filter and (album or "").strip().casefold() != album_filter:
                    continue
                items.append(MediaItem(path=fp, orig_path=fp, rel_path=rel, name=filename,
                                       stem=Path(filename).stem, ext=ext, album=album, size=size))
    items.sort(key=lambda item: str(item.orig_path).casefold())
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
    pb = Progress("Hashing same-size files", len(candidates))
    results = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(digest, item.path): item for item in candidates}
        for future in as_completed(futures):
            results.append((futures[future], future.result()))
            pb.step()
    pb.done()
    results.sort(key=lambda pair: str(pair[0].path).casefold())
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
                dirs[:] = [d for d in dirs if d.casefold() not in ("json", "duplicates", "gtmo_reports") and
                           (dp.resolve() != target_dir.resolve() or not d.casefold().startswith("_stage_"))]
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


@dataclass
class RepairPlan:
    """Reusable preview state for repairing dates without rerunning Takeout processing."""
    items: list[MediaItem]
    metadata_records: list[MetadataRecord]
    csv_map: dict
    json_index: JSONIndex
    embedded_dates: dict[str, datetime]
    metadata_files: list[Path]
    archives: list[Path]
    media_signatures: dict[str, tuple[int, int]]
    metadata_signatures: dict[str, tuple[int, int]]
    json_signatures: dict[str, tuple[int, int]]
    archive_signatures: dict[str, tuple[int, int]]
    metadata_csv_duplicate_copies: int = 0
    metadata_csv_in_archives: int = 0
    json_count: int = 0
    dated_csv_rows: int = 0


# ----- Stage 6: Flatten -----

def flatten_items(config: Config, items: list[MediaItem], dup_mode: int) -> tuple[int, int, int, int]:
    """Move nested media into album folders at target root with duplicate handling.

    Returns (kept, dups_dir, dups_del, renamed).
    """
    kept = dups_dir = dups_del = renamed = 0
    nested = [it for it in items if str(it.path.parent.resolve()).lower() != str(config.target_dir.resolve()).lower()]
    pb = Progress("Flattening nested media", len(nested))
    for it in nested:
        pb.step()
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
                    it.path = None
                    continue
                except Exception:
                    it.flattened_ok = False
                    it.error_code = ERR_FLATTEN
                    continue
        # Already in its final album folder: do not move it onto itself or
        # manufacture a needless _1 collision name.
        if it.path and it.path.exists() and it.path.parent.resolve() == dest_folder.resolve():
            kept += 1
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
        if dp_norm == str(config.target_dir.resolve()).lower() or dp.name.casefold() in ("json", "gtmo_reports"):
            continue
        if any(dp_norm.startswith(str(s.resolve()).lower()) for s in config.target_dir.glob("_stage_*")):
            continue
        try:
            if not any(dp.iterdir()):
                dp.rmdir()
        except OSError:
            pass
    pb.done()
    return kept, dups_dir, dups_del, renamed


# ----- Stage 7: Date Resolution -----

def resolve_dates(
    items: list[MediaItem],
    csv_map: dict,
    json_index: JSONIndex,
    embedded_dates: dict[str, datetime],
) -> tuple[int, int, int, int, int]:
    """Resolve dates in priority order: metadata.csv → filename → JSON → embedded tags."""
    from_csv = from_fn = from_json = from_exif = unresolved = 0
    need_json = []

    pb = Progress("Checking metadata.csv + names", len(items))
    for it in items:
        pb.step()
        dt_csv, match_kind, match_warning = lookup_csv_match(csv_map, it.name, it.size, it.album)
        it.csv_match, it.csv_warning = match_kind, match_warning
        if dt_csv:
            it.capture_dt, it.date_source = dt_csv, DateSource.CSV
            from_csv += 1
        elif dt := extract_filename_date(it.name):
            it.capture_dt, it.date_source = dt, DateSource.FILENAME
            from_fn += 1
        else:
            need_json.append(it)
    pb.done()

    pb = Progress("Reading JSON timestamps", len(need_json))
    need_exif = []
    for it in need_json:
        pb.step()
        jp = json_index.find(it.path, it.album, it.orig_path)
        it.sidecar_path = jp
        if dt := (read_json_date(jp) if jp else None):
            it.capture_dt, it.date_source = dt, DateSource.JSON
            from_json += 1
        else:
            need_exif.append(it)
    pb.done()

    pb = Progress("Using embedded capture dates", len(need_exif))
    for it in need_exif:
        pb.step()
        dt = embedded_dates.get(it.norm_path)
        if dt:
            it.capture_dt, it.date_source = dt, DateSource.EXIF
            from_exif += 1
        else:
            unresolved += 1
            if it.error_code == 0:
                it.error_code = ERR_NO_DATE
    pb.done()
    return from_csv, from_fn, from_json, from_exif, unresolved


# ----- Stage 8: Stamp & Sync -----

def write_metadata(
    items: list[MediaItem],
    exiftool: ExifTool,
    write_video: bool,
    embedded_dates: dict[str, datetime],
) -> tuple[set[str], int, int]:
    """Write only changed metadata; reuse the date scan performed by resolve_dates."""
    candidates = [it for it in items if it.capture_dt and
                  (it.media_type == MediaType.PHOTO or (it.media_type == MediaType.VIDEO and write_video))]
    pending_photos, pending_videos = [], []
    unchanged = 0
    pb = Progress("Checking existing dates", len(candidates))
    for item in candidates:
        existing = embedded_dates.get(item.norm_path)
        if existing and abs((existing - item.capture_dt).total_seconds()) <= 2.0:
            unchanged += 1
            pb.step()
            continue
        pair = (item.path, item.capture_dt)
        (pending_videos if item.media_type == MediaType.VIDEO else pending_photos).append(pair)
    pb.done()

    total_pending = len(pending_photos) + len(pending_videos)
    pb = Progress("Writing embedded metadata", total_pending)
    failed = exiftool.write_dates(pending_photos, is_video=False, on_progress=pb.step)
    failed.update(exiftool.write_dates(pending_videos, is_video=True, on_progress=pb.step))
    pb.done()
    return failed, total_pending - len(failed), unchanged


def sync_and_cleanup(resolved: list[MediaItem], failed_paths: set[str], json_index: JSONIndex,
                     target_dir: Path, move_json: bool = True) -> tuple[int, int]:
    """Sync OS dates; archive matching JSON sidecars only after successful sync."""
    synced = moved = 0
    json_dir = target_dir / "json"
    pb = Progress("Syncing OS dates and JSONs", len(resolved))
    for item in resolved:
        pb.step()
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
            item.sidecar_path = sidecar
            if sidecar and sidecar.exists():
                try:
                    json_dir.mkdir(parents=True, exist_ok=True)
                    dest = unique_dest(json_dir, sidecar.name)
                    shutil.move(str(sidecar), str(dest))
                    item.sidecar_archived = True
                    moved += 1
                except OSError as exc:
                    msg(f"JSON move warning ({sidecar.name}): {exc}", "warning")
    pb.done()
    return synced, moved


# ----- Stage 9: List.csv -----

def build_list_rows(manifest_rows: list[ManifestEntry], csv_map: dict, album_filter: Optional[str] = None) -> list[ListRow]:
    """Build list.csv rows from manifest + CSV index, floating attention items first."""
    norm_filter = album_filter.strip().lower() if album_filter else None
    media = [r for r in manifest_rows if not r.is_json and (r.ext or "").lower() in MEDIA_EXTS]
    if norm_filter:
        media = [r for r in media if (r.album or "").strip().lower() == norm_filter]
    rows = []
    pb = Progress("Building work list", len(media))
    for idx, m in enumerate(media, 1):
        pb.step()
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
    pb.done()
    rows.sort(key=lambda r: (0 if r.needs_attention else 1, r.item_id))
    return rows


def write_list_csv(config: Config, rows: list[ListRow]) -> None:
    config.report_dir.mkdir(parents=True, exist_ok=True)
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
            elif it.is_duplicate and config.duplicate_mode == DuplicateMode.DUPLICATES_FOLDER:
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
        f"ts={datetime.now().strftime('%Y-%m-%dT%H:%M:%S')} | app={APP} {VER} | mode={label} | "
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
    is_preview = label.startswith("DRY")
    say(f"\n{INDENT}{C}{B}Summary ({label}):{R}")
    if is_preview:
        say(f"{INDENT}{D}Preflight lists ZIP contents without extracting them; metadata.csv files inside ZIPs are read during LIVE.{R}")
        pbul([
            ("Target folder", str(config.target_dir)),
            ("Takeout ZIP archives", f"{stats.zips:,}"),
            ("Media entries in ZIPs/folders", f"{stats.source_media:,}"),
            ("metadata.csv files found outside ZIPs", f"{stats.metadata_csv_files:,}"),
            ("metadata.csv files inside ZIPs", f"{stats.metadata_csv_in_archives:,}"),
            ("metadata.csv media rows read now", f"{stats.metadata_rows:,}"),
            ("Dates identified from metadata.csv", f"{stats.from_csv:,}"),
            ("Dates identified from filenames", f"{stats.from_fn:,}"),
            ("Further date checks during LIVE", f"{stats.unresolved:,}"),
            ("Reports folder", str(config.report_dir)),
        ])
        return

    pct = (stats.csv_correct / stats.csv_expected_dated * 100) if stats.csv_expected_dated else 0.0
    inventory_pct = (stats.csv_inventory_correct / stats.csv_inventory_expected * 100) if stats.csv_inventory_expected else 0.0
    say(f"{INDENT}{G}{B}GOOGLE PHOTOS DATE SUCCESS{R} {D}(metadata.csv benchmark){R}")
    pbul([
        ("Media inventory accounted for", f"{stats.csv_inventory_correct:,} / {stats.csv_inventory_expected:,} ({inventory_pct:.2f}%)"),
        ("Unaccounted inventory items", f"{stats.csv_inventory_discrepancy:,}"),
        ("Expected files with valid CSV dates", f"{stats.csv_expected_dated:,}"),
        ("Successfully output with correct dates", f"{stats.csv_correct:,}"),
        ("DISCREPANCY", f"{stats.csv_discrepancy:,} files"),
        ("Date success rate", f"{pct:.2f}%"),
        ("Rows without CSV dates (excluded)", f"{stats.csv_without_reference_date:,}"),
    ])
    say(f"\n{INDENT}{C}{B}DISCREPANCY DETAILS{R}")
    pbul([
        ("Exact duplicate CSV inventories ignored", f"{stats.metadata_csv_duplicate_copies:,}"),
        ("Media inventory accounted for", f"{stats.csv_inventory_correct:,} / {stats.csv_inventory_expected:,} ({inventory_pct:.2f}%)"),
        ("Rows matched to output", f"{stats.csv_matched:,}"),
        ("Expected dated rows missing from output", f"{stats.csv_missing_dated:,}"),
        ("Expected dated rows with ambiguous matches", f"{stats.csv_ambiguous_dated:,}"),
        ("Other expected-date failures", f"{stats.csv_other_dated_failure:,}"),
        ("All output media files", f"{stats.output_media:,}"),
        ("All files with dates successfully synced", f"{stats.dated_output:,}"),
    ])
    say(f"\n{INDENT}{D}Date sources: metadata.csv {stats.from_csv:,} | filename {stats.from_fn:,} | "
        f"JSON {stats.from_json:,} | embedded tags {stats.from_exif:,}{R}")
    pbul([
        ("Embedded metadata written", f"{stats.metadata_written:,}"),
        ("Already-correct dates left untouched", f"{stats.metadata_unchanged:,}"),
        ("JSON sidecars moved", f"{stats.cleaned_jsons:,}"),
        ("Skip log", str(config.log_path) if config.log_mode != "none" else "disabled"),
        ("Reports and accounting CSV", str(config.report_dir)),
    ])


# ═══════════════════════════════════════════════════════════════════════════
# ORCHESTRATION
# ═══════════════════════════════════════════════════════════════════════════

def archive_signatures(archives: list[Path]) -> dict[str, tuple[int, int]]:
    """Capture archive size and modification time so LIVE can reuse its exact preview."""
    result = {}
    for archive in archives:
        stat = archive.stat()
        result[str(archive.resolve()).casefold()] = (stat.st_size, stat.st_mtime_ns)
    return result


def validate_run_plan(plan: RunPlan) -> None:
    """Refuse LIVE if the source ZIPs changed after the dry preview."""
    current = archive_signatures(plan.archives)
    if current != plan.archive_signatures:
        raise RuntimeError("A Takeout ZIP changed after the preview. Run a new dry preview before LIVE.")


def _path_signatures(paths: list[Path]) -> dict[str, tuple[int, int]]:
    signatures = {}
    for path in paths:
        st = path.stat()
        signatures[str(path.resolve()).casefold()] = (st.st_size, st.st_mtime_ns)
    return signatures


def build_repair_plan(config: Config, exiftool: ExifTool) -> RepairPlan:
    """Inspect only media already in the target folder; never extract or flatten."""
    msg("Reading metadata.csv from folders and ZIPs", "stage")
    records, metadata_files = load_metadata_records(config)
    archives = discover_archives(config.target_dir)
    archived_records, archive_csv_count = load_archived_metadata_records(archives)
    records.extend(archived_records)
    records, duplicate_csv_copies = deduplicate_identical_metadata_inventories(records)
    csv_map, dated_rows = index_metadata_records(records)

    msg("Discovering remaining media and JSON sidecars", "stage")
    items, json_count = discover_media(config, [config.target_dir])
    if not items:
        raise RuntimeError("No existing media files were found in the selected target folder.")

    json_index = JSONIndex(config.target_dir, [config.target_dir])
    msg("Reading existing embedded dates", "stage")
    read_pb = Progress("Reading embedded dates", len(items))
    embedded_dates = exiftool.read_dates(
        [item.path for item in items if item.path],
        on_progress=lambda count: read_pb.step(count),
    )
    read_pb.done()

    msg("Resolving dates: metadata.csv → filename → JSON → embedded tags", "stage")
    resolve_dates(items, csv_map, json_index, embedded_dates)

    return RepairPlan(
        items=items,
        metadata_records=records,
        csv_map=csv_map,
        json_index=json_index,
        embedded_dates=embedded_dates,
        metadata_files=metadata_files,
        archives=archives,
        media_signatures=_path_signatures([item.path for item in items if item.path]),
        metadata_signatures=_path_signatures(metadata_files),
        json_signatures=_path_signatures([path for paths in json_index.by_dir.values() for path in paths]),
        archive_signatures=archive_signatures(archives),
        metadata_csv_duplicate_copies=duplicate_csv_copies,
        metadata_csv_in_archives=archive_csv_count,
        json_count=json_count,
        dated_csv_rows=dated_rows,
    )


def validate_repair_plan(config: Config, plan: RepairPlan) -> None:
    """Ensure media, metadata.csv files, and ZIP sources have not changed since preview."""
    current_media, _ = discover_media(config, [config.target_dir])
    current_media_signatures = _path_signatures([item.path for item in current_media if item.path])
    if current_media_signatures != plan.media_signatures:
        raise RuntimeError("The media files changed after the repair preview. Run a new preview before LIVE.")
    if _path_signatures(plan.metadata_files) != plan.metadata_signatures:
        raise RuntimeError("A metadata.csv file changed after the repair preview. Run a new preview before LIVE.")
    json_paths = [path for paths in plan.json_index.by_dir.values() for path in paths]
    if _path_signatures(json_paths) != plan.json_signatures:
        raise RuntimeError("A JSON sidecar changed after the repair preview. Run a new preview before LIVE.")
    if archive_signatures(plan.archives) != plan.archive_signatures:
        raise RuntimeError("A Takeout ZIP changed after the repair preview. Run a new preview before LIVE.")


def _repair_preview_status(item: MediaItem, embedded_dates: dict[str, datetime], write_video: bool) -> str:
    if not item.capture_dt:
        return "unresolved"
    if item.media_type == MediaType.VIDEO and not write_video:
        return "filesystem_only_video_metadata_disabled"
    existing = embedded_dates.get(item.norm_path)
    if existing and abs((existing - item.capture_dt).total_seconds()) <= 2.0:
        return "already_correct"
    return "ready_to_write"


def write_repair_report(config: Config, plan: RepairPlan, mode: str,
                        failed_paths: Optional[set[str]] = None,
                        metadata_written: int = 0, metadata_unchanged: int = 0,
                        synced: int = 0, json_moved: int = 0) -> tuple[Path, Path]:
    """Write a focused, row-by-row report for the remaining files only."""
    config.report_dir.mkdir(parents=True, exist_ok=True)
    failed_paths = failed_paths or set()
    report_path = config.report_dir / "date_repair_report.csv"
    fields = ["filename", "album", "size_bytes", "file_path", "resolved_date", "date_source",
              "metadata_csv_match", "csv_warning", "embedded_date_before", "embedded_metadata_action",
              "filesystem_timestamp_status", "json_sidecar", "json_archived", "error_code"]
    counts = Counter()
    with report_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for item in plan.items:
            key = str(item.path.resolve()).casefold() if item.path else ""
            existing = plan.embedded_dates.get(item.norm_path)
            if mode == "PREVIEW":
                action = _repair_preview_status(item, plan.embedded_dates, config.write_video_metadata)
                fs_status = "not_run"
            elif not item.capture_dt:
                action, fs_status = "no_date_found", "not_run"
            elif key in failed_paths:
                action, fs_status = "write_or_verification_failed", "not_synced"
            elif item.media_type == MediaType.VIDEO and not config.write_video_metadata:
                action = "embedded_video_metadata_not_requested"
                fs_status = "synced" if item.synced_ok else "sync_failed"
            elif existing and abs((existing - item.capture_dt).total_seconds()) <= 2.0:
                action = "already_correct"
                fs_status = "synced" if item.synced_ok else "sync_failed"
            elif not item.synced_ok:
                action, fs_status = "sync_failed", "failed"
            else:
                action = "written"
                fs_status = "synced"
            counts[action] += 1
            writer.writerow({
                "filename": item.name,
                "album": item.album or "",
                "size_bytes": "" if item.size is None else item.size,
                "file_path": str(item.path or item.orig_path),
                "resolved_date": item.capture_dt.isoformat(sep=" ") if item.capture_dt else "",
                "date_source": item.date_source or "",
                "metadata_csv_match": item.csv_match,
                "csv_warning": item.csv_warning,
                "embedded_date_before": existing.isoformat(sep=" ") if existing else "",
                "embedded_metadata_action": action,
                "filesystem_timestamp_status": fs_status,
                "json_sidecar": str(item.sidecar_path) if item.sidecar_path else "",
                "json_archived": "yes" if item.sidecar_archived else "no",
                "error_code": item.error_code,
            })

    summary_path = config.report_dir / "date_repair_summary.txt"
    resolved = sum(1 for item in plan.items if item.capture_dt)
    unresolved = len(plan.items) - resolved
    lines = [
        f"{APP} {VER} — Date Repair {mode}",
        f"Completed: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Target: {config.target_dir}",
        f"Media files scanned: {len(plan.items):,}",
        f"metadata.csv rows read: {len(plan.metadata_records):,}",
        f"Dated metadata.csv rows: {plan.dated_csv_rows:,}",
        f"Exact duplicate metadata.csv inventories ignored: {plan.metadata_csv_duplicate_copies:,}",
        f"metadata.csv files inside ZIPs read without extraction: {plan.metadata_csv_in_archives:,}",
        "",
        f"Dates resolved: {resolved:,}",
        f"Dates unresolved: {unresolved:,}",
        f"Resolved from metadata.csv: {sum(1 for i in plan.items if i.date_source == DateSource.CSV):,}",
        f"Resolved from filename: {sum(1 for i in plan.items if i.date_source == DateSource.FILENAME):,}",
        f"Resolved from JSON: {sum(1 for i in plan.items if i.date_source == DateSource.JSON):,}",
        f"Resolved from embedded metadata: {sum(1 for i in plan.items if i.date_source == DateSource.EXIF):,}",
        "",
        f"Embedded metadata successfully written: {metadata_written:,}",
        f"Embedded metadata already correct: {metadata_unchanged:,}",
        f"Filesystem timestamps synchronized: {synced:,}",
        f"JSON sidecars archived: {json_moved:,}",
        f"Still unresolved after repair: {counts.get('no_date_found', unresolved):,}",
        f"Write/verification failures: {counts.get('write_or_verification_failed', 0):,}",
        f"Filesystem sync failures: {counts.get('sync_failed', 0):,}",
        "",
        f"Row-by-row report: {report_path}",
    ]
    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path, summary_path


def print_repair_summary(config: Config, plan: RepairPlan, mode: str,
                         metadata_written: int = 0, metadata_unchanged: int = 0,
                         synced: int = 0, json_moved: int = 0) -> None:
    unresolved = sum(1 for item in plan.items if not item.capture_dt)
    source_counts = [
        ("Dates found in metadata.csv", sum(1 for i in plan.items if i.date_source == DateSource.CSV)),
        ("Dates found in filenames", sum(1 for i in plan.items if i.date_source == DateSource.FILENAME)),
        ("Dates found in JSON sidecars", sum(1 for i in plan.items if i.date_source == DateSource.JSON)),
        ("Dates found in embedded metadata", sum(1 for i in plan.items if i.date_source == DateSource.EXIF)),
    ]
    say(f"\n{INDENT}{C}{B}Date repair summary ({mode}):{R}")
    pbul([
        ("Remaining media files scanned", f"{len(plan.items):,}"),
        *[(label, f"{count:,}") for label, count in source_counts],
        ("CSV matches with secondary-field warnings", f"{sum(1 for i in plan.items if i.csv_warning):,}"),
        ("Ambiguous CSV filename matches", f"{sum(1 for i in plan.items if i.csv_match == 'ambiguous'):,}"),
        ("Files still without a date", f"{unresolved:,}"),
    ])
    if mode == "DRY PREVIEW":
        ready = sum(1 for item in plan.items
                    if _repair_preview_status(item, plan.embedded_dates, config.write_video_metadata) == "ready_to_write")
        unchanged = sum(1 for item in plan.items
                        if _repair_preview_status(item, plan.embedded_dates, config.write_video_metadata) == "already_correct")
        video_os_only = sum(1 for item in plan.items
                            if _repair_preview_status(item, plan.embedded_dates, config.write_video_metadata) == "filesystem_only_video_metadata_disabled")
        pbul([
            ("Ready for embedded metadata writing", f"{ready:,}"),
            ("Embedded dates already correct", f"{unchanged:,}"),
            ("Videos with embedded writing disabled", f"{video_os_only:,}"),
        ])
    else:
        pbul([
            ("Embedded metadata written and verified", f"{metadata_written:,}"),
            ("Already-correct metadata left untouched", f"{metadata_unchanged:,}"),
            ("Filesystem timestamps synchronized", f"{synced:,}"),
            ("JSON sidecars moved into ./json", f"{json_moved:,}"),
            ("Files requiring attention", f"{sum(1 for item in plan.items if item.error_code != 0):,}"),
        ])
    pbul([("Repair reports", str(config.report_dir))])


def run_date_repair(config: Config, exiftool: ExifTool, is_dry: bool,
                    plan: Optional[RepairPlan] = None) -> RepairPlan:
    """Dry preview or targeted date repair; deliberately skips full Takeout stages."""
    label = "DRY PREVIEW" if is_dry else "LIVE"
    if DASHBOARD:
        DASHBOARD.message(f"DATE REPAIR {label} — {config.target_dir}", "stage")
    else:
        say(f"\n{INDENT}{C}{B}DATE REPAIR {label}{R} {D}— {config.target_dir}{R}")

    if is_dry:
        plan = build_repair_plan(config, exiftool)
        write_repair_report(config, plan, "PREVIEW")
        msg("Repair preview ready; no media files have been changed", "success")
        return plan

    if plan is None:
        raise RuntimeError("LIVE date repair requires a completed dry-preview plan.")
    validate_repair_plan(config, plan)
    resolved = [item for item in plan.items if item.capture_dt]
    msg("Applying resolved dates to remaining files", "stage")
    failed_paths, metadata_written, metadata_unchanged = write_metadata(
        resolved, exiftool, config.write_video_metadata, plan.embedded_dates
    )

    # Verify newly written dates with a fresh, batched ExifTool read before
    # marking the repair successful or archiving its JSON sidecar.
    to_verify = [item for item in resolved
                 if item.media_type == MediaType.PHOTO or
                 (item.media_type == MediaType.VIDEO and config.write_video_metadata)]
    already_correct = {item.norm_path for item in to_verify
                       if (existing := plan.embedded_dates.get(item.norm_path)) and
                       abs((existing - item.capture_dt).total_seconds()) <= 2.0}
    written_items = [item for item in to_verify if item.norm_path not in already_correct
                     and str(item.path.resolve()).casefold() not in failed_paths]
    if written_items:
        msg("Verifying written embedded dates", "stage")
        verify_pb = Progress("Verifying embedded dates", len(written_items))
        verified_dates = exiftool.read_dates(
            [item.path for item in written_items if item.path],
            on_progress=lambda count: verify_pb.step(count),
        )
        verify_pb.done()
        for item in written_items:
            actual = verified_dates.get(item.norm_path)
            if not actual or abs((actual - item.capture_dt).total_seconds()) > 2.0:
                failed_paths.add(str(item.path.resolve()).casefold())
    metadata_written = sum(
        1 for item in written_items
        if str(item.path.resolve()).casefold() not in failed_paths
    )

    msg("Synchronizing filesystem dates and archiving matching JSON sidecars", "stage")
    synced, json_moved = sync_and_cleanup(
        resolved, failed_paths, plan.json_index, config.target_dir, config.move_json
    )
    for item in resolved:
        if str(item.path.resolve()).casefold() in failed_paths:
            item.synced_ok = False
            item.error_code = item.error_code or ERR_SYNC

    stats = RunStats()
    stats.skipped = sum(1 for item in plan.items if item.error_code != 0)
    write_repair_report(config, plan, "LIVE", failed_paths, metadata_written,
                        metadata_unchanged, synced, json_moved)
    write_log(config, stats, plan.items, "DATE REPAIR")
    print_repair_summary(config, plan, "LIVE", metadata_written,
                         metadata_unchanged, synced, json_moved)
    msg(f"Date repair report: {config.report_dir / 'date_repair_summary.txt'}", "success")
    return plan


def run_repair_with_ui(config: Config, exiftool: ExifTool, is_dry: bool,
                       plan: Optional[RepairPlan] = None) -> RepairPlan:
    """Use the same optional Rich dashboard for the targeted repair workflow."""
    global DASHBOARD
    if PLAIN_MODE:
        return run_date_repair(config, exiftool, is_dry, plan)
    ui = LiveDashboard()
    with ui:
        if ui.rich_ok:
            DASHBOARD = ui
        else:
            msg("Rich is not installed or this is not an interactive terminal; using plain progress. Install with: pip install rich", "warning")
        try:
            return run_date_repair(config, exiftool, is_dry, plan)
        finally:
            DASHBOARD = None


def is_final_output_file(item: MediaItem, target_dir: Path) -> bool:
    """True only for a media file that survived flattening outside temporary/report areas."""
    if not item.path or not item.path.is_file() or not item.flattened_ok:
        return False
    try:
        rel = item.path.resolve().relative_to(target_dir.resolve())
    except ValueError:
        return False
    if not rel.parts or rel.parts[0].casefold() in ("json", "gtmo_reports") or rel.parts[0].casefold().startswith("_stage_"):
        return False
    return True


def account_metadata_rows(records: list[MetadataRecord], items: list[MediaItem], target_dir: Path) -> list[MetadataAccount]:
    """Match each metadata.csv media row to at most one discovered output candidate."""
    norm_album = lambda value: re.sub(r"\s*\(\d+\)\s*$", "", (value or "")).strip().casefold()
    ordered = sorted(items, key=lambda item: str(item.orig_path).casefold())
    available = {idx for idx, _ in enumerate(ordered)}
    exact, album_name, name_size, by_name = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for idx, item in enumerate(ordered):
        name = item.name.casefold()
        album = norm_album(item.album or "")
        exact[(name, album, item.size)].append(idx)
        album_name[(name, album)].append(idx)
        name_size[(name, item.size)].append(idx)
        by_name[name].append(idx)

    accounts = []
    record_name_counts = Counter(record.name.casefold() for record in records)
    for record in records:
        name = record.name.casefold()
        album = norm_album(record.album)
        candidates = []
        kind = ""
        # Keep inventory accounting consistent with date resolution: when the
        # filename occurs once in both inventories, secondary discrepancies
        # must not turn that uniquely identifiable file into a missing row.
        if record_name_counts[name] == 1:
            unique_name = [i for i in by_name.get(name, []) if i in available]
            if len(unique_name) == 1:
                candidates = unique_name
                kind = "unique filename"
        if not candidates and record.size is not None and album:
            candidates = [i for i in exact.get((name, album, record.size), []) if i in available]
            if candidates:
                kind = "exact name+album+size"
        if not candidates and album:
            candidates = [i for i in album_name.get((name, album), [])
                          if i in available and (record.size is None or ordered[i].size is None)]
            if len(candidates) == 1:
                kind = "name+album"
            elif candidates:
                candidates = []
        if not candidates and record.size is not None:
            candidates = [i for i in name_size.get((name, record.size), []) if i in available
                          and (not album or not norm_album(ordered[i].album or "") or norm_album(ordered[i].album or "") == album)]
            if len(candidates) == 1:
                kind = "name+size"
            elif candidates:
                candidates = []
        if not candidates and record.size is None and not album:
            candidates = [i for i in by_name.get(name, []) if i in available]
            if len(candidates) == 1:
                kind = "unique filename"
            elif candidates:
                candidates = []
        if candidates:
            chosen = candidates[0]
            available.remove(chosen)
            item = ordered[chosen]
            present = is_final_output_file(item, target_dir)
            status = "present" if present else ("duplicate_removed" if item.path is None else "missing_after_processing")
            accounts.append(MetadataAccount(record, item, kind, status))
            continue

        # Distinguish an ambiguous same-name collision from a genuinely absent row.
        remaining = [i for i in by_name.get(name, []) if i in available]
        status = "ambiguous" if remaining else "missing_from_output"
        accounts.append(MetadataAccount(record, None, "", status))
    return accounts


def write_metadata_accounting(config: Config, records: list[MetadataRecord], items: list[MediaItem],
                               stats: RunStats) -> Path:
    """Compare final output against every dated media row in metadata.csv."""
    config.report_dir.mkdir(parents=True, exist_ok=True)
    accounts = account_metadata_rows(records, items, config.target_dir)
    output_items = [it for it in items if is_final_output_file(it, config.target_dir)]
    dated_items = [it for it in output_items if it.capture_dt and it.synced_ok]
    stats.output_media = len(output_items)
    stats.dated_output = len(dated_items)
    stats.date_apply_failed = sum(1 for it in output_items if it.capture_dt and not it.synced_ok) + sum(
        1 for it in output_items if not it.capture_dt
    )
    stats.metadata_rows = len(records)
    stats.csv_inventory_expected = len(accounts)
    stats.csv_matched = sum(1 for row in accounts if row.status == "present")
    stats.csv_inventory_correct = stats.csv_matched
    stats.csv_inventory_discrepancy = stats.csv_inventory_expected - stats.csv_inventory_correct
    stats.csv_missing = sum(1 for row in accounts if row.status in ("missing_from_output", "missing_after_processing", "duplicate_removed"))
    stats.csv_ambiguous = sum(1 for row in accounts if row.status == "ambiguous")

    # Only rows with a valid metadata.csv capture date belong in the expected
    # denominator. A row counts as correct only when its output exists, the
    # resolved date agrees with the CSV date (within the same 2-second
    # tolerance used by the embedded-metadata comparison), and syncing/writing
    # completed successfully.
    stats.csv_expected_dated = sum(1 for row in accounts if row.record.taken_dt is not None)
    stats.csv_without_reference_date = len(accounts) - stats.csv_expected_dated

    def correct(row: MetadataAccount) -> bool:
        item, expected = row.item, row.record.taken_dt
        if row.status != "present" or not item or not expected or not item.capture_dt or not item.synced_ok:
            return False
        if not is_final_output_file(item, config.target_dir):
            return False
        return abs((item.capture_dt - expected).total_seconds()) <= 2.0

    stats.csv_correct = sum(1 for row in accounts if correct(row))
    stats.csv_dated = stats.csv_correct
    stats.csv_missing_dated = sum(1 for row in accounts if row.record.taken_dt and row.status in
                                  ("missing_from_output", "missing_after_processing", "duplicate_removed"))
    stats.csv_ambiguous_dated = sum(1 for row in accounts if row.record.taken_dt and row.status == "ambiguous")
    stats.csv_discrepancy = stats.csv_expected_dated - stats.csv_correct
    stats.csv_other_dated_failure = max(0, stats.csv_discrepancy - stats.csv_missing_dated - stats.csv_ambiguous_dated)

    report_path = config.report_dir / "metadata_accounting.csv"
    with report_path.open("w", encoding="utf-8-sig", newline="") as stream:
        fields = ["metadata_file", "csv_row", "filename", "album", "size_bytes",
                  "expected_metadata_date", "output_capture_date", "date_matches_csv",
                  "accounting_status", "match_method", "output_path", "date_source", "date_applied"]
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row in accounts:
            item = row.item
            output_path = str(item.path) if item and is_final_output_file(item, config.target_dir) else ""
            is_correct = correct(row)
            expected = row.record.taken_dt
            actual = item.capture_dt if item else None
            if expected is None:
                result = "no_reference_date"
            elif is_correct:
                result = "correct"
            elif row.status != "present":
                result = row.status
            elif not item or not item.capture_dt:
                result = "date_not_resolved"
            elif abs((item.capture_dt - expected).total_seconds()) > 2.0:
                result = "date_mismatch"
            else:
                result = "date_not_successfully_applied"
            writer.writerow({
                "metadata_file": row.record.source_file,
                "csv_row": row.record.row_number,
                "filename": row.record.name,
                "album": row.record.album,
                "size_bytes": "" if row.record.size is None else row.record.size,
                "expected_metadata_date": expected.isoformat(sep=" ") if expected else "",
                "output_capture_date": actual.isoformat(sep=" ") if actual else "",
                "date_matches_csv": "yes" if is_correct else "no" if expected else "n/a",
                "accounting_status": result,
                "match_method": row.match_kind,
                "output_path": output_path,
                "date_source": item.date_source if item else "",
                "date_applied": "yes" if is_correct else "no",
            })

    pct = (stats.csv_correct / stats.csv_expected_dated * 100) if stats.csv_expected_dated else 0.0
    inventory_pct = (stats.csv_inventory_correct / stats.csv_inventory_expected * 100) if stats.csv_inventory_expected else 0.0
    summary_path = config.report_dir / "run_summary.txt"
    lines = [
        f"{APP} {VER} — Final Output & Metadata Accounting",
        f"Completed: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Target: {config.target_dir}",
        "",
        "GOOGLE PHOTOS INVENTORY COVERAGE — every retained media row",
        f"Media inventory accounted for: {stats.csv_inventory_correct} / {stats.csv_inventory_expected} ({inventory_pct:.2f}%)",
        f"Unaccounted inventory items: {stats.csv_inventory_discrepancy}",
        "",
        "GOOGLE PHOTOS DATE SUCCESS — metadata.csv is the benchmark",
        f"Expected files with a valid date in metadata.csv: {stats.csv_expected_dated}",
        f"Successfully output with the matching date: {stats.csv_correct}",
        f"Discrepancy (expected minus successful): {stats.csv_discrepancy}",
        f"Date success rate: {pct:.2f}%",
        f"Rows without a valid reference date (excluded from benchmark): {stats.csv_without_reference_date}",
        "",
        "DISCREPANCY BREAKDOWN",
        f"Expected dated rows missing from output / removed as duplicates: {stats.csv_missing_dated}",
        f"Expected dated rows with ambiguous matches: {stats.csv_ambiguous_dated}",
        f"Other expected-date failures (not applied or date mismatch): {stats.csv_other_dated_failure}",
        "",
        "OUTPUT FILE CHECK",
        f"Media files present in output: {stats.output_media}",
        f"Files with a resolved date successfully synced: {stats.dated_output}",
        f"Files without an applied date: {stats.date_apply_failed}",
        f"Embedded metadata writes completed: {stats.metadata_written}",
        f"Already-correct embedded dates left untouched: {stats.metadata_unchanged}",
        "",
        "GPTK metadata.csv INVENTORY",
        f"Media rows in metadata.csv after exact-inventory deduplication: {stats.metadata_rows}",
        f"Media inventory accounted for: {stats.csv_inventory_correct} / {stats.csv_inventory_expected} ({inventory_pct:.2f}%)",
        f"Unaccounted inventory items: {stats.csv_inventory_discrepancy}",
        f"Exact duplicate metadata.csv inventory copies ignored: {stats.metadata_csv_duplicate_copies}",
        f"Rows matched to output files: {stats.csv_matched}",
        f"Rows missing from output: {stats.csv_missing}",
        f"Ambiguous filename/album/size matches: {stats.csv_ambiguous}",
        f"Rows with an explicit accounting status: {stats.csv_matched + stats.csv_missing + stats.csv_ambiguous} / {stats.metadata_rows}",
        "Exact duplicate whole-CSV inventories are counted once; partial overlaps and individual rows are never silently removed.",
        "Media inventory coverage counts every retained metadata.csv media row, including rows without a reference date.",
        "Rows without a CSV date are accounted for but excluded from the expected-date benchmark.",
        "A successful row means the final output exists, its resolved date matches metadata.csv within 2 seconds, and GTMO reports the date application/sync as successful.",
        f"Row-by-row report: {report_path}",
    ]
    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary_path


def discover_archives(target_dir: Path) -> list[Path]:
    """Find Takeout ZIP exports. Existing extracted folders are scanned separately."""
    return sorted(
        (p for p in target_dir.iterdir() if p.is_file() and p.suffix.lower() == ".zip"),
        key=lambda p: p.name.lower(),
    )


def run_pass(config: Config, stats: RunStats, is_dry: bool, plan: Optional[RunPlan] = None) -> Optional[RunPlan]:
    """Build one preview plan, then reuse it for LIVE without rebuilding the manifest."""
    label = "DRY PREVIEW" if is_dry else "LIVE"
    if DASHBOARD:
        DASHBOARD.message(f"{label} RUN — {config.target_dir}", "stage")
    else:
        say(f"\n{INDENT}{C}{B}{label} RUN{R} {D}— {config.target_dir}{R}")
    sevenzip = SevenZipImpl(config.sevenzip_path) if config.sevenzip_path else None

    if is_dry:
        archives = discover_archives(config.target_dir)
        msg("Reading metadata.csv from folders and ZIPs", "stage")
        records, metadata_files = load_metadata_records(config)
        archived_records, archive_csv_count = load_archived_metadata_records(archives)
        records.extend(archived_records)
        records, duplicate_csv_copies = deduplicate_identical_metadata_inventories(records)
        stats.metadata_csv_duplicate_copies = duplicate_csv_copies
        csv_map, csv_dated_rows = index_metadata_records(records)
        msg("Building Takeout inventory", "stage")
        summary, manifest_rows = build_manifest(config, sevenzip)
        write_manifest_files(config, summary, manifest_rows)
        list_rows = build_list_rows(manifest_rows, csv_map, album_filter=config.album_filter)
        write_list_csv(config, list_rows)
        stats.zips = len(archives)
        stats.source_media = sum(1 for row in manifest_rows if not row.is_json and row.ext.casefold() in MEDIA_EXTS)
        stats.jsons = sum(1 for row in manifest_rows if row.is_json)
        stats.metadata_csv_files = len(metadata_files)
        stats.metadata_csv_in_archives = archive_csv_count
        stats.metadata_rows = len(records)
        stats.from_csv = sum(1 for row in list_rows if row.date_source == "csv")
        stats.from_fn = sum(1 for row in list_rows if row.date_source == "fn")
        stats.unresolved = sum(1 for row in list_rows if not row.target_date)
        stats.needs_attn = sum(1 for row in list_rows if row.needs_attention)
        stats.skipped = 0
        msg(f"Preview ready: {len(list_rows):,} media entries; manifest will be reused for LIVE", "success")
        return RunPlan(summary, manifest_rows, archives, archive_signatures(archives), list_rows,
                       records, len(metadata_files), archive_csv_count)

    if plan is None:
        raise RuntimeError("LIVE requires a completed dry-preview plan; run the preview first.")
    validate_run_plan(plan)
    manifest_rows, archives = plan.manifest_entries, plan.archives
    stats.zips = len(archives)
    msg("Reusing dry-run manifest; no second manifest build", "success")

    msg("Extracting Takeout archives", "stage")
    staging_dirs = extract_archives(config, sevenzip, archives)

    records = plan.metadata_records
    csv_map, csv_dated_rows = index_metadata_records(records)
    stats.metadata_csv_files = plan.metadata_csv_files
    stats.metadata_csv_in_archives = plan.metadata_csv_in_archives
    stats.metadata_rows = len(records)
    if csv_dated_rows:
        msg(f"Reusing {csv_dated_rows:,} dated rows from metadata.csv; no second CSV scan", "success")
    elif not records:
        msg("No metadata.csv rows found; using filename, JSON and embedded-date fallbacks", "warning")
    list_rows = plan.list_rows

    msg("Discovering media and JSON sidecars", "stage")
    scan_roots = [config.target_dir] + staging_dirs
    items, json_count = discover_media(config, scan_roots)
    msg(f"Found {len(items):,} unique media files and {json_count:,} JSON sidecars", "success")
    stats.jsons = json_count
    root_path = str(config.target_dir.resolve()).casefold()
    stats.root_media = sum(1 for it in items if str(it.path.parent.resolve()).casefold() == root_path)
    stats.nested_media = len(items) - stats.root_media

    msg("Checking same-size files for duplicate content", "stage")
    hash_same_size(items, config.workers, config.hash_chunk_mb)

    msg("Flattening media into album folders", "stage")
    kept, dups_dir, dups_del, renamed = flatten_items(config, items, config.duplicate_mode)
    stats.kept, stats.dups_dir, stats.dups_del, stats.renamed = kept, dups_dir, dups_del, renamed

    json_index = JSONIndex(config.target_dir, scan_roots)
    exiftool = ExifToolImpl(config.exiftool_path, chunk_size=config.chunk_size) if config.exiftool_path else None
    active = [it for it in items if it.path and it.flattened_ok]
    embedded_dates = {}
    if exiftool and active:
        msg("Reading embedded dates in batches (single pass)", "stage")
        read_pb = Progress("Reading embedded dates", len(active))
        embedded_dates = exiftool.read_dates(
            [it.path for it in active], on_progress=lambda count: read_pb.step(count)
        )
        read_pb.done()

    msg("Resolving capture dates: metadata.csv → filename → JSON → embedded EXIF", "stage")
    stats.from_csv, stats.from_fn, stats.from_json, stats.from_exif, stats.unresolved = resolve_dates(
        active, csv_map, json_index, embedded_dates
    )

    resolved = [it for it in active if it.capture_dt is not None]
    if exiftool and resolved:
        msg("Applying only missing or different embedded metadata", "stage")
        failed_all, stats.metadata_written, stats.metadata_unchanged = write_metadata(
            resolved, exiftool, config.write_video_metadata, embedded_dates
        )
    else:
        failed_all = set()

    msg("Synchronizing filesystem dates and archiving applied JSON sidecars", "stage")
    stats.synced, stats.cleaned_jsons = sync_and_cleanup(
        resolved, failed_all, json_index, config.target_dir, config.move_json
    )

    msg("Updating final work list and metadata.csv accounting", "stage")
    update_list_csv(config, items, list_rows)
    stats.skipped = sum(1 for it in items if it.error_code != 0)
    summary_path = write_metadata_accounting(config, records, items, stats)
    write_log(config, stats, items, "LIVE")
    msg(f"Final accounting report: {summary_path}", "success")
    cleanup_staging(config, staging_dirs)
    return plan


def run_with_ui(config: Config, stats: RunStats, is_dry: bool,
                plan: Optional[RunPlan] = None) -> Optional[RunPlan]:
    """Run with Rich when available; --plain preserves the classic console."""
    global DASHBOARD
    if PLAIN_MODE:
        return run_pass(config, stats, is_dry, plan)
    ui = LiveDashboard()
    with ui:
        if ui.rich_ok:
            DASHBOARD = ui
        else:
            msg("Rich is not installed or this is not an interactive terminal; using plain progress. Install with: pip install rich", "warning")
        try:
            return run_pass(config, stats, is_dry, plan)
        finally:
            DASHBOARD = None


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
            raw = input(f"  {C}?{R} Target folder [{D}Enter = script folder: {shown_def}{R}]: ").strip()
        except KeyboardInterrupt:
            say("\nCancelled.")
            sys.exit(0)
        if not raw:
            return default_target.resolve()
        chosen = Path(raw).expanduser()
        if not chosen.is_absolute():
            chosen = default_target / chosen
        chosen = chosen.resolve()
        if chosen.is_dir():
            return chosen
        msg(f"Folder not found or not a directory: {chosen}", "warning")


def prompt_path(label: str, default_path: Optional[Path], tool_type: Optional[str] = None) -> Optional[Path]:
    """Prompt for an optional tool path; Enter accepts the detected default."""
    shown_def = str(default_path).replace(str(Path.home()), "$HOME") if default_path else "not found (optional)"
    try:
        raw = input(f"  {C}?{R} {label} [{D}{shown_def}{R}]: ").strip()
    except KeyboardInterrupt:
        say("\nCancelled.")
        sys.exit(0)
    chosen = Path(raw).expanduser().resolve() if raw else default_path
    if tool_type == "exiftool":
        if chosen and chosen.is_file():
            return chosen
        if chosen and chosen.is_dir():
            for fn in ("exiftool.exe", "exiftool"):
                if (chosen / fn).is_file():
                    return chosen / fn
        found = find_tool(["exiftool.exe", "exiftool"], "EXIFTOOL_PATH")
        if found:
            return found
        msg("ExifTool not found; embedded EXIF reading/writing will be unavailable.", "warning")
        return None
    if tool_type == "7z":
        if chosen and chosen.is_file():
            return chosen
        if chosen and chosen.is_dir():
            for fn in ("7z.exe", "7za.exe", "7z"):
                if (chosen / fn).is_file():
                    return chosen / fn
        found = find_tool(["7z.exe", "7za.exe", "7z"], "SEVENZIP_PATH")
        if found:
            return found
        msg("7-Zip not found; using the built-in Python ZIP reader.", "warning")
        return None
    return chosen


def prompt_int(label: str, default: int, choices: str) -> int:
    """Read a validated menu choice; Enter accepts the displayed default."""
    allowed = {int(x.strip()) for x in choices.split("/") if x.strip().isdigit()}
    while True:
        try:
            raw = input(f"  {C}?{R} {label} [{default}]: ").strip()
        except KeyboardInterrupt:
            say("\nCancelled.")
            sys.exit(0)
        if not raw:
            return default
        if raw.isdigit() and (not allowed or int(raw) in allowed):
            return int(raw)
        msg(f"Choose one of: {choices}", "warning")


def prompt_bool(label: str, default: bool = True) -> bool:
    """Read a yes/no answer, showing the default and validating input."""
    hint = "Y/n" if default else "y/N"
    while True:
        try:
            raw = input(f"  {C}?{R} {label} [{Y}{hint}{R}]: ").strip().lower()
        except KeyboardInterrupt:
            say("\nCancelled.")
            sys.exit(0)
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        msg("Please answer Y or N.", "warning")


def prompt_log(default_log: Path) -> tuple[str, Optional[Path]]:
    """Configure the skipped-file log."""
    shown = str(default_log).replace(str(Path.home()), "$HOME")
    try:
        raw = input(f"  {C}?{R} Log skipped files [(Y)All [default]; (N)No; (path)Custom] [{D}{shown}{R}]: ").strip()
    except KeyboardInterrupt:
        say("\nCancelled.")
        sys.exit(0)
    if raw.lower() in ("n", "no"):
        return "none", None
    if raw and raw.lower() not in ("y", "yes"):
        custom = Path(raw).expanduser()
        if not custom.is_absolute():
            custom = default_log.parent / custom
        return "custom", custom.resolve()
    return "all", default_log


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
    """Reconcile metadata.csv media rows against manifest — no extraction needed.
    
    Compares: for each CSV entry (filename + size + album), check if manifest
    contains a matching media file. Reports matched, missing (in CSV but not manifest),
    and extra (in manifest but not CSV).
    
    If album_filter is given, only entries for that album are checked.
    """
    say(f"\n  {C}{B}RECONCILE — verifying Takeout contains all GPTK album photos{R}")
    if album_filter:
        msg(f"Album filter: {album_filter}", "info")
    raw_filter = album_filter.strip().lower() if album_filter else None
    
    # Read metadata.csv first so uncommon media extensions are recognized by the manifest.
    records, metadata_files = load_metadata_records(config)
    archived_records, archive_csv_count = load_archived_metadata_records(discover_archives(config.target_dir))
    records.extend(archived_records)
    records, duplicate_csv_copies = deduplicate_identical_metadata_inventories(records)
    if duplicate_csv_copies:
        msg(f"Ignored {duplicate_csv_copies:,} exact duplicate metadata.csv inventory copy/copies", "info")
    csv_map, csv_rows = index_metadata_records(records)

    # Build manifest (reads ZIPs, no extraction)
    summary, manifest_entries = build_manifest(config, sevenzip)
    write_manifest_files(config, summary, manifest_entries)
    if not records:
        msg("No metadata.csv media rows found; nothing to reconcile.", "warning")
        return
    
    # Build lookup: manifest media files by (album, name, size)
    manifest_media = {}
    for e in manifest_entries:
        if not e.is_json and e.ext.lower() in MEDIA_EXTS:
            alb_key = _norm_album(e.album or "")
            if raw_filter and (e.album or "").strip().lower() != raw_filter:
                continue
            key = (alb_key, e.name.lower(), e.size)
            manifest_media.setdefault(key, []).append(e)

    # Reconcile
    matched = []
    missing = []  # in CSV but not in manifest

    for record in records:
        name_lower, sz, album, dt = record.name.casefold(), record.size, record.album, record.taken_dt
        if raw_filter and album.strip().casefold() != raw_filter:
            continue
        alb_key = _norm_album(album or "")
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
    say(f"\n  {C}{B}Results{R}")
    pbul([("Matched", f"{len(matched):,}"),
          ("Missing", f"{len(missing):,} (in CSV, not in Takeout)"),
          ("Extra", f"{len(extra):,} (in Takeout, not in CSV)")])
    
    if missing:
        say(f"\n  {Y}MISSING FROM TAKEOUT ({len(missing)}):{R}")
        for name, sz, dt, album in missing[:20]:
            say(f"    {name}  ({sz or 0} bytes, album={album or 'None'}, date={dt})")
        if len(missing) > 20:
            say(f"    ... and {len(missing) - 20} more")
    
    if extra:
        say(f"\n  {C}EXTRA IN TAKEOUT ({len(extra)}):{R}")
        for e in extra[:20]:
            say(f"    {e.name}  ({e.size or 0} bytes, album={e.album or 'None'})")
        if len(extra) > 20:
            say(f"    ... and {len(extra) - 20} more")
    
    # Write reconciliation report
    report_name = f"reconcile_report_{album_filter.replace(' ', '_').replace('(', '').replace(')', '')}.txt" if album_filter else "reconcile_report.txt"
    config.report_dir.mkdir(parents=True, exist_ok=True)
    report_path = config.report_dir / report_name
    lines = [
        f"{APP} {VER} — Reconciliation Report — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Target: {config.target_dir}",
        f"Matched: {len(matched)}, Missing: {len(missing)}, Extra: {len(extra)}",
        "",
        "MISSING (in metadata.csv, not in Takeout):",
    ]
    for name, sz, dt, album in missing:
        lines.append(f"  {name} | {sz or 0} bytes | {album or 'None'} | {dt}")
    lines.append("")
    lines.append("EXTRA (in Takeout, not in metadata.csv):")
    for e in extra:
        lines.append(f"  {e.name} | {e.size or 0} bytes | {e.album or 'None'} | {e.path}")
    report_path.write_text("\n".join(lines), encoding="utf-8")
    msg(f"Reconciliation report written to: {report_path}", "success")


def move_legacy_reports(config: Config) -> int:
    """Move known reports from older releases into the new reports folder."""
    names = {MNF_JSON, MNF_CSV, MNF_TXT, LIST_CSV, DEFAULT_LOG_NAME, "run_summary.txt", "metadata_accounting.csv"}
    candidates = [p for p in config.target_dir.iterdir() if p.is_file() and
                  (p.name.casefold() in {name.casefold() for name in names} or
                   p.name.casefold().startswith("reconcile_report") and p.suffix.casefold() == ".txt")]
    if not candidates:
        return 0
    config.report_dir.mkdir(parents=True, exist_ok=True)
    moved = 0
    for source in candidates:
        try:
            destination = unique_dest(config.report_dir, source.name)
            shutil.move(str(source), str(destination))
            moved += 1
        except OSError as exc:
            msg(f"Could not move old report {source.name}: {exc}", "warning")
    return moved


def main() -> None:
    """Interactive workflow: one preview, followed by explicit LIVE approval."""
    enable_vt()
    say(f"\n  {C}{B}{APP} {VER}{R}")
    say(f"  {D}{SUB}{R}\n")

    target_dir = prompt_target(Path(__file__).resolve().parent)
    moved_reports = move_legacy_reports(Config(target_dir=target_dir))
    if moved_reports:
        msg(f"Moved {moved_reports:,} previous report file(s) into {REPORT_DIR_NAME}", "success")
    say(f"\n  {C}{B}Choose a workflow{R}")
    say("    [1] Process all media — preview, then confirm LIVE (default)")
    say("    [2] Process one album — preview, then confirm LIVE")
    say(f"    [3] {G}Repair dates on remaining files — no re-extraction or flattening{R}")
    say("    [4] Tools & reports")
    mode = prompt_int("choice", 1, "1/2/3/4")

    if mode == 4:
        say(f"\n  {C}{B}Tools & reports{R}")
        say("    [1] Verify metadata.csv")
        say("    [2] Generate manifest")
        say("    [3] Reconcile albums (CSV vs manifest)")
        tool_mode = prompt_int("choice", 1, "1/2/3")
        if tool_mode == 1:
            msg("Checking metadata.csv files", "stage")
            cfg = Config(target_dir=target_dir)
            records, files = load_metadata_records(cfg)
            archive_records, archive_count = load_archived_metadata_records(discover_archives(target_dir))
            records.extend(archive_records)
            csv_map, total = index_metadata_records(records)
            msg(f"Found {len(files) + archive_count:,} metadata.csv file(s), {len(records):,} media rows, {total:,} dated rows", "success")
            for name, values in list(csv_map.items())[:10]:
                dt, size, album = values[0]
                say(f"    {D}{name} -> {dt} ({size or 0:,} bytes, album={album or 'None'}){R}")
            return
        sevenzip_path = prompt_path("7-Zip (optional)", find_7zip(), tool_type="7z")
        sevenzip = SevenZipImpl(sevenzip_path) if sevenzip_path else None
        if tool_mode == 2:
            cfg = Config(target_dir=target_dir)
            records, _ = load_metadata_records(cfg)
            archived_records, _ = load_archived_metadata_records(discover_archives(target_dir))
            records.extend(archived_records)
            records, duplicate_csv_copies = deduplicate_identical_metadata_inventories(records)
            if duplicate_csv_copies:
                msg(f"Ignored {duplicate_csv_copies:,} exact duplicate metadata.csv inventory copy/copies", "info")
            msg("Building Takeout manifest", "stage")
            summary, entries = build_manifest(cfg, sevenzip)
            write_manifest_files(cfg, summary, entries)
            msg(f"Manifest written to {cfg.report_dir}", "success")
            return
        if tool_mode == 3:
            album = input(f"  {C}?{R} Reconcile specific album [Enter for all]: ").strip() or None
            reconcile_albums(Config(target_dir=target_dir), sevenzip, album_filter=album)
            return
        msg("Unknown utility choice; cancelled.", "warning")
        return

    if mode == 3:
        exiftool_path = prompt_path("ExifTool (required for embedded date repair)", find_exiftool(), tool_type="exiftool")
        if not exiftool_path:
            msg("Date repair requires ExifTool to write and verify embedded metadata. Nothing was changed.", "error")
            return
        log_mode, log_path = prompt_log(Config(target_dir=target_dir).default_log)
        video_meta = prompt_bool("Embed video metadata (slower)?", default=False)
        move_json = prompt_bool("Move successfully applied JSON sidecars into ./json?", default=True)
        cfg = Config(target_dir=target_dir, exiftool_path=exiftool_path,
                     write_video_metadata=video_meta, log_mode=log_mode,
                     log_path=log_path, move_json=move_json)
        exiftool = ExifToolImpl(exiftool_path, chunk_size=cfg.chunk_size)
        try:
            plan = run_repair_with_ui(cfg, exiftool, is_dry=True)
            print_repair_summary(cfg, plan, "DRY PREVIEW")
        except Exception as exc:
            msg(f"Date repair preview stopped: {exc}", "error")
            return
        if not prompt_bool("Proceed with LIVE date repair? Only existing media dates will be changed", default=False):
            msg("Date repair not approved. Media files were not changed; preview reports were saved.", "success")
            return
        try:
            run_repair_with_ui(cfg, exiftool, is_dry=False, plan=plan)
        except Exception as exc:
            msg(f"LIVE date repair stopped safely: {exc}", "error")
            return
        msg("Date repair finished.", "success")
        return

    if mode not in (1, 2):
        msg("Unknown choice; cancelled.", "warning")
        return

    album_filter = None
    if mode == 2:
        album_filter = input(f"  {C}?{R} Album name to process: ").strip()
        if not album_filter:
            msg("No album specified; cancelled.", "warning")
            return

    exiftool_path = prompt_path("ExifTool (recommended)", find_exiftool(), tool_type="exiftool")
    sevenzip_path = prompt_path("7-Zip (optional; Python fallback available)", find_7zip(), tool_type="7z")
    log_mode, log_path = prompt_log(Config(target_dir=target_dir).default_log)

    say(f"\n  {C}{B}Duplicate handling{R}")
    say("    [1] Keep and rename collisions (default)")
    say("    [2] Move duplicates into each album's Duplicates folder")
    say(f"    [3] {RD}Delete duplicate files permanently{R}")
    duplicate_mode = prompt_int("choice", 1, "1/2/3")
    if duplicate_mode == DuplicateMode.DELETE and not prompt_bool("Permanently delete duplicate files?", default=False):
        msg("Duplicate deletion was not approved; using keep-and-rename.", "warning")
        duplicate_mode = DuplicateMode.RENAME

    video_meta = prompt_bool("Embed video metadata (slower)?", default=False)
    move_json = prompt_bool("Move successfully applied JSON sidecars into ./json?", default=True)
    cfg = Config(
        target_dir=target_dir, exiftool_path=exiftool_path, sevenzip_path=sevenzip_path,
        duplicate_mode=duplicate_mode, write_video_metadata=video_meta,
        log_mode=log_mode, log_path=log_path, album_filter=album_filter,
        move_json=move_json,
    )

    preview_stats = RunStats()
    plan = run_with_ui(cfg, preview_stats, is_dry=True)
    print_summary(cfg, preview_stats, "DRY PREVIEW")

    if not prompt_bool("Proceed with LIVE processing? This will extract/move media and apply dates", default=False):
        msg("Live run not approved. Media files were not changed; preview reports were saved.", "success")
        return

    live_stats = RunStats()
    try:
        run_with_ui(cfg, live_stats, is_dry=False, plan=plan)
    except Exception as exc:
        msg(f"LIVE stopped safely: {exc}", "error")
        return
    print_summary(cfg, live_stats, "LIVE")
    msg("Processing finished.", "success")


if __name__ == "__main__":
    main()
