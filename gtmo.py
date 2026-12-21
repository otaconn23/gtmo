#!/usr/bin/env python3
"""GTMO — Google Takeout Media Organizer.

Unpacks Google Takeout ZIP archives (via 7-Zip or Python zipfile), stores
validated manifests, worklists and recovery state in one SQLite database, and
writes consolidated audit.csv and summary.txt files beside the separately
supplied metadata.csv. It flattens media into album folders, resolves true
capture dates from metadata.csv / filenames / JSON sidecars / embedded tags,
stamps supported metadata fields, and synchronizes Windows filesystem dates.

Album names are derived dynamically from the Takeout archive path structure —
nothing is hardcoded.

Ground-up reliability-focused rebuild combining the strongest v2.14 and v3.0 workflows with:
- Typed dataclasses for all data structures
- Protocol-based tool abstraction (7-Zip, ExifTool)
- Reusable operation blocks composed into Full Takeout and Date Repair workflows
- Pipeline stages as focused functions with dependency injection
- Parallel hashing, batched EXIF reads, persistent-process metadata writes
- Structured logging with documented error codes
- Safe ZIP extraction and run-scoped staging cleanup
- Deterministic duplicate handling
- Reversible JSON sidecar archiving to ./json
- Per-ZIP validated manifest caching and logical multi-part progress
- Per-entry resumable extraction with .partial files and size/CRC verification
- Fast size-first reuse for existing media; content hashes are reserved for extraction and small immutable sidecars
- Incrementally checkpointed SQLite worklist generation
- Directory-indexed JSON sidecar matching and safer staging retention
- One root-level SQLite state database with legacy migration
- Root-level consolidated audit.csv and summary.txt (no reports subfolder)
- Interactive CLI with prompts (no flags required)
- Recoverable ADB server reconnects and consolidated per-file device checks
- Batch media-scan requests and continuously refreshed elapsed-time display
"""

from __future__ import annotations

import bisect
import csv
import ctypes
import hashlib
import io
import json
import os
import re
import shlex
import stat as stat_module
import shutil
import subprocess
import sys
import time
import threading
import zipfile
import zlib
import sqlite3
from contextlib import contextmanager
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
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

APP, VER = "GTMO — Google Takeout Media Organizer", "5.6.13"
WORKLIST_LOGIC_VERSION = 2
SUB = "Reuses verified processing results, reports concise date outcomes, and repairs only outstanding work."

MNF_JSON = "manifest_export.json"
MNF_CSV = "manifest_export.csv"
MNF_TXT = "manifest_export_summary.txt"
METADATA_CSV_NAME = "metadata.csv"
STATE_DB_NAME = "state.db"
AUDIT_FILE_NAME = "audit.csv"
SUMMARY_FILE_NAME = "summary.txt"
INDENT = "  "
PROGRESS_LABEL_WIDTH = 30
ADB_RECOVERY_ATTEMPTS = 3
ADB_RECOVERY_WAIT_SECONDS = (1, 2, 4)
ADB_MEDIA_SCAN_CHUNK = 20

# ANSI terminal styling, restored from the original v2.14 interface.
R, B, D = "\033[0m", "\033[1m", "\033[2m"
C, G, Y, RD, BL, W = "\033[36m", "\033[32m", "\033[33m", "\033[31m", "\033[34m", "\033[97m"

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
        self.batch_number = None
        self.path = ""
        self.detail = ""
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
            from rich.progress import Progress as RichProgress, BarColumn, TextColumn, TaskProgressColumn, MofNCompleteColumn
            self.Console, self.Group, self.Panel, self.Table, self.Text = Console, Group, Panel, Table, Text
            self.console = Console()
            self.progress = RichProgress(
                TextColumn("[bold]{task.description}", table_column=None),
                BarColumn(bar_width=None), TaskProgressColumn(), MofNCompleteColumn(),
                expand=True, console=self.console,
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
            match = re.search(r"Starting Android batch\s+(\d+)", text, re.IGNORECASE)
            if match:
                self.batch_number = int(match.group(1))
                # Keep the processing-stage panel focused on the current batch
                # cycle; replace the previous batch's phase lines on rollover.
                self.completed = [name for name in self.completed
                                  if not name.casefold().startswith(("adb batch", "verifying batch"))]
            if " RUN — " in text:
                self.path = text.split(" RUN — ", 1)[1]
        if kind in ("success", "warning", "error"):
            # Keep one live entry per severity. In particular, each completed
            # Android batch replaces the previous success line instead of
            # growing the Recent activity panel indefinitely. Warnings and
            # errors remain visible alongside the latest success until another
            # message of the same severity replaces them.
            self.events = [(event_kind, event_text)
                           for event_kind, event_text in self.events
                           if event_kind != kind]
            self.events.append((kind, text))
        self.refresh()

    def start_progress(self, label: str, total: int) -> None:
        self.label, self.current, self.total = label, 0, max(0, total)
        self.detail = ""
        if self.rich_ok:
            self.progress.update(self.task_id, description=label, total=max(1, total), completed=0)
        self.refresh()

    def update_progress(self, current: int, total: int) -> None:
        self.current, self.total = current, total
        if self.rich_ok:
            self.progress.update(self.task_id, total=max(1, total), completed=current)
        self.refresh()

    def finish_progress(self, label: str) -> None:
        key = label.casefold()
        if label and key != "batch delay":
            if key in ("adb batch", "verifying batch") and self.batch_number:
                label = f"{label} ({self.batch_number})"
            self.completed.append(label)
            self.completed = self.completed[-6:]
        self.refresh()

    def refresh(self) -> None:
        if self.live:
            # Rich's Live refresh loop runs at 5 FPS. Updating the renderable without
            # forcing an immediate redraw avoids terminal overhead on every file.
            self.live.update(self.render(), refresh=False)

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
        if self.detail:
            grid.add_row(self.Text(self.detail, style="bold yellow", overflow="ellipsis"), self.Text("CURRENT FILE", style="dim"))
        elapsed_seconds = time.monotonic() - self.started
        elapsed = fdur(elapsed_seconds)
        progress_elapsed = max(0.0, time.monotonic() - getattr(self, "progress_started", time.monotonic()))
        rate = self.current / max(0.1, progress_elapsed)
        if self.total <= 0:
            eta = "--"
        elif self.current <= 0 or progress_elapsed <= 0:
            eta = "Calculating…"
        elif self.current >= self.total:
            eta = "0s"
        else:
            # Use the same elapsed/current × remaining calculation that produced
            # the working v5.3 estimate. Do not rely on Rich's sampled speed,
            # which can display 00:00 when its internal sample window is empty.
            eta = fdur(progress_elapsed / self.current * (self.total - self.current))
        rate_unit = "steps/s" if self.label.casefold() == "batch delay" else "files/s"
        grid.add_row(
            self.Text(f"{self.current:,} / {self.total:,} · {rate:,.1f} {rate_unit}"),
            self.Text(f"ETA {eta} · Elapsed {elapsed}", style="dim"),
        )
        event_lines = []
        for kind, value in self.events:
            style = {"success": "green", "warning": "yellow", "error": "bold red"}[kind]
            event_lines.append(self.Text(value, style=style, overflow="ellipsis"))
        events = self.Group(*event_lines) if event_lines else self.Text("No warnings or completed stages yet", style="dim")
        stage_lines = [self.Text(f"✓ {name}", style="green") for name in self.completed]
        label_key = self.label.casefold()
        if label_key in ("adb batch", "verifying batch"):
            phase_label = f"{self.label} ({self.batch_number})" if self.batch_number else self.label
            stage_lines.append(self.Text(f"● {phase_label}", style="bold cyan"))
        elif label_key == "batch delay":
            stage_lines.append(self.Text(f"● Batch delay", style="bold cyan"))
        else:
            stage_lines.append(self.Text(f"● {self.label}", style="bold cyan"))
        stages = self.Group(*stage_lines)
        # Keep the batch bar inside the live-run panel, directly beneath the
        # processed/total + files-per-second + ETA row. This makes them one
        # cohesive transfer display rather than two unrelated panels.
        live_run = self.Group(grid, self.progress)
        return self.Group(
            self.Panel(live_run, border_style="cyan", title="[bold]GTMO LIVE RUN[/bold]"),
            self.Panel(stages, border_style="green", title="[bold]Processing stages[/bold]"),
            self.Panel(events, border_style="dim", title="[bold]Recent activity[/bold]"),
        )


class Progress:
    """Compact live progress bar with percent, count, ETA and elapsed time."""
    def __init__(self, label: str, total: int):
        self.label, self.total, self.current = label, max(0, int(total)), 0
        self.detail = ""
        self.started = time.monotonic()
        self.last_draw = 0.0
        self.finished = self.total == 0
        self.is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)()) or os.name == "nt"
        self._timer_stop = threading.Event()
        self._timer_thread = None
        if DASHBOARD:
            DASHBOARD.progress_started = self.started
            DASHBOARD.detail = ""
            DASHBOARD.start_progress(label, self.total)
        elif self.total:
            self.draw(force=True)
            if self.is_tty:
                self._timer_thread = threading.Thread(target=self._clock_loop, daemon=True)
                self._timer_thread.start()

    def _clock_loop(self) -> None:
        """Refresh elapsed time even while a long operation emits no progress events."""
        while not self._timer_stop.wait(1.0):
            if not self.finished:
                self.draw(force=True)

    def draw(self, force: bool = False) -> None:
        if DASHBOARD:
            DASHBOARD.update_progress(self.current, self.total)
            return
        now = time.monotonic()
        if not force and now - self.last_draw < 0.10 and self.current < self.total:
            return
        self.last_draw = now
        pct = min(100.0, self.current / self.total * 100) if self.total else (100.0 if self.finished else 0.0)
        elapsed = now - self.started
        eta = fdur(elapsed / self.current * (self.total - self.current)) if 0 < self.current < self.total else ("0s" if self.finished else "--")
        line = (f"{INDENT}{C}▸{R} {W}{self.label[:PROGRESS_LABEL_WIDTH]:<{PROGRESS_LABEL_WIDTH}}{R} "
                f"{G}{pct:5.1f}%{R} {D}({self.current:,}/{self.total:,}){R}  "
                f"{D}ETA{R} {Y}{eta:<6}{R} {D}{fdur(elapsed)}{R}")
        if self.detail and self.is_tty:
            line += f"  {Y}{self.detail[:100]}{R}"
        if self.is_tty:
            say("\r" + line + "\x1b[K", end="", flush=True)
        elif force or self.current == self.total:
            say(line, flush=True)

    def set_detail(self, detail: str) -> None:
        self.detail = detail
        if DASHBOARD:
            DASHBOARD.detail = detail
            DASHBOARD.refresh()
        elif self.is_tty:
            self.draw(force=True)

    def step(self, amount: int = 1) -> None:
        if self.total:
            self.current = min(self.total, self.current + amount)
            self.draw()

    def done(self) -> None:
        self.finished = True
        self._timer_stop.set()
        if self._timer_thread and self._timer_thread.is_alive():
            self._timer_thread.join(timeout=1.2)
        if not self.total:
            if DASHBOARD:
                DASHBOARD.finish_progress(self.label)
            return
        self.current = self.total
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


# ═══════════════════════════════════════════════════════════════════════════
# CENTRAL PERSISTENT STATE (SQLite)
# ═══════════════════════════════════════════════════════════════════════════

_STATE_STORE = None


class StateStore:
    """Single durable store for manifests, worklists, stage journal and migration.

    The database is deliberately placed beside the separately downloaded
    metadata.csv. SQLite transactions use FULL synchronous writes; the program
    never relies on a checkpoint alone when deciding that a file is complete.
    """

    SCHEMA_VERSION = 5

    def __init__(self, target_dir: Path):
        self.target_dir = target_dir.resolve()
        self.path = self.target_dir / STATE_DB_NAME
        self.target_dir.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connection(self, write: bool = False):
        conn = sqlite3.connect(str(self.path), timeout=60)
        try:
            conn.execute("PRAGMA busy_timeout=60000")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=FULL")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except Exception:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connection(write=True) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS db_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS manifest_cache (
                    archive_key TEXT PRIMARY KEY,
                    archive_name TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS manifest_snapshot (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    fingerprint TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    entries_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS manifest_entries (
                    archive_name TEXT NOT NULL,
                    src TEXT NOT NULL,
                    member_path TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (archive_name, src, member_path)
                );
                CREATE TABLE IF NOT EXISTS worklists (
                    fingerprint TEXT PRIMARY KEY,
                    row_count INTEGER NOT NULL,
                    rows_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS work_items (
                    item_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS worklist_builds (
                    fingerprint TEXT PRIMARY KEY,
                    expected_count INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    completed_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS worklist_items (
                    fingerprint TEXT NOT NULL,
                    item_index INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (fingerprint, item_index)
                );
                CREATE TABLE IF NOT EXISTS legacy_work_items (
                    item_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    workflow TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    last_stage TEXT
                );
                CREATE TABLE IF NOT EXISTS stage_events (
                    run_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    status TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, stage)
                );
                CREATE TABLE IF NOT EXISTS archive_progress (
                    archive_key TEXT PRIMARY KEY,
                    group_name TEXT,
                    status TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS extraction_entries (
                    archive_key TEXT NOT NULL,
                    member_name TEXT NOT NULL,
                    member_size INTEGER,
                    member_crc TEXT,
                    status TEXT NOT NULL,
                    output_path TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (archive_key, member_name)
                );
                CREATE TABLE IF NOT EXISTS extraction_fingerprints (
                    archive_key TEXT NOT NULL,
                    member_name TEXT NOT NULL,
                    output_path TEXT NOT NULL,
                    observed_size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    ctime_ns INTEGER NOT NULL,
                    st_dev INTEGER NOT NULL,
                    st_ino INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    actual_crc32 TEXT NOT NULL,
                    expected_size INTEGER NOT NULL,
                    expected_crc32 TEXT NOT NULL,
                    validation_status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (archive_key, member_name)
                );
                CREATE INDEX IF NOT EXISTS idx_extraction_fingerprints_path
                    ON extraction_fingerprints(output_path);
                CREATE TABLE IF NOT EXISTS operation_status (
                    item_key TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    status TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (item_key, operation)
                );
                CREATE INDEX IF NOT EXISTS idx_operation_status_operation
                    ON operation_status(operation);
                CREATE TABLE IF NOT EXISTS metadata_cache (
                    source_path TEXT PRIMARY KEY,
                    sha256 TEXT NOT NULL,
                    records_json TEXT NOT NULL,
                    row_count INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS legacy_imports (
                    source_path TEXT PRIMARY KEY,
                    sha256 TEXT NOT NULL,
                    byte_count INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    contents BLOB NOT NULL,
                    imported_at TEXT NOT NULL
                );
            """)
            current_schema = conn.execute(
                "SELECT value FROM db_meta WHERE key='schema_version'"
            ).fetchone()
            if current_schema:
                try:
                    if int(current_schema[0]) > self.SCHEMA_VERSION:
                        raise RuntimeError(
                            f"state.db was created by a newer GTMO database schema ({current_schema[0]}). "
                            "Use the newer GTMO version; this older release will not downgrade it."
                        )
                except ValueError:
                    raise RuntimeError("state.db contains an invalid schema version; refusing to overwrite its state.")
            # v5 keeps the v4 table layout intact. The migration records the
            # new path/reconciliation semantics without rewriting or pruning data.
            if current_schema and str(current_schema[0]) == "4":
                conn.execute(
                    "INSERT INTO db_meta(key,value) VALUES('schema_migration_5',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (datetime.now().isoformat(timespec="seconds"),),
                )
            conn.execute(
                "INSERT INTO db_meta(key,value) VALUES('schema_version',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(self.SCHEMA_VERSION),),
            )
            conn.execute(
                "INSERT INTO db_meta(key,value) VALUES('target_dir',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(self.target_dir),),
            )

    def get_json(self, key: str, default=None):
        with self._connection() as conn:
            row = conn.execute("SELECT value FROM db_meta WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except (ValueError, TypeError):
            return default

    def set_json(self, key: str, value) -> None:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO db_meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, payload)
            )

    def put_manifest_cache(self, archive: Path, payload: dict) -> None:
        key = str(archive.resolve()).casefold()
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO manifest_cache(archive_key,archive_name,payload_json,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(archive_key) DO UPDATE SET archive_name=excluded.archive_name, "
                "payload_json=excluded.payload_json, updated_at=excluded.updated_at",
                (key, archive.name, json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str),
                 datetime.now().isoformat(timespec="seconds")),
            )

    def get_manifest_cache(self, archive: Path) -> Optional[dict]:
        key = str(archive.resolve()).casefold()
        with self._connection() as conn:
            row = conn.execute("SELECT payload_json FROM manifest_cache WHERE archive_key=?", (key,)).fetchone()
        if not row:
            return None
        try:
            payload = json.loads(row[0])
            return payload if isinstance(payload, dict) else None
        except (ValueError, TypeError):
            return None

    def save_manifest_snapshot(self, summary, entries: list) -> None:
        serial_entries = [entry.__dict__ for entry in entries]
        fingerprint = hashlib.sha256(
            json.dumps(serial_entries, ensure_ascii=False, sort_keys=True, default=str,
                       separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        summary_payload = summary.__dict__ if hasattr(summary, "__dict__") else summary
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO manifest_snapshot(id,fingerprint,summary_json,entries_json,updated_at) "
                "VALUES(1,?,?,?,?) ON CONFLICT(id) DO UPDATE SET fingerprint=excluded.fingerprint, "
                "summary_json=excluded.summary_json, entries_json=excluded.entries_json, updated_at=excluded.updated_at",
                (fingerprint, json.dumps(summary_payload, ensure_ascii=False, default=str),
                 json.dumps(serial_entries, ensure_ascii=False, default=str),
                 datetime.now().isoformat(timespec="seconds")),
            )

    def get_migrated_manifest_entries(self, archive_name: str) -> list:
        """Return old manifest rows imported from manifest.json/manifest.csv."""
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM manifest_entries WHERE archive_name=? AND src='zip' ORDER BY member_path",
                (archive_name,),
            ).fetchall()
        result = []
        for row in rows:
            try:
                payload = json.loads(row[0])
                result.append(ManifestEntry(
                    src="zip", archive=archive_name, path=str(payload.get("path", "")),
                    name=str(payload.get("name", "")), ext=str(payload.get("ext", "")).casefold(),
                    size=(int(payload["size"]) if payload.get("size") not in (None, "") else None),
                    modified=str(payload.get("modified", "")) or None,
                    crc=str(payload.get("crc", "")).upper() or None,
                    album=str(payload.get("album", "")) or None,
                    is_json=bool(payload.get("is_json", False)),
                ))
            except (ValueError, TypeError, KeyError):
                return []
        return result

    @staticmethod
    def _serialize_list_row(row: ListRow) -> dict:
        data = dict(row.__dict__)
        for key in ("target_date", "current_date"):
            if data.get(key):
                data[key] = data[key].isoformat()
        return data

    @staticmethod
    def _deserialize_list_row(data: dict) -> ListRow:
        row_data = dict(data)
        for key in ("target_date", "current_date"):
            if row_data.get(key):
                row_data[key] = datetime.fromisoformat(row_data[key])
        return ListRow(**row_data)

    def begin_worklist_build(self, fingerprint: str, expected_count: int) -> int:
        """Begin or resume a partially built worklist; return reusable saved row count."""
        now = datetime.now().isoformat(timespec="seconds")
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT expected_count,status FROM worklist_builds WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
            if existing and int(existing[0]) != int(expected_count):
                conn.execute("DELETE FROM worklist_items WHERE fingerprint=?", (fingerprint,))
                conn.execute("DELETE FROM worklist_builds WHERE fingerprint=?", (fingerprint,))
                existing = None
            if not existing:
                conn.execute(
                    "INSERT INTO worklist_builds(fingerprint,expected_count,status,completed_count,updated_at) "
                    "VALUES(?,?,'building',0,?)",
                    (fingerprint, int(expected_count), now),
                )
            else:
                conn.execute(
                    "UPDATE worklist_builds SET status='building',updated_at=? WHERE fingerprint=?",
                    (now, fingerprint),
                )
            row = conn.execute(
                "SELECT COUNT(*) FROM worklist_items WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
            count = int(row[0]) if row else 0
            conn.execute(
                "UPDATE worklist_builds SET completed_count=?,updated_at=? WHERE fingerprint=?",
                (count, now, fingerprint),
            )
            return count

    def load_partial_worklist(self, fingerprint: str, expected_count: int) -> dict[int, ListRow]:
        """Load valid individual rows saved before an interrupted worklist build."""
        with self._connection() as conn:
            build = conn.execute(
                "SELECT expected_count FROM worklist_builds WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
            if not build or int(build[0]) != int(expected_count):
                return {}
            rows = conn.execute(
                "SELECT item_index,payload_json FROM worklist_items "
                "WHERE fingerprint=? ORDER BY item_index",
                (fingerprint,),
            ).fetchall()
        result: dict[int, ListRow] = {}
        invalid_indices = []
        for index, payload in rows:
            try:
                row = self._deserialize_list_row(json.loads(payload))
                if int(index) < 1 or int(index) > int(expected_count) or row.item_id != int(index):
                    invalid_indices.append(int(index))
                    continue
                result[int(index)] = row
            except (ValueError, TypeError, KeyError):
                invalid_indices.append(int(index))
        if invalid_indices:
            with self._connection(write=True) as conn:
                conn.executemany(
                    "DELETE FROM worklist_items WHERE fingerprint=? AND item_index=?",
                    [(fingerprint, index) for index in invalid_indices],
                )
        return result

    def save_partial_worklist_batch(self, fingerprint: str, rows: list[ListRow]) -> None:
        """Commit a small batch so a power loss repeats at most the current batch."""
        if not rows:
            return
        now = datetime.now().isoformat(timespec="seconds")
        serial = [
            (fingerprint, int(row.item_id),
             json.dumps(self._serialize_list_row(row), ensure_ascii=False, separators=(",", ":")), now)
            for row in rows
        ]
        with self._connection(write=True) as conn:
            conn.executemany(
                "INSERT INTO worklist_items(fingerprint,item_index,payload_json,updated_at) "
                "VALUES(?,?,?,?) ON CONFLICT(fingerprint,item_index) DO UPDATE SET "
                "payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                serial,
            )
            count = conn.execute(
                "SELECT COUNT(*) FROM worklist_items WHERE fingerprint=?", (fingerprint,)
            ).fetchone()[0]
            conn.execute(
                "UPDATE worklist_builds SET completed_count=?,updated_at=? WHERE fingerprint=?",
                (int(count), now, fingerprint),
            )

    def save_worklist(self, fingerprint: str, rows: list) -> None:
        """Publish a completed worklist once; partial rows are removed atomically."""
        serial = [self._serialize_list_row(row) for row in rows]
        now = datetime.now().isoformat(timespec="seconds")
        payload = json.dumps(serial, ensure_ascii=False, separators=(",", ":"))
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO worklists(fingerprint,row_count,rows_json,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(fingerprint) DO UPDATE SET row_count=excluded.row_count, "
                "rows_json=excluded.rows_json, updated_at=excluded.updated_at",
                (fingerprint, len(serial), payload, now),
            )
            conn.execute("DELETE FROM worklist_items WHERE fingerprint=?", (fingerprint,))
            conn.execute(
                "INSERT INTO worklist_builds(fingerprint,expected_count,status,completed_count,updated_at) "
                "VALUES(?,?,'complete',?,?) ON CONFLICT(fingerprint) DO UPDATE SET "
                "expected_count=excluded.expected_count,status='complete',completed_count=excluded.completed_count,updated_at=excluded.updated_at",
                (fingerprint, len(serial), len(serial), now),
            )

    def load_legacy_work_items(self) -> list[dict]:
        """Return prior-version list.csv rows imported during the one-time migration."""
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM legacy_work_items ORDER BY rowid"
            ).fetchall()
        result = []
        for (payload,) in rows:
            try:
                data = json.loads(payload)
                if isinstance(data, dict):
                    result.append(data)
            except (ValueError, TypeError):
                return []
        return result

    def clear_legacy_work_items(self) -> None:
        with self._connection(write=True) as conn:
            conn.execute("DELETE FROM legacy_work_items")

    def load_worklist(self, fingerprint: str) -> Optional[list]:
        with self._connection() as conn:
            row = conn.execute("SELECT row_count,rows_json FROM worklists WHERE fingerprint=?", (fingerprint,)).fetchone()
        if not row:
            return None
        try:
            raw = json.loads(row[1])
            if not isinstance(raw, list) or len(raw) != int(row[0]):
                return None
            return [self._deserialize_list_row(data) for data in raw]
        except (ValueError, TypeError, KeyError):
            return None

    def record_stage(self, run_id: str, workflow: str, stage: str, status: str,
                     details: Optional[dict] = None, started_at: Optional[str] = None) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        details_json = json.dumps(details or {}, ensure_ascii=False, separators=(",", ":"), default=str)
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO runs(run_id,workflow,status,started_at,last_stage) VALUES(?,?,?,?,?) "
                "ON CONFLICT(run_id) DO UPDATE SET status=excluded.status,last_stage=excluded.last_stage",
                (run_id, workflow, "in_progress", started_at or now, stage),
            )
            conn.execute(
                "INSERT INTO stage_events(run_id,stage,status,details_json,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(run_id,stage) DO UPDATE SET status=excluded.status,details_json=excluded.details_json,updated_at=excluded.updated_at",
                (run_id, stage, status, details_json, now),
            )

    def finish_run(self, run_id: str, status: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connection(write=True) as conn:
            conn.execute("UPDATE runs SET status=?,finished_at=? WHERE run_id=?", (status, now, run_id))

    def record_archive_progress(self, archive: Path, **details) -> None:
        key = str(archive.resolve()).casefold()
        now = datetime.now().isoformat(timespec="seconds")
        payload = json.dumps(details, ensure_ascii=False, separators=(",", ":"), default=str)
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO archive_progress(archive_key,group_name,status,details_json,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(archive_key) DO UPDATE SET group_name=excluded.group_name,status=excluded.status,"
                "details_json=excluded.details_json,updated_at=excluded.updated_at",
                (key, details.get("group"), details.get("status", "in_progress"), payload, now),
            )

    def record_extraction_entry(self, archive: Path, member: str, size: int, crc: int,
                                status: str, output_path: Optional[Path]) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO extraction_entries(archive_key,member_name,member_size,member_crc,status,output_path,updated_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(archive_key,member_name) DO UPDATE SET "
                "member_size=excluded.member_size,member_crc=excluded.member_crc,status=excluded.status,"
                "output_path=excluded.output_path,updated_at=excluded.updated_at",
                (str(archive.resolve()).casefold(), member, size, f"{crc:08X}", status,
                 str(output_path) if output_path else None, now),
            )

    def record_extraction_entries(self, entries: list[tuple[Path, str, int, int, str, Optional[Path]]]) -> None:
        """Persist a small group of per-entry extraction results in one transaction."""
        if not entries:
            return
        now = datetime.now().isoformat(timespec="seconds")
        rows = [
            (str(archive.resolve()).casefold(), member, size, f"{crc:08X}", status,
             str(output_path) if output_path else None, now)
            for archive, member, size, crc, status, output_path in entries
        ]
        with self._connection(write=True) as conn:
            conn.executemany(
                "INSERT INTO extraction_entries(archive_key,member_name,member_size,member_crc,status,output_path,updated_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(archive_key,member_name) DO UPDATE SET "
                "member_size=excluded.member_size,member_crc=excluded.member_crc,status=excluded.status,"
                "output_path=excluded.output_path,updated_at=excluded.updated_at",
                rows,
            )

    def load_extraction_fingerprints(self) -> dict[tuple[str, str], dict]:
        """Load the compact per-member fingerprint cache once per extraction run."""
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT archive_key,member_name,output_path,observed_size,mtime_ns,ctime_ns,"
                "st_dev,st_ino,sha256,actual_crc32,expected_size,expected_crc32,validation_status "
                "FROM extraction_fingerprints"
            ).fetchall()
        result = {}
        for row in rows:
            result[(row[0], row[1])] = {
                "archive_key": row[0], "member_name": row[1], "output_path": row[2],
                "observed_size": int(row[3]), "mtime_ns": int(row[4]), "ctime_ns": int(row[5]),
                "st_dev": int(row[6]), "st_ino": int(row[7]), "sha256": row[8],
                "actual_crc32": row[9], "expected_size": int(row[10]),
                "expected_crc32": row[11], "validation_status": row[12],
            }
        return result

    def load_source_identity_by_output_path(self) -> dict[str, dict]:
        """Return unambiguous original ZIP identity for already extracted files."""
        identities: dict[str, set[tuple[str, Optional[int], str]]] = defaultdict(set)
        with self._connection() as conn:
            fingerprints = conn.execute(
                "SELECT output_path,member_name,expected_size,expected_crc32,validation_status "
                "FROM extraction_fingerprints WHERE output_path IS NOT NULL AND output_path<>''"
            ).fetchall()
            entries = conn.execute(
                "SELECT output_path,member_name,member_size,member_crc,status "
                "FROM extraction_entries WHERE output_path IS NOT NULL AND output_path<>''"
            ).fetchall()
        trusted_fingerprints = {
            "zip_crc_verified", "metadata_structurally_verified", "size_match_fast",
            "metadata_size_match_fast", "size_changed_present",
        }
        trusted_entries = {
            "extracted_and_crc_verified", "verified", "present", "present_size_changed",
            "present_in_existing_target_size_or_crc_verified",
            "existing_flattened_size_changed_pending_normal_metadata_check",
            "legacy_staging_migrated_and_crc_verified",
        }
        for output, member, size, crc, status in fingerprints:
            if str(status) not in trusted_fingerprints or size is None:
                continue
            try:
                key = os.path.normcase(os.path.abspath(str(output))).casefold()
            except (OSError, TypeError, ValueError):
                continue
            name = PurePosixPath(str(member).replace("\\", "/")).name
            identities[key].add((name, int(size), str(crc or "").upper()))
        for output, member, size, crc, status in entries:
            if str(status) not in trusted_entries or size is None:
                continue
            try:
                key = os.path.normcase(os.path.abspath(str(output))).casefold()
            except (OSError, TypeError, ValueError):
                continue
            name = PurePosixPath(str(member).replace("\\", "/")).name
            identities[key].add((name, int(size), str(crc or "").upper()))
        return {
            key: {"name": value[0], "size": value[1], "crc": value[2]}
            for key, values in identities.items() if len(values) == 1
            for value in values
        }

    def save_extraction_fingerprints(self, records: list[dict]) -> None:
        """Upsert fingerprint records in one durable transaction."""
        if not records:
            return
        now = datetime.now().isoformat(timespec="seconds")
        rows = [(
            r["archive_key"], r["member_name"], r["output_path"], int(r["observed_size"]),
            int(r["mtime_ns"]), int(r["ctime_ns"]), int(r["st_dev"]), int(r["st_ino"]),
            r["sha256"], r["actual_crc32"], int(r["expected_size"]), r["expected_crc32"],
            r["validation_status"], now,
        ) for r in records]
        with self._connection(write=True) as conn:
            conn.executemany(
                "INSERT INTO extraction_fingerprints(archive_key,member_name,output_path,observed_size,"
                "mtime_ns,ctime_ns,st_dev,st_ino,sha256,actual_crc32,expected_size,expected_crc32,"
                "validation_status,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(archive_key,member_name) DO UPDATE SET "
                "output_path=excluded.output_path,observed_size=excluded.observed_size,"
                "mtime_ns=excluded.mtime_ns,ctime_ns=excluded.ctime_ns,st_dev=excluded.st_dev,"
                "st_ino=excluded.st_ino,sha256=excluded.sha256,actual_crc32=excluded.actual_crc32,"
                "expected_size=excluded.expected_size,expected_crc32=excluded.expected_crc32,"
                "validation_status=excluded.validation_status,updated_at=excluded.updated_at",
                rows,
            )

    def record_operation(self, item_key: str, operation: str, status: str, details: Optional[dict] = None) -> None:
        self.record_operations([(item_key, operation, status, details or {})])

    def record_operations(self, operations: list[tuple[str, str, str, dict]]) -> None:
        """Persist per-file operation outcomes using one SQLite transaction."""
        if not operations:
            return
        now = datetime.now().isoformat(timespec="seconds")
        rows = [
            (item_key, operation, status,
             json.dumps(details or {}, ensure_ascii=False, separators=(",", ":"), default=str), now)
            for item_key, operation, status, details in operations
        ]
        with self._connection(write=True) as conn:
            conn.executemany(
                "INSERT INTO operation_status(item_key,operation,status,details_json,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(item_key,operation) DO UPDATE SET status=excluded.status,details_json=excluded.details_json,updated_at=excluded.updated_at",
                rows,
            )

    def load_operation_status_by_output_path(self, operations: tuple[str, ...]) -> dict[str, dict[str, dict]]:
        """Load saved operation outcomes indexed by final output path.

        Older releases keyed rows by the original staging path, but stored the
        final flattened path in details_json. Indexing by that output path lets
        later runs reuse verified work after the staging source has disappeared.
        """
        if not operations:
            return {}
        placeholders = ",".join("?" for _ in operations)
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT operation,status,details_json,updated_at FROM operation_status "
                f"WHERE operation IN ({placeholders}) ORDER BY updated_at DESC",
                tuple(operations),
            ).fetchall()
        result: dict[str, dict[str, dict]] = {}
        for operation, status, raw_details, updated_at in rows:
            try:
                details = json.loads(raw_details)
            except (ValueError, TypeError):
                continue
            path_text = str(details.get("path", "")).strip()
            if not path_text:
                continue
            try:
                path_key = os.path.normcase(os.path.abspath(path_text)).casefold()
            except (OSError, TypeError, ValueError):
                path_key = path_text.casefold()
            result.setdefault(path_key, {}).setdefault(operation, {
                "status": str(status), "details": details, "updated_at": updated_at,
            })
        return result

    def count_rows(self, table: str) -> int:
        allowed = {"manifest_cache", "work_items", "worklist_items", "extraction_entries", "operation_status"}
        if table not in allowed:
            return 0
        with self._connection() as conn:
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row else 0

    def load_metadata_cache(self, path: Path, sha256: str) -> Optional[list]:
        key = str(path.resolve()).casefold()
        with self._connection() as conn:
            row = conn.execute("SELECT sha256,records_json,row_count FROM metadata_cache WHERE source_path=?", (key,)).fetchone()
        if not row or row[0] != sha256:
            return None
        try:
            records = json.loads(row[1])
            if not isinstance(records, list) or len(records) != int(row[2]):
                return None
            if records and any("media_key" not in r or "dedup_key" not in r for r in records):
                return None
            return [MetadataRecord(
                source_file=str(r["source_file"]), row_number=int(r["row_number"]),
                name=str(r["name"]), size=(int(r["size"]) if r.get("size") is not None else None),
                album=(str(r["album"]) if r.get("album") else None),
                taken_dt=(datetime.fromisoformat(r["taken_dt"]) if r.get("taken_dt") else None),
                media_key=str(r.get("media_key", "")), dedup_key=str(r.get("dedup_key", "")),
            ) for r in records]
        except (ValueError, TypeError, KeyError):
            return None

    def save_metadata_cache(self, path: Path, sha256: str, records: list) -> None:
        key = str(path.resolve()).casefold()
        serial = [{
            "source_file": r.source_file, "row_number": r.row_number, "name": r.name,
            "size": r.size, "album": r.album, "taken_dt": r.taken_dt.isoformat() if r.taken_dt else None,
            "media_key": r.media_key, "dedup_key": r.dedup_key,
        } for r in records]
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO metadata_cache(source_path,sha256,records_json,row_count,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(source_path) DO UPDATE SET sha256=excluded.sha256,records_json=excluded.records_json,"
                "row_count=excluded.row_count,updated_at=excluded.updated_at",
                (key, sha256, json.dumps(serial, ensure_ascii=False, separators=(",", ":")), len(serial),
                 datetime.now().isoformat(timespec="seconds")),
            )



def get_state_store(target_dir: Path) -> StateStore:
    global _STATE_STORE
    resolved = target_dir.resolve()
    if _STATE_STORE is None or _STATE_STORE.target_dir != resolved:
        _STATE_STORE = StateStore(resolved)
    return _STATE_STORE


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


# Date tags read in every available metadata group. ExifTool's -a and -G1
# options are essential: without them, same-named EXIF/IPTC/XMP tags can hide
# one another and a correct first value can mask stale values elsewhere.
EMBEDDED_DATE_TAGS = (
    "DateTimeOriginal", "CreateDate", "ModifyDate", "DateTimeDigitized",
    "DateCreated", "TimeCreated", "DigitalCreationDate", "DigitalCreationTime",
    "MediaCreateDate", "MediaModifyDate", "TrackCreateDate", "TrackModifyDate",
    "CreationDate", "SubSecDateTimeOriginal", "SubSecCreateDate", "SubSecModifyDate",
)


@dataclass
class ExifToolImpl:
    exe: Path
    chunk_size: int = 500
    create_no_window: bool = True
    last_errors: dict[str, str] = field(default_factory=dict)
    last_read_errors: dict[str, str] = field(default_factory=dict)
    last_date_fields: dict[str, dict[str, list[datetime]]] = field(default_factory=dict)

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
        formats = (
            "%Y:%m:%d %H:%M:%S.%f", "%Y:%m:%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S",
            "%Y:%m:%d", "%Y-%m-%d", "%H:%M:%S.%f", "%H:%M:%S", "%H:%M",
        )
        for fmt in formats:
            try:
                return datetime.strptime(s_clean, fmt)
            except ValueError:
                continue
        return None

    def read_date_fields(self, paths: list[Path],
                         on_progress: Optional[Callable[[int], None]] = None,
                         fast: bool = True) -> dict[str, dict[str, list[datetime]]]:
        """Read date fields and retain explicit diagnostics for failed ExifTool chunks."""
        result: dict[str, dict[str, list[datetime]]] = {}
        self.last_date_fields = result
        self.last_read_errors = {}
        if not paths:
            return result

        tag_args = [f"-{tag}" for tag in EMBEDDED_DATE_TAGS]
        # Windows CreateProcess has a ~32,767-character command-line ceiling.
        # A fixed file count is unsafe because full paths vary considerably.
        # Keep a conservative budget and retain chunk_size as an upper bound.
        command_budget = 24000 if os.name == "nt" else 120000
        batches: list[list[Path]] = []
        current: list[Path] = []
        fixed_args = ["-a", "-G1", "-s", "-j", "-api", "QuickTimeUTC=1", *tag_args]
        if fast:
            fixed_args.insert(4, "-fast2")
        fixed_len = len(subprocess.list2cmdline(fixed_args)) + 2
        current_len = fixed_len
        for path in paths:
            arg_len = len(subprocess.list2cmdline([str(path)])) + 1
            if current and (len(current) >= self.chunk_size or current_len + arg_len > command_budget):
                batches.append(current)
                current = []
                current_len = fixed_len
            current.append(path)
            current_len += arg_len
        if current:
            batches.append(current)
        for chunk in batches:
            try:
                read_args = [*fixed_args, *[str(path) for path in chunk]]
                proc = self._run(read_args)
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or "").strip()
                    detail = detail[:1000] or f"ExifTool exited with status {proc.returncode}."
                    for path in chunk:
                        self.last_read_errors[self._path_key(path)] = detail
                    continue
                if not proc.stdout.strip():
                    continue  # No tags is a valid result, not automatically a read failure.
                try:
                    rows = json.loads(proc.stdout)
                except (json.JSONDecodeError, TypeError) as exc:
                    detail = f"ExifTool returned unreadable JSON: {exc}"
                    for path in chunk:
                        self.last_read_errors[self._path_key(path)] = detail
                    continue
                if not isinstance(rows, list):
                    detail = "ExifTool returned an unexpected JSON structure."
                    for path in chunk:
                        self.last_read_errors[self._path_key(path)] = detail
                    continue
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    source = row.get("SourceFile")
                    if not source:
                        continue
                    key = self._path_key(Path(source))
                    fields = result.setdefault(key, {})
                    for raw_key, raw_value in row.items():
                        if raw_key == "SourceFile":
                            continue
                        tag = str(raw_key).rsplit(":", 1)[-1]
                        if tag not in EMBEDDED_DATE_TAGS:
                            continue
                        values = raw_value if isinstance(raw_value, list) else [raw_value]
                        parsed = [dt for value in values if (dt := self._parse_dt(value)) is not None]
                        if parsed:
                            fields.setdefault(str(raw_key), []).extend(parsed)
            except (OSError, subprocess.SubprocessError) as exc:
                detail = f"ExifTool read failed: {exc}"[:1000]
                for path in chunk:
                    self.last_read_errors[self._path_key(path)] = detail
            finally:
                if on_progress:
                    on_progress(len(chunk))
        self.last_date_fields = result
        return result

    def read_dates(self, paths: list[Path],
                   on_progress: Optional[Callable[[int], None]] = None) -> dict[str, datetime]:
        """Return the best embedded capture date while retaining all read fields for validation."""
        fields_by_path = self.read_date_fields(paths, on_progress)
        result: dict[str, datetime] = {}
        priorities = (
            "DateTimeOriginal", "SubSecDateTimeOriginal", "DateCreated", "CreationDate",
            "CreateDate", "SubSecCreateDate", "DateTimeDigitized", "DigitalCreationDate",
            "MediaCreateDate", "TrackCreateDate",
        )
        for path_key, fields in fields_by_path.items():
            for tag in priorities:
                found = next((values[0] for key, values in fields.items()
                              if key.rsplit(":", 1)[-1] == tag and values), None)
                if found is not None:
                    result[path_key] = found
                    break
        return result

    @staticmethod
    def _write_args(path: Path, dt: datetime, is_video: bool) -> list[str]:
        stamp = dt.strftime("%Y:%m:%d %H:%M:%S")
        if is_video:
            # Store integer-format QuickTime dates as UTC, and normalize every
            # track/media date rather than only the movie-header date. String dates
            # are also written for common Apple/Android media catalogues.
            tags = [
                "QuickTime:CreateDate", "QuickTime:ModifyDate",
                "Track*Date", "Media*Date",
                "Keys:CreationDate", "UserData:DateTimeOriginal",
                "XMP-xmp:CreateDate", "XMP-xmp:ModifyDate",
                "XMP-exif:DateTimeOriginal", "XMP-exif:DateTimeDigitized",
            ]
        else:
            # MWG composite tags synchronize standard EXIF/IPTC/XMP equivalents.
            # The two XMP-exif fields cover the newer EXIF-for-XMP date properties.
            tags = [
                "MWG:DateTimeOriginal", "MWG:CreateDate", "MWG:ModifyDate",
                "XMP-exif:DateTimeOriginal", "XMP-exif:DateTimeDigitized",
            ]
        api_args = ["-api", "QuickTimeUTC=1"] if is_video else []
        return [
            "-q", "-m", "-P", "-overwrite_original", *api_args,
            *[f"-{tag}={stamp}" for tag in tags],
            "-echo3", "GTMO_STATUS=${status}", str(path),
        ]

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
                key = self._path_key(path)
                if proc.returncode != 0:
                    failed.add(key)
                    detail = (proc.stderr or proc.stdout or "").strip()
                    self.last_errors[key] = detail[:1200] or f"ExifTool exited with status {proc.returncode}."
                else:
                    self.last_errors.pop(key, None)
            except (OSError, subprocess.SubprocessError) as exc:
                key = self._path_key(path)
                failed.add(key)
                self.last_errors[key] = str(exc)[:1200]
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
        self.last_errors = {}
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

def _album_from_directory_components(components: tuple[str, ...] | list[str]) -> Optional[str]:
    """Infer the actual Takeout album folder, ignoring extraction wrappers.

    Handles layouts such as:
      _stage_x/Takeout/Google Photos/Album/file.jpg
      Quota/Takeout/Google Photos/Album/file.jpg
      Quota/Album/file.jpg                 (legacy flattened output)
      Album/file.jpg                       (normal flattened output)

    The same helper is used for archive members, staging paths and existing
    output paths so the recovery lookup follows the *same* album convention
    as flatten_items instead of comparing unrelated path components.
    """
    parts = [str(part).strip() for part in components if str(part).strip() not in ("", ".")]
    if not parts:
        return None

    # A stage folder is an implementation wrapper, wherever it occurs.
    for index, part in enumerate(parts):
        if part.casefold().startswith("_stage_"):
            parts = parts[index + 1:]
            break
    if not parts:
        return None

    # The strongest Takeout anchor is Google Photos. The first directory
    # beneath it is the album name, regardless of any outer Quota/Takeout path.
    google_index = next((i for i, part in enumerate(parts)
                         if part.casefold() == "google photos"), None)
    if google_index is not None:
        return parts[google_index + 1] if google_index + 1 < len(parts) else None

    # Some exports omit the Google Photos wrapper but retain Takeout.
    takeout_index = next((i for i, part in enumerate(parts)
                          if part.casefold() == "takeout" or part.casefold().startswith("takeout-")), None)
    if takeout_index is not None:
        remainder = parts[takeout_index + 1:]
        if remainder and remainder[0].casefold() == "google photos":
            remainder = remainder[1:]
        return remainder[0] if remainder else None

    # Older runs sometimes placed the extracted Takeout payload under a folder
    # called Quota (or Quota (2)); ignore it only when it is clearly a wrapper
    # with another directory beneath it. A sole folder named Quota can itself
    # legitimately be an album.
    while len(parts) > 1:
        first = re.sub(r"\s*\(\d+\)$", "", parts[0], flags=re.I).casefold()
        if first == "quota" or first == "google photos" or first == "takeout" or first.startswith("takeout-"):
            parts.pop(0)
        else:
            break
    return parts[0] if parts else None


def detect_album(target_dir: Path, file_path: Path) -> Optional[str]:
    """Derive album using the same canonical mapping for staged and final paths."""
    try:
        rel = file_path.resolve().relative_to(target_dir.resolve())
    except (ValueError, OSError):
        try:
            rel = file_path.absolute().relative_to(target_dir.absolute())
        except ValueError:
            return None
    parts = list(rel.parts)
    # JSONIndex also calls detect_album with a directory, while the media
    # discovery and archive paths pass files. Avoid dropping a real directory
    # component when the supplied path already exists as a directory.
    if file_path.is_dir():
        directories = parts
    else:
        directories = parts[:-1]
    return _album_from_directory_components(directories)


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


def _windows_set_file_times(path: Path, local_dt: datetime) -> tuple[str, str, str]:
    """Set and independently verify Windows Date created and Date modified."""
    import ctypes
    from ctypes import wintypes

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    utc_dt = local_dt.astimezone(timezone.utc).replace(tzinfo=None)
    epoch = datetime(1601, 1, 1)
    delta = utc_dt - epoch
    ticks = ((delta.days * 86400 + delta.seconds) * 10_000_000) + delta.microseconds * 10
    expected = FILETIME(ticks & 0xFFFFFFFF, (ticks >> 32) & 0xFFFFFFFF)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.SetFileTime.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    kernel32.SetFileTime.restype = wintypes.BOOL
    kernel32.GetFileTime.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    kernel32.GetFileTime.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    invalid = ctypes.c_void_p(-1).value
    handle = kernel32.CreateFileW(
        str(path), 0x0100, 0x00000001 | 0x00000002 | 0x00000004, None,
        3, 0x00000080, None,
    )
    if not handle or handle == invalid:
        error = ctypes.WinError(ctypes.get_last_error())
        return "failed", "failed", f"Windows could not open file timestamps: {error}"

    try:
        if not kernel32.SetFileTime(handle, ctypes.byref(expected), None, ctypes.byref(expected)):
            error = ctypes.WinError(ctypes.get_last_error())
            return "failed", "failed", f"Windows SetFileTime failed: {error}"

        actual_created, actual_accessed, actual_written = FILETIME(), FILETIME(), FILETIME()
        if not kernel32.GetFileTime(
            handle, ctypes.byref(actual_created), ctypes.byref(actual_accessed),
            ctypes.byref(actual_written),
        ):
            error = ctypes.WinError(ctypes.get_last_error())
            return "failed", "failed", f"Windows GetFileTime verification failed: {error}"

        def ticks_of(value: FILETIME) -> int:
            return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)

        expected_ticks = ticks_of(expected)
        created_ok = abs(ticks_of(actual_created) - expected_ticks) <= 20_000_000
        modified_ok = abs(ticks_of(actual_written) - expected_ticks) <= 20_000_000
        details = []
        if not created_ok:
            details.append("Windows Date created did not verify within two seconds.")
        if not modified_ok:
            details.append("Windows Date modified did not verify within two seconds.")
        return ("synced" if modified_ok else "failed",
                "synced" if created_ok else "failed", "; ".join(details))
    finally:
        kernel32.CloseHandle(handle)


def sync_os_timestamps_detailed(path: Path, dt: datetime) -> tuple[str, str, str]:
    """Set filesystem modification time and Windows creation time independently."""
    try:
        timestamp = dt.timestamp()
        local_dt = datetime.fromtimestamp(timestamp).astimezone()
    except (OverflowError, OSError, ValueError) as exc:
        return "failed", "not_attempted" if os.name == "nt" else "not_applicable", str(exc)

    if os.name == "nt":
        try:
            return _windows_set_file_times(path, local_dt)
        except (OSError, ValueError, OverflowError) as exc:
            return "failed", "failed", f"Windows timestamp synchronization: {exc}"

    try:
        current = path.stat()
        os.utime(path, (current.st_atime, timestamp))
        actual_mtime = path.stat().st_mtime
        if abs(actual_mtime - timestamp) <= 2.0:
            return "synced", "not_applicable", ""
        return "failed", "not_applicable", "Filesystem modification time did not verify within two seconds."
    except (OSError, OverflowError, ValueError) as exc:
        return "failed", "not_applicable", f"Filesystem modification time: {exc}"




# ═══════════════════════════════════════════════════════════════════════════
# PIPELINE STAGES
# ═══════════════════════════════════════════════════════════════════════════

# ----- Stage 1: Manifest -----

MANIFEST_CACHE_SCHEMA = 1


def _zip_inventory_fingerprint(infos: list[zipfile.ZipInfo]) -> str:
    """Fingerprint the ZIP central-directory inventory without extracting file bodies.

    Content CRC values, names, sizes, timestamps and format flags are included.
    Extraction later verifies the actual decompressed bytes against each CRC.
    """
    digest = hashlib.sha256()
    for info in infos:
        record = [
            info.filename, info.file_size, info.compress_size, int(info.CRC),
            list(info.date_time), int(info.compress_type), int(info.flag_bits),
            int(info.external_attr), int(info.create_system),
        ]
        digest.update(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _manifest_entries_digest(entries: list[dict]) -> str:
    normalized = [{
        key: entry.get(key)
        for key in ("src", "archive", "path", "name", "ext", "size", "modified", "crc", "album", "is_json")
    } for entry in entries]
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _read_zip_manifest_cache(
    config: Config, archive: Path, inventory_fingerprint: str,
    member_count: int, safe_member_count: int,
) -> Optional[list[ManifestEntry]]:
    """Load a per-part inventory from SQLite only when the ZIP listing verifies."""
    store = get_state_store(config.target_dir)
    payload = store.get_manifest_cache(archive)
    if not isinstance(payload, dict):
        return None
    try:
        raw_entries = payload.get("entries")
        if not isinstance(raw_entries, list):
            return None
        if payload.get("schema") != MANIFEST_CACHE_SCHEMA:
            return None
        if str(payload.get("archive_name", "")).casefold() != archive.name.casefold():
            return None
        if payload.get("inventory_sha256") != inventory_fingerprint:
            return None
        if payload.get("member_count") != member_count:
            return None
        if len(raw_entries) != safe_member_count:
            return None
        if payload.get("entries_sha256") != _manifest_entries_digest(raw_entries):
            return None
        entries: list[ManifestEntry] = []
        for raw in raw_entries:
            if not isinstance(raw, dict) or raw.get("src") != "zip":
                return None
            if str(raw.get("archive", "")).casefold() != archive.name.casefold():
                return None
            relative = safe_member_path(str(raw.get("path", "")))
            if relative is None:
                return None
            entries.append(ManifestEntry(
                src="zip", archive=archive.name, path=relative.as_posix(),
                name=str(raw.get("name", relative.name)),
                ext=str(raw.get("ext", Path(relative.name).suffix)).casefold(),
                size=(int(raw["size"]) if raw.get("size") is not None else None),
                modified=(str(raw["modified"]) if raw.get("modified") is not None else None),
                crc=(str(raw["crc"]).upper() if raw.get("crc") is not None else None),
                album=(str(raw["album"]) if raw.get("album") else None),
                is_json=bool(raw.get("is_json", False)),
            ))
        # If the validated payload came from a legacy JSON cache, promote it to DB.
        store.put_manifest_cache(archive, payload)
        return entries
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None


def _write_zip_manifest_cache(
    config: Config, archive: Path, inventory_fingerprint: str,
    member_count: int, entries: list[ManifestEntry],
) -> None:
    """Persist a validated per-ZIP inventory in the single SQLite state file."""
    cache_entries = [entry.__dict__ for entry in entries]
    stat = archive.stat()
    payload = {
        "schema": MANIFEST_CACHE_SCHEMA,
        "application": APP,
        "version": VER,
        "archive_name": archive.name,
        "archive_size": stat.st_size,
        "archive_mtime_ns": stat.st_mtime_ns,
        "inventory_sha256": inventory_fingerprint,
        "member_count": member_count,
        "entries_sha256": _manifest_entries_digest(cache_entries),
        "entries": cache_entries,
    }
    get_state_store(config.target_dir).put_manifest_cache(archive, payload)


def _manifest_entry_from_zip(config: Config, archive: Path, info: zipfile.ZipInfo) -> Optional[ManifestEntry]:
    safe = safe_member_path(info.filename)
    if safe is None:
        return None
    name = safe.name
    ext = Path(name).suffix.casefold()
    album = detect_album(config.target_dir, config.target_dir / safe) if len(safe.parts) > 1 else None
    modified = (
        f"{info.date_time[0]:04d}-{info.date_time[1]:02d}-{info.date_time[2]:02d} "
        f"{info.date_time[3]:02d}:{info.date_time[4]:02d}:{info.date_time[5]:02d}"
    )
    return ManifestEntry(
        src="zip", archive=archive.name, path=safe.as_posix(), name=name,
        ext=ext, size=info.file_size, modified=modified,
        crc=f"{info.CRC:08X}", album=album, is_json=(ext == ".json"),
    )


def _validated_legacy_manifest_entries(
    archive: Path, infos: list[zipfile.ZipInfo], legacy_entries: list[ManifestEntry]
) -> Optional[list[ManifestEntry]]:
    """Accept a legacy manifest only if every safe ZIP member matches name, size and CRC."""
    safe_members = {}
    for info in infos:
        relative = safe_member_path(info.filename)
        if relative is not None:
            key = relative.as_posix().casefold()
            if key in safe_members:
                return None
            safe_members[key] = info
    if len(legacy_entries) != len(safe_members):
        return None
    migrated = {}
    for entry in legacy_entries:
        if entry.src != "zip" or entry.archive.casefold() != archive.name.casefold():
            return None
        relative = safe_member_path(entry.path)
        if relative is None:
            return None
        key = relative.as_posix().casefold()
        info = safe_members.get(key)
        if info is None or key in migrated:
            return None
        if entry.size != info.file_size or not entry.crc or entry.crc.upper() != f"{info.CRC:08X}":
            return None
        migrated[key] = ManifestEntry(
            src="zip", archive=archive.name, path=relative.as_posix(), name=relative.name,
            ext=relative.suffix.casefold(), size=info.file_size, modified=entry.modified,
            crc=f"{info.CRC:08X}", album=entry.album, is_json=(relative.suffix.casefold() == ".json"),
        )
    if len(migrated) != len(safe_members):
        return None
    return list(migrated.values())


def build_manifest(config: Config, sevenzip: Optional[SevenZip] = None) -> tuple[ManifestSummary, list[ManifestEntry]]:
    """Build a combined manifest, validating/reusing per-ZIP inventories where possible.

    ZIP parts are presented as one logical Takeout progress bar. Each physical ZIP
    remains independently cached and independently recoverable. Every run checks
    the current central-directory listing against the saved inventory fingerprint;
    changed/corrupt/unreadable caches are rebuilt only for the affected ZIP part.
    Existing extracted Takeout folders are rescanned because their contents can
    change independently of the ZIP archives.
    """
    entries: list[ManifestEntry] = []
    archive_stats: list[dict] = []
    archives = discover_archives(config.target_dir)
    groups = group_takeout_archives(archives)
    store = get_state_store(config.target_dir)
    cache_hits = cache_rebuilds = 0

    for group in groups:
        group_archives = group["archives"]
        group_counts: dict[str, int] = {}
        group_infos: dict[str, list[zipfile.ZipInfo]] = {}
        group_errors: dict[str, str] = {}
        total_group_media = 0

        # Read each central directory once to establish one combined MEDIA-only
        # progress total. JSON sidecars and other archive entries remain in the
        # manifest/cache; they simply do not inflate the media progress counter.
        for archive in group_archives:
            try:
                with zipfile.ZipFile(archive, "r") as zf:
                    infos = [info for info in zf.infolist() if not info.is_dir()]
                group_infos[archive.name] = infos
                group_counts[archive.name] = len(infos)
                total_group_media += sum(
                    1 for info in infos
                    if (safe := safe_member_path(info.filename)) is not None
                    and safe.suffix.casefold() in MEDIA_EXTS
                )
            except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                group_errors[archive.name] = str(exc)

        label_name = str(group.get("group") or group_archives[0].stem)
        pb = Progress(f"Manifest media {label_name[:15]}", total_group_media)
        try:
            for archive in group_archives:
                if archive.name in group_errors:
                    raise RuntimeError(f"Cannot read Takeout ZIP {archive.name}: {group_errors[archive.name]}")
                infos = group_infos[archive.name]
                fingerprint = _zip_inventory_fingerprint(infos)
                safe_count = sum(1 for info in infos if safe_member_path(info.filename) is not None)
                cached = _read_zip_manifest_cache(
                    config, archive, fingerprint, len(infos), safe_count
                )
                if cached is not None:
                    entries.extend(cached)
                    pb.step(sum(1 for entry in cached if entry.ext.casefold() in MEDIA_EXTS))
                    cache_hits += 1
                    tool_label = "zipfile inventory (validated cache reused)"
                    sizes = [info.file_size for info in infos]
                else:
                    # Promote a legacy combined manifest into the new DB only when
                    # its entire per-ZIP member inventory matches the live central directory.
                    migrated = _validated_legacy_manifest_entries(
                        archive, infos, store.get_migrated_manifest_entries(archive.name)
                    )
                    if migrated is not None:
                        _write_zip_manifest_cache(config, archive, fingerprint, len(infos), migrated)
                        entries.extend(migrated)
                        cache_hits += 1
                        pb.step(sum(1 for entry in migrated if entry.ext.casefold() in MEDIA_EXTS))
                        tool_label = "legacy manifest (fully validated and imported to state.db)"
                        sizes = [info.file_size for info in infos]
                        stat = archive.stat()
                        archive_stats.append({
                            "archive": archive.name, "tool": tool_label,
                            "archive_bytes": stat.st_size, "file_count": len(infos),
                            "uncompressed_bytes": sum(sizes), "inventory_sha256": fingerprint,
                        })
                        continue
                    rebuilt: list[ManifestEntry] = []
                    for info in infos:
                        manifest_entry = _manifest_entry_from_zip(config, archive, info)
                        if manifest_entry is not None:
                            rebuilt.append(manifest_entry)
                            if manifest_entry.ext.casefold() in MEDIA_EXTS:
                                pb.step()
                    _write_zip_manifest_cache(config, archive, fingerprint, len(infos), rebuilt)
                    entries.extend(rebuilt)
                    cache_rebuilds += 1
                    tool_label = "zipfile inventory (cache built/rebuilt)"
                    sizes = [info.file_size for info in infos]

                stat = archive.stat()
                archive_stats.append({
                    "archive": archive.name,
                    "tool": tool_label,
                    "archive_bytes": stat.st_size,
                    "file_count": len(infos),
                    "uncompressed_bytes": sum(sizes),
                    "inventory_sha256": fingerprint,
                })
        finally:
            pb.done()

        if len(group_archives) > 1:
            msg(
                f"Takeout {label_name}: validated {len(group_archives)} ZIP parts under one manifest progress bar.",
                "success",
            )

    # Existing extracted Takeout folders are never blindly trusted or cached.
    # Their current contents are inventoried afresh because they may be changing.
    for folder in sorted(config.target_dir.iterdir(), key=lambda path: path.name.casefold()):
        low = folder.name.casefold()
        if not (folder.is_dir() and not low.startswith("_stage_")
                and (low == "takeout" or low.startswith("takeout-"))):
            continue
        folder_files = [(base, filename) for base, _, names in walk(folder) for filename in names]
        folder_media_count = sum(
            1 for _, filename in folder_files
            if Path(filename).suffix.casefold() in MEDIA_EXTS
        )
        pb = Progress(f"Manifest media {folder.name[:15]}", folder_media_count)
        for base, filename in folder_files:
            file_path = base / filename
            try:
                relative = file_path.relative_to(config.target_dir).as_posix()
                ext = Path(filename).suffix.casefold()
                stat = file_path.stat()
            except OSError as exc:
                msg(f"Manifest folder scan warning ({file_path}): {exc}", "warning")
                continue
            modified = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            album = detect_album(config.target_dir, file_path)
            entries.append(ManifestEntry(
                src="folder", archive=folder.name, path=relative, name=filename,
                ext=ext, size=stat.st_size, modified=modified, crc=None,
                album=album, is_json=(ext == ".json"),
            ))
            if ext in MEDIA_EXTS:
                pb.step()
        pb.done()

    ext_c = Counter(entry.ext or "<none>" for entry in entries)
    alb_m = Counter(entry.album or "<ROOT>" for entry in entries if entry.ext.casefold() in MEDIA_EXTS)
    alb_j = Counter(entry.album or "<ROOT>" for entry in entries if entry.is_json)
    j_pat = Counter()
    cols = defaultdict(list)
    j_ex, m_ex = [], []
    for entry in entries:
        cols[entry.name.lower()].append({"path": entry.path, "size": entry.size, "album": entry.album})
        if entry.is_json:
            if len(j_ex) < 40:
                j_ex.append(entry.path)
            lower = entry.name.lower()
            if ".supplemental-metadata" in lower:
                j_pat[lower[lower.index(".supplemental-metadata"):]] += 1
            elif lower.endswith(".json"):
                parts = entry.name.split(".")
                j_pat[("." + ".".join(parts[-2:]) if len(parts) >= 3 else ".json").lower()] += 1
        elif entry.ext.casefold() in MEDIA_EXTS and len(m_ex) < 40:
            m_ex.append(entry.path)

    repeated = {key: value for key, value in cols.items() if len(value) > 1}
    summary = ManifestSummary(
        target_dir=config.target_dir.resolve(), archives=archive_stats,
        total_entries=len(entries),
        total_media=sum(1 for entry in entries if entry.ext.casefold() in MEDIA_EXTS),
        total_json=sum(1 for entry in entries if entry.is_json),
        extensions=dict(ext_c.most_common()), json_patterns=dict(j_pat.most_common()),
        albums_media=dict(alb_m.most_common()), albums_json=dict(alb_j.most_common()),
        repeated_filename_count=len(repeated),
        sample_repeated_filenames=dict(sorted(repeated.items(), key=lambda pair: len(pair[1]), reverse=True)[:15]),
        sample_json_paths=j_ex, sample_media_paths=m_ex,
    )
    # Per-ZIP inventories are already cached and validated in SQLite. Avoid writing
    # a second full JSON copy of the complete manifest (unused by any reader).
    if archives:
        msg(
            f"Manifest inventory check: {cache_hits:,} ZIP part(s) reused, "
            f"{cache_rebuilds:,} rebuilt; {len(groups):,} logical Takeout export(s).",
            "success",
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
            "app_version", "src", "archive", "path", "name", "ext", "size", "modified", "crc", "album", "is_json"
        ])
        writer.writeheader()
        for e in entries:
            writer.writerow({
                "app_version": VER,
                **{
                    k: ("" if getattr(e, k) is None else getattr(e, k))
                    for k in ["src", "archive", "path", "name", "ext", "size", "modified", "crc", "album", "is_json"]
                },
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




# ----- Stage 2: metadata.csv Index -----



def find_metadata_csvs(config: Config, extra_roots: Optional[list[Path]] = None) -> list[Path]:
    """Find separately downloaded metadata.csv files at the selected root only.

    Takeout ZIPs and extracted Takeout subfolders are not searched for metadata.csv;
    the user downloads this inventory separately beside the archives.
    """
    # Google Takeout metadata.csv is downloaded separately into the selected target root.
    # Ignore extra_roots deliberately; never search extracted Takeout folders or ZIPs.
    roots = [config.target_dir]
    seen_roots, seen_files, found = set(), set(), []
    for root in roots:
        if not root.is_dir():
            continue
        root_key = str(root.resolve()).casefold()
        if root_key in seen_roots:
            continue
        seen_roots.add(root_key)
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for path in children:
            if not path.is_file():
                continue
            low = path.name.casefold()
            if not (low == METADATA_CSV_NAME or
                    (low.startswith("metadata") and low.endswith(".csv"))):
                continue
            key = str(path.resolve()).casefold()
            if key not in seen_files:
                seen_files.add(key)
                found.append(path)
    return sorted(found, key=lambda path: str(path).casefold())


def parse_metadata_stream(stream, source_file: str) -> list[MetadataRecord]:
    """Parse the original metadata inventory, preserving stable Google Photos IDs."""
    records = []
    for row_no, row in enumerate(csv.DictReader(stream), 2):
        values = {re.sub(r"[^a-z0-9]", "", str(key).casefold()): value for key, value in row.items()}

        def value(*names: str) -> str:
            for name in names:
                raw = values.get(re.sub(r"[^a-z0-9]", "", name.casefold()))
                if raw is not None and str(raw).strip():
                    return str(raw).strip()
            return ""

        filename = value("fileName", "filename", "name")
        name = filename.replace("\\", "/").rsplit("/", 1)[-1]
        ext = Path(name).suffix.casefold()
        if not name or not ext or ext in {".json", ".csv", ".txt", ".html", ".xml"}:
            continue
        MEDIA_EXTS.add(ext)
        raw_date = value("takenAt", "photoTakenTime", "creationTime", "dateTaken")
        taken_dt = parse_taken_dt(raw_date, value("timezoneOffsetMs", "timeZoneOffsetMs")) if raw_date else None
        try:
            size = int(float(value("sizeBytes", "size", "fileSize"))) if value("sizeBytes", "size", "fileSize") else None
        except (TypeError, ValueError, OverflowError):
            size = None
        records.append(MetadataRecord(
            source_file, row_no, name, size, value("sourceAlbumTitle", "albumTitle", "album"),
            taken_dt, value("mediaKey"), value("dedupKey"),
        ))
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
    """Read separately downloaded metadata.csv files; reuse parsed rows only on SHA match."""
    records: list[MetadataRecord] = []
    csv_files = find_metadata_csvs(config, extra_roots)
    store = get_state_store(config.target_dir)
    for csv_path in csv_files:
        try:
            digest = _sha256_path(csv_path)
            cached = store.load_metadata_cache(csv_path, digest)
            if cached is not None:
                records.extend(cached)
                continue
            with csv_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as stream:
                try:
                    source = csv_path.relative_to(config.target_dir).as_posix()
                except ValueError:
                    source = str(csv_path)
                parsed = parse_metadata_stream(stream, source)
            store.save_metadata_cache(csv_path, digest, parsed)
            records.extend(parsed)
        except (OSError, csv.Error, UnicodeError) as exc:
            msg(f"metadata.csv read warning ({csv_path.name}): {exc}", "warning")
    return records, csv_files




def index_metadata_records(records: list[MetadataRecord]) -> tuple[dict[str, list[tuple[Optional[datetime], Optional[int], str]]], int]:
    """Index every media row by exact filename; separately count rows with usable dates."""
    by_name = defaultdict(list)
    dated_rows = 0
    for record in records:
        by_name[record.name.casefold()].append((record.taken_dt, record.size, record.album))
        dated_rows += bool(record.taken_dt)
    return by_name, dated_rows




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




# ----- Persistent recovery checkpoint and Takeout part grouping -----

CHECKPOINT_SCHEMA = 1
TAKEOUT_PART_RE = re.compile(r"^(?P<group>.+)-(?P<part>\d{3,})$", re.IGNORECASE)


class RecoveryCheckpoint:
    """Atomic, human-readable run journal. Filesystem/archive verification remains authoritative."""

    def __init__(self, target_dir: Path):
        self.target_dir = target_dir.resolve()
        self.store = get_state_store(self.target_dir)
        self.path = self.store.path
        self.data = self._load()
        self.current_run: Optional[dict] = None

    def _load(self) -> dict:
        data = self.store.get_json("recovery_checkpoint")
        if isinstance(data, dict) and data.get("schema") == CHECKPOINT_SCHEMA:
            try:
                if str(Path(data.get("target_dir", "")).resolve()).casefold() == str(self.target_dir).casefold():
                    return data
            except (OSError, TypeError, ValueError):
                pass
        return {"schema": CHECKPOINT_SCHEMA, "app_version": VER,
                "target_dir": str(self.target_dir),
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "last_run": None, "previous_run": None}

    def save(self) -> None:
        self.data["app_version"] = VER
        self.data["updated_at"] = datetime.now().isoformat(timespec="seconds")
        self.store.set_json("recovery_checkpoint", self.data)

    def begin_run(self, workflow: str) -> None:
        previous = self.data.get("last_run")
        if previous:
            self.data["previous_run"] = previous
        self.current_run = {
            "run_id": hashlib.sha256(f"{datetime.now().isoformat()}|{workflow}|{os.getpid()}".encode()).hexdigest()[:24],
            "workflow": workflow,
            "status": "in_progress",
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": None,
            "last_stage": None,
            "stages": {},
            "archives": {},
        }
        self.data["last_run"] = self.current_run
        self.save()

    def stage_started(self, name: str) -> None:
        if self.current_run is None:
            return
        self.current_run["last_stage"] = name
        self.current_run["stages"][name] = {
            "status": "in_progress",
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }
        self.store.record_stage(self.current_run["run_id"], self.current_run["workflow"], name,
                                "in_progress", self.current_run["stages"][name],
                                self.current_run.get("started_at"))
        self.save()

    def stage_completed(self, name: str) -> None:
        if self.current_run is None:
            return
        item = self.current_run["stages"].setdefault(name, {})
        item.update({"status": "completed", "finished_at": datetime.now().isoformat(timespec="seconds")})
        self.store.record_stage(self.current_run["run_id"], self.current_run["workflow"], name,
                                "completed", item, self.current_run.get("started_at"))
        self.save()

    def stage_failed(self, name: str, error: str) -> None:
        if self.current_run is None:
            return
        item = self.current_run["stages"].setdefault(name, {})
        item.update({"status": "interrupted_or_failed", "error": str(error)[:1200],
                     "updated_at": datetime.now().isoformat(timespec="seconds")})
        self.store.record_stage(self.current_run["run_id"], self.current_run["workflow"], name,
                                "interrupted_or_failed", item, self.current_run.get("started_at"))
        self.save()

    def archive_progress(self, archive: Path, **details) -> None:
        if self.current_run is None:
            return
        existing = self.current_run["archives"].setdefault(archive.name, {})
        existing.update(details)
        existing["updated_at"] = datetime.now().isoformat(timespec="seconds")
        self.store.record_archive_progress(archive, **existing)
        self.save()

    def finish_run(self, status: str = "completed") -> None:
        if self.current_run is None:
            return
        self.current_run["status"] = status
        self.current_run["finished_at"] = datetime.now().isoformat(timespec="seconds")
        self.store.finish_run(self.current_run.get("run_id", ""), status)
        self.save()


def group_takeout_archives(archives: list[Path]) -> list[dict]:
    """Group numbered ZIP volumes by their shared export name; do not concatenate them."""
    groups: dict[str, list[tuple[Optional[int], Path]]] = defaultdict(list)
    for archive in archives:
        match = TAKEOUT_PART_RE.match(archive.stem)
        if match:
            group_name = match.group("group")
            part_number = int(match.group("part"))
        else:
            group_name = archive.stem
            part_number = None
        groups[group_name.casefold()].append((part_number, archive))

    result = []
    for _, members in sorted(groups.items()):
        members.sort(key=lambda pair: (pair[0] is None, pair[0] or 0, pair[1].name.casefold()))
        numbered = [number for number, _ in members if number is not None]
        numbered_set = set(numbered)
        # Takeout volume numbering starts at 001. We can detect gaps up to the
        # highest supplied part, but cannot infer a missing final part number.
        missing = [n for n in range(1, max(numbered) + 1) if n not in numbered_set] if numbered else []
        part_counts = Counter(numbered)
        duplicates = sorted(n for n, count in part_counts.items() if count > 1)
        result.append({
            "group": members[0][1].stem.rsplit("-", 1)[0] if members[0][0] is not None else members[0][1].stem,
            "archives": [path for _, path in members],
            "parts": numbered,
            "missing_parts_between_found": missing,
            "duplicate_parts": duplicates,
            "part_numbers_known": all(number is not None for number, _ in members),
        })
    return result


def _path_stat_record(path: Path) -> dict:
    """Return the inexpensive filesystem signature used to validate a saved fingerprint."""
    st = path.stat()
    return {
        "observed_size": int(st.st_size),
        "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))),
        "ctime_ns": int(getattr(st, "st_ctime_ns", int(st.st_ctime * 1_000_000_000))),
        "st_dev": int(getattr(st, "st_dev", 0) or 0),
        "st_ino": int(getattr(st, "st_ino", 0) or 0),
    }


def _fingerprint_file(path: Path, chunk_size: int = 4 * 1024 * 1024) -> dict:
    """Read an existing file once, calculating SHA-256 and CRC32 together.

    The before/after stat comparison rejects a fingerprint if another process
    changes the file while it is being read.
    """
    before = _path_stat_record(path)
    sha = hashlib.sha256()
    crc = 0
    actual_size = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            sha.update(chunk)
            crc = zlib.crc32(chunk, crc)
            actual_size += len(chunk)
    after = _path_stat_record(path)
    if before != after or actual_size != after["observed_size"]:
        raise OSError(f"File changed while fingerprinting: {path}")
    return {
        **after,
        "sha256": sha.hexdigest(),
        "actual_crc32": f"{crc & 0xFFFFFFFF:08X}",
    }


def _archive_key(archive: Path) -> str:
    return str(archive.resolve()).casefold()


def _same_cached_file(record: dict, path: Path, stat_record: dict) -> bool:
    """Match unchanged files by normalized path+stat without resolving the path again."""
    signature_keys = ("observed_size", "mtime_ns", "ctime_ns", "st_dev", "st_ino")
    if any(record.get(key) != stat_record.get(key) for key in signature_keys):
        return False
    current_key = os.path.normcase(os.path.abspath(str(path))).casefold()
    cached_key = os.path.normcase(os.path.abspath(str(record.get("output_path", "")))).casefold()
    if current_key == cached_key:
        return True
    # Windows exposes the file index through st_ino; an in-place move/rename on
    # the same volume retains it. Do not infer identity when the platform reports 0.
    return bool(stat_record.get("st_ino") and stat_record.get("st_dev") == record.get("st_dev"))


def _fingerprint_cache_key(archive: Path, member: zipfile.ZipInfo) -> tuple[str, str]:
    return _archive_key(archive), member.filename


def _csv_expected_sizes(csv_map: Optional[dict], filename: str, album: Optional[str]) -> set[int]:
    """Return only unambiguous metadata.csv byte sizes for this media file."""
    if not csv_map:
        return set()
    candidates = csv_map.get((filename or "").casefold(), [])
    if not candidates:
        return set()
    normalize = lambda value: re.sub(r"\s*\(\d+\)\s*$", "", (value or "")).strip().casefold()
    album_key = normalize(album or "")
    selected = candidates
    if len(candidates) > 1 and album_key:
        album_matches = [row for row in candidates if normalize(row[2]) == album_key]
        if album_matches:
            selected = album_matches
    sizes = {int(row[1]) for row in selected if len(row) > 1 and row[1] is not None and int(row[1]) > 0}
    # Never choose among conflicting sizes for a repeated filename.
    if len(candidates) > 1 and len(sizes) != 1:
        return set()
    return sizes


def _crc32_file(path: Path, chunk_size: int = 256 * 1024) -> tuple[int, dict]:
    """Read an immutable sidecar once and return CRC32 plus a stable stat signature.

    JSON sidecars are small and immutable; CRC is sufficient to compare them to
    their ZIP entry. Avoid computing SHA-256 as well, which was redundant work.
    """
    before = _path_stat_record(path)
    crc = 0
    actual_size = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            crc = zlib.crc32(chunk, crc)
            actual_size += len(chunk)
    after = _path_stat_record(path)
    if before != after or actual_size != after["observed_size"]:
        raise OSError(f"File changed while checking CRC: {path}")
    return crc & 0xFFFFFFFF, after


def _verify_existing_member(
    store: StateStore,
    cache: dict[tuple[str, str], dict],
    pending_saves: list[dict],
    archive: Path,
    member: zipfile.ZipInfo,
    path: Path,
    *,
    allow_fingerprint: bool = True,
    stat_record: Optional[dict] = None,
    expected_sizes: Optional[set[int]] = None,
    allow_size_changed_final: bool = False,
) -> str:
    """Fast first-pass check of existing output files.

    For media, the common legacy case is handled using only filename/album
    matching plus the manifest's expected uncompressed size and a small stat
    signature. It deliberately does NOT read every image/video to calculate
    SHA-256/CRC. A content hash is produced during extraction itself, or on
    exceptional paths where a changed file must be investigated.

    Small immutable JSON sidecars receive an exact CRC check when no reusable
    record exists. Media with a different size is sent to batched ExifTool
    structural validation; it is not immediately re-extracted because embedded
    date writes can legitimately change size and CRC.
    """
    key = _fingerprint_cache_key(archive, member)
    archive_key, member_name = key
    if stat_record is None:
        try:
            stat_record = _path_stat_record(path)
        except OSError:
            return "missing"
    if int(stat_record.get("observed_size", 0)) <= 0:
        return "invalid"

    ext = Path(member.filename).suffix.casefold()
    is_media = ext in MEDIA_EXTS
    is_json = ext == ".json"
    expected_crc = f"{member.CRC:08X}"
    observed_size = stat_record["observed_size"]
    cached = cache.get(key)
    csv_sizes = expected_sizes or set()

    if (cached and cached.get("expected_size") == member.file_size
            and str(cached.get("expected_crc32", "")).upper() == expected_crc
            and _same_cached_file(cached, path, stat_record)):
        cached_status = cached.get("validation_status")
        reusable = (
            cached_status in ("zip_crc_verified", "metadata_structurally_verified")
            or (cached_status == "size_match_fast" and observed_size == int(member.file_size))
            or (cached_status == "metadata_size_match_fast" and observed_size in csv_sizes)
            or (cached_status == "size_changed_present" and is_media and allow_size_changed_final)
        )
        if reusable:
            # Reuse the saved stat signature; no file-content read is required.
            if str(cached.get("output_path", "")).casefold() != str(path).casefold():
                cached["output_path"] = str(path)
                pending_saves.append(dict(cached))
            return "present_size_changed" if cached_status == "size_changed_present" else "verified"
        if cached_status in ("needs_structural_validation", "validation_inconclusive", "size_mismatch_preserved"):
            if is_media and allow_size_changed_final:
                cached["validation_status"] = "size_changed_present"
                cache[key] = cached
                pending_saves.append(dict(cached))
                return "present_size_changed"
            return "needs_structural_validation"

    # Legacy, already-flattened media: size match is the fast acceptance test.
    # Save a stat-only signature now; do not read GBs of existing media to hash it.
    if is_media:
        if observed_size == int(member.file_size):
            status = "size_match_fast"
        elif observed_size in csv_sizes:
            status = "metadata_size_match_fast"
        elif allow_size_changed_final:
            # At the exact expected album destination, a size change is not proof
            # of a missing/corrupt file: earlier metadata stamping can change size.
            # Preserve it and let the normal metadata read/write stage validate it.
            status = "size_changed_present"
        else:
            return "invalid"  # staging should still match the original ZIP exactly
        record = {
            "archive_key": archive_key, "member_name": member_name,
            "output_path": str(path), **stat_record,
            "sha256": "", "actual_crc32": "",
            "expected_size": int(member.file_size),
            "expected_crc32": expected_crc,
            "validation_status": status,
        }
        cache[key] = record
        pending_saves.append(dict(record))
        return "present_size_changed" if status == "size_changed_present" else "verified"

    # JSON sidecars are immutable. Verify size first, then read only CRC32 once.
    # SHA-256 is unnecessary for matching an immutable archive member here.
    if is_json:
        if observed_size != int(member.file_size):
            return "invalid"
        try:
            actual_crc, measured_stat = _crc32_file(path, chunk_size=256 * 1024)
        except (OSError, ValueError):
            return "inconclusive"
        if f"{actual_crc:08X}" != expected_crc:
            return "invalid"
        record = {
            "archive_key": archive_key, "member_name": member_name,
            "output_path": str(path), **measured_stat,
            "sha256": "", "actual_crc32": f"{actual_crc:08X}",
            "expected_size": int(member.file_size),
            "expected_crc32": expected_crc,
            "validation_status": "zip_crc_verified",
        }
        cache[key] = record
        pending_saves.append(dict(record))
        return "verified"

    # Other immutable non-media entries are not retained after flattening in
    # normal runs; if encountered, keep the stricter exact comparison.
    if observed_size != int(member.file_size):
        return "invalid"
    try:
        measured = _fingerprint_file(path)
    except (OSError, ValueError):
        return "inconclusive"
    if measured["actual_crc32"] != expected_crc:
        return "invalid"
    record = {
        "archive_key": archive_key, "member_name": member_name,
        "output_path": str(path), **measured,
        "expected_size": int(member.file_size),
        "expected_crc32": expected_crc,
        "validation_status": "zip_crc_verified",
    }
    cache[key] = record
    pending_saves.append(dict(record))
    return "verified"



def _make_extraction_fingerprint(
    archive: Path, member: zipfile.ZipInfo, path: Path, sha256: str, crc32: int,
) -> dict:
    """Build a trusted fingerprint from hashes collected during atomic extraction."""
    stat_record = _path_stat_record(path)
    return {
        "archive_key": _archive_key(archive), "member_name": member.filename,
        "output_path": str(path), **stat_record, "sha256": sha256,
        "actual_crc32": f"{crc32:08X}", "expected_size": int(member.file_size),
        "expected_crc32": f"{member.CRC:08X}", "validation_status": "zip_crc_verified",
    }

def _stage_tag(archive: Path) -> str:
    readable = re.sub(r"[^A-Za-z0-9._-]+", "_", archive.stem)[:48].strip("._-") or "archive"
    digest = hashlib.sha1(archive.name.casefold().encode("utf-8")).hexdigest()[:8]
    return f"_stage_{readable}_{digest}"


def _member_album_keys(rel: Path) -> list[str]:
    """Return the canonical album for a ZIP member, not every wrapper folder."""
    album = _album_from_directory_components(list(rel.parts[:-1]))
    return [album.casefold()] if album else []


def _json_collision_alias(filename: str) -> str:
    """Normalize unique_dest collision suffixes such as name_1.json/name (1).json."""
    path = Path(filename)
    if path.suffix.casefold() != ".json":
        return filename.casefold()
    stem = re.sub(r"(?:_\d+|\s*\(\d+\))$", "", path.stem, flags=re.IGNORECASE)
    return f"{stem}{path.suffix}".casefold()


class FlattenedAlbumIndex:
    """Index the target root, then recursively index only recognized album trees and JSON.

    It does not crawl the entire target tree. Each non-reserved direct child
    is treated as an album folder and indexed beneath that folder; the dedicated
    json tree is indexed separately. File stats are fetched lazily.
    """
    _RESERVED = {
        "json", "bin", "manifest_cache", "__pycache__",
        ".git", ".venv", "venv", "duplicates",
    }

    def __init__(self, target_dir: Path):
        self.target_dir = target_dir.resolve()
        self.album_dirs: dict[str, Path] = {}
        self.wrapper_dirs: list[Path] = []
        self.media: dict[tuple[str, str], list[Path]] = defaultdict(list)
        self.media_by_stem: dict[tuple[str, str, str], list[Path]] = defaultdict(list)
        self.json_by_filename: dict[str, list[Path]] = defaultdict(list)
        self.json_by_normalized_name: dict[str, list[Path]] = defaultdict(list)
        self.file_stat: dict[str, dict] = {}
        self.stage_dirs: list[Path] = []
        self.takeout_dirs: list[Path] = []
        self.metadata_files: list[Path] = []
        self.album_counts: Counter[str] = Counter()
        self.archived_json_count = 0
        self.scan_errors: list[str] = []

        try:
            with os.scandir(self.target_dir) as root_entries:
                entries = list(root_entries)
        except OSError as exc:
            self.scan_errors.append(str(exc))
            entries = []

        for entry in entries:
            path = Path(entry.path)
            low = entry.name.casefold()
            try:
                if entry.is_file(follow_symlinks=False):
                    if low == METADATA_CSV_NAME or (low.startswith("metadata") and low.endswith(".csv")):
                        self.metadata_files.append(path)
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if low.startswith("_stage_"):
                    self.stage_dirs.append(path)
                    continue
                if low == "takeout" or low.startswith("takeout-"):
                    self.takeout_dirs.append(path)
                    continue
                if low == "json":
                    # Older runs may have stored sidecars flat or in album subfolders.
                    # Scan only this dedicated JSON tree, never the entire target.
                    try:
                        for base, dirs, files in os.walk(path):
                            dirs[:] = sorted(dirs, key=str.casefold)
                            for filename in files:
                                if not filename.casefold().endswith(".json"):
                                    continue
                                json_path = Path(base) / filename
                                self.json_by_filename[filename.casefold()].append(json_path)
                                self.json_by_normalized_name[_json_collision_alias(filename)].append(json_path)
                                self.archived_json_count += 1
                    except OSError as exc:
                        self.scan_errors.append(f"{path}: {exc}")
                    continue
                if low in self._RESERVED:
                    continue

                # A direct child folder is the album folder produced by flatten_items.
                self.album_dirs[low] = path
                # Only classify a directory as an old extraction wrapper when it
                # actually contains a Takeout/Google Photos subtree. Album folders
                # are never probed as wrappers for every archive entry.
                try:
                    if (path / "Takeout").is_dir() or (path / "Google Photos").is_dir():
                        self.wrapper_dirs.append(path)
                except OSError:
                    pass
                indexed_paths: set[str] = set()
                # Expected output is target/<album>/<filename>. Walk only this
                # known album subtree so older nested/duplicates layouts are found.
                for base, dirs, files in os.walk(path):
                    dirs[:] = sorted(dirs, key=str.casefold)
                    for filename in files:
                        child_path = Path(base) / filename
                        path_key = os.path.normcase(os.path.abspath(str(child_path))).casefold()
                        if path_key in indexed_paths:
                            continue
                        indexed_paths.add(path_key)
                        ext_key = child_path.suffix.casefold()
                        if ext_key == ".json":
                            self.json_by_filename[filename.casefold()].append(child_path)
                            self.json_by_normalized_name[_json_collision_alias(filename)].append(child_path)
                            continue
                        if ext_key not in MEDIA_EXTS:
                            continue
                        filename_key = filename.casefold()
                        stem_key = child_path.stem.casefold()
                        self.media[(low, filename_key)].append(child_path)
                        self.media_by_stem[(low, ext_key, stem_key)].append(child_path)
                        numbered = re.fullmatch(r"(.+)_\d+", stem_key)
                        if numbered:
                            self.media_by_stem[(low, ext_key, numbered.group(1))].append(child_path)
                        self.album_counts[entry.name] += 1
            except OSError as exc:
                self.scan_errors.append(f"{path}: {exc}")

        self.stage_dirs.sort(key=lambda p: str(p).casefold())
        self.takeout_dirs.sort(key=lambda p: str(p).casefold())
        self.metadata_files.sort(key=lambda p: str(p).casefold())

    def stat_for(self, path: Path) -> Optional[dict]:
        key = os.path.normcase(os.path.abspath(str(path))).casefold()
        cached = self.file_stat.get(key)
        if cached is not None:
            return cached
        try:
            st = path.stat()
        except OSError:
            return None
        record = {
            "observed_size": int(st.st_size),
            "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))),
            "ctime_ns": int(getattr(st, "st_ctime_ns", int(st.st_ctime * 1_000_000_000))),
            "st_dev": int(getattr(st, "st_dev", 0) or 0),
            "st_ino": int(getattr(st, "st_ino", 0) or 0),
        }
        self.file_stat[key] = record
        return record

    def find_stage_file(self, stage_root: Path, rel: Path) -> Optional[Path]:
        candidate = stage_root / rel
        try:
            return candidate if candidate.is_file() else None
        except OSError:
            return None

    def find_media(self, album: str, filename: str, expected_size: Optional[int] = None) -> list[Path]:
        album_key = (album or "Unsorted").casefold()
        exact = list(self.media.get((album_key, filename.casefold()), []))
        if exact:
            return exact
        stem, ext = Path(filename).stem.casefold(), Path(filename).suffix.casefold()
        variants = list(dict.fromkeys(self.media_by_stem.get((album_key, ext, stem), [])))
        if len(variants) == 1:
            return variants
        if expected_size is not None:
            sized = [path for path in variants if (self.stat_for(path) or {}).get("observed_size") == expected_size]
            if len(sized) == 1:
                return sized
        return []

    def find_json(self, filename: str) -> list[Path]:
        exact = self.json_by_filename.get(filename.casefold(), [])
        normalized = self.json_by_normalized_name.get(_json_collision_alias(filename), [])
        return list(dict.fromkeys([*exact, *normalized]))

    def find_json_for_archive_member(
        self, member_filename: str, album: str, related_media_names: list[str] | None = None,
    ) -> list[Path]:
        """Match an archive sidecar against previously archived JSON naming variants.

        Earlier GTMO JSONIndex matching allowed a media file such as photo.jpg to
        use photo.jpg.json, photo.json, or photo.jpg.supplemental-metadata.json.
        The JSON archive step preserved the *matched sidecar's* original name,
        which may therefore differ from the JSON member name in the ZIP. This
        method recreates that same candidate set and also handles unique_dest()
        collision suffixes such as _1 and (1).
        """
        candidate_names: list[str] = [Path(member_filename).name]
        media_names = list(related_media_names or [])

        name = Path(member_filename).name
        lower = name.casefold()
        suffixes = (
            ".supplemental-metadata(3).json", ".supplemental-metadata(2).json",
            ".supplemental-metadata(1).json", ".supplemental-metadata.json", ".json",
        )
        for suffix in suffixes:
            if lower.endswith(suffix):
                base = name[:-len(suffix)]
                if base:
                    if Path(base).suffix.casefold() in MEDIA_EXTS:
                        media_names.append(base)
                    else:
                        # A JSON name without a media extension can still be
                        # associated with the flattened/archive media by stem.
                        album_key = (album or "Unsorted").casefold()
                        stem = re.sub(r"(?:\s*\(\d+\)|_\d+)$", "", Path(base).stem, flags=re.I).casefold()
                        for media_ext in MEDIA_EXTS:
                            for path in self.media_by_stem.get((album_key, media_ext, stem), []):
                                media_names.append(path.name)
                break

        for media_name in dict.fromkeys(media_names):
            candidate_names.extend(_candidate_sidecar_names(media_name))

        paths: list[Path] = []
        seen: set[str] = set()
        for candidate_name in candidate_names:
            candidate_alias = _json_collision_alias(candidate_name)
            for path in self.json_by_filename.get(candidate_name.casefold(), []):
                key = os.path.normcase(os.path.abspath(str(path))).casefold()
                if key not in seen:
                    seen.add(key)
                    paths.append(path)
            for path in self.json_by_normalized_name.get(candidate_alias, []):
                key = os.path.normcase(os.path.abspath(str(path))).casefold()
                if key not in seen:
                    seen.add(key)
                    paths.append(path)
        return paths

def _matching_final_candidates(
    target_dir: Path, stage_hint: Path, rel: Path, member: zipfile.ZipInfo,
    final_index: Optional[FlattenedAlbumIndex] = None,
    related_media_names: Optional[list[str]] = None,
) -> list[Path]:
    """Find an existing item in its expected flattened album before staging.

    For a ZIP path Takeout/Google Photos/<Album>/.../file.jpg, flatten_items
    writes target/<Album>/file.jpg. The first album folder under Google Photos
    is authoritative; the deeper original subfolders are intentionally dropped.
    """
    parts = list(rel.parts)
    google_index = next((i for i, value in enumerate(parts)
                         if value.casefold() == "google photos"), None)
    album = parts[google_index + 1] if google_index is not None and google_index + 1 < len(parts) else None
    if album is None:
        album_keys = _member_album_keys(rel)
        album = album_keys[0] if album_keys else "Unsorted"

    candidates: list[Path] = []
    ext = rel.suffix.casefold()
    if ext in MEDIA_EXTS:
        album_dir = (final_index.album_dirs.get(album.casefold()) if final_index else None)
        if album_dir is None:
            # Resolve case-insensitively on the filesystem without scanning the tree.
            try:
                with os.scandir(target_dir) as root_entries:
                    album_dir = next((Path(entry.path) for entry in root_entries
                                      if entry.is_dir(follow_symlinks=False)
                                      and entry.name.casefold() == album.casefold()), None)
            except OSError:
                album_dir = None
        if album_dir is not None and final_index is not None:
            candidates.extend(final_index.find_media(album, rel.name, member.file_size))
        elif album_dir is not None:
            candidates.append(album_dir / rel.name)
    elif ext == ".json":
        if final_index is not None:
            candidates.extend(final_index.find_json_for_archive_member(
                rel.name, album, related_media_names
            ))
        archived = target_dir / "json" / rel.name
        candidates.append(archived)
        album_dir = final_index.album_dirs.get(album.casefold()) if final_index else (target_dir / album)
        if album_dir is not None:
            candidates.append(album_dir / rel.name)

    # Previous unflattened layouts are checked only at their expected archive-relative
    # location and beneath known direct wrapper folders; no recursive file crawl.
    raw = target_dir / rel
    candidates.append(raw)
    if final_index is not None:
        for wrapper in final_index.wrapper_dirs:
            candidates.append(wrapper / rel)

    unique: dict[str, Path] = {}
    for candidate in candidates:
        unique[os.path.normcase(os.path.abspath(str(candidate))).casefold()] = candidate
    return list(unique.values())

def inspect_target_structure(target_dir: Path) -> dict:
    """Perform a root-only startup assessment; media contents are checked later."""
    archives = discover_archives(target_dir)
    groups = group_takeout_archives(archives)
    store = get_state_store(target_dir)
    checkpoint = store.get_json("recovery_checkpoint")

    stage_dirs: list[Path] = []
    takeout_dirs: list[Path] = []
    metadata_files: list[Path] = []
    potential_albums: list[tuple[str, int]] = []
    archived_json = -1
    scan_errors: list[str] = []
    try:
        with os.scandir(target_dir) as root_entries:
            for entry in root_entries:
                try:
                    low = entry.name.casefold()
                    if entry.is_file(follow_symlinks=False):
                        if low == METADATA_CSV_NAME or (low.startswith("metadata") and low.endswith(".csv")):
                            metadata_files.append(Path(entry.path))
                    elif entry.is_dir(follow_symlinks=False):
                        path = Path(entry.path)
                        if low.startswith("_stage_"):
                            stage_dirs.append(path)
                        elif low == "takeout" or low.startswith("takeout-"):
                            takeout_dirs.append(path)
                        elif low == "json":
                            # Presence is enough for startup; don't enumerate thousands of sidecars here.
                            archived_json = -1
                        elif low not in FlattenedAlbumIndex._RESERVED:
                            # Directory names are enough to infer likely album output folders.
                            potential_albums.append((entry.name, -1))
                except OSError as exc:
                    scan_errors.append(f"{entry.path}: {exc}")
    except OSError as exc:
        scan_errors.append(str(exc))

    return {
        "archives": archives, "groups": groups, "stage_dirs": stage_dirs,
        "takeout_dirs": takeout_dirs,
        "albums": sorted(potential_albums, key=lambda x: x[0].casefold()),
        "metadata_files": metadata_files, "archived_json": archived_json,
        "state_db_exists": store.path.is_file(),
        "audit_exists": (target_dir / AUDIT_FILE_NAME).is_file(),
        "summary_exists": (target_dir / SUMMARY_FILE_NAME).is_file(),
        "manifest_cache_count": store.count_rows("manifest_cache"),
        "checkpoint": checkpoint, "scan_errors": scan_errors,
    }

def show_recovery_assessment(target_dir: Path) -> None:
    """Brief startup diagnosis; actual decisions are made by per-file verification."""
    try:
        state = inspect_target_structure(target_dir)
    except OSError as exc:
        msg(f"Recovery scan could not inspect the target folder: {exc}", "warning")
        return
    has_evidence = bool(state["archives"] or state["stage_dirs"] or state["takeout_dirs"] or
                        state["albums"] or state["metadata_files"] or state["archived_json"] == -1 or
                        state.get("state_db_exists"))
    if not has_evidence:
        return
    groups = state["groups"]
    stage_count = len(state["stage_dirs"])
    album_count = len(state["albums"])
    say(f"\n  {C}{B}TARGET STRUCTURE / RECOVERY CHECK{R}")
    say(f"    Takeout ZIP parts: {len(state['archives']):,} across {len(groups):,} export group(s)")
    say(f"    Existing extracted Takeout folders: {len(state['takeout_dirs']):,}")
    say(f"    Staging folders: {stage_count:,}")
    say(f"    Potential flattened album folders: {album_count:,} (contents checked only during workflow)")
    say(f"    metadata.csv files detected: {len(state['metadata_files']):,}")
    say(f"    Cached ZIP inventories in state.db: {state.get('manifest_cache_count', 0):,}")
    say(f"    Central state database: {'present' if state.get('state_db_exists') else 'not yet created'}")
    say(f"    Archived JSON folder: {'present' if state['archived_json'] == -1 else 'not present'}")
    say(f"    Previous audit/summary: {'yes' if state['audit_exists'] and state['summary_exists'] else 'not both present'}")
    checkpoint = state.get("checkpoint") or {}
    last_run = checkpoint.get("last_run") or {}
    previous_run = checkpoint.get("previous_run") or {}
    candidate = last_run if last_run else previous_run
    if candidate:
        status = candidate.get("status", "unknown")
        last_stage = candidate.get("last_stage") or "not recorded"
        say(f"    Checkpoint: {status}; last stage: {last_stage}")
    elif state["archives"] and (state["stage_dirs"] or state["albums"] or state["takeout_dirs"]):
        say("    Checkpoint: none found; previous work will be inferred from files and archive contents")
    for group in groups:
        if group["missing_parts_between_found"]:
            missing_text = ", ".join(f"{n:03d}" for n in group["missing_parts_between_found"])
            msg(f"Takeout part gap in {group['group']}: missing {missing_text}", "warning")
        if group.get("duplicate_parts"):
            duplicate_text = ", ".join(f"{n:03d}" for n in group["duplicate_parts"])
            msg(f"Duplicate Takeout part number(s) in {group['group']}: {duplicate_text}", "warning")
        if len(group["archives"]) > 1:
            parts = ", ".join(f"{n:03d}" for n in group["parts"])
            msg(f"Recognized one Takeout export with {len(group['archives'])} ZIP parts ({parts}); parts remain separate archives.", "info")
    msg("GTMO checks target/<album>/<file> first, then staging and raw extraction paths; only missing entries are extracted.", "info")


# ----- Stage 3: Extract -----




def _extract_zip_member_atomic(zf: zipfile.ZipFile, member: zipfile.ZipInfo, destination: Path) -> tuple[int, int, str]:
    """Extract one ZIP member to a .partial sibling and publish only after CRC verification."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".partial")
    try:
        partial.unlink(missing_ok=True)
        crc = 0
        size = 0
        sha = hashlib.sha256()
        with zf.open(member, "r") as source, partial.open("wb") as output:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                size += len(chunk)
                crc = zlib.crc32(chunk, crc)
                sha.update(chunk)
            output.flush()
            os.fsync(output.fileno())
        crc &= 0xFFFFFFFF
        if size != member.file_size or crc != member.CRC:
            raise zipfile.BadZipFile(
                f"Extracted entry verification failed (size {size}/{member.file_size}, "
                f"CRC {crc:08X}/{member.CRC:08X})."
            )
        os.replace(partial, destination)
        return size, crc, sha.hexdigest()
    except Exception:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
        raise



def extract_archives(
    config: Config, sevenzip: Optional[SevenZip], archives: list[Path],
    recovery: Optional[RecoveryCheckpoint] = None,
    csv_map: Optional[dict] = None,
) -> list[Path]:
    """Reconcile ZIP parts against final album output, archived JSON and staging.

    Each archive central directory is loaded once. Existing media are resolved
    by the album derived from Takeout/Google Photos/<album>/ and basename. The
    target root itself is not recursively crawled: only album subtrees, the
    dedicated json tree and known staging roots are inspected. Media changed by
    prior metadata writes are preserved for normal date verification; only
    genuinely missing media/sidecars are extracted to .partial and CRC-checked.
    """
    staging_dirs: list[Path] = []
    store = get_state_store(config.target_dir)
    album_filter = config.album_filter.strip().casefold() if config.album_filter else None
    archive_groups = group_takeout_archives(archives)
    group_by_archive = {path.name: group["group"] for group in archive_groups for path in group["archives"]}

    # Index only the expected flattened layout: target/<album>/<file>.
    # This replaces the earlier recursive crawl of the entire target tree.
    final_output_index = FlattenedAlbumIndex(config.target_dir)
    has_prior_layout = bool(final_output_index.media or final_output_index.stage_dirs
                            or final_output_index.takeout_dirs)

    # Read each ZIP central directory once and keep its ZipInfo records for both
    # the quick reconciliation pass and targeted extraction lookups.
    archive_members: dict[Path, list[zipfile.ZipInfo]] = {}
    total_relevant = 0
    for archive in archives:
        try:
            with zipfile.ZipFile(archive, "r") as zf:
                members = [member for member in zf.infolist() if not member.is_dir()]
            archive_members[archive] = members
            for member in members:
                rel = safe_member_path(member.filename)
                if rel is None or rel.name.casefold() == METADATA_CSV_NAME:
                    continue
                ext = rel.suffix.casefold()
                if ext not in MEDIA_EXTS and ext != ".json":
                    continue
                if album_filter and ext in MEDIA_EXTS and album_filter not in _member_album_keys(rel):
                    continue
                total_relevant += 1
        except (OSError, zipfile.BadZipFile) as exc:
            raise RuntimeError(f"Cannot read Takeout archive {archive.name}: {exc}") from exc

    # Build a cross-part media-name index. Google Takeout may store a sidecar as
    # photo.json while the corresponding media is photo.jpg; the older JSONIndex
    # intentionally supports that relationship. Keep the mapping at export/album
    # scope so sidecars split into a different ZIP part can still be matched.
    group_media_by_album: dict[str, dict[str, dict[str, list[str]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    for archive_path, members in archive_members.items():
        group_key = str(group_by_archive.get(archive_path.name, archive_path.stem)).casefold()
        album_map = group_media_by_album[group_key]
        for archive_member in members:
            media_rel = safe_member_path(archive_member.filename)
            if media_rel is None or media_rel.suffix.casefold() not in MEDIA_EXTS:
                continue
            if media_rel.name.casefold() == METADATA_CSV_NAME:
                continue
            media_album_keys = _member_album_keys(media_rel)
            media_album = media_album_keys[0] if media_album_keys else "unsorted"
            album_map[media_album].setdefault(media_rel.name.casefold(), []).append(media_rel.name)
            media_stem = re.sub(r"(?:\s*\(\d+\)|_\d+)$", "", media_rel.stem, flags=re.I).casefold()
            album_map[media_album].setdefault("#stem:" + media_stem, []).append(media_rel.name)

    def related_media_for_sidecar(group_key: str, album: str, sidecar_name: str) -> list[str]:
        """Resolve archive sidecar basename to possible media names across ZIP parts."""
        album_map = group_media_by_album.get(group_key.casefold(), {}).get((album or "unsorted").casefold(), {})
        lower = sidecar_name.casefold()
        suffixes = (
            ".supplemental-metadata(3).json", ".supplemental-metadata(2).json",
            ".supplemental-metadata(1).json", ".supplemental-metadata.json", ".json",
        )
        base = None
        for suffix in suffixes:
            if lower.endswith(suffix):
                base = sidecar_name[:-len(suffix)]
                break
        if not base:
            return []
        base_path = Path(base)
        if base_path.suffix.casefold() in MEDIA_EXTS:
            exact = album_map.get(base.casefold(), [])
            if exact:
                return list(dict.fromkeys(exact))
            stem = re.sub(r"(?:\s*\(\d+\)|_\d+)$", "", base_path.stem, flags=re.I).casefold()
        else:
            stem = re.sub(r"(?:\s*\(\d+\)|_\d+)$", "", base_path.stem, flags=re.I).casefold()
        return list(dict.fromkeys(album_map.get("#stem:" + stem, [])))

    # Discover persistent and older stage roots directly under the selected target.
    stage_map: dict[str, list[Path]] = {}
    stable_map: dict[str, Path] = {}
    for archive in archives:
        tag = re.sub(r"[^A-Za-z0-9._-]+", "_", archive.stem)[:48].strip("._-") or "archive"
        prefix = f"_stage_{tag}_".casefold()
        old = [p for p in final_output_index.stage_dirs if p.name.casefold().startswith(prefix)]
        try:
            old.extend(p for p in config.target_dir.glob(prefix + "*") if p.is_dir())
        except OSError:
            pass
        stable = config.target_dir / _stage_tag(archive)
        roots = list(dict.fromkeys([p for p in old if p.is_dir()] + ([stable] if stable.is_dir() else [])))
        stage_map[archive.name] = roots
        stable_map[archive.name] = stable
        for root in roots:
            if root not in staging_dirs:
                staging_dirs.append(root)

    fingerprint_cache = store.load_extraction_fingerprints()
    pending_fingerprint_saves: list[dict] = []
    pending_db_entries: list[tuple[Path, str, int, int, str, Optional[Path]]] = []
    pb = Progress(
        f"Check Takeout ({len(archives)} ZIP parts)",
        total_relevant,
    )
    group_totals: dict[str, Counter] = defaultdict(Counter)
    extracted_by_group: Counter[str] = Counter()

    # Counters distinguish files accepted by fast size/stat checks from files
    # requiring structural validation, extraction, or preservation as unknown.
    total_reused = 0
    total_extracted = 0
    total_extracted_relevant = 0
    total_repaired = 0
    total_unverified = 0
    invalid_json_candidates: dict[tuple[str, str], tuple[Path, zipfile.ZipInfo, Path]] = {}
    claimed_json_paths: set[str] = set()
    pending_extractions: list[tuple[Path, str, Path]] = []

    def save_batches(force: bool = False) -> None:
        if force or len(pending_db_entries) >= 250:
            if pending_db_entries:
                store.record_extraction_entries(pending_db_entries)
                pending_db_entries.clear()
        if force or len(pending_fingerprint_saves) >= 250:
            if pending_fingerprint_saves:
                store.save_extraction_fingerprints(pending_fingerprint_saves)
                pending_fingerprint_saves.clear()

    try:
        for archive in archives:
            roots = stage_map[archive.name]
            stable = stable_map[archive.name]
            archive_reused = archive_repaired = 0
            archive_flattened = archive_staged = archive_raw = 0
            archive_expected_media = archive_expected_json = 0
            archive_media_found = archive_json_found = 0
            archive_media_missing = archive_json_missing = 0
            archive_size_changed = 0

            def queue_entry(member: zipfile.ZipInfo, status: str, output_path: Optional[Path]) -> None:
                pending_db_entries.append((archive, member.filename, member.file_size, member.CRC, status, output_path))
                save_batches()

            members = archive_members[archive]
            if recovery:
                recovery.archive_progress(
                    archive, group=group_by_archive.get(archive.name, archive.stem),
                    status="in_progress", expected_entries=len(members),
                    verified_entries=0, extracted_entries=0, existing_outputs=0,
                )

            for index, member in enumerate(members, 1):
                rel = safe_member_path(member.filename)
                if rel is None or rel.name.casefold() == METADATA_CSV_NAME:
                    continue
                ext = rel.suffix.casefold()
                album_keys = _member_album_keys(rel)
                relevant = ext in MEDIA_EXTS or ext == ".json"
                if album_filter and ext in MEDIA_EXTS and album_filter not in album_keys:
                    continue
                if ext in MEDIA_EXTS:
                    archive_expected_media += 1
                elif ext == ".json":
                    archive_expected_json += 1
                if relevant:
                    pb.step()

                # On an already processed target, non-media archive documents are
                # not inputs to date processing and should not trigger re-extraction.
                if has_prior_layout and not relevant:
                    continue

                # FIRST inspect the target's final/raw extracted tree. This is
                # deliberately ahead of staging: a previous run may already
                # have flattened the media into target/<album>/<filename>, and
                # that completed output is more advanced than an older staging
                # copy. Never let a valid staging copy hide a valid flattened one.
                related_media_names = []
                if ext == ".json":
                    group_key = str(group_by_archive.get(archive.name, archive.stem)).casefold()
                    album_key = album_keys[0] if album_keys else "unsorted"
                    related_media_names = related_media_for_sidecar(group_key, album_key, rel.name)
                candidates = _matching_final_candidates(
                    config.target_dir, stable, rel, member, final_output_index,
                    related_media_names=related_media_names,
                )
                if ext == ".json":
                    candidates = [
                        path for path in candidates
                        if os.path.normcase(os.path.abspath(str(path))).casefold() not in claimed_json_paths
                    ]
                chosen: Optional[Path] = None
                chosen_status = ""
                pending_json_candidate: Optional[Path] = None
                for candidate in candidates:
                    stat_record = final_output_index.stat_for(candidate)
                    if stat_record is None:
                        try:
                            stat_record = _path_stat_record(candidate)
                        except OSError:
                            continue
                    expected_csv_sizes = (
                        _csv_expected_sizes(csv_map, rel.name, album_keys[0] if album_keys else "Unsorted")
                        if ext in MEDIA_EXTS else set()
                    )
                    result = _verify_existing_member(
                        store, fingerprint_cache, pending_fingerprint_saves,
                        archive, member, candidate, stat_record=stat_record,
                        expected_sizes=expected_csv_sizes, allow_size_changed_final=(ext in MEDIA_EXTS),
                    )
                    if result == "verified":
                        chosen, chosen_status = candidate, "verified"
                        break
                    if result == "present_size_changed" and ext in MEDIA_EXTS:
                        chosen, chosen_status = candidate, "size_changed_present"
                        break
                    if result in ("needs_structural_validation", "validation_inconclusive") and ext in MEDIA_EXTS:
                        # This is an older/uncertain final output, not a missing file.
                        # Preserve it for the normal metadata read stage.
                        chosen, chosen_status = candidate, "size_changed_present"
                        break
                    if ext == ".json" and result == "invalid":
                        # Replace a corrupt copy only when its name is the exact
                        # archive name or a unique_dest collision alias. An
                        # alternate sidecar naming variant may belong to a
                        # different media entry; never overwrite it blindly.
                        if _json_collision_alias(candidate.name) == _json_collision_alias(rel.name):
                            pending_json_candidate = candidate

                if chosen is not None and chosen_status in ("verified", "size_changed_present", "size_mismatch_preserved"):
                    album_name = album_keys[0] if album_keys else "unsorted"
                    album_dir = final_output_index.album_dirs.get(album_name.casefold())
                    if album_dir is not None and (
                        chosen.parent == album_dir or
                        (chosen.parent.name.casefold() == "duplicates" and chosen.parent.parent == album_dir)
                    ):
                        archive_flattened += 1
                    else:
                        archive_raw += 1
                    # The final/raw output already exists. Any same-member stage
                    # copy and interrupted .partial are redundant; remove them so
                    # media discovery cannot process both copies and flatten a
                    # duplicate such as filename_1.jpg.
                    for root in roots:
                        for redundant in (
                            final_output_index.find_stage_file(root, rel),
                            final_output_index.find_stage_file(root, rel.with_name(rel.name + ".partial")),
                        ):
                            if redundant is not None and redundant.exists():
                                try:
                                    redundant.unlink()
                                    total_repaired += 1
                                    archive_repaired += 1
                                except OSError as exc:
                                    raise RuntimeError(
                                        f"Cannot remove redundant staging copy {redundant}: {exc}"
                                    ) from exc
                    if ext == ".json":
                        claimed_json_paths.add(os.path.normcase(os.path.abspath(str(chosen))).casefold())
                        archive_json_found += 1
                    else:
                        archive_media_found += 1
                    total_reused += 1
                    archive_reused += 1
                    if chosen_status == "size_changed_present":
                        archive_size_changed += 1
                        queue_entry(member, "existing_flattened_size_changed_pending_normal_metadata_check", chosen)
                    else:
                        queue_entry(member, "present_in_existing_target_size_or_crc_verified", chosen)
                    continue

                # No acceptable final/raw output was found. Now inspect every
                # known staging root for the exact archive-relative path.
                staged_match_path: Optional[Path] = None
                staged_status = ""
                for root in roots:
                    staged = final_output_index.find_stage_file(root, rel)
                    partial = final_output_index.find_stage_file(root, rel.with_name(rel.name + ".partial"))
                    if partial is not None:
                        try:
                            partial.unlink()
                            total_repaired += 1
                            archive_repaired += 1
                        except OSError as exc:
                            raise RuntimeError(f"Cannot remove interrupted partial file {partial}: {exc}") from exc
                    if staged is None:
                        continue
                    staged_stat = final_output_index.stat_for(staged)
                    if staged_stat is None:
                        try:
                            staged_stat = _path_stat_record(staged)
                        except OSError:
                            continue
                    result = _verify_existing_member(
                        store, fingerprint_cache, pending_fingerprint_saves,
                        archive, member, staged, stat_record=staged_stat,
                    )
                    if result == "verified":
                        staged_match_path = staged
                        staged_status = result
                        break
                    # Staging is still an untouched archive extraction; its
                    # original size/CRC must match exactly. Unlike flattened
                    # output, a size-mismatched stage file is safe to replace.
                    if ext == ".json" or result in ("invalid", "missing", "needs_structural_validation", "validation_inconclusive"):
                        try:
                            staged.unlink()
                            total_repaired += 1
                            archive_repaired += 1
                        except OSError as exc:
                            raise RuntimeError(f"Cannot replace invalid staged file {staged}: {exc}") from exc

                if staged_match_path is not None:
                    # A verified legacy staged entry is promoted to its permanent
                    # destination. Never delete the source until the destination
                    # is published and independently checked.
                    if ext == ".json":
                        final_dest = config.target_dir / "json" / rel.name
                    else:
                        album_name = album_keys[0] if album_keys else "Unsorted"
                        final_dest = config.target_dir / album_name / rel.name
                    final_dest.parent.mkdir(parents=True, exist_ok=True)
                    if final_dest.exists():
                        # Existing destination is only accepted when byte-identical.
                        same = (final_dest.stat().st_size == staged_match_path.stat().st_size and
                                hashlib.sha256(final_dest.read_bytes()).digest() ==
                                hashlib.sha256(staged_match_path.read_bytes()).digest())
                        if not same:
                            raise RuntimeError(f"Cannot safely migrate staged entry; destination differs: {final_dest}")
                        staged_match_path.unlink()
                    else:
                        os.replace(staged_match_path, final_dest)
                    staged_match_path = final_dest
                    total_reused += 1
                    archive_reused += 1
                    archive_staged += 1
                    if ext == ".json":
                        claimed_json_paths.add(os.path.normcase(os.path.abspath(str(staged_match_path))).casefold())
                        archive_json_found += 1
                    else:
                        archive_media_found += 1
                    queue_entry(member, "legacy_staging_migrated_and_crc_verified", staged_match_path)
                    continue

                if pending_json_candidate is not None:
                    invalid_json_candidates[(archive.name.casefold(), member.filename.casefold())] = (
                        archive, member, pending_json_candidate
                    )
                    queue_entry(member, "pending_json_crc_restore", pending_json_candidate)
                    continue

                # No matching existing file at any recognized folder depth.
                # Do not create thousands of empty paths during the check pass;
                # only create the persistent stage directory when extraction begins.
                if ext == ".json":
                    dest = config.target_dir / "json" / rel.name
                else:
                    album_name = album_keys[0] if album_keys else "Unsorted"
                    dest = config.target_dir / album_name / rel.name
                pending_extractions.append((archive, member.filename, dest))
                if ext == ".json":
                    archive_json_missing += 1
                else:
                    archive_media_missing += 1
                queue_entry(member, "pending_extraction_after_fast_check", dest)

                if recovery and (index % 250 == 0 or index == len(members)):
                    recovery.archive_progress(
                        archive, group=group_by_archive.get(archive.name, archive.stem),
                        status="in_progress", expected_entries=len(members),
                        verified_entries=archive_reused, extracted_entries=0,
                        existing_outputs=archive_reused,
                        repaired_entries=archive_repaired, current_member=member.filename,
                    )

            if recovery:
                recovery.archive_progress(
                    archive, group=group_by_archive.get(archive.name, archive.stem),
                    status="existing_files_checked", expected_entries=len(members),
                    verified_entries=archive_reused, extracted_entries=0,
                    existing_outputs=archive_reused,
                    repaired_entries=archive_repaired,
                    stage_dirs=[str(path) for path in roots],
                )
            group_key = group_by_archive.get(archive.name, archive.stem).casefold()
            grouped = group_totals[group_key]
            grouped["parts"] += 1
            grouped["expected_media"] += archive_expected_media
            grouped["expected_json"] += archive_expected_json
            grouped["found_media"] += archive_media_found
            grouped["found_json"] += archive_json_found
            grouped["missing_media"] += archive_media_missing
            grouped["missing_json"] += archive_json_missing
            grouped["size_changed"] += archive_size_changed
            grouped["staged"] += archive_staged
            grouped["repaired"] += archive_repaired
            save_batches(force=True)

    except Exception as exc:
        try:
            save_batches(force=True)
        except Exception:
            pass
        if recovery:
            try:
                recovery.archive_progress(archive, status="interrupted_or_failed", error=str(exc)[:1200])
            except Exception:
                pass
        pb.done()
        raise RuntimeError(f"Existing album/staging verification stopped safely: {exc}") from exc

    # Report each logical Takeout once, aggregating all numbered ZIP parts.
    for group in archive_groups:
        group_name = str(group["group"])
        metrics = group_totals[group_name.casefold()]
        part_count = len(group["archives"])
        expected_media = metrics["expected_media"]
        expected_json = metrics["expected_json"]
        found_media = metrics["found_media"]
        found_json = metrics["found_json"]
        missing_media = metrics["missing_media"]
        missing_json = metrics["missing_json"]
        missing_total = missing_media + missing_json
        missing_parts = group.get("missing_parts_between_found", [])
        parts_note = f", missing ZIP parts {','.join(f'{n:03d}' for n in missing_parts)}" if missing_parts else ""
        msg(
            f"Takeout {group_name} ({part_count} parts): "
            f"media {found_media:,}/{expected_media:,}; JSON {found_json:,}/{expected_json:,}; "
            f"missing {missing_total:,}; changed {metrics['size_changed']:,}; "
            f"repaired {metrics['repaired']:,}{parts_note}.",
            "success" if missing_total == 0 and not missing_parts else "warning",
        )

    # JSON sidecars are immutable. Only mismatched sidecars are reread/restored.
    for (archive_key, member_key), (archive_path, member, candidate) in invalid_json_candidates.items():
        msg(f"Restoring mismatched JSON sidecar: {candidate.name}", "warning")
        with zipfile.ZipFile(archive_path, "r") as zf:
            info = zf.getinfo(member.filename)
            candidate.parent.mkdir(parents=True, exist_ok=True)
            size, crc, sha256 = _extract_zip_member_atomic(zf, info, candidate)
        record = _make_extraction_fingerprint(archive_path, member, candidate, sha256, crc)
        fingerprint_cache[_fingerprint_cache_key(archive_path, member)] = record
        pending_fingerprint_saves.append(dict(record))
        store.record_extraction_entry(archive_path, member.filename, member.file_size, member.CRC,
                                      "restored_json_crc_verified", candidate)
        total_repaired += 1
        total_reused += 1

    # Extract only missing/invalid entries. The extraction stream computes SHA-256
    # and CRC32 while writing the .partial file, so no reread is needed afterward.
    if pending_extractions:
        missing_examples = []
        for archive_path, member_name, _ in pending_extractions[:5]:
            rel_missing = safe_member_path(member_name)
            if rel_missing is None:
                continue
            album_keys_missing = _member_album_keys(rel_missing)
            album_missing = album_keys_missing[0] if album_keys_missing else "Unsorted"
            missing_examples.append(str(config.target_dir / album_missing / rel_missing.name))
        msg(
            f"Extracting {len(pending_extractions):,} genuinely missing archive entries. "
            f"Expected flattened path examples: {' | '.join(missing_examples)}",
            "stage",
        )
        extraction_pb = Progress("Extracting missing files", len(pending_extractions))
        by_archive: dict[Path, list[tuple[str, Path]]] = defaultdict(list)
        for archive_path, member_name, dest_path in pending_extractions:
            by_archive[archive_path].append((member_name, dest_path))

        for archive_path, entries in by_archive.items():
            stage_root = stable_map[archive_path.name]
            if stage_root not in staging_dirs:
                staging_dirs.append(stage_root)
            db_batch: list[tuple[Path, str, int, int, str, Optional[Path]]] = []
            fingerprint_batch: list[dict] = []
            try:
                with zipfile.ZipFile(archive_path, "r") as zf:
                    for member_name, dest_path in entries:
                        member = zf.getinfo(member_name)
                        dest_path.parent.mkdir(parents=True, exist_ok=True)
                        size, crc, sha256 = _extract_zip_member_atomic(zf, member, dest_path)
                        record = _make_extraction_fingerprint(archive_path, member, dest_path, sha256, crc)
                        fingerprint_cache[_fingerprint_cache_key(archive_path, member)] = record
                        fingerprint_batch.append(dict(record))
                        db_batch.append((archive_path, member.filename, member.file_size, member.CRC,
                                         "extracted_and_crc_verified", dest_path))
                        extraction_pb.step()
                        total_extracted += 1
                        if Path(member.filename).suffix.casefold() in MEDIA_EXTS | {".json"}:
                            total_extracted_relevant += 1
                        if len(db_batch) >= 250:
                            store.record_extraction_entries(db_batch)
                            db_batch.clear()
                        if len(fingerprint_batch) >= 250:
                            store.save_extraction_fingerprints(fingerprint_batch)
                            fingerprint_batch.clear()
                if db_batch:
                    store.record_extraction_entries(db_batch)
                if fingerprint_batch:
                    store.save_extraction_fingerprints(fingerprint_batch)
                group_key = str(group_by_archive.get(archive_path.name, archive_path.stem)).casefold()
                extracted_by_group[group_key] += len(entries)
                if recovery:
                    recovery.archive_progress(
                        archive_path, group=group_by_archive.get(archive_path.name, archive_path.stem),
                        status="verified", expected_entries=None, extracted_entries=len(entries),
                    )
            except Exception as exc:
                if db_batch:
                    try: store.record_extraction_entries(db_batch)
                    except Exception: pass
                if fingerprint_batch:
                    try: store.save_extraction_fingerprints(fingerprint_batch)
                    except Exception: pass
                if recovery:
                    recovery.archive_progress(archive_path, status="interrupted_or_failed_during_extract", error=str(exc)[:1200])
                extraction_pb.done()
                raise RuntimeError(f"Extraction of missing entries stopped safely: {exc}") from exc
        extraction_pb.done()
        for group in archive_groups:
            group_name = str(group["group"])
            extracted_count = extracted_by_group[group_name.casefold()]
            if extracted_count:
                msg(
                    f"Takeout {group_name} ({len(group['archives'])} parts): "
                    f"extracted {extracted_count:,} missing entries; CRC verified.",
                    "success",
                )
    else:
        msg("All expected media and JSON files already exist; no extraction required.", "success")
        if recovery:
            for archive_path in archives:
                recovery.archive_progress(
                    archive_path, group=group_by_archive.get(archive_path.name, archive_path.stem),
                    status="verified", reused_existing_files=True,
                )

    save_batches(force=True)
    if pending_fingerprint_saves:
        store.save_extraction_fingerprints(pending_fingerprint_saves)
        pending_fingerprint_saves.clear()

    # The initial reconciliation pass accounted for each media/JSON entry.
    # New extraction entries were CRC-checked while streaming. Existing flattened
    # media with metadata-altered sizes are preserved for the normal date/metadata
    # readback stage; no duplicate full-file ExifTool validation pass is run here.
    audit_expected = total_relevant
    audit_accounted = total_reused + total_extracted_relevant + total_unverified
    audit_ok = audit_accounted == audit_expected and total_unverified == 0
    pb.done()
    msg(
        f"Takeout check: {audit_accounted:,}/{audit_expected:,} entries accounted; "
        f"{total_reused:,} reused, {total_extracted:,} extracted, "
        f"{total_repaired:,} repaired, {total_unverified:,} unverified.",
        "success" if audit_ok else "warning",
    )
    return staging_dirs


# ----- Stage 4: Discover Media & Hash -----

def discover_media(config: Config, scan_roots: list[Path]) -> tuple[list[MediaItem], int]:
    items, json_count = [], 0
    album_filter = config.album_filter.strip().casefold() if config.album_filter else None
    seen_paths = set()
    source_ids = get_state_store(config.target_dir).load_source_identity_by_output_path()
    directory_count = 0
    for root_index, root in enumerate(scan_roots, 1):
        msg(f"Scanning folder {root_index}/{len(scan_roots)}: {root.name}", "stage")
        for dp, dirs, files in walk(root):
            directory_count += 1
            if directory_count == 1 or directory_count % 25 == 0:
                msg(f"Scanning {root.name} · {directory_count:,} folders · {len(items):,} media found", "stage")
            dirs[:] = [d for d in dirs if d.casefold() not in ("duplicates", "json") and
                       (dp.resolve() != config.target_dir.resolve() or not d.casefold().startswith("_stage_"))]
            for filename in files:
                ext = Path(filename).suffix.casefold()
                fp = dp / filename
                if ext == ".json":
                    json_count += 1
                    continue
                if ext not in MEDIA_EXTS:
                    continue
                key = os.path.normcase(os.path.abspath(str(fp))).casefold()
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
                identity = source_ids.get(key, {})
                items.append(MediaItem(
                    path=fp, orig_path=fp, rel_path=rel, name=filename,
                    stem=Path(filename).stem, ext=ext, album=album, size=size,
                    source_name=identity.get("name"), source_size=identity.get("size"),
                    source_crc=identity.get("crc"),
                ))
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
            item = futures[future]
            try:
                results.append((item, future.result()))
            except (OSError, PermissionError, RuntimeError) as exc:
                detail = f"Duplicate-check hash failed; file retained and not treated as a duplicate: {exc}"
                mark_item_error(item, ERR_HASH, detail)
                msg(f"{item.name}: {detail}", "warning")
            except Exception as exc:
                detail = f"Unexpected duplicate-check failure; file retained: {type(exc).__name__}: {exc}"
                mark_item_error(item, ERR_HASH, detail)
                msg(f"{item.name}: {detail}", "warning")
            finally:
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
    """Indexes JSON sidecars by directory/album and precomputes name lookup tables."""

    def __init__(self, target_dir: Path, roots: list[Path]):
        self.target_dir = target_dir
        self.by_dir: dict[str, list[Path]] = defaultdict(list)
        self.by_album: dict[str, list[Path]] = defaultdict(list)
        self._dir_lookup: dict[str, tuple[dict[str, list[Path]], list[str]]] = {}
        self._album_lookup: dict[str, tuple[dict[str, list[Path]], list[str]]] = {}
        # Sidecars already archived by GTMO live under target/json, which is
        # intentionally excluded from album scans. Index that archive separately
        # so date resolution can reuse it without walking the whole target tree.
        self._global_json_lookup: tuple[dict[str, list[Path]], list[str]] = ({}, [])
        self._global_json_aliases: dict[str, list[Path]] = defaultdict(list)
        seen = set()
        for root in roots:
            root_key = str(root.resolve()).casefold()
            if root_key in seen or not root.exists():
                continue
            seen.add(root_key)
            for directory, dirs, files in walk(root):
                dirs[:] = [name for name in dirs if name.casefold() not in ("json", "duplicates")
                           and (directory.resolve() != target_dir.resolve() or not name.casefold().startswith("_stage_"))]
                dir_key = str(directory.resolve()).casefold()
                album_key = (detect_album(target_dir, directory) or "").casefold()
                for filename in files:
                    if filename.casefold().endswith(".json"):
                        path = directory / filename
                        self.by_dir[dir_key].append(path)
                        if album_key:
                            self.by_album[album_key].append(path)
        self._dir_lookup = {key: self._make_lookup(paths) for key, paths in self.by_dir.items()}
        self._album_lookup = {key: self._make_lookup(paths) for key, paths in self.by_album.items()}

        archived_json_root = target_dir / "json"
        archived_json_paths: list[Path] = []
        if archived_json_root.is_dir():
            for directory, dirs, files in walk(archived_json_root):
                dirs.sort(key=str.casefold)
                files.sort(key=str.casefold)
                for filename in files:
                    if filename.casefold().endswith(".json") and not filename.casefold().endswith(".partial"):
                        path = directory / filename
                        archived_json_paths.append(path)
                        self._global_json_aliases[_json_collision_alias(filename)].append(path)
        self._global_json_lookup = self._make_lookup(archived_json_paths)

    @staticmethod
    def _make_lookup(paths: list[Path]) -> tuple[dict[str, list[Path]], list[str]]:
        names: dict[str, list[Path]] = defaultdict(list)
        for path in paths:
            names[path.name.casefold()].append(path)
        return dict(names), sorted(names)

    def _match(self, lookup: Optional[tuple[dict[str, list[Path]], list[str]]], media_path: Path) -> Optional[Path]:
        if not lookup:
            return None
        names, sorted_names = lookup
        for candidate_name in _candidate_sidecar_names(media_path.name):
            matches = names.get(candidate_name, [])
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                # Multiple same-name sidecars in an album are ambiguous; never pick arbitrarily.
                return None
        stem_prefix = Path(media_path.name).stem.casefold()[:24]
        if len(stem_prefix) >= 12:
            position = bisect.bisect_left(sorted_names, stem_prefix)
            prefix_matches = []
            while position < len(sorted_names) and sorted_names[position].startswith(stem_prefix):
                prefix_matches.extend(names[sorted_names[position]])
                position += 1
            unique_paths = {str(path.resolve()).casefold(): path for path in prefix_matches}
            if len(unique_paths) == 1:
                return next(iter(unique_paths.values()))
        return None

    def _match_archived_json(self, media_path: Path) -> Optional[Path]:
        """Find a unique archived sidecar, including unique_dest collision names."""
        names, _ = self._global_json_lookup
        for candidate_name in _candidate_sidecar_names(media_path.name):
            exact = list(names.get(candidate_name, []))
            alias = list(self._global_json_aliases.get(_json_collision_alias(candidate_name), []))
            paths = {str(path.resolve()).casefold(): path for path in (*exact, *alias)}
            if len(paths) == 1:
                return next(iter(paths.values()))
            if len(paths) > 1:
                # Do not guess between archived sidecars with the same alias.
                return None
        # Prefix fallback is deliberately limited to a unique result.
        return self._match(self._global_json_lookup, media_path)

    def find(self, media_path: Path, album: Optional[str], orig_path: Optional[Path] = None) -> Optional[Path]:
        for candidate in (media_path, orig_path):
            if candidate:
                directory_key = str(candidate.parent.resolve()).casefold()
                hit = self._match(self._dir_lookup.get(directory_key), candidate)
                if hit:
                    return hit
        album_key = (album or detect_album(self.target_dir, orig_path or media_path) or "").casefold()
        if album_key:
            hit = self._match(self._album_lookup.get(album_key), orig_path or media_path)
            if hit:
                return hit
        # Previously archived JSON sidecars are global to the target, not
        # necessarily co-located with their album media.
        return self._match_archived_json(orig_path or media_path)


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
    media_roots: list[Path] = field(default_factory=list)


@dataclass(frozen=True)
class AndroidIndexRoot:
    """Minimal path context for Android transfers; sidecar indexing is not needed."""
    target_dir: Path


@dataclass
class AndroidTransferRecord:
    """Per-file Android transfer outcome retained for the unified audit."""
    item: MediaItem
    remote_path: str
    selection_status: str = "eligible"
    transfer_status: str = "pending"
    local_sha256: str = ""
    remote_sha256: str = ""
    integrity_status: str = "not_attempted"
    timestamp_expected: str = ""
    timestamp_actual: str = ""
    timestamp_status: str = "not_attempted"
    media_scan_status: str = "not_attempted"
    source_delete_status: str = "not_attempted"
    error: str = ""
    device_serial: str = ""


@dataclass
class AndroidTransferPlan:
    """Frozen selection and source inventory for one resumable ADB transfer run."""
    repair_plan: RepairPlan
    adb_path: Path
    device_serial: str
    destination: str
    cutoff_date: Optional[date]
    initial_batch_size: int
    records: list[AndroidTransferRecord]
    accounts: list[MetadataAccount]
    transfer_loop_enabled: bool = False
    inter_batch_wait_seconds: int = 60
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    batches_completed: int = 0
    stopped_reason: str = ""


@dataclass
class PipelineContext:
    """State passed between reusable GTMO operation blocks."""
    config: Config
    mode: str
    stats: RunStats = field(default_factory=RunStats)
    state: dict = field(default_factory=dict)


@dataclass(frozen=True)
class WorkflowRecipe:
    """An ordered selection of named operation blocks."""
    name: str
    blocks: tuple[str, ...]


@dataclass(frozen=True)
class OperationBlock:
    """One reusable operation that can be composed into multiple workflows."""
    name: str
    handler: Callable[[PipelineContext], None]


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
        if dp_norm == str(config.target_dir.resolve()).lower() or dp.name.casefold() in ("json",):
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
    """Resolve dates in priority order, reusing the pre-resolved external lookup."""
    from_csv = from_fn = from_json = from_exif = unresolved = 0
    need_json = []

    pb = Progress("Checking metadata.csv + names", len(items))
    for it in items:
        pb.step()
        pre = getattr(it, "_pre_resolved_external", None)
        if pre:
            dt, source, match_kind, match_warning, sidecar = pre
            it.csv_match, it.csv_warning = match_kind, match_warning
            if sidecar:
                it.sidecar_path = sidecar
            if dt is not None:
                it.capture_dt, it.date_source = dt, source
                if source == DateSource.CSV:
                    from_csv += 1
                elif source == DateSource.FILENAME:
                    from_fn += 1
                elif source == DateSource.JSON:
                    from_json += 1
                continue
        else:
            dt_csv, match_kind, match_warning = lookup_csv_match(csv_map, *_item_csv_identity(it), it.album)
            it.csv_match, it.csv_warning = match_kind, match_warning
            if dt_csv:
                it.capture_dt, it.date_source = dt_csv, DateSource.CSV
                from_csv += 1
                continue
            if dt := extract_filename_date(it.name):
                it.capture_dt, it.date_source = dt, DateSource.FILENAME
                from_fn += 1
                continue
        need_json.append(it)
    pb.done()

    pb = Progress("Reading JSON timestamps", len(need_json))
    need_exif = []
    for it in need_json:
        pb.step()
        # A pre-resolved JSON lookup was already read in the cache-validation pass.
        pre = getattr(it, "_pre_resolved_external", None)
        if pre and pre[1] == DateSource.JSON and pre[0] is not None:
            it.capture_dt, it.date_source = pre[0], DateSource.JSON
            it.sidecar_path = pre[4]
            from_json += 1
            continue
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

def mark_item_error(item: MediaItem, code: int, detail: str) -> None:
    """Preserve the first error code while retaining every stage-specific detail."""
    if not item.error_code:
        item.error_code = code
    if detail:
        item.error_detail = " | ".join(part for part in (item.error_detail, detail) if part)


def _date_field_tag_names(fields: dict[str, list[datetime]]) -> set[str]:
    return {key.rsplit(":", 1)[-1] for key, values in fields.items() if values}


def _embedded_field_matches(key: str, value: datetime, expected: datetime) -> bool:
    """Compare IPTC split date/time components at their actual stored precision."""
    group, _, leaf = key.rpartition(":")
    if group.casefold() == "iptc":
        if leaf in ("DateCreated", "DigitalCreationDate"):
            return value.date() == expected.date()
        if leaf in ("TimeCreated", "DigitalCreationTime"):
            return value.time().replace(microsecond=0) == expected.time().replace(microsecond=0)
    return abs((value - expected).total_seconds()) <= 2.0


def embedded_date_fields_match(fields: dict[str, list[datetime]], expected: datetime, is_video: bool) -> bool:
    """True only when all present date tags agree and the format's core date families exist."""
    flat = [(key, value) for key, values in fields.items() for value in values]
    if not flat:
        return False
    if any(not _embedded_field_matches(key, value, expected) for key, value in flat):
        return False

    names = _date_field_tag_names(fields)
    capture_names = {"DateTimeOriginal", "SubSecDateTimeOriginal", "DateCreated", "CreationDate"}
    create_names = {"CreateDate", "SubSecCreateDate", "DateTimeDigitized", "DigitalCreationDate", "MediaCreateDate", "TrackCreateDate"}
    modify_names = {"ModifyDate", "SubSecModifyDate", "MediaModifyDate", "TrackModifyDate"}

    # Photos must have all three conventional date dimensions. Video containers
    # vary, so require a creation/capture date and a modification date family.
    if is_video:
        return bool(names & (capture_names | create_names)) and bool(names & modify_names)
    return bool(names & capture_names) and bool(names & create_names) and bool(names & modify_names)


def serialize_embedded_date_fields(fields: dict[str, list[datetime]]) -> str:
    """Compact, audit-friendly representation of every recognized embedded date field."""
    payload = {key: [value.isoformat(sep=" ") for value in values]
               for key, values in sorted(fields.items()) if values}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def filesystem_date_snapshot(path: Optional[Path]) -> tuple[str, str]:
    """Read Windows creation and filesystem modification timestamps for auditing."""
    if not path or not path.exists():
        return "", ""
    try:
        st = path.stat()
        if os.name == "nt":
            created_ts = getattr(st, "st_birthtime", st.st_ctime)
            created = datetime.fromtimestamp(created_ts).isoformat(sep=" ")
        else:
            created = "not_supported"
        modified = datetime.fromtimestamp(st.st_mtime).isoformat(sep=" ")
        return created, modified
    except (OSError, OverflowError, ValueError):
        return "", ""


def filesystem_date_alignment(item: MediaItem) -> tuple[Optional[bool], Optional[bool]]:
    """Preview whether Windows creation and filesystem modification dates match capture date."""
    if not item.capture_dt:
        return None, None

    def aligned(raw: str) -> Optional[bool]:
        if not raw or raw == "not_supported":
            return None
        try:
            actual = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return None
        return abs((actual - item.capture_dt).total_seconds()) <= 2.0

    created_raw = getattr(item, "_filesystem_created_before", "")
    modified_raw = getattr(item, "_filesystem_modified_before", "")
    created = aligned(created_raw) if os.name == "nt" else None
    modified = aligned(modified_raw)
    return created, modified


def write_metadata(
    items: list[MediaItem],
    exiftool: ExifTool,
    write_video: bool,
    embedded_dates: dict[str, datetime],
) -> tuple[set[str], int, int]:
    """Normalize all supported embedded date fields, not just the first date found."""
    candidates = [it for it in items if it.capture_dt]
    pending_photos, pending_videos = [], []
    unchanged = 0
    pb = Progress("Checking all embedded date fields", len(candidates))
    for item in candidates:
        if item.media_type == MediaType.VIDEO and not write_video:
            item.metadata_write_status = "not_requested"
            item.metadata_verify_status = "not_required"
            pb.step()
            continue
        if item.media_type not in (MediaType.PHOTO, MediaType.VIDEO):
            item.metadata_write_status = "not_supported"
            item.metadata_verify_status = "not_required"
            pb.step()
            continue

        current_fields = getattr(item, "_embedded_date_fields_before", {})
        if embedded_date_fields_match(current_fields, item.capture_dt, item.media_type == MediaType.VIDEO):
            item.metadata_write_status = "already_correct"
            item.metadata_verify_status = "verified"
            item.embedded_date_after = item.capture_dt
            item._embedded_date_fields_after = current_fields
            unchanged += 1
            pb.step()
            continue

        item.metadata_write_status = "pending"
        item.metadata_verify_status = "pending"
        pair = (item.path, item.capture_dt)
        (pending_videos if item.media_type == MediaType.VIDEO else pending_photos).append(pair)
    pb.done()

    total_pending = len(pending_photos) + len(pending_videos)
    pb = Progress("Writing normalized embedded dates", total_pending)
    failed = exiftool.write_dates(pending_photos, is_video=False, on_progress=pb.step)
    failure_details = dict(getattr(exiftool, "last_errors", {}))
    failed_video = exiftool.write_dates(pending_videos, is_video=True, on_progress=pb.step)
    failed.update(failed_video)
    failure_details.update(getattr(exiftool, "last_errors", {}))
    pb.done()

    for item in candidates:
        if item.metadata_write_status != "pending":
            continue
        key = os.path.normcase(os.path.abspath(str(item.path))).casefold()
        if key in failed:
            item.metadata_write_status = "failed"
            item.metadata_verify_status = "not_run"
            item.metadata_write_error = failure_details.get(key, "ExifTool reported a write failure; no diagnostic was returned.")
            mark_item_error(item, ERR_METADATA_WRITE, f"Embedded metadata write failed: {item.metadata_write_error}")
        else:
            item.metadata_write_status = "written"
            item.metadata_verify_status = "pending"
    return failed, total_pending - len(failed), unchanged


def verify_written_metadata(
    items: list[MediaItem], exiftool: ExifTool,
) -> set[str]:
    """Read back every recognized embedded date field and verify consistency."""
    written = [item for item in items if item.metadata_write_status == "written" and item.path]
    if not written:
        return set()

    msg("Verify dates", "stage")
    pb = Progress("Reading back embedded date fields", len(written))
    if hasattr(exiftool, "read_date_fields"):
        actual_by_path = exiftool.read_date_fields(
            [item.path for item in written], on_progress=lambda count: pb.step(count), fast=False
        )
    else:
        # Protocol-compatible fallback for third-party ExifTool adapters.
        simple = exiftool.read_dates([item.path for item in written], on_progress=lambda count: pb.step(count))
        actual_by_path = {key: {"DateTimeOriginal": [value]} for key, value in simple.items()}
    pb.done()

    failed: set[str] = set()
    for item in written:
        key = os.path.normcase(os.path.abspath(str(item.path))).casefold()
        actual_fields = actual_by_path.get(key, {})
        item._embedded_date_fields_after = actual_fields
        all_values = [(tag, value) for tag, values in actual_fields.items() for value in values]
        mismatches = [
            f"{tag}={actual.isoformat(sep=' ')}"
            for tag, actual in all_values
            if not _embedded_field_matches(tag, actual, item.capture_dt)
        ]
        if not embedded_date_fields_match(actual_fields, item.capture_dt, item.media_type == MediaType.VIDEO):
            item.metadata_verify_status = "failed"
            if mismatches:
                item.metadata_verify_error = "Date fields differ from the resolved capture date: " + "; ".join(mismatches[:12])
            elif not all_values:
                item.metadata_verify_error = "ExifTool readback returned no recognized embedded date fields."
            else:
                item.metadata_verify_error = "One or more required date-field families are missing after writing."
        else:
            item.metadata_verify_status = "verified"
            preferred = next((value for tag, value in all_values
                              if tag.rsplit(":", 1)[-1] in ("DateTimeOriginal", "SubSecDateTimeOriginal", "CreationDate", "CreateDate")), None)
            item.embedded_date_after = preferred or item.capture_dt
            continue
        failed.add(key)
        mark_item_error(item, ERR_METADATA_VERIFY, f"Embedded metadata verification failed: {item.metadata_verify_error}")
    return failed


def sync_filesystem_timestamps(items: list[MediaItem]) -> tuple[int, int]:
    """Attempt filesystem timestamps for every resolved file, regardless of EXIF outcome."""
    fully_synced = modified_synced = 0
    pb = Progress("Synchronizing filesystem timestamps", len(items))
    for item in items:
        pb.step()
        if not item.capture_dt:
            continue
        if not item.path or not item.path.exists():
            item.filesystem_modified_status = "failed"
            item.filesystem_created_status = "not_attempted" if os.name == "nt" else "not_applicable"
            item.synced_ok = False
            item.filesystem_error = "Media file is missing at timestamp synchronization."
            mark_item_error(item, ERR_FILESYSTEM_MODIFIED, item.filesystem_error)
            continue

        created_aligned, modified_aligned = filesystem_date_alignment(item)
        # Validate the real filesystem values first. Leave already-correct timestamps untouched.
        if modified_aligned is True and (created_aligned is True or os.name != "nt"):
            item.filesystem_modified_status = "synced"
            item.filesystem_created_status = "synced" if os.name == "nt" else "not_applicable"
            item.filesystem_error = ""
            item._filesystem_created_after, item._filesystem_modified_after = filesystem_date_snapshot(item.path)
            item.synced_ok = True
            modified_synced += 1
            fully_synced += 1
            continue

        modified, created, detail = sync_os_timestamps_detailed(item.path, item.capture_dt)
        item.filesystem_modified_status = modified
        item.filesystem_created_status = created
        item.filesystem_error = detail
        item._filesystem_created_after, item._filesystem_modified_after = filesystem_date_snapshot(item.path)
        item.synced_ok = modified == "synced" and created in ("synced", "not_applicable")
        if modified == "synced":
            modified_synced += 1
        else:
            mark_item_error(item, ERR_FILESYSTEM_MODIFIED, detail or "Filesystem modification time failed.")
        if created == "failed":
            mark_item_error(item, ERR_WINDOWS_CREATED, detail or "Windows creation time failed.")
        if item.synced_ok:
            fully_synced += 1
    pb.done()
    return fully_synced, modified_synced


def archive_json_sidecars(
    items: list[MediaItem], json_index: JSONIndex, target_dir: Path, move_json: bool = True,
) -> int:
    """Archive every matched sidecar, whether or not its media date was resolved."""
    if not move_json:
        return 0
    json_dir = target_dir / "json"
    moved = 0
    pb = Progress("Archiving JSON sidecars", len(items))
    for item in items:
        pb.step()
        if not item.path or not item.path.exists():
            continue
        sidecar = json_index.find(item.path, item.album, item.orig_path)
        item.sidecar_path = sidecar
        if not sidecar or not sidecar.exists():
            continue
        try:
            json_dir.mkdir(parents=True, exist_ok=True)
            try:
                archived = sidecar.resolve().is_relative_to(json_dir.resolve())
            except (OSError, ValueError):
                archived = False
            if archived:
                item.sidecar_archived = True
                continue
            dest = unique_dest(json_dir, sidecar.name)
            shutil.move(str(sidecar), str(dest))
            item.sidecar_path, item.sidecar_archived = dest, True
            moved += 1
        except OSError as exc:
            detail = f"JSON sidecar archive failed ({sidecar.name}): {exc}"
            mark_item_error(item, ERR_JSON_ARCHIVE, detail)
            msg(detail, "warning")
    pb.done()
    return moved




# ----- Stage 9: List.csv -----

def _make_list_row(idx: int, manifest_entry: ManifestEntry, csv_map: dict) -> ListRow:
    """Build one deterministic worklist row from one media manifest entry."""
    name = manifest_entry.name or ""
    ext = (manifest_entry.ext or "").lower()
    album = manifest_entry.album or "Unsorted"
    archive = manifest_entry.archive or ""
    rel_path = manifest_entry.path or ""
    size = manifest_entry.size
    crc = manifest_entry.crc or ""
    target_dt = None
    date_source = ""
    notes = []

    dt_csv = lookup_csv_date(csv_map, name, size, album)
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

    needs_attention = target_dt is None
    status = "needs_check" if target_dt else "missing_date"
    return ListRow(
        item_id=idx, needs_attention=needs_attention, status=status,
        date_source=date_source, target_date=target_dt, current_date=target_dt,
        name=name, ext=ext, album=album, archive=archive, rel_path=rel_path,
        size=size, crc=crc, notes=";".join(notes),
    )


def _worklist_row_matches_manifest(row: ListRow, entry: ManifestEntry) -> bool:
    """Reject a partial saved row if its identity no longer matches the manifest."""
    return (
        row.name.casefold() == (entry.name or "").casefold()
        and row.ext.casefold() == (entry.ext or "").casefold()
        and row.archive.casefold() == (entry.archive or "").casefold()
        and row.rel_path.replace("\\", "/").casefold() == (entry.path or "").replace("\\", "/").casefold()
        and row.album.casefold() == (entry.album or "Unsorted").casefold()
        and row.size == entry.size
        and (row.crc or "").upper() == (entry.crc or "").upper()
    )


def build_list_rows(
    manifest_rows: list[ManifestEntry], csv_map: dict,
    album_filter: Optional[str] = None,
    state_store: Optional[StateStore] = None,
    fingerprint: Optional[str] = None,
    batch_size: int = 250,
) -> list[ListRow]:
    """Build/recover the media worklist with incremental SQLite commits.

    The fingerprint covers the complete manifest plus metadata.csv SHA-256 values.
    Saved rows are reused only when their position and manifest identity still match.
    On interruption, at most the uncommitted batch is recomputed.
    """
    norm_filter = album_filter.strip().casefold() if album_filter else None
    media = [entry for entry in manifest_rows
             if not entry.is_json and (entry.ext or "").casefold() in MEDIA_EXTS
             and (not norm_filter or (entry.album or "").strip().casefold() == norm_filter)]

    saved: dict[int, ListRow] = {}
    if state_store is not None and fingerprint:
        state_store.begin_worklist_build(fingerprint, len(media))
        saved = state_store.load_partial_worklist(fingerprint, len(media))
        # Validate saved identities before reusing them. Any stale/corrupt row is rebuilt.
        for index in list(saved):
            if not _worklist_row_matches_manifest(saved[index], media[index - 1]):
                del saved[index]

    rows_by_index = dict(saved)
    pb = Progress("Building / resuming work list", len(media))
    if saved:
        pb.step(len(saved))
        msg(f"Resuming work list: {len(saved):,}/{len(media):,} rows already saved in state.db", "success")

    pending: list[ListRow] = []
    commit_size = max(1, int(batch_size))
    for idx, entry in enumerate(media, 1):
        if idx in rows_by_index:
            continue
        row = _make_list_row(idx, entry, csv_map)
        rows_by_index[idx] = row
        pending.append(row)
        if state_store is not None and fingerprint and len(pending) >= commit_size:
            state_store.save_partial_worklist_batch(fingerprint, pending)
            pending.clear()
        pb.step()

    if state_store is not None and fingerprint and pending:
        state_store.save_partial_worklist_batch(fingerprint, pending)
    pb.done()

    rows = [rows_by_index[index] for index in range(1, len(media) + 1)]
    rows.sort(key=lambda row: (0 if row.needs_attention else 1, row.item_id))
    if state_store is not None and fingerprint:
        state_store.save_worklist(fingerprint, rows)
        msg(f"Work list saved and verified in state.db ({len(rows):,} media rows)", "success")
    return rows






# ----- Logging -----



def write_preflight_summary(config: Config, stats: RunStats) -> Path:
    """Write a compact preview with separate Google Photos and Takeout totals."""
    config.report_dir.mkdir(parents=True, exist_ok=True)
    path = config.report_dir / SUMMARY_FILE_NAME
    expected = stats.metadata_unique_records or stats.metadata_rows
    resolved = stats.from_csv + stats.from_fn
    pct = resolved / stats.source_media * 100 if stats.source_media else 0.0
    lines = [
        f"{APP} {VER} — FULL TAKEOUT DRY PREVIEW",
        f"Completed: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Target: {config.target_dir}", "",
        f"Takeout ZIP archives/parts: {stats.zips:,}",
        f"Logical Takeout export groups: {stats.takeout_groups:,}",
        f"Missing numbered ZIP parts detected: {stats.missing_takeout_parts:,}",
        f"Takeout media entries inventoried: {stats.source_media:,}",
        f"JSON sidecars inventoried: {stats.jsons:,}",
        "",
        "GOOGLE PHOTOS BENCHMARK",
        f"Unique Google Photos media records: {expected:,}",
        f"Takeout media entries: {stats.source_media:,}",
        f"Count above Google Photos benchmark: {stats.source_media - expected:+,}",
        f"Minimum-count check: {'PASS' if stats.source_media >= expected else 'FAIL — LIVE will be blocked'}",
        f"metadata.csv files found outside ZIPs: {stats.metadata_csv_files:,}",
        f"metadata.csv media rows read: {stats.metadata_rows:,}",
        f"metadata.csv rows with valid dates: {stats.metadata_dated_rows:,}",
        "",
        "DATE RESOLUTION PROJECTION — ALL TAKEOUT MEDIA",
        f"Dates identified from metadata.csv: {stats.from_csv:,}",
        f"Dates identified from filenames: {stats.from_fn:,}",
        f"Dates currently resolved: {resolved:,} / {stats.source_media:,} Takeout media entries ({pct:.2f}%)",
        f"Media awaiting JSON/embedded date checks during LIVE: {stats.unresolved:,}",
        "Additional media are not discarded: they remain in the date-correction and Android-transfer inventories.",
        "",
        "No media files have been changed.",
        "Every additional/unmatched media file remains eligible for date correction and Android transfer.",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def print_summary(config: Config, stats: RunStats, label: str) -> None:
    is_preview = label.startswith("DRY")
    say(f"\n{INDENT}{C}{B}Summary ({label}):{R}")
    if is_preview:
        expected = stats.metadata_unique_records or stats.metadata_rows
        resolved = stats.from_csv + stats.from_fn
        pct = resolved / stats.source_media * 100 if stats.source_media else 0.0
        pbul([
            ("Target folder", str(config.target_dir)),
            ("Takeout media entries", f"{stats.source_media:,}"),
            ("Google Photos expected media records", f"{expected:,}"),
            ("Count above Google Photos benchmark", f"{stats.source_media - expected:+,}"),
            ("Minimum-count check", "PASS" if stats.source_media >= expected else "FAIL — LIVE blocked"),
            ("JSON sidecars", f"{stats.jsons:,}"),
            ("Dates identified from metadata.csv", f"{stats.from_csv:,}"),
            ("Dates identified from filenames", f"{stats.from_fn:,}"),
            ("Dates currently resolved across Takeout", f"{resolved:,} / {stats.source_media:,} ({pct:.2f}%)"),
            ("Awaiting JSON/embedded date checks", f"{stats.unresolved:,}"),
            ("State database", str(config.state_db)),
        ])
        say(f"{INDENT}{D}Additional media remain included in LIVE date correction and Android transfer.{R}")
        return

    sources = (("metadata.csv", "csv"), ("filename", "fn"), ("JSON", "json"), ("embedded tags", "exif"))
    source_line = " | ".join(f"{name}: {stats.successful_changed_by_source.get(key, 0):,}" for name, key in sources)
    pct = stats.dated_output / stats.output_media * 100 if stats.output_media else 0.0
    say(f"\n{INDENT}{G}{B}LIVE RESULTS{R}")
    pbul([
        ("Takeout media files", f"{stats.output_media:,}"),
        ("Google Photos expected records", f"{stats.csv_inventory_expected:,}"),
        ("Additional / unmatched media", f"{stats.additional_media:,}"),
        ("Files with dates successfully applied", f"{stats.dated_output:,} / {stats.output_media:,} ({pct:.2f}%)"),
        ("Corrected by date source", source_line),
        ("Already correct and verified", f"{stats.already_correct:,}"),
        ("Unresolved", f"{stats.skipped_unresolved:,}"),
        ("Failed date operations", f"{stats.processing_failed:,}"),
        ("Detailed audit", str(config.report_dir / AUDIT_FILE_NAME)),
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
    """Refuse LIVE when sources changed or the Takeout is below the album count."""
    expected = metadata_unique_count(plan.metadata_records)
    actual = len(plan.list_rows)
    if actual < expected:
        raise RuntimeError(
            f"Takeout contains {actual:,} media entries but metadata.csv identifies "
            f"{expected:,} unique Google Photos items. LIVE is blocked to avoid "
            "processing an incomplete album. Check that all ZIP parts are present."
        )
    if archive_signatures(plan.archives) != plan.archive_signatures:
        raise RuntimeError("A Takeout ZIP changed after the preview. Run a new dry preview before LIVE.")
    try:
        if plan.metadata_files and _path_signatures(plan.metadata_files) != plan.metadata_signatures:
            raise RuntimeError("A metadata.csv file changed after the preview. Run a new dry preview before LIVE.")
        if plan.folder_files and _path_signatures(plan.folder_files) != plan.folder_signatures:
            raise RuntimeError("An existing Takeout folder file changed after the preview. Run a new dry preview before LIVE.")
    except OSError as exc:
        raise RuntimeError(f"An inventoried source disappeared or became inaccessible after preview: {exc}") from exc


def _path_signatures(paths: list[Path], label: str = "Check files") -> dict[str, tuple[int, int]]:
    signatures = {}
    progress = Progress(label, len(paths))
    for path in paths:
        try:
            st = path.stat()
            signatures[str(path.resolve()).casefold()] = (st.st_size, st.st_mtime_ns)
        except OSError as exc:
            raise RuntimeError(f"Cannot inspect file signature for {path}: {exc}") from exc
        progress.step()
    progress.done()
    return signatures


def build_repair_plan(config: Config, exiftool: ExifTool) -> RepairPlan:
    """Build repair preview state by running the reusable repair-discovery recipe."""
    context = PipelineContext(config=config, mode="REPAIR_PREVIEW")
    context.state["exiftool"] = exiftool
    execute_workflow(context, REPAIR_PREVIEW_WORKFLOW)
    return context.state["plan"]



def validate_repair_plan(config: Config, plan: RepairPlan) -> None:
    """Ensure media, metadata.csv files, and ZIP sources have not changed since preview."""
    # The preview already froze the complete media inventory. Re-walking every
    # directory and rebuilding the identity map here duplicated discovery work;
    # stat the frozen paths directly to detect changes/disappearances instead.
    current_media_signatures = _path_signatures([item.path for item in plan.items if item.path])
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
    fields = getattr(item, "_embedded_date_fields_before", {})
    if embedded_date_fields_match(fields, item.capture_dt, item.media_type == MediaType.VIDEO):
        return "already_correct"
    return "ready_to_write"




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
        created_alignment = [filesystem_date_alignment(item)[0] for item in plan.items if item.capture_dt]
        modified_alignment = [filesystem_date_alignment(item)[1] for item in plan.items if item.capture_dt]
        pbul([
            ("Ready for embedded metadata writing", f"{ready:,}"),
            ("Embedded dates already correct", f"{unchanged:,}"),
            ("Windows Date created needs correction", f"{sum(value is False for value in created_alignment):,}"),
            ("Windows Date modified needs correction", f"{sum(value is False for value in modified_alignment):,}"),
            ("Videos with embedded writing disabled", f"{video_os_only:,}"),
        ])
    else:
        pbul([
            ("Embedded metadata written and verified", f"{metadata_written:,}"),
            ("Already-correct metadata left untouched", f"{metadata_unchanged:,}"),
            ("Filesystem timestamps fully synchronized", f"{synced:,}"),
            ("Embedded metadata write failures", f"{sum(1 for item in plan.items if item.metadata_write_status in ('failed', 'unavailable')):,}"),
            ("Embedded metadata verification failures", f"{sum(1 for item in plan.items if item.metadata_verify_status == 'failed'):,}"),
            ("Filesystem modification-time failures", f"{sum(1 for item in plan.items if item.filesystem_modified_status == 'failed'):,}"),
            ("Windows creation-time failures", f"{sum(1 for item in plan.items if item.filesystem_created_status == 'failed'):,}"),
            ("JSON sidecars moved into ./json", f"{json_moved:,}"),
            ("Files requiring attention", f"{sum(1 for item in plan.items if item.error_code != 0):,}"),
        ])
    pbul([("Audit file", str(config.report_dir / AUDIT_FILE_NAME))])


def run_date_repair(config: Config, exiftool: ExifTool, is_dry: bool,
                    plan: Optional[RepairPlan] = None) -> RepairPlan:
    """Execute the native date-repair recipe using the same reusable date blocks."""
    label = "DRY PREVIEW" if is_dry else "LIVE"
    if DASHBOARD:
        DASHBOARD.message(f"DATE REPAIR {label} — {config.target_dir}", "stage")
    else:
        say(f"\n{INDENT}{C}{B}DATE REPAIR {label}{R} {D}— {config.target_dir}{R}")

    if is_dry:
        plan = build_repair_plan(config, exiftool)
        write_metadata_accounting(config, plan.metadata_records, plan.items, RunStats(), "DATE REPAIR PREVIEW")
        msg("Repair preview ready; no media files have been changed", "success")
        return plan

    if plan is None:
        raise RuntimeError("LIVE date repair requires a completed dry-preview plan.")
    context = PipelineContext(config=config, mode="LIVE")
    context.state.update({"plan": plan, "exiftool": exiftool})
    execute_workflow(context, configured_workflow(REPAIR_LIVE_WORKFLOW, config))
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
    if not rel.parts or rel.parts[0].casefold() in ("json",) or rel.parts[0].casefold().startswith("_stage_"):
        return False
    return True


def account_metadata_rows(records: list[MetadataRecord], items: list[MediaItem], target_dir: Path) -> list[MetadataAccount]:
    """Assign each Google Photos row to at most one output using original source identity."""
    ordered = sorted(items, key=lambda item: str(item.orig_path).casefold())
    available = set(range(len(ordered)))
    by_name_album = defaultdict(list)
    by_name = defaultdict(list)
    by_alias_album = defaultdict(list)
    by_alias_album_size = defaultdict(list)
    for idx, item in enumerate(ordered):
        source_name, source_size = _item_csv_identity(item)
        name_key = source_name.casefold()
        album = _album_key(item.album)
        by_name[name_key].append(idx)
        by_name_album[(name_key, album)].append(idx)
        for alias in _filename_aliases(source_name):
            by_alias_album[(alias, album)].append(idx)
            if source_size is not None:
                by_alias_album_size[(alias, album, source_size)].append(idx)

    record_counts = Counter((record.name.casefold(), _album_key(record.album)) for record in records)
    name_counts = Counter(record.name.casefold() for record in records)
    accounts = []
    progress = Progress("Match Google Photos records", len(records))
    for record in records:
        name, album = record.name.casefold(), _album_key(record.album)
        exact = [idx for idx in by_name_album.get((name, album), []) if idx in available]
        chosen = None
        kind = ""

        # Repeated filenames require a unique original-size match.
        if exact and record.size is not None:
            sized = [idx for idx in exact if _item_csv_identity(ordered[idx])[1] == record.size]
            if len(sized) == 1:
                chosen, kind = sized[0], "exact source name+album+size"
        # A single row and a single exact-name file remain identifiable even when
        # embedded metadata previously changed its current file size.
        if chosen is None and len(exact) == 1 and record_counts[(name, album)] == 1:
            chosen, kind = exact[0], "unique source name+album"
        # Cross-album fallback is allowed only when both sides are globally unique.
        if chosen is None and name_counts[name] == 1:
            global_exact = [idx for idx in by_name.get(name, []) if idx in available]
            if len(global_exact) == 1:
                chosen, kind = global_exact[0], "unique source filename"
        # Collision suffix / apostrophe fallback must match both the original size
        # and album exactly; no fuzzy or first-candidate assignment is permitted.
        if chosen is None and record.size is not None:
            alias_candidates = list(dict.fromkeys(
                idx for alias in _filename_aliases(record.name)
                for idx in by_alias_album_size.get((alias, album, record.size), []) if idx in available
            ))
            if len(alias_candidates) == 1:
                chosen, kind = alias_candidates[0], "normalized filename+album+source size"

        if chosen is not None:
            available.remove(chosen)
            item = ordered[chosen]
            status = "present" if is_final_output_file(item, target_dir) else (
                "duplicate_removed" if item.path is None else "missing_after_processing"
            )
            accounts.append(MetadataAccount(record, item, kind, status))
            progress.step()
            continue

        possible = [idx for idx in exact if idx in available]
        if not possible:
            possible = list(dict.fromkeys(
                idx for alias in _filename_aliases(record.name)
                for idx in by_alias_album.get((alias, album), []) if idx in available
            ))
        accounts.append(MetadataAccount(record, None, "", "ambiguous" if possible else "missing_from_output"))
        progress.step()
    progress.done()
    return accounts


def item_date_success(item: Optional[MediaItem], target_dir: Path) -> bool:
    """Whether a final media file has a resolved, applied and verified capture date."""
    return bool(
        item and item.path and item.capture_dt and item.synced_ok
        and item.metadata_write_status in ("written", "cached_written", "already_correct", "cached_already_correct")
        and item.metadata_verify_status in ("verified", "not_required")
        and is_final_output_file(item, target_dir)
    )


def additional_date_result(item: MediaItem, target_dir: Path) -> str:
    """Describe date processing for files outside the Google Photos CSV benchmark."""
    if not item.capture_dt:
        return "date_unresolved_unbenchmarked"
    if item.metadata_verify_status == "failed":
        return "embedded_verification_failed_unbenchmarked"
    if item.metadata_write_status in ("failed", "unavailable"):
        return "embedded_write_failed_unbenchmarked"
    if item.filesystem_modified_status == "failed" or item.filesystem_created_status == "failed" or not item.synced_ok:
        return "filesystem_timestamp_failed_unbenchmarked"
    if item_date_success(item, target_dir):
        return "date_correct_unbenchmarked"
    return "date_not_successfully_applied_unbenchmarked"


def write_unified_audit(
    config: Config,
    records: list[MetadataRecord],
    items: list[MediaItem],
    mode: str,
    accounts: Optional[list[MetadataAccount]] = None,
    android_records: Optional[list[AndroidTransferRecord]] = None,
) -> Path:
    """Export expected Google Photos rows and every discovered media file."""
    config.report_dir.mkdir(parents=True, exist_ok=True)
    accounts = accounts if accounts is not None else account_metadata_rows(records, items, config.target_dir)
    android_mode = mode.upper().startswith("ANDROID TRANSFER")
    android_by_path = {record.item.norm_orig_path: record for record in (android_records or [])}
    matched_items: set[str] = set()
    report_path = config.report_dir / AUDIT_FILE_NAME
    fields = [
        "app_version", "run_mode", "inventory_source", "google_media_key", "google_dedup_key",
        "metadata_file", "csv_row", "filename", "album", "size_bytes", "actual_size_bytes",
        "expected_metadata_date", "resolved_capture_date", "date_source", "csv_match_method", "csv_warning",
        "embedded_date_before", "embedded_date_fields_before", "embedded_write_status", "embedded_verify_status",
        "embedded_date_after", "filesystem_modified_status", "filesystem_created_status", "filesystem_error",
        "filesystem_created_before", "filesystem_modified_before", "filesystem_created_after",
        "filesystem_modified_after", "embedded_date_fields_after", "json_sidecar", "json_archived",
        "source_path", "output_path", "source_inventory_status", "date_result", "date_matches_csv",
        "error_code", "error_detail",
    ]
    android_fields = [
        "adb_device", "android_destination", "transfer_eligible", "transfer_status", "local_sha256",
        "remote_sha256", "integrity_status", "timestamp_expected", "timestamp_actual", "timestamp_status",
        "media_scan_status", "source_delete_status",
    ]
    if android_mode:
        fields.extend(android_fields)

    def make_row(item: Optional[MediaItem], *, source: str, record: Optional[MetadataRecord] = None,
                 inventory_status: str = "", match_method: str = "") -> dict:
        android = android_by_path.get(item.norm_orig_path) if item else None
        expected = record.taken_dt if record else None
        actual = item.capture_dt if item else None
        final_output = bool(item and is_final_output_file(item, config.target_dir))
        status = inventory_status
        if item and status == "present" and not android_mode and not final_output:
            status = "missing_after_processing" if item.path else "duplicate_removed"

        if android_mode:
            date_result = "transfer_only; date correction belongs to processing workflow"
        elif expected is not None:
            if status != "present":
                date_result = status or "not_present"
            elif not actual:
                date_result = "date_not_resolved"
            elif abs((actual - expected).total_seconds()) > 2.0:
                date_result = "date_mismatch"
            elif item_date_success(item, config.target_dir):
                date_result = "correct"
            else:
                date_result = "date_not_successfully_applied"
        elif record is not None:
            date_result = "no_reference_date" if actual else "date_unresolved_without_reference"
        elif item is not None:
            date_result = additional_date_result(item, config.target_dir)
        else:
            date_result = "not_present"

        before = getattr(item, "_embedded_date_before", None) if item else None
        row = {
            "app_version": VER, "run_mode": mode,
            "inventory_source": source,
            "google_media_key": record.media_key if record else "",
            "google_dedup_key": record.dedup_key if record else "",
            "metadata_file": record.source_file if record else "",
            "csv_row": record.row_number if record else "",
            "filename": record.name if record else (item.name if item else ""),
            "album": record.album if record else (item.album or "" if item else ""),
            "size_bytes": record.size if record and record.size is not None else (
                (item.source_size if item.source_size is not None else item.size) if item else ""
            ),
            "actual_size_bytes": item.path.stat().st_size if item and item.path and item.path.is_file() else "",
            "expected_metadata_date": expected.isoformat(sep=" ") if expected else "",
            "resolved_capture_date": actual.isoformat(sep=" ") if actual else "",
            "date_source": item.date_source if item else "",
            "csv_match_method": match_method or (item.csv_match if item else ""),
            "csv_warning": item.csv_warning if item else "",
            "embedded_date_before": before.isoformat(sep=" ") if before else "",
            "embedded_date_fields_before": serialize_embedded_date_fields(getattr(item, "_embedded_date_fields_before", {})) if item else "",
            "embedded_write_status": item.metadata_write_status if item else "",
            "embedded_verify_status": item.metadata_verify_status if item else "",
            "embedded_date_after": item.embedded_date_after.isoformat(sep=" ") if item and item.embedded_date_after else "",
            "filesystem_modified_status": item.filesystem_modified_status if item else "",
            "filesystem_created_status": item.filesystem_created_status if item else "",
            "filesystem_error": item.filesystem_error if item else "",
            "filesystem_created_before": getattr(item, "_filesystem_created_before", "") if item else "",
            "filesystem_modified_before": getattr(item, "_filesystem_modified_before", "") if item else "",
            "filesystem_created_after": getattr(item, "_filesystem_created_after", "") if item else "",
            "filesystem_modified_after": getattr(item, "_filesystem_modified_after", "") if item else "",
            "embedded_date_fields_after": serialize_embedded_date_fields(getattr(item, "_embedded_date_fields_after", {})) if item else "",
            "json_sidecar": str(item.sidecar_path) if item and item.sidecar_path else "",
            "json_archived": "yes" if item and item.sidecar_archived else "no" if item else "",
            "source_path": str(item.orig_path) if item else "",
            "output_path": str(item.path) if item and final_output else "",
            "source_inventory_status": status,
            "date_result": date_result,
            "date_matches_csv": "yes" if expected and date_result == "correct" else "no" if expected else "n/a",
            "error_code": item.error_code if item else "",
            "error_detail": " | ".join(part for part in (
                item.error_detail if item else "", android.error if android else ""
            ) if part),
        }
        if android_mode:
            row.update({
                "adb_device": android.device_serial if android else "",
                "android_destination": android.remote_path if android else "",
                "transfer_eligible": "yes" if android and android.selection_status == "eligible" else "no" if android else "",
                "transfer_status": android.transfer_status if android else "",
                "local_sha256": android.local_sha256 if android else "",
                "remote_sha256": android.remote_sha256 if android else "",
                "integrity_status": android.integrity_status if android else "",
                "timestamp_expected": android.timestamp_expected if android else "",
                "timestamp_actual": android.timestamp_actual if android else "",
                "timestamp_status": android.timestamp_status if android else "",
                "media_scan_status": android.media_scan_status if android else "",
                "source_delete_status": android.source_delete_status if android else "",
            })
        return row

    with report_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for account in accounts:
            item = account.item
            if item:
                matched_items.add(item.norm_orig_path)
            writer.writerow(make_row(
                item, source="metadata.csv", record=account.record,
                inventory_status=account.status, match_method=account.match_kind,
            ))
        for item in items:
            if item.norm_orig_path in matched_items:
                continue
            status = "additional_media" if is_final_output_file(item, config.target_dir) else "not_final_output"
            writer.writerow(make_row(item, source="additional_media", inventory_status=status))
    return report_path


def write_metadata_accounting(
    config: Config, records: list[MetadataRecord], items: list[MediaItem],
    stats: RunStats, label: str = "FULL PROCESSING",
) -> Path:
    """Reconcile the Google Photos benchmark while accounting for every Takeout file."""
    accounts = account_metadata_rows(records, items, config.target_dir)
    output_items = [item for item in items if is_final_output_file(item, config.target_dir)]
    matched_paths = {row.item.norm_orig_path for row in accounts if row.item and row.status == "present"}
    additional = [item for item in output_items if item.norm_orig_path not in matched_paths]
    dated = [item for item in output_items if item_date_success(item, config.target_dir)]

    stats.output_media = len(output_items)
    stats.dated_output = len(dated)
    stats.date_apply_failed = len(output_items) - len(dated)
    stats.metadata_rows = len(records)
    stats.metadata_unique_records = metadata_unique_count(records)
    stats.csv_inventory_expected = stats.metadata_unique_records
    stats.csv_matched = sum(1 for row in accounts if row.status == "present")
    stats.csv_inventory_correct = stats.csv_matched
    stats.csv_inventory_discrepancy = max(0, stats.csv_inventory_expected - stats.csv_inventory_correct)
    stats.csv_missing = sum(1 for row in accounts if row.status in (
        "missing_from_output", "missing_after_processing", "duplicate_removed"
    ))
    stats.csv_ambiguous = sum(1 for row in accounts if row.status == "ambiguous")
    stats.csv_expected_dated = sum(1 for row in accounts if row.record.taken_dt is not None)
    stats.csv_without_reference_date = len(accounts) - stats.csv_expected_dated

    def expected_success(row: MetadataAccount) -> bool:
        item, expected = row.item, row.record.taken_dt
        return bool(
            row.status == "present" and expected and item and item_date_success(item, config.target_dir)
            and abs((item.capture_dt - expected).total_seconds()) <= 2.0
        )

    stats.csv_correct = sum(1 for row in accounts if expected_success(row))
    stats.csv_dated = stats.csv_correct
    stats.csv_missing_dated = sum(
        1 for row in accounts if row.record.taken_dt and row.status in
        ("missing_from_output", "missing_after_processing", "duplicate_removed")
    )
    stats.csv_ambiguous_dated = sum(1 for row in accounts if row.record.taken_dt and row.status == "ambiguous")
    stats.csv_discrepancy = max(0, stats.csv_expected_dated - stats.csv_correct)
    stats.csv_other_dated_failure = max(
        0, stats.csv_discrepancy - stats.csv_missing_dated - stats.csv_ambiguous_dated
    )

    success = [item for item in output_items if item_date_success(item, config.target_dir)]
    successful_changed = [item for item in success if item.metadata_write_status in ("written", "cached_written")]
    already_correct = [item for item in success if item.metadata_write_status in ("already_correct", "cached_already_correct")]
    cached_success = [item for item in success if getattr(item, "_cached_metadata_verified", False)]
    failure_items = [
        item for item in output_items if item.capture_dt and not item_date_success(item, config.target_dir)
        and (item.metadata_write_status in ("failed", "unavailable")
             or item.metadata_verify_status == "failed"
             or item.filesystem_modified_status == "failed"
             or item.filesystem_created_status == "failed" or not item.synced_ok)
    ]
    stats.successful_changed = len(successful_changed)
    stats.already_correct = len(already_correct)
    stats.reused_verified = len(cached_success)
    stats.processing_failed = len(failure_items)
    stats.skipped_unresolved = max(0, len(output_items) - len(success) - len(failure_items))
    stats.successful_changed_by_source = dict(Counter(str(item.date_source or "unknown") for item in successful_changed))

    stats.additional_media = len(additional)
    stats.additional_media_dated = sum(1 for item in additional if item_date_success(item, config.target_dir))
    stats.additional_media_failed = sum(1 for item in additional if item.capture_dt and not item_date_success(item, config.target_dir))
    stats.additional_media_unresolved = sum(1 for item in additional if not item.capture_dt)
    sidecar_paths = {str(item.sidecar_path.resolve()).casefold() for item in items if item.sidecar_path}
    archived_sidecars = {str(item.sidecar_path.resolve()).casefold() for item in items
                         if item.sidecar_path and item.sidecar_archived}
    stats.json_associated = len(sidecar_paths)
    stats.json_archived_total = len(archived_sidecars)
    stats.json_unassociated = max(0, stats.jsons - stats.json_associated)

    audit_path = write_unified_audit(config, records, items, label, accounts=accounts)
    expected_pct = stats.csv_correct / stats.csv_expected_dated * 100 if stats.csv_expected_dated else 0.0
    inventory_pct = stats.csv_matched / stats.csv_inventory_expected * 100 if stats.csv_inventory_expected else 0.0
    successful_pct = stats.dated_output / stats.output_media * 100 if stats.output_media else 0.0
    is_preview = "PREVIEW" in label.upper()
    summary_path = config.report_dir / SUMMARY_FILE_NAME
    lines = [
        f"{APP} {VER} — {label}",
        f"Completed: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Target: {config.target_dir}", "",
        "GOOGLE PHOTOS INVENTORY",
        f"Unique Google Photos media records: {stats.csv_inventory_expected:,}",
        f"Expected records matched to output: {stats.csv_matched:,} / {stats.csv_inventory_expected:,} ({inventory_pct:.2f}%)",
        f"Expected records missing: {stats.csv_missing:,}",
        f"Expected records ambiguous: {stats.csv_ambiguous:,}",
        f"One-to-one Google Photos reconciliation: {'PASS' if stats.csv_matched == stats.csv_inventory_expected else 'INCOMPLETE'}",
        "",
        "TAKEOUT MEDIA INVENTORY",
        f"Media output files: {stats.output_media:,}",
        f"Minimum-count check: {'PASS' if stats.output_media >= stats.csv_inventory_expected else 'FAIL'}",
        f"Additional/unmatched media files: {stats.additional_media:,}",
        "All additional/unmatched media remain in date processing and Android transfer inventories.",
        f"JSON sidecars inventoried: {stats.jsons:,}",
        f"JSON sidecars associated with media: {stats.json_associated:,}",
        f"JSON sidecars archived in json/: {stats.json_archived_total:,}",
        f"JSON sidecars not associated with discovered media: {stats.json_unassociated:,}",
        "",
    ]
    if is_preview:
        matches = sum(1 for row in accounts if expected_success(row))
        unresolved = sum(1 for row in accounts if row.status == "present" and row.record.taken_dt and row.item and not row.item.capture_dt)
        mismatches = sum(1 for row in accounts if row.status == "present" and row.record.taken_dt and row.item and row.item.capture_dt
                         and abs((row.item.capture_dt - row.record.taken_dt).total_seconds()) > 2.0)
        lines.extend([
            "DATE RESOLUTION PREVIEW — NOT YET APPLIED",
            f"Expected CSV records with valid dates: {stats.csv_expected_dated:,}",
            f"Expected dates currently matching: {matches:,}",
            f"Expected dates differing: {mismatches:,}",
            f"Expected dates not resolved: {unresolved:,}",
            f"Additional media with dates resolved: {stats.additional_media_dated:,} / {stats.additional_media:,}",
            f"Additional media awaiting date fallback: {stats.additional_media_unresolved:,}",
            "",
            "No embedded metadata or filesystem timestamps were changed during this preview.",
        ])
    else:
        sources = (("metadata.csv", "csv"), ("filename", "fn"), ("JSON", "json"), ("embedded tags", "exif"))
        source_line = " | ".join(f"{name}: {stats.successful_changed_by_source.get(key, 0):,}" for name, key in sources)
        lines.extend([
            "DATE PROCESSING RESULTS — ALL TAKEOUT MEDIA",
            f"Dates corrected and verified: {stats.successful_changed:,}",
            f"Already correct and verified: {stats.already_correct:,}",
            f"Unresolved / not successfully applied: {stats.skipped_unresolved:,}",
            f"Failed date operations: {stats.processing_failed:,}",
            f"Files with successful date processing: {stats.dated_output:,} / {stats.output_media:,} ({successful_pct:.2f}%)",
            f"Corrected date source counts: {source_line}",
            "",
            "ADDITIONAL / UNMATCHED MEDIA — STILL PROCESSED",
            f"Additional files: {stats.additional_media:,}",
            f"Dates successfully applied: {stats.additional_media_dated:,}",
            f"Date processing failures: {stats.additional_media_failed:,}",
            f"Dates unresolved: {stats.additional_media_unresolved:,}",
        ])
    lines.extend(["", f"Detailed row-level audit: {audit_path}"])
    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    say(f"{INDENT}{G}Summary written: {summary_path}{R}")
    return audit_path


def discover_archives(target_dir: Path) -> list[Path]:
    """Find Takeout ZIP parts. Numbered volumes are grouped for inventory/progress, not concatenated."""
    return sorted(
        (p for p in target_dir.iterdir() if p.is_file() and p.suffix.lower() == ".zip"),
        key=lambda p: p.name.lower(),
    )


def execute_workflow(context: PipelineContext, recipe: WorkflowRecipe) -> PipelineContext:
    """Execute operation blocks with an atomic stage journal for Windows/full-run recovery."""
    recovery = None
    if context.mode == "LIVE":
        recovery = RecoveryCheckpoint(context.config.target_dir)
        recovery.begin_run(recipe.name)
        context.state["recovery"] = recovery
        prior = recovery.data.get("previous_run") or {}
        if prior.get("status") in ("in_progress", "interrupted_or_failed"):
            msg(
                f"Previous run was interrupted during '{prior.get('last_stage') or 'an unknown stage'}'. "
                "Existing files will be verified before any work is repeated.",
                "warning",
            )
    for block_name in recipe.blocks:
        block = OPERATION_BLOCKS.get(block_name)
        if block is None:
            raise RuntimeError(f"Workflow '{recipe.name}' references unknown block '{block_name}'.")
        if recovery:
            recovery.stage_started(block_name)
        try:
            block.handler(context)
        except Exception as exc:
            if recovery:
                recovery.stage_failed(block_name, str(exc))
            raise RuntimeError(f"Workflow '{recipe.name}' stopped in block '{block_name}': {exc}") from exc
        if recovery:
            recovery.stage_completed(block_name)
    if recovery:
        recovery.finish_run("completed")
    return context


def _block_full_preflight_metadata(ctx: PipelineContext) -> None:
    config, stats = ctx.config, ctx.stats
    archives = discover_archives(config.target_dir)
    groups = group_takeout_archives(archives)
    ctx.state["takeout_groups"] = groups
    if archives:
        msg(f"Recognized {len(archives):,} ZIP part(s) across {len(groups):,} logical Takeout export(s). Parts are processed independently, not joined.", "info")
        for group in groups:
            if group["missing_parts_between_found"]:
                missing = ", ".join(f"{n:03d}" for n in group["missing_parts_between_found"])
                msg(f"Missing ZIP part number(s) in {group['group']}: {missing}", "warning")
    msg("Read metadata.csv", "stage")
    records, metadata_files = load_metadata_records(config)
    if config.album_filter:
        selected = [record for record in records
                    if _album_key(record.album) == _album_key(config.album_filter)]
        if selected:
            records = selected
    archive_csv_count = 0
    records, duplicate_csv_copies = deduplicate_identical_metadata_inventories(records)
    csv_map, csv_dated_rows = index_metadata_records(records)
    ctx.state.update({
        "archives": archives, "metadata_records": records, "metadata_files": metadata_files,
        "archive_csv_count": archive_csv_count, "duplicate_csv_copies": duplicate_csv_copies,
        "csv_map": csv_map, "csv_dated_rows": csv_dated_rows,
    })
    stats.zips = len(archives)
    stats.takeout_groups = len(groups)
    stats.missing_takeout_parts = sum(len(group["missing_parts_between_found"]) for group in groups)
    stats.metadata_csv_files = len(metadata_files)
    stats.metadata_csv_in_archives = archive_csv_count
    stats.metadata_csv_duplicate_copies = duplicate_csv_copies
    stats.metadata_rows = len(records)
    stats.metadata_unique_records = metadata_unique_count(records)
    stats.metadata_dated_rows = csv_dated_rows


def _worklist_fingerprint(manifest_rows: list[ManifestEntry], metadata_files: list[Path],
                          album_filter: Optional[str]) -> str:
    """Fingerprint the exact inputs that determine list.csv/worklist content."""
    manifest_digest = _manifest_entries_digest([entry.__dict__ for entry in manifest_rows])
    metadata = []
    for path in sorted(metadata_files, key=lambda p: str(p).casefold()):
        try:
            metadata.append((str(path.resolve()).casefold(), path.stat().st_size, _sha256_path(path)))
        except OSError:
            metadata.append((str(path), -1, "missing"))
    payload = {"manifest": manifest_digest, "metadata": metadata,
               "album_filter": (album_filter or "").strip().casefold(),
               "logic_version": WORKLIST_LOGIC_VERSION}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_legacy_worklist_datetime(value) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return parse_taken_dt(text)


def _promote_legacy_worklist(
    store: StateStore, manifest_rows: list[ManifestEntry], csv_map: dict,
    fingerprint: str, album_filter: Optional[str],
) -> Optional[list[ListRow]]:
    """Reuse an old list.csv only when every row agrees with current manifest and date inputs."""
    legacy = store.load_legacy_work_items()
    if not legacy:
        return None
    norm_filter = album_filter.strip().casefold() if album_filter else None
    expected = [entry for entry in manifest_rows
                if not entry.is_json and (entry.ext or "").casefold() in MEDIA_EXTS
                and (not norm_filter or (entry.album or "Unsorted").strip().casefold() == norm_filter)]
    if len(legacy) != len(expected):
        return None

    expected_map = defaultdict(list)
    for entry in expected:
        key = (entry.archive.casefold(), entry.path.casefold(), entry.name.casefold())
        expected_map[key].append(entry)

    promoted: list[ListRow] = []
    seen = Counter()
    for data in legacy:
        archive = str(data.get("archive", "")).strip()
        rel_path = str(data.get("rel_path", data.get("path", ""))).replace("\\", "/").strip()
        name = str(data.get("name", "")).strip()
        key = (archive.casefold(), rel_path.casefold(), name.casefold())
        candidates = expected_map.get(key, [])
        if not candidates:
            return None
        entry = candidates[0]
        seen[key] += 1
        if seen[key] > len(candidates):
            return None

        try:
            size = int(data.get("size")) if str(data.get("size", "")).strip() else None
        except (TypeError, ValueError):
            return None
        ext = str(data.get("ext", "")).casefold().strip()
        album = str(data.get("album", "Unsorted")).strip() or "Unsorted"
        crc = str(data.get("crc", "")).strip().upper()
        if size != entry.size or ext != entry.ext.casefold() or album.casefold() != (entry.album or "Unsorted").casefold():
            return None
        if entry.crc and crc != entry.crc.upper():
            return None

        expected_date = lookup_csv_date(csv_map, entry.name, entry.size, entry.album)
        expected_source = "csv" if expected_date else ""
        if expected_date is None:
            expected_date = extract_filename_date(entry.name)
            expected_source = "fn" if expected_date else "json_pending"
        saved_date = _parse_legacy_worklist_datetime(data.get("target_date"))
        saved_source = str(data.get("date_source", "")).casefold().strip()
        if saved_source != expected_source:
            return None
        if (saved_date is None) != (expected_date is None):
            return None
        if saved_date is not None and expected_date is not None:
            if saved_date.replace(tzinfo=None) != expected_date.replace(tzinfo=None):
                return None

        needs_attention_raw = str(data.get("needs_attention", "")).strip().casefold()
        needs_attention = needs_attention_raw in {"1", "true", "yes", "y", "on"}
        if needs_attention != (expected_date is None):
            return None
        try:
            item_id = int(data.get("item_id", len(promoted) + 1))
        except (TypeError, ValueError):
            item_id = len(promoted) + 1
        promoted.append(ListRow(
            item_id=item_id, needs_attention=needs_attention,
            status=str(data.get("status", "needs_check" if expected_date else "missing_date")),
            date_source=expected_source, target_date=expected_date,
            current_date=_parse_legacy_worklist_datetime(data.get("current_date")),
            name=entry.name, ext=entry.ext.casefold(), album=entry.album or "Unsorted",
            archive=entry.archive, rel_path=entry.path,
            staged_path=str(data.get("staged_path", "")),
            sidecar_path=str(data.get("sidecar_path", "")),
            size=entry.size, crc=entry.crc or "", notes=str(data.get("notes", "")),
        ))

    if len(promoted) != len(expected):
        return None
    promoted.sort(key=lambda row: (0 if row.needs_attention else 1, row.item_id))
    store.save_worklist(fingerprint, promoted)
    store.clear_legacy_work_items()
    msg(f"Promoted and validated previous list.csv into state.db ({len(promoted):,} media rows)", "success")
    return promoted


def _block_full_preflight_manifest(ctx: PipelineContext) -> None:
    config, stats, state = ctx.config, ctx.stats, ctx.state
    sevenzip = SevenZipImpl(config.sevenzip_path) if config.sevenzip_path else None
    msg("Scan Takeout", "stage")
    summary, manifest_rows = build_manifest(config, sevenzip)
    worklist_key = _worklist_fingerprint(manifest_rows, state["metadata_files"], config.album_filter)
    store = get_state_store(config.target_dir)
    list_rows = store.load_worklist(worklist_key)
    if list_rows is not None:
        msg(f"Reusing validated work list from state.db ({len(list_rows):,} media rows)", "success")
    else:
        list_rows = _promote_legacy_worklist(
            store, manifest_rows, state["csv_map"], worklist_key, config.album_filter
        )
        if list_rows is None:
            msg("Build worklist", "stage")
            list_rows = build_list_rows(
                manifest_rows, state["csv_map"], album_filter=config.album_filter,
                state_store=store, fingerprint=worklist_key, batch_size=250,
            )
    stats.source_media = len(list_rows)
    stats.jsons = sum(1 for row in manifest_rows if row.is_json)
    stats.from_csv = sum(1 for row in list_rows if row.date_source == "csv")
    stats.from_fn = sum(1 for row in list_rows if row.date_source == "fn")
    stats.unresolved = sum(1 for row in list_rows if not row.target_date)
    stats.needs_attn = sum(1 for row in list_rows if row.needs_attention)
    stats.skipped = 0
    folder_files = [
        config.target_dir / Path(entry.path)
        for entry in manifest_rows
        if entry.src == "folder" and (config.target_dir / Path(entry.path)).is_file()
    ]
    metadata_files = state["metadata_files"]
    ctx.state["plan"] = RunPlan(
        summary, manifest_rows, state["archives"], archive_signatures(state["archives"]),
        list_rows, state["metadata_records"], len(metadata_files), state["archive_csv_count"],
        metadata_files=metadata_files,
        metadata_signatures=_path_signatures(metadata_files),
        folder_files=folder_files,
        folder_signatures=_path_signatures(folder_files),
    )
    summary_path = write_preflight_summary(config, stats)
    msg(f"Preview ready: {len(list_rows):,} media entries; plan retained for LIVE; summary: {summary_path}", "success")


def _block_validate_full_plan(ctx: PipelineContext) -> None:
    plan = ctx.state.get("plan")
    if plan is None:
        raise RuntimeError("LIVE requires a completed dry-preview plan; run the preview first.")
    validate_run_plan(plan)
    ctx.state.update({
        "archives": plan.archives, "metadata_records": plan.metadata_records,
        "csv_map": index_metadata_records(plan.metadata_records)[0],
        "list_rows": plan.list_rows,
    })
    ctx.stats.zips = len(plan.archives)
    ctx.stats.source_media = len(plan.list_rows)
    ctx.stats.jsons = sum(1 for row in plan.manifest_entries if row.is_json)
    ctx.stats.metadata_csv_files = plan.metadata_csv_files
    ctx.stats.metadata_csv_in_archives = plan.metadata_csv_in_archives
    ctx.stats.metadata_rows = len(plan.metadata_records)
    ctx.stats.metadata_unique_records = metadata_unique_count(plan.metadata_records)
    _, ctx.stats.metadata_dated_rows = index_metadata_records(plan.metadata_records)
    groups = group_takeout_archives(plan.archives)
    ctx.stats.takeout_groups = len(groups)
    ctx.stats.missing_takeout_parts = sum(len(group["missing_parts_between_found"]) for group in groups)
    msg("Reusing dry-run manifest; no second manifest build", "success")


def _block_extract_archives(ctx: PipelineContext) -> None:
    config = ctx.config
    sevenzip = SevenZipImpl(config.sevenzip_path) if config.sevenzip_path else None
    msg("Extract media", "stage")
    ctx.state["staging_dirs"] = extract_archives(
        config, sevenzip, ctx.state["archives"], ctx.state.get("recovery"),
        csv_map=ctx.state.get("csv_map"),
    )


def _block_discover_media(ctx: PipelineContext) -> None:
    config, stats, state = ctx.config, ctx.stats, ctx.state
    scan_roots = [config.target_dir] + state.get("staging_dirs", [])
    msg("Find media + JSON", "stage")
    items, json_count = discover_media(config, scan_roots)
    msg(f"Found {len(items):,} unique media files and {json_count:,} JSON sidecars", "success")
    state.update({"scan_roots": scan_roots, "items": items, "json_count": json_count})
    if not stats.jsons:
        stats.jsons = json_count
    root_path = str(config.target_dir.resolve()).casefold()
    stats.root_media = sum(1 for it in items if it.path and str(it.path.parent.resolve()).casefold() == root_path)
    stats.nested_media = len(items) - stats.root_media


def _record_item_operation(items: list[MediaItem], operation: str, status_getter) -> None:
    """Persist operation outcomes with the current final-file stat signature."""
    if not items:
        return
    store = _STATE_STORE or get_state_store((items[0].orig_path.parent if items[0].orig_path else Path.cwd()))
    pending = []
    for item in items:
        key_path = item.orig_path or item.path
        if not key_path:
            continue
        try:
            key = str(key_path.resolve()).casefold()
        except OSError:
            key = str(key_path).casefold()
        output_path = item.path or item.orig_path
        details = {
            "path": str(output_path), "name": item.name,
            "size": item.size, "error_code": item.error_code,
            "error_detail": item.error_detail[:500] if item.error_detail else "",
            "capture_date": item.capture_dt.isoformat() if item.capture_dt else "",
            "date_source": str(item.date_source or ""),
            "metadata_write_status": item.metadata_write_status,
            "metadata_verify_status": item.metadata_verify_status,
            "filesystem_modified_status": item.filesystem_modified_status,
            "filesystem_created_status": item.filesystem_created_status,
        }
        try:
            if output_path and output_path.is_file():
                st = output_path.stat()
                details.update({
                    "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns),
                    "ctime_ns": int(st.st_ctime_ns), "st_dev": int(st.st_dev),
                    "st_ino": int(st.st_ino),
                })
        except OSError:
            pass
        pending.append((key, operation, str(status_getter(item)), details))
        if len(pending) >= 250:
            store.record_operations(pending)
            pending.clear()
    if pending:
        store.record_operations(pending)


def _block_organize_media(ctx: PipelineContext) -> None:
    config, stats, state = ctx.config, ctx.stats, ctx.state
    items = state["items"]
    store = get_state_store(config.target_dir)
    prior = store.load_operation_status_by_output_path(("organize",))
    all_organized = bool(items)
    for item in items:
        if not item.path or not item.path.is_file():
            all_organized = False
            break
        path_key = os.path.normcase(os.path.abspath(str(item.path))).casefold()
        record = prior.get(path_key, {}).get("organize", {})
        details = record.get("details", {})
        if record.get("status") != "complete" or str(details.get("path", "")).casefold() != str(item.path).casefold():
            all_organized = False
            break
    if all_organized:
        # The final paths and prior successful organization records agree for
        # every discovered item. Duplicate hashing and flattening would repeat
        # completed work without changing the result.
        stats.kept = len(items)
        stats.dups_dir = stats.dups_del = stats.renamed = 0
        msg(f"Reusing completed organization for {len(items):,} existing media files; skipping duplicate hashing and flattening.", "success")
    else:
        msg("Check duplicates", "stage")
        hash_same_size(items, config.workers, config.hash_chunk_mb)
        msg("Organize albums", "stage")
        kept, dups_dir, dups_del, renamed = flatten_items(config, items, config.duplicate_mode)
        stats.kept, stats.dups_dir, stats.dups_del, stats.renamed = kept, dups_dir, dups_del, renamed
    state["json_index"] = JSONIndex(config.target_dir, state["scan_roots"])
    state["active_items"] = [it for it in items if it.path and it.flattened_ok]
    expected = metadata_unique_count(state.get("metadata_records", []))
    if len(state["active_items"]) < expected:
        raise RuntimeError(
            f"Only {len(state['active_items']):,} media files reached final album folders, "
            f"below the {expected:,} unique Google Photos records. Processing stopped "
            "before date correction so the incomplete output is not reported as complete."
        )
    if not all_organized:
        _record_item_operation(items, "organize", lambda item: "complete" if item.path and item.flattened_ok else "needs_attention")


def _block_load_repair_inventory(ctx: PipelineContext) -> None:
    config, state = ctx.config, ctx.state
    msg("Read metadata.csv", "stage")
    records, metadata_files = load_metadata_records(config)
    archives = discover_archives(config.target_dir)
    archive_csv_count = 0
    records, duplicate_csv_copies = deduplicate_identical_metadata_inventories(records)
    # Date-repair uses the complete separately downloaded metadata.csv inventory.
    # Media selection is applied independently, avoiding stale Android-only state.
    csv_map, dated_rows = index_metadata_records(records)
    msg("Find remaining media", "stage")
    items, json_count = discover_media(config, [config.target_dir])
    if not items:
        raise RuntimeError("No existing media files were found in the selected target folder.")
    json_index = JSONIndex(config.target_dir, [config.target_dir])
    json_paths = {str(path.resolve()).casefold() for paths in json_index.by_dir.values() for path in paths}
    json_paths.update(str(path.resolve()).casefold() for paths in json_index._global_json_lookup[0].values() for path in paths)
    ctx.stats.jsons = len(json_paths)
    state.update({
        "metadata_records": records, "metadata_files": metadata_files, "archives": archives,
        "archive_csv_count": archive_csv_count, "duplicate_csv_copies": duplicate_csv_copies,
        "csv_map": csv_map, "dated_rows": dated_rows, "items": items,
        "json_count": len(json_paths), "json_index": json_index,
    })


def _block_read_embedded_dates(ctx: PipelineContext) -> None:
    """Reuse previously verified metadata when the final file is unchanged.

    Existing v5.3.9 operation records are supported: their path and size are
    checked, and the current Windows timestamps must still agree with the
    freshly resolved CSV/filename date. New records also validate mtime/file ID.
    Failed or inconclusive files are always sent through ExifTool again.
    """
    state, config = ctx.state, ctx.config
    items = state.get("active_items", state.get("items", []))
    exiftool = state.get("exiftool")
    if exiftool is None and config.exiftool_path:
        exiftool = ExifToolImpl(config.exiftool_path, chunk_size=config.chunk_size)
    state["exiftool"] = exiftool

    # Resolve the non-embedded sources once; this both verifies the current
    # date inputs and allows unchanged, previously verified files to bypass a
    # repeated full ExifTool metadata read.
    json_index = state.get("json_index")
    csv_map = state.get("csv_map", {})
    for item in items:
        dt, source, match_kind, match_warning, sidecar = None, DateSource.UNKNOWN, "", "", None
        dt_csv, match_kind, match_warning = lookup_csv_match(csv_map, *_item_csv_identity(item), item.album)
        if dt_csv:
            dt, source = dt_csv, DateSource.CSV
        elif (dt_fn := extract_filename_date(item.name)) is not None:
            dt, source = dt_fn, DateSource.FILENAME
        elif json_index is not None:
            sidecar = json_index.find(item.path, item.album, item.orig_path)
            dt_json = read_json_date(sidecar) if sidecar else None
            if dt_json:
                dt, source = dt_json, DateSource.JSON
        item._pre_resolved_external = (dt, source, match_kind, match_warning, sidecar)
        item.csv_match, item.csv_warning = match_kind, match_warning
        if sidecar:
            item.sidecar_path = sidecar
        item._filesystem_created_before, item._filesystem_modified_before = filesystem_date_snapshot(item.path)

    store = get_state_store(config.target_dir)
    previous = store.load_operation_status_by_output_path((
        "embedded_metadata_write", "embedded_metadata_verify", "windows_timestamps"
    ))
    cached_count = 0
    items_to_read: list[MediaItem] = []

    for item in items:
        cached_item = False
        candidate = getattr(item, "_pre_resolved_external", None)
        saved = previous.get(os.path.normcase(os.path.abspath(str(item.path))).casefold(), {}) if item.path else {}
        write_rec = saved.get("embedded_metadata_write", {})
        verify_rec = saved.get("embedded_metadata_verify", {})
        fs_rec = saved.get("windows_timestamps", {})
        write_status = str(write_rec.get("status", ""))
        verified = str(verify_rec.get("status", "")) == "verified"
        fs_verified = str(fs_rec.get("status", "")) == "verified"
        date_text = str((fs_rec.get("details") or {}).get("capture_date", "") or
                        (verify_rec.get("details") or {}).get("capture_date", "") or
                        (write_rec.get("details") or {}).get("capture_date", ""))
        source_text = str((fs_rec.get("details") or {}).get("date_source", "") or
                          (verify_rec.get("details") or {}).get("date_source", "") or
                          (write_rec.get("details") or {}).get("date_source", ""))
        current_date = candidate[0] if candidate and candidate[0] is not None else None
        current_source = candidate[1] if candidate and candidate[0] is not None else None

        # For records created by 5.3.10+, embedded-only dates can also be reused.
        if current_date is None and date_text and source_text == DateSource.EXIF:
            try:
                current_date = datetime.fromisoformat(date_text)
                current_source = DateSource.EXIF
            except ValueError:
                current_date = None

        if (current_date is not None and write_status in
                ("written", "already_correct", "cached_written", "cached_already_correct")
                and verified and fs_verified and item.path and item.path.is_file()):
            try:
                st = item.path.stat()
                details = {}
                for saved_record in (write_rec, verify_rec, fs_rec):
                    details.update(saved_record.get("details") or {})
                saved_size = details.get("size")
                same_stat = saved_size is not None and int(saved_size) == int(st.st_size)
                # New records carry a full stat signature. Legacy records only
                # have size; those are accepted only if the current OS dates align.
                if details.get("mtime_ns") is not None:
                    same_stat = same_stat and int(details.get("mtime_ns")) == int(st.st_mtime_ns)
                if details.get("ctime_ns") is not None:
                    same_stat = same_stat and int(details.get("ctime_ns")) == int(st.st_ctime_ns)
                if details.get("st_dev") is not None:
                    same_stat = same_stat and int(details.get("st_dev")) == int(st.st_dev)
                if details.get("st_ino") is not None:
                    same_stat = same_stat and int(details.get("st_ino")) == int(st.st_ino)
                if date_text and datetime.fromisoformat(date_text).replace(tzinfo=None) != current_date.replace(tzinfo=None):
                    same_stat = False
                item.capture_dt = current_date
                created_aligned, modified_aligned = filesystem_date_alignment(item)
                fs_aligned = modified_aligned is True and (created_aligned is True or os.name != "nt")
                cached_item = bool(same_stat and fs_aligned)
            except (OSError, ValueError, TypeError, OverflowError):
                cached_item = False

        if cached_item:
            original_status = write_status
            item._cached_metadata_verified = True
            item._cached_original_write_status = original_status
            item.metadata_write_status = (
                "cached_written" if original_status in ("written", "cached_written")
                else "cached_already_correct"
            )
            item.metadata_verify_status = "verified"
            item.embedded_date_after = current_date
            item.date_source = current_source
            item.synced_ok = True
            item.filesystem_modified_status = "synced"
            item.filesystem_created_status = "synced" if os.name == "nt" else "not_applicable"
            if current_source == DateSource.EXIF:
                # Populate the embedded fallback so the normal date resolver
                # can count this cached date without invoking ExifTool.
                state.setdefault("cached_embedded_dates", {})[item.norm_path] = current_date
            cached_count += 1
        elif state.get("android_cutoff_only") and current_date is not None:
            # A date cutoff needs no EXIF read when a trusted external source resolved it.
            item.capture_dt, item.date_source = current_date, current_source
        else:
            items_to_read.append(item)

    if cached_count:
        msg(f"Reusing {cached_count:,} previously verified date results; ExifTool will read only remaining files.", "success")

    if exiftool and items_to_read:
        msg(f"Reading embedded date fields for {len(items_to_read):,} file(s) not already verified", "stage")
        pb = Progress("Reading embedded date fields", len(items_to_read))
        if hasattr(exiftool, "read_date_fields"):
            date_fields = exiftool.read_date_fields(
                [item.path for item in items_to_read if item.path],
                on_progress=lambda count: pb.step(count), fast=False,
            )
            embedded_dates = {}
            read_errors = getattr(exiftool, "last_read_errors", {})
            if read_errors:
                msg(f"ExifTool could not read embedded dates from {len(read_errors):,} file(s); other date sources will still be checked.", "warning")
            priorities = ("DateTimeOriginal", "SubSecDateTimeOriginal", "DateCreated",
                          "CreationDate", "CreateDate", "SubSecCreateDate", "DateTimeDigitized",
                          "DigitalCreationDate", "MediaCreateDate", "TrackCreateDate")
            for path_key, fields in date_fields.items():
                for tag in priorities:
                    value = next((values[0] for key, values in fields.items()
                                  if key.rsplit(":", 1)[-1] == tag and values), None)
                    if value is not None:
                        embedded_dates[path_key] = value
                        break
        else:
            date_fields = {}
            embedded_dates = exiftool.read_dates(
                [item.path for item in items_to_read if item.path],
                on_progress=lambda count: pb.step(count),
            )
        pb.done()
    else:
        date_fields, embedded_dates = {}, {}
        if not exiftool and items_to_read:
            msg("ExifTool is unavailable; embedded metadata will not be read or written", "warning")

    embedded_dates.update(state.get("cached_embedded_dates", {}))
    state["embedded_dates"] = embedded_dates
    state["embedded_date_fields"] = date_fields
    read_keys = {item.norm_path for item in items_to_read}
    read_errors = getattr(exiftool, "last_read_errors", {}) if exiftool else {}
    for item in items:
        item._embedded_date_before = embedded_dates.get(item.norm_path)
        if item.norm_path in read_keys:
            item._embedded_date_fields_before = date_fields.get(item.norm_path, {})
        elif getattr(item, "_cached_metadata_verified", False):
            item._embedded_date_fields_before = {"CACHE:Verified": [item.capture_dt]} if item.capture_dt else {}
        else:
            item._embedded_date_fields_before = {}
        if item.norm_path in read_errors:
            item.error_detail = " | ".join(part for part in (item.error_detail, "Embedded date read warning: " + read_errors[item.norm_path]) if part)


def _block_resolve_dates(ctx: PipelineContext) -> None:
    state, stats = ctx.state, ctx.stats
    items = state.get("active_items", state.get("items", []))
    msg("Resolve dates", "stage")
    stats.from_csv, stats.from_fn, stats.from_json, stats.from_exif, stats.unresolved = resolve_dates(
        items, state["csv_map"], state["json_index"], state.get("embedded_dates", {})
    )
    state["resolved_items"] = [item for item in items if item.capture_dt is not None]


def _block_write_embedded_metadata(ctx: PipelineContext) -> None:
    """Write missing/different embedded dates and retain per-file write outcomes."""
    state, config = ctx.state, ctx.config
    resolved = state.get("resolved_items", [])
    exiftool = state.get("exiftool")
    pending = [item for item in resolved if not getattr(item, "_cached_metadata_verified", False)]
    if exiftool:
        failed = set()
        if pending:
            msg(f"Writing only missing or different embedded metadata ({len(pending):,} file(s) require inspection)", "stage")
            failed, _, _ = write_metadata(
                pending, exiftool, config.write_video_metadata, state.get("embedded_dates", {})
            )
        else:
            msg("All resolved files were previously verified; no embedded metadata writes needed.", "success")
    else:
        failed = set()
        for item in pending:
            if item.media_type == MediaType.VIDEO and not config.write_video_metadata:
                item.metadata_write_status = "not_requested"
                item.metadata_verify_status = "not_required"
            else:
                item.metadata_write_status = "unavailable"
                item.metadata_verify_status = "not_run"
                key = os.path.normcase(os.path.abspath(str(item.path))).casefold() if item.path else ""
                if key:
                    failed.add(key)
                mark_item_error(item, ERR_METADATA_WRITE, "ExifTool is unavailable; embedded metadata was not written.")
    state["failed_paths"] = failed
    _record_item_operation(resolved, "embedded_metadata_write", lambda item: item.metadata_write_status)


def _block_verify_embedded_metadata(ctx: PipelineContext) -> None:
    """Read back only newly written dates and merge verification failures."""
    state, stats = ctx.state, ctx.stats
    resolved = state.get("resolved_items", [])
    exiftool = state.get("exiftool")
    failed = set(state.get("failed_paths", set()))
    if exiftool and resolved:
        failed.update(verify_written_metadata(resolved, exiftool))
    state["failed_paths"] = failed
    stats.metadata_written = sum(
        1 for item in resolved
        if item.metadata_write_status == "written" and item.metadata_verify_status == "verified"
    )
    stats.metadata_unchanged = sum(1 for item in resolved if item.metadata_write_status in ("already_correct", "cached_already_correct"))
    stats.metadata_write_failed = sum(
        1 for item in resolved if item.metadata_write_status in ("failed", "unavailable")
    )
    stats.metadata_verify_failed = sum(1 for item in resolved if item.metadata_verify_status == "failed")
    _record_item_operation(resolved, "embedded_metadata_verify", lambda item: item.metadata_verify_status)


def _block_sync_filesystem_timestamps(ctx: PipelineContext) -> None:
    msg("Sync file dates", "stage")
    synced, modified_synced = sync_filesystem_timestamps(ctx.state.get("resolved_items", []))
    ctx.state["synced_count"] = synced
    ctx.state["modified_synced_count"] = modified_synced
    ctx.stats.synced = synced
    resolved = ctx.state.get("resolved_items", [])
    ctx.stats.filesystem_modified_failed = sum(1 for item in resolved if item.filesystem_modified_status == "failed")
    ctx.stats.filesystem_created_failed = sum(1 for item in resolved if item.filesystem_created_status == "failed")
    _record_item_operation(resolved, "windows_timestamps", lambda item: "verified" if item.synced_ok else "needs_attention")


def _block_archive_json_sidecars(ctx: PipelineContext) -> None:
    config, stats, state = ctx.config, ctx.stats, ctx.state
    items = state.get("active_items", state.get("items", []))
    moved = archive_json_sidecars(items, state["json_index"], config.target_dir, config.move_json)
    state["json_moved"] = moved
    stats.cleaned_jsons = moved
    _record_item_operation(items, "json_sidecar_archive",
                           lambda item: "archived" if item.sidecar_archived else
                           "archive_failed" if item.error_code == ERR_JSON_ARCHIVE else "not_found")


def _block_snapshot_repair_plan(ctx: PipelineContext) -> None:
    state, config = ctx.state, ctx.config
    items = state["items"]
    android_only = bool(state.get("android_only_snapshot"))
    json_paths = [] if android_only else [path for paths in state["json_index"].by_dir.values() for path in paths]
    msg("Prepare transfer snapshot", "stage")
    ctx.state["plan"] = RepairPlan(
        items=items,
        metadata_records=state["metadata_records"],
        csv_map=state["csv_map"],
        json_index=state["json_index"],
        embedded_dates=state["embedded_dates"],
        metadata_files=state["metadata_files"],
        archives=state["archives"],
        media_signatures=_path_signatures([item.path for item in items if item.path], "Check media files"),
        metadata_signatures={} if android_only else _path_signatures(state["metadata_files"], "Check metadata files"),
        json_signatures={} if android_only else _path_signatures(json_paths, "Check JSON sidecars"),
        archive_signatures={} if android_only else archive_signatures(state["archives"]),
        metadata_csv_duplicate_copies=state["duplicate_csv_copies"],
        metadata_csv_in_archives=state["archive_csv_count"],
        json_count=state["json_count"],
        dated_csv_rows=state["dated_rows"],
        media_roots=state.get("scan_roots", [config.target_dir]),
    )


def validate_android_repair_plan(plan: RepairPlan) -> None:
    """Validate only media sources used by ADB; sidecars, CSVs and ZIPs are irrelevant here."""
    current = _path_signatures([item.path for item in plan.items if item.path], "Validate Android media")
    if current != plan.media_signatures:
        raise RuntimeError("The media files changed after the Android preview. Run a new preview before LIVE.")


def _block_validate_android_plan(ctx: PipelineContext) -> None:
    plan = ctx.state.get("plan")
    if plan is None:
        raise RuntimeError("Android LIVE requires a completed transfer preview.")
    validate_android_repair_plan(plan)


def _block_validate_repair_plan(ctx: PipelineContext) -> None:
    plan = ctx.state.get("plan")
    if plan is None:
        raise RuntimeError("LIVE date repair requires a completed dry-preview plan.")
    validate_repair_plan(ctx.config, plan)
    ctx.state.update({
        "items": plan.items, "active_items": plan.items, "resolved_items": [i for i in plan.items if i.capture_dt],
        "csv_map": plan.csv_map, "json_index": plan.json_index,
        "embedded_dates": plan.embedded_dates,
    })


def cleanup_staging(config: Config, staging_dirs: list[Path]) -> int:
    """Remove only fully empty staging trees; retain every unresolved file.

    Earlier releases called this helper but did not include its definition,
    causing a NameError after successful processing. This implementation never
    deletes residual media, JSON, partial files, or unknown files.
    """
    removed = 0
    for root in sorted({Path(p) for p in staging_dirs}, key=lambda p: len(p.parts), reverse=True):
        if not root.exists() or not root.is_dir():
            continue
        # Prune empty child directories bottom-up, but never remove file contents.
        try:
            for base, dirs, files in os.walk(root, topdown=False):
                if files:
                    continue
                for dirname in dirs:
                    child = Path(base) / dirname
                    try:
                        child.rmdir()
                    except OSError:
                        pass
                try:
                    Path(base).rmdir()
                    removed += 1
                except OSError:
                    pass
        except OSError as exc:
            msg(f"Could not finish staging cleanup for {root}: {exc}", "warning")
        if root.exists():
            residual = 0
            try:
                for _, _, files in os.walk(root):
                    residual += len(files)
            except OSError:
                residual = -1
            msg(
                f"Preserved staging folder {root.name}: {residual if residual >= 0 else 'unknown'} unresolved file(s).",
                "warning",
            )
    return removed


def _block_write_full_reports(ctx: PipelineContext) -> None:
    config, stats, state = ctx.config, ctx.stats, ctx.state
    items = state["items"]
    msg("Write reports", "stage")
    stats.skipped = sum(1 for item in items if item.error_code != 0)
    summary_path = write_metadata_accounting(config, state["metadata_records"], items, stats, "FULL PROCESSING")
    msg(f"Audit and summary written to {config.report_dir}", "success")
    cleanup_staging(config, state.get("staging_dirs", []))


def _block_write_repair_reports(ctx: PipelineContext) -> None:
    config, stats, state = ctx.config, ctx.stats, ctx.state
    plan = state["plan"]
    stats.skipped = sum(1 for item in plan.items if item.error_code != 0)
    summary_path = write_metadata_accounting(config, plan.metadata_records, plan.items, stats, "DATE REPAIR")
    print_repair_summary(config, plan, "LIVE", stats.metadata_written,
                         stats.metadata_unchanged, stats.synced, stats.cleaned_jsons)
    msg(f"Consolidated audit and summary written to {config.report_dir}", "success")


# ----- Android / ADB transfer workflow -----

def _adb_connection_lost(result: subprocess.CompletedProcess) -> bool:
    detail = f"{result.stdout or ''}\n{result.stderr or ''}".casefold()
    markers = (
        "cannot connect to daemon", "cannot connect to server", "daemon still not running",
        "failed to start daemon", "connection refused", "connection attempt failed",
        "cannot connect to 127.0.0.1:5037", "server is out of date", "device offline",
        "no devices/emulators found", "transport error", "device not found",
    )
    return result.returncode != 0 and any(marker in detail for marker in markers)


def _adb_server_listener_pids() -> list[int]:
    """Find Windows processes listening on ADB's default server port (5037)."""
    if os.name != "nt":
        return []
    flags = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=8, creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    pids = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper().startswith("TCP"):
            local, state, pid_text = parts[1], parts[3].upper(), parts[4]
            if local.rsplit(":", 1)[-1] == "5037" and state == "LISTENING" and pid_text.isdigit():
                pids.add(int(pid_text))
    return sorted(pids)


def _clear_stuck_adb_server() -> str:
    """Stop only processes holding ADB's server port when a normal restart fails."""
    if os.name != "nt":
        return ""
    pids = _adb_server_listener_pids()
    if not pids:
        return "No process was identified listening on TCP port 5037."
    messages = []
    for pid in pids:
        try:
            stopped = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            messages.append(f"Stopped port-5037 process {pid}." if stopped.returncode == 0
                            else f"Could not stop port-5037 process {pid}: {(stopped.stderr or stopped.stdout).strip()}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            messages.append(f"Could not stop port-5037 process {pid}: {exc}")
    return " ".join(messages)


def _restart_adb_server(adb_path: Path, serial: str) -> tuple[bool, str]:
    """Recover a wedged ADB server, then wait for the same authorized device."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    base = [str(adb_path)]
    last_state = "ADB server did not become ready"
    cleanup_detail = ""

    # First use ADB's own shutdown. If its daemon is wedged or port 5037 is
    # occupied, clear the listener and make one clean second startup attempt.
    for startup_attempt in range(2):
        try:
            try:
                subprocess.run(
                    base + ["kill-server"], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=8, creationflags=flags,
                )
            except subprocess.TimeoutExpired:
                last_state = "adb kill-server timed out"

            if startup_attempt:
                cleanup_detail = _clear_stuck_adb_server()
                time.sleep(1)

            try:
                start = subprocess.run(
                    base + ["start-server"], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=20, creationflags=flags,
                )
                if start.returncode != 0:
                    last_state = (start.stderr or start.stdout or "ADB start-server failed").strip()
                else:
                    last_state = "waiting for the selected device"
            except subprocess.TimeoutExpired:
                last_state = "adb start-server timed out"

            # ADB may report a startup error while a previously running server
            # is still usable, so test the device before deciding to fail.
            for delay in (0, 1, 2, 3, 5, 8):
                if delay:
                    time.sleep(delay)
                try:
                    devices = subprocess.run(
                        base + ["devices", "-l"], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=6, creationflags=flags,
                    )
                except subprocess.TimeoutExpired:
                    last_state = "adb devices -l timed out while checking server readiness"
                    continue
                if devices.returncode != 0:
                    last_state = (devices.stderr or devices.stdout or "device enumeration failed").strip()
                    continue
                for line in devices.stdout.splitlines():
                    parts = line.strip().split()
                    if len(parts) >= 2 and parts[0] == serial:
                        if parts[1] == "device":
                            return True, ""
                        last_state = f"device state is {parts[1]}"
                        break
        except OSError as exc:
            last_state = str(exc)

    extra = f" {cleanup_detail}" if cleanup_detail else ""
    return False, f"ADB recovery failed: {last_state}.{extra} The phone must remain connected and authorized."


def adb_run(adb_path: Path, serial: str, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    """Run an ADB command, recovering only recognized host/device connection failures."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    command = [str(adb_path), "-s", serial, *map(str, args)]
    last = None
    for attempt in range(ADB_RECOVERY_ATTEMPTS):
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, creationflags=flags,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return subprocess.CompletedProcess(command, 124, stdout, (stderr + "\nADB command timed out.").strip())
        last = result
        if result.returncode == 0 or not _adb_connection_lost(result):
            return result
        if attempt + 1 >= ADB_RECOVERY_ATTEMPTS:
            break
        msg(f"ADB connection lost; restarting server ({attempt + 1}/{ADB_RECOVERY_ATTEMPTS - 1})", "warning")
        recovered, detail = _restart_adb_server(adb_path, serial)
        if not recovered:
            return subprocess.CompletedProcess(
                command, 1, result.stdout or "",
                f"{(result.stderr or result.stdout or 'ADB connection lost').strip()}\n{detail}",
            )
        time.sleep(ADB_RECOVERY_WAIT_SECONDS[min(attempt, len(ADB_RECOVERY_WAIT_SECONDS) - 1)])
    return last


def adb_shell(adb_path: Path, serial: str, command: str, timeout: int = 60) -> subprocess.CompletedProcess:
    """Run one safely quoted command in the selected Android shell."""
    return adb_run(adb_path, serial, "shell", command, timeout=timeout)


def find_adb() -> Optional[Path]:
    """Find Android Debug Bridge from PATH, SDK environment variables, or common locations."""
    candidates = ["adb.exe", "adb"]
    env_roots = [os.environ.get("ANDROID_SDK_ROOT"), os.environ.get("ANDROID_HOME")]
    if os.environ.get("LOCALAPPDATA"):
        env_roots.append(str(Path(os.environ["LOCALAPPDATA"]) / "Android" / "Sdk"))
    env_roots.extend([
        str(Path.home() / "AppData" / "Local" / "Android" / "Sdk"),
        str(Path.home() / "Android" / "Sdk"),
    ])
    for root in env_roots:
        if root:
            base = Path(root).expanduser()
            for filename in candidates:
                path = base / "platform-tools" / filename
                if path.is_file():
                    return path.resolve()
    return resolve_tool_path(candidates, "ANDROID_ADB_PATH", None, "adb")


def adb_devices(adb_path: Path) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return authorized devices and other listed devices (offline/unauthorized)."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(
        [str(adb_path), "devices", "-l"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=20, creationflags=flags,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "ADB device enumeration failed.").strip())
    ready, unavailable = [], []
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) < 2 or parts[0].lower() == "list":
            continue
        details = " ".join(parts[2:])
        if parts[1] == "device":
            ready.append((parts[0], details))
        else:
            unavailable.append((parts[0], parts[1] + (f" ({details})" if details else "")))
    return ready, unavailable


def verify_adb_device(adb_path: Path, serial: str) -> None:
    """Require the shell tools used for content and timestamp verification."""
    command = (
        "command -v sha256sum >/dev/null 2>&1 && "
        "command -v touch >/dev/null 2>&1 && "
        "command -v stat >/dev/null 2>&1 && echo GTMO_ADB_READY"
    )
    proc = adb_shell(adb_path, serial, command, timeout=20)
    if proc.returncode != 0 or "GTMO_ADB_READY" not in proc.stdout:
        raise RuntimeError(
            "The selected Android device does not expose the required shell tools "
            "(sha256sum, touch and stat). No files were transferred."
        )


def sha256_file(path: Path) -> str:
    """Calculate a streaming SHA-256 digest without loading the file into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def android_destination_path(source_dir: Path, source_file: Path, destination: str) -> str:
    """Map a local file to DCIM while preserving its useful subfolder structure."""
    try:
        relative = source_file.relative_to(source_dir)
    except ValueError as exc:
        raise ValueError(f"Source file is outside the selected source folder: {source_file}") from exc
    parts = list(relative.parts)
    while parts and (parts[0].casefold() == "takeout" or parts[0].casefold().startswith("takeout-")):
        parts.pop(0)
    if parts and parts[0].casefold() == "google photos":
        parts.pop(0)
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe Android destination path derived from: {source_file}")
    return str(PurePosixPath(destination, *parts))


def normalize_android_destination(raw: str) -> str:
    """Validate an absolute Android path and normalize redundant separators."""
    text = raw.strip().replace("\\", "/")
    if not text.startswith("/"):
        raise ValueError("Android destination must be an absolute path, such as /sdcard/DCIM.")
    path = PurePosixPath(text)
    if any(part == ".." for part in path.parts):
        raise ValueError("Android destination cannot contain '..' path segments.")
    normalized = str(path)
    if normalized == "/":
        raise ValueError("Android destination cannot be the device root.")
    return normalized.rstrip("/")


def _inspect_remote_file(plan: AndroidTransferPlan, remote_path: str) -> Optional[tuple[int, str]]:
    """Create the parent and inspect existence, size and hash in one device round-trip."""
    quoted = shlex.quote(remote_path)
    parent = shlex.quote(str(PurePosixPath(remote_path).parent))
    command = (
        f"mkdir -p {parent} && if [ -f {quoted} ]; then "
        f"printf 'GTMO_EXISTS\\n'; printf 'GTMO_SIZE='; wc -c < {quoted}; "
        f"printf 'GTMO_SHA='; sha256sum {quoted}; else printf 'GTMO_MISSING\\n'; fi"
    )
    proc = adb_shell(plan.adb_path, plan.device_serial, command, timeout=180)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "Could not inspect Android destination.").strip())
    if "GTMO_MISSING" in proc.stdout:
        return None
    size_match = re.search(r"(?m)^GTMO_SIZE=(\d+)\s*$", proc.stdout)
    hash_match = re.search(r"(?m)^GTMO_SHA=.*?\b([0-9a-fA-F]{64})\b", proc.stdout)
    if "GTMO_EXISTS" not in proc.stdout or not size_match or not hash_match:
        raise RuntimeError(f"Android returned an incomplete destination inspection for {remote_path}.")
    return int(size_match.group(1)), hash_match.group(1).lower()


def _verify_remote_file(plan: AndroidTransferPlan, remote_path: str) -> tuple[int, str]:
    """Read remote size and SHA-256 together after push."""
    quoted = shlex.quote(remote_path)
    command = (
        f"if [ -f {quoted} ]; then printf 'GTMO_SIZE='; wc -c < {quoted}; "
        f"printf 'GTMO_SHA='; sha256sum {quoted}; else printf 'GTMO_MISSING\\n'; fi"
    )
    proc = adb_shell(plan.adb_path, plan.device_serial, command, timeout=240)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "Android file verification failed.").strip())
    size_match = re.search(r"(?m)^GTMO_SIZE=(\d+)\s*$", proc.stdout)
    hash_match = re.search(r"(?m)^GTMO_SHA=.*?\b([0-9a-fA-F]{64})\b", proc.stdout)
    if not size_match or not hash_match:
        raise RuntimeError(f"Android returned incomplete verification for {remote_path}.")
    return int(size_match.group(1)), hash_match.group(1).lower()

def _inspect_remote_batch(plan: AndroidTransferPlan, records: list[AndroidTransferRecord]) -> dict[int, Optional[tuple[int, str]]]:
    """Check destination collisions in groups, avoiding one ADB round-trip per file."""
    from itertools import islice
    results: dict[int, Optional[tuple[int, str]]] = {}
    # Keep each shell command comfortably below Windows command-line limits.
    for base in range(0, len(records), 20):
        chunk = records[base:base + 20]
        commands = []
        for offset, record in enumerate(chunk):
            index = base + offset
            path = shlex.quote(record.remote_path)
            commands.append(
                f"if [ -f {path} ]; then printf 'GTMO_EXISTS_{index}\\n'; "
                f"printf 'GTMO_SIZE_{index}='; wc -c < {path}; "
                f"printf 'GTMO_SHA_{index}='; sha256sum {path}; "
                f"else printf 'GTMO_MISSING_{index}\\n'; fi"
            )
        proc = adb_shell(plan.adb_path, plan.device_serial, "; ".join(commands), timeout=240)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "Could not inspect Android batch destinations.").strip())
        for offset, _record in enumerate(chunk):
            index = base + offset
            if f"GTMO_MISSING_{index}" in proc.stdout:
                results[index] = None
                continue
            size_match = re.search(rf"(?m)^GTMO_SIZE_{index}=(\d+)\s*$", proc.stdout)
            hash_match = re.search(rf"(?m)^GTMO_SHA_{index}=.*?\b([0-9a-fA-F]{{64}})\b", proc.stdout)
            if f"GTMO_EXISTS_{index}" not in proc.stdout or not size_match or not hash_match:
                raise RuntimeError(f"Incomplete Android destination check for {chunk[offset].remote_path}.")
            results[index] = (int(size_match.group(1)), hash_match.group(1).lower())
    return results


def _expected_remote_datetime(item: MediaItem) -> datetime:
    """Use GTMO's resolved capture date, falling back to the source file mtime."""
    if item.capture_dt:
        timestamp = item.capture_dt.timestamp()
    else:
        if not item.path:
            raise RuntimeError("Source path is unavailable for timestamp preservation.")
        timestamp = item.path.stat().st_mtime
    return datetime.fromtimestamp(timestamp).astimezone()


def _set_and_verify_android_timestamp(plan: AndroidTransferPlan, record: AndroidTransferRecord) -> None:
    """Set remote mtime using Android Toybox touch and verify it with stat."""
    expected_dt = _expected_remote_datetime(record.item)
    expected_epoch = int(expected_dt.timestamp())
    iso_value = expected_dt.isoformat(timespec="seconds")
    quoted_date = shlex.quote(iso_value)
    quoted_path = shlex.quote(record.remote_path)
    record.timestamp_expected = iso_value
    timestamp_proc = adb_shell(
        plan.adb_path, plan.device_serial,
        f"touch -m -d {quoted_date} {quoted_path} && printf 'GTMO_MTIME=' && stat -c %Y {quoted_path}",
    )
    if timestamp_proc.returncode != 0:
        raise RuntimeError((timestamp_proc.stderr or timestamp_proc.stdout or "Android timestamp set/read-back failed.").strip())
    match = re.search(r"(?m)^GTMO_MTIME=(\d{9,12})\s*$", timestamp_proc.stdout)
    if not match:
        raise RuntimeError(f"Android returned an unreadable timestamp for {record.remote_path}.")
    actual_epoch = int(match.group(1))
    record.timestamp_actual = str(actual_epoch)
    if abs(actual_epoch - expected_epoch) > 2:
        raise RuntimeError(
            f"Android timestamp differs from expected by {abs(actual_epoch - expected_epoch)} seconds."
        )
    record.timestamp_status = "verified"


def _request_android_media_scans(plan: AndroidTransferPlan, records: list[AndroidTransferRecord]) -> None:
    """Request one directory scan per completed batch, as in the fast PowerShell flow."""
    pending = [r for r in records if r.media_scan_status == "queued"]
    if not pending:
        return
    from urllib.parse import quote
    scan_uri = "file://" + quote(plan.destination.rstrip("/"), safe="/")
    proc = adb_shell(
        plan.adb_path, plan.device_serial,
        "am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE "
        f"-d {shlex.quote(scan_uri)} >/dev/null 2>&1",
        timeout=120,
    )
    status = "request_sent" if proc.returncode == 0 else "request_failed"
    for record in pending:
        record.media_scan_status = status

def _transfer_one_android_file(
    plan: AndroidTransferPlan, record: AndroidTransferRecord,
    existing: Optional[tuple[int, str]] = None,
) -> None:
    """Push one source file; remote size/date verification is deferred to a batch."""
    item = record.item
    if not item.path or not item.path.is_file():
        raise RuntimeError("Local source file no longer exists.")
    before = item.path.stat()
    signature_key = str(item.path.resolve()).casefold()
    expected_signature = plan.repair_plan.media_signatures.get(signature_key)
    if expected_signature and (before.st_size, before.st_mtime_ns) != expected_signature:
        raise RuntimeError("Local source changed after the preview; refusing to transfer it.")

    if existing is not None:
        # Existing destinations are uncommon on a first run. Retain full identity
        # checking here so a same-name file is never silently accepted/overwritten.
        local_hash = sha256_file(item.path)
        remote_size, remote_hash = existing
        if remote_size != before.st_size or remote_hash != local_hash:
            record.transfer_status = "destination_collision"
            raise RuntimeError(
                f"A different file already exists at {record.remote_path}; it was not overwritten."
            )
        record.local_sha256 = local_hash
        record.remote_sha256 = remote_hash
        record.transfer_status = "already_present"
        record.integrity_status = "verified"
        return

    push_proc = adb_run(
        plan.adb_path, plan.device_serial,
        "push", "-a", str(item.path), record.remote_path, timeout=900,
    )
    if push_proc.returncode != 0:
        record.transfer_status = "failed"
        detail = (push_proc.stderr or push_proc.stdout or "adb push failed.").strip()
        raise RuntimeError(detail[-1200:])
    record.transfer_status = "pushed"


def _verify_android_transfer_batch(
    plan: AndroidTransferPlan, records: list[AndroidTransferRecord], progress: Optional[Progress] = None,
) -> Optional[AndroidTransferRecord]:
    """Verify remote size and timestamp in grouped shell calls, then safely delete sources.

    adb push -a already carries the source mtime. The remote touch is therefore
    conditional and is only run when the resolved capture date differs. One shell
    process verifies up to 20 files, instead of one shell process per file.
    """
    candidates = [r for r in records if r.transfer_status in ("pushed", "already_present") and not r.error]
    if not candidates:
        return None
    first_failure = None
    for base in range(0, len(candidates), 20):
        chunk = candidates[base:base + 20]
        commands = []
        expected = {}
        for offset, record in enumerate(chunk):
            index = base + offset
            item = record.item
            if not item.path:
                record.error = "Local source path is unavailable after transfer."
                record.integrity_status = "not_verified"
                first_failure = first_failure or record
                continue
            try:
                local_stat = item.path.stat()
            except OSError as exc:
                record.error = f"Could not inspect local source for batch verification: {exc}"
                record.integrity_status = "not_verified"
                record.timestamp_status = "not_verified"
                record.source_delete_status = "retained"
                first_failure = first_failure or record
                continue
            expected_size = local_stat.st_size
            expected_dt = _expected_remote_datetime(item)
            expected_epoch = int(expected_dt.timestamp())
            iso_value = expected_dt.isoformat(timespec="seconds")
            try:
                local_hash = record.local_sha256 or sha256_file(item.path)
                after_hash = item.path.stat()
            except OSError as exc:
                record.error = f"Could not hash or recheck local source for batch verification: {exc}"
                record.integrity_status = "not_verified"
                record.timestamp_status = "not_verified"
                record.source_delete_status = "retained"
                first_failure = first_failure or record
                continue
            if (after_hash.st_size, after_hash.st_mtime_ns) != (local_stat.st_size, local_stat.st_mtime_ns):
                record.error = "Local source changed while its integrity hash was calculated; source retained."
                record.integrity_status = "not_verified"
                record.source_delete_status = "retained"
                first_failure = first_failure or record
                continue
            record.local_sha256 = local_hash
            expected[index] = (expected_size, expected_epoch, iso_value, local_stat.st_mtime_ns, local_hash)
            path_q = shlex.quote(record.remote_path)
            date_q = shlex.quote(iso_value)
            commands.append(
                f"if [ -f {path_q} ]; then "
                f"s=$(stat -c %s {path_q} 2>/dev/null); "
                f"if [ \"$s\" = {expected_size} ]; then "
                f"t=$(stat -c %Y {path_q} 2>/dev/null); "
                f"if [ \"$t\" != {expected_epoch} ]; then "
                f"touch -m -d {date_q} {path_q} 2>/dev/null && t=$(stat -c %Y {path_q} 2>/dev/null) || t=''; "
                f"fi; h=$(sha256sum {path_q} 2>/dev/null); h=${{h%% *}}; "
                f"printf 'GTMO_RESULT_{index}=%s,%s,%s\\n' \"$s\" \"$t\" \"$h\"; "
                f"else printf 'GTMO_SIZE_ERROR_{index}=%s\\n' \"$s\"; fi; "
                f"else printf 'GTMO_MISSING_{index}\\n'; fi"
            )
        if commands:
            proc = adb_shell(plan.adb_path, plan.device_serial, "; ".join(commands), timeout=240)
            output = proc.stdout or ""
            for offset, record in enumerate(chunk):
                index = base + offset
                if index not in expected:
                    continue
                expected_size, expected_epoch, iso_value, before_mtime_ns, local_hash = expected[index]
                result = re.search(rf"(?m)^GTMO_RESULT_{index}=(\d+),(\d{{9,12}}),([0-9a-fA-F]{{64}})\s*$", output)
                size_error = re.search(rf"(?m)^GTMO_SIZE_ERROR_{index}=(\d*)\s*$", output)
                if proc.returncode != 0 or not result:
                    if size_error:
                        detail = f"Remote size mismatch: expected {expected_size:,} bytes, received {size_error.group(1) or 'unknown'}."
                        record.integrity_status = "failed"
                    elif f"GTMO_MISSING_{index}" in output:
                        detail = "Remote file is missing after adb push."
                        record.integrity_status = "failed"
                    else:
                        detail = (proc.stderr or "Remote batch verification did not return a valid result.").strip()[-800:]
                        record.integrity_status = "not_verified"
                    record.timestamp_status = "not_verified"
                    record.source_delete_status = "retained"
                    record.error = detail
                    first_failure = first_failure or record
                    continue
                remote_size, actual_epoch, remote_hash = int(result.group(1)), int(result.group(2)), result.group(3).lower()
                if remote_size != expected_size:
                    record.integrity_status = "failed"
                    record.timestamp_status = "not_verified"
                    record.error = f"Remote size mismatch: expected {expected_size:,} bytes, received {remote_size:,}."
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                if remote_hash != local_hash:
                    record.integrity_status = "failed"
                    record.timestamp_status = "not_verified"
                    record.remote_sha256 = remote_hash
                    record.error = "Remote SHA-256 does not match the local source; source retained."
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                record.remote_sha256 = remote_hash
                record.integrity_status = "verified"
                if abs(actual_epoch - expected_epoch) > 2:
                    record.timestamp_status = "not_verified"
                    record.error = f"Android timestamp differs from expected by {abs(actual_epoch - expected_epoch)} seconds."
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                record.integrity_status = "verified"
                record.timestamp_expected = iso_value
                record.timestamp_actual = str(actual_epoch)
                record.timestamp_status = "verified"
                # Confirm the local source remained unchanged while ADB was working.
                try:
                    after = record.item.path.stat()
                except OSError as exc:
                    record.error = f"Could not recheck local source after transfer: {exc}"
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                if (after.st_size, after.st_mtime_ns) != (expected_size, before_mtime_ns):
                    record.error = "Local source changed during transfer; source retained for safety."
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                try:
                    record.item.path.unlink()
                except OSError as exc:
                    record.error = f"Remote transfer verified, but local source could not be deleted: {exc}"
                    record.source_delete_status = "retained"
                    first_failure = first_failure or record
                    continue
                record.source_delete_status = "deleted_after_verification"
                record.media_scan_status = "queued"
        if progress:
            progress.step(len(chunk))
    return first_failure

def write_android_reports(plan: AndroidTransferPlan, mode: str) -> tuple[Path, Path]:
    """Persist transfer results for all selected media, including unmatched extras."""
    source_dir = plan.repair_plan.json_index.target_dir
    config = Config(target_dir=source_dir)
    audit_path = write_unified_audit(
        config, plan.repair_plan.metadata_records, plan.repair_plan.items,
        "ANDROID TRANSFER", accounts=plan.accounts, android_records=plan.records,
    )
    eligible = [record for record in plan.records if record.selection_status == "eligible"]
    excluded_date = sum(record.selection_status == "excluded_after_cutoff" for record in plan.records)
    excluded_unknown = sum(record.selection_status == "excluded_unknown_date" for record in plan.records)
    pushed = sum(record.transfer_status == "pushed" for record in eligible)
    already = sum(record.transfer_status == "already_present" for record in eligible)
    integrity_ok = sum(record.integrity_status in ("verified", "size_verified") for record in eligible)
    timestamp_ok = sum(record.timestamp_status == "verified" for record in eligible)
    deleted = sum(record.source_delete_status == "deleted_after_verification" for record in eligible)
    retained = sum(record.source_delete_status != "deleted_after_verification" for record in eligible)
    failed = sum(bool(record.error) or record.transfer_status in ("failed", "destination_collision") for record in eligible)
    lookup_performed = plan.cutoff_date is not None
    unknown_dates = sum(not record.item.capture_dt for record in plan.records) if lookup_performed else 0
    summary_path = source_dir / SUMMARY_FILE_NAME
    cutoff_text = plan.cutoff_date.isoformat() if plan.cutoff_date else "No date limit"
    lines = [
        f"{APP} {VER} — ANDROID TRANSFER {mode}",
        f"Completed: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Source root: {source_dir}",
        "Selected album folders:", *(f"  {path}" for path in plan.repair_plan.media_roots),
        f"Google Photos expected records: {len(plan.accounts):,}",
        f"All discovered media files: {len(plan.records):,}",
        f"Additional/unmatched media included: {getattr(plan, 'additional_count', 0):,}",
        f"ADB: {plan.adb_path}", f"Android device: {plan.device_serial}",
        f"Android destination: {plan.destination}", f"Transfer files dated before: {cutoff_text}",
        f"Initial batch size: {plan.initial_batch_size}",
        f"Automatic transfer loop: {'Yes' if plan.transfer_loop_enabled else 'No (manual batch continuation)'}",
        f"Wait between batches: {plan.inter_batch_wait_seconds if plan.transfer_loop_enabled else 0} seconds", "",
        "SELECTION", f"Media files scanned: {len(plan.records):,}",
        f"Eligible for transfer: {len(eligible):,}",
        f"Excluded because date is on/after cutoff: {excluded_date:,}",
        f"Excluded because capture date is unknown: {excluded_unknown:,}",
        f"Capture-date lookup: {'performed for cutoff filtering' if lookup_performed else 'skipped (no date cutoff)'}",
        f"Files with unknown capture dates: {unknown_dates:,}" if lookup_performed else "Capture dates were not scanned because no cutoff was requested.",
        "", "TRANSFER RESULTS", f"Files pushed: {pushed:,}",
        f"Identical files already present and verified: {already:,}",
        f"Remote size/content check passed: {integrity_ok:,}",
        "Verification method: SHA-256 for pre-existing destinations; ADB success + remote size for new pushes.",
        f"Android timestamps verified: {timestamp_ok:,}",
        f"Local source files deleted after verification: {deleted:,}",
        f"Local source files retained: {retained:,}", f"Transfer failures/collisions: {failed:,}",
        f"Batches completed: {plan.batches_completed:,}", f"Run state: {plan.stopped_reason or mode}", "",
        f"Detailed row-level audit: {audit_path}",
        "Every selected media file, including additional/unmatched media, is included in the transfer plan.",
        "Media scan requests are best-effort; Android may index shared-storage media asynchronously.",
    ]
    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return audit_path, summary_path


def _block_android_load_inventory(ctx: PipelineContext) -> None:
    """Load all selected album media; Google Photos records are a benchmark, not a filter."""
    config, state, stats = ctx.config, ctx.state, ctx.stats
    metadata_root = state.get("android_metadata_root", config.target_dir)
    source_roots = list(dict.fromkeys(path.resolve() for path in (state.get("android_source_roots") or [config.target_dir])))
    msg("Read metadata.csv", "stage")
    records, metadata_files = load_metadata_records(config)
    if state.get("android_only_snapshot"):
        archives = []
    else:
        msg("Find ZIP archives", "stage")
        archives = discover_archives(config.target_dir)
    records, duplicate_copies = deduplicate_identical_metadata_inventories(records)
    normalize_album = _album_key
    if metadata_root.resolve() != config.target_dir.resolve():
        album = normalize_album(config.target_dir.name)
        subset = [record for record in records if normalize_album(record.album) == album]
        if subset:
            records = subset
    elif not state.get("android_all_albums", True):
        selected = {normalize_album(path.name) for path in source_roots}
        subset = [record for record in records if normalize_album(record.album) in selected]
        if subset:
            records = subset
    if not source_roots or any(not path.is_dir() for path in source_roots):
        raise RuntimeError("One or more selected Android album folders no longer exist.")
    msg("Find media files", "stage")
    items, json_count = discover_media(config, source_roots)
    if not items:
        raise RuntimeError("No supported media files were found in the selected Android album folder(s).")
    msg("Match media to Google Photos", "stage")
    accounts = account_metadata_rows(records, items, config.target_dir)
    matched_paths = {row.item.norm_orig_path for row in accounts if row.item and row.status == "present"}
    additional = sum(1 for item in items if is_final_output_file(item, config.target_dir) and item.norm_orig_path not in matched_paths)
    stats.metadata_rows = len(records)
    stats.metadata_unique_records = metadata_unique_count(records)
    stats.metadata_dated_rows = sum(bool(record.taken_dt) for record in records)
    state.update({
        "metadata_records": records, "metadata_files": metadata_files, "archives": archives,
        "archive_csv_count": 0, "duplicate_csv_copies": duplicate_copies,
        "csv_map": index_metadata_records(records)[0], "dated_rows": stats.metadata_dated_rows,
        "items": items, "json_count": json_count, "scan_roots": source_roots,
        "json_index": AndroidIndexRoot(config.target_dir) if state.get("android_only_snapshot") else JSONIndex(config.target_dir, source_roots),
        "android_additional_count": additional,
        "android_accounts": accounts,
        "embedded_dates": {}, "embedded_date_fields": {},
    })
    stats.additional_media = additional
    for folder in source_roots:
        folder_items = [item for item in items if item.path and item.path.parent.resolve() == folder.resolve()]
        msg(f"Source album: {folder} — {len(folder_items):,} media file(s)", "info")
    msg(
        f"Google Photos records: {stats.metadata_unique_records:,}; "
        f"additional/unmatched media: {additional:,}. All {len(items):,} media files remain eligible.",
        "success",
    )


def _block_android_build_plan(ctx: PipelineContext) -> None:
    state, config = ctx.state, ctx.config
    repair_plan: RepairPlan = state["plan"]
    cutoff: Optional[date] = state["android_cutoff"]
    destination = state["android_destination"]
    records = []
    progress = Progress("Build Android transfer list", len(repair_plan.items))
    for item in repair_plan.items:
        if cutoff and not item.capture_dt:
            selection = "excluded_unknown_date"
        elif cutoff and item.capture_dt and item.capture_dt.date() >= cutoff:
            selection = "excluded_after_cutoff"
        else:
            selection = "eligible"
        remote = android_destination_path(config.target_dir, item.path or item.orig_path, destination)
        records.append(AndroidTransferRecord(
            item=item, remote_path=remote, selection_status=selection,
            device_serial=state["android_device"],
        ))
        progress.step()
    progress.done()
    accounts = state.get("android_accounts") or account_metadata_rows(
        repair_plan.metadata_records, repair_plan.items, config.target_dir
    )
    transfer_plan = AndroidTransferPlan(
        repair_plan=repair_plan,
        adb_path=state["adb_path"],
        device_serial=state["android_device"],
        destination=destination,
        cutoff_date=cutoff,
        initial_batch_size=state["android_batch_size"],
        records=records,
        accounts=accounts,
        transfer_loop_enabled=state.get("android_transfer_loop", False),
        inter_batch_wait_seconds=state.get("android_inter_batch_wait", 60),
    )
    transfer_plan.additional_count = state.get("android_additional_count", 0)
    state["android_plan"] = transfer_plan
    ctx.state["android_candidates"] = [r for r in records if r.selection_status == "eligible"]


def _block_android_write_preview(ctx: PipelineContext) -> None:
    plan: AndroidTransferPlan = ctx.state["android_plan"]
    write_android_reports(plan, "PREVIEW")
    candidates = sum(1 for record in plan.records if record.selection_status == "eligible")
    excluded = len(plan.records) - candidates
    msg(f"Android preview ready: {candidates:,} eligible; {excluded:,} excluded", "success")


def _block_android_transfer_batches(ctx: PipelineContext) -> None:
    """Transfer in batches; defer remote verification to grouped shell calls."""
    plan: AndroidTransferPlan = ctx.state["android_plan"]
    pending = [r for r in plan.records if r.selection_status == "eligible"
               and r.source_delete_status != "deleted_after_verification"]
    batch_size = plan.initial_batch_size
    if not pending:
        plan.stopped_reason = "no eligible files remaining"
        write_android_reports(plan, "LIVE")
        msg("No eligible Android transfer files remain.", "success")
        return

    while pending:
        batch = pending[:batch_size]
        msg(
            f"Starting Android batch {plan.batches_completed + 1:,} "
            f"({len(batch):,} files; {len(pending):,} eligible files remaining)", "stage"
        )
        batch_bytes = sum(max(0, r.item.size or 0) for r in batch)
        ext_counts = defaultdict(int)
        for record in batch:
            ext_counts[(record.item.ext or Path(record.item.name).suffix).lower() or "[no ext]"] += 1
        ext_summary = ", ".join(f"{ext} {count:,}" for ext, count in sorted(ext_counts.items()))
        msg(f"Batch payload: {batch_bytes / (1024 ** 3):.2f} GiB across {len(batch):,} files · {ext_summary}", "info")
        progress = Progress("ADB batch", len(batch))
        failed_record = None
        try:
            destination_checks = _inspect_remote_batch(plan, batch)
        except Exception as exc:
            plan.stopped_reason = f"destination preflight failed: {exc}"
            msg(f"ADB batch preflight failed: {exc}", "error")
            progress.done()
            write_android_reports(plan, "LIVE")
            return

        # Keep adb push -a as the transfer primitive (one push per file, as in the
        # user's fast PowerShell loop), but do no per-file follow-up shell calls.
        for batch_offset, record in enumerate(batch):
            file_size = max(0, record.item.size or (record.item.path.stat().st_size if record.item.path else 0))
            ext = record.item.ext or Path(record.item.name).suffix or "[no ext]"
            progress.set_detail(f"{record.item.name} · {ext} · {file_size / (1024 ** 2):.1f} MiB")
            try:
                _transfer_one_android_file(plan, record, destination_checks.get(batch_offset))
            except Exception as exc:
                record.error = str(exc)
                if record.transfer_status == "pending":
                    record.transfer_status = "failed"
                if record.integrity_status == "not_attempted":
                    record.integrity_status = "not_verified"
                if record.timestamp_status == "not_attempted":
                    record.timestamp_status = "not_verified"
                record.source_delete_status = "retained"
                failed_record = failed_record or record
            progress.step()
            if failed_record:
                break

        # Switch the same dashboard bar from transfer to grouped verification.
        # Verification advances once per remotely checked chunk (up to 20 files).
        progress.done()
        verify_candidates = sum(
            1 for r in batch
            if r.transfer_status in ("pushed", "already_present") and not r.error
        )
        verify_progress = Progress("Verifying batch", verify_candidates)
        verify_failure = _verify_android_transfer_batch(plan, batch, verify_progress)
        verify_progress.done()
        failed_record = failed_record or verify_failure
        verified_for_scan = [r for r in batch if r.source_delete_status == "deleted_after_verification"]
        _request_android_media_scans(plan, verified_for_scan)

        batch_operations = []
        for record in batch:
            source_key_path = record.item.orig_path or record.item.path
            if source_key_path:
                try:
                    source_key = str(source_key_path.resolve()).casefold()
                except OSError:
                    source_key = str(source_key_path).casefold()
                batch_operations.append((
                    source_key, "android_transfer", record.transfer_status,
                    {"destination": record.remote_path, "integrity": record.integrity_status,
                     "timestamp": record.timestamp_status, "source_delete": record.source_delete_status,
                     "error": record.error[:500] if record.error else ""},
                ))
        if batch_operations:
            get_state_store(plan.repair_plan.json_index.target_dir).record_operations(batch_operations)
        plan.batches_completed += 1
        if failed_record:
            write_android_reports(plan, "LIVE")
            plan.stopped_reason = f"stopped after failure: {failed_record.item.name}"
            msg(f"ADB transfer stopped on {failed_record.item.name}: {failed_record.error}", "error")
            return

        completed_ids = {id(record) for record in batch}
        pending = [record for record in pending if id(record) not in completed_ids]
        msg(
            f"Batch ({plan.batches_completed}) complete. Verified and removed "
            f"{sum(1 for r in batch if r.source_delete_status == 'deleted_after_verification'):,} "
            f"local file(s). {len(pending):,} eligible files remain.", "success"
        )
        if not pending:
            plan.stopped_reason = "all eligible files transferred and verified"
            break
        if plan.transfer_loop_enabled:
            wait_seconds = plan.inter_batch_wait_seconds
            if wait_seconds > 0:
                msg(f"Waiting {wait_seconds:,} second(s) before the next batch. Press CTRL+C to pause safely.", "stage")
                delay_progress = Progress("Batch delay", wait_seconds)
                try:
                    for _ in range(wait_seconds):
                        time.sleep(1)
                        delay_progress.step()
                    delay_progress.done()
                except KeyboardInterrupt:
                    delay_progress.done()
                    plan.stopped_reason = "paused by user during inter-batch wait; remaining source files are intact"
                    write_android_reports(plan, "LIVE")
                    msg("Transfer paused. Verified batches remain complete; unprocessed source files are intact.", "warning")
                    return
            else:
                msg("Next batch", "stage")
            continue
        while True:
            try:
                choice = input(
                    f"  {C}?{R} Press ENTER for the next 100 files, enter a custom number, "
                    "or type 'q' to pause: "
                ).strip().lower()
            except KeyboardInterrupt:
                choice = "q"
            if choice == "":
                batch_size = 100
                break
            if choice == "q":
                plan.stopped_reason = "paused by user; remaining source files are intact"
                msg("Transfer paused. Run GTMO again and select Android transfer to resume with remaining source files.", "warning")
                return
            if choice.isdigit() and int(choice) > 0:
                batch_size = int(choice)
                break
            msg("Enter a positive number, press ENTER for 100, or type 'q' to pause.", "warning")
    write_android_reports(plan, "LIVE")

def _block_android_write_reports(ctx: PipelineContext) -> None:
    plan: AndroidTransferPlan = ctx.state["android_plan"]
    write_android_reports(plan, "LIVE")
    msg(f"Android transfer audit and summary updated in {plan.repair_plan.json_index.target_dir}", "success")


ANDROID_PREVIEW_WORKFLOW = WorkflowRecipe(
    "Android transfer preview with date cutoff",
    ("android_load_inventory", "read_embedded_dates", "resolve_dates", "snapshot_repair_plan",
     "android_build_plan", "android_write_preview"),
)
ANDROID_PREVIEW_NO_CUTOFF_WORKFLOW = WorkflowRecipe(
    "Android transfer preview",
    ("android_load_inventory", "snapshot_repair_plan", "android_build_plan", "android_write_preview"),
)
ANDROID_LIVE_WORKFLOW = WorkflowRecipe(
    "Android ADB transfer",
    ("validate_android_plan", "android_transfer_batches", "android_write_reports"),
)


OPERATION_BLOCKS = {
    block.name: block for block in (
        OperationBlock("full_preflight_metadata", _block_full_preflight_metadata),
        OperationBlock("full_preflight_manifest", _block_full_preflight_manifest),
        OperationBlock("validate_full_plan", _block_validate_full_plan),
        OperationBlock("extract_archives", _block_extract_archives),
        OperationBlock("discover_media", _block_discover_media),
        OperationBlock("organize_media", _block_organize_media),
        OperationBlock("load_repair_inventory", _block_load_repair_inventory),
        OperationBlock("read_embedded_dates", _block_read_embedded_dates),
        OperationBlock("resolve_dates", _block_resolve_dates),
        OperationBlock("write_embedded_metadata", _block_write_embedded_metadata),
        OperationBlock("verify_embedded_metadata", _block_verify_embedded_metadata),
        OperationBlock("sync_filesystem_timestamps", _block_sync_filesystem_timestamps),
        OperationBlock("archive_json_sidecars", _block_archive_json_sidecars),
        OperationBlock("snapshot_repair_plan", _block_snapshot_repair_plan),
        OperationBlock("validate_repair_plan", _block_validate_repair_plan),
        OperationBlock("validate_android_plan", _block_validate_android_plan),
        OperationBlock("write_full_reports", _block_write_full_reports),
        OperationBlock("write_repair_reports", _block_write_repair_reports),
        OperationBlock("android_load_inventory", _block_android_load_inventory),
        OperationBlock("android_build_plan", _block_android_build_plan),
        OperationBlock("android_write_preview", _block_android_write_preview),
        OperationBlock("android_transfer_batches", _block_android_transfer_batches),
        OperationBlock("android_write_reports", _block_android_write_reports),
    )
}

FULL_DRY_WORKFLOW = WorkflowRecipe(
    "Full Takeout preview", ("full_preflight_metadata", "full_preflight_manifest")
)
FULL_LIVE_WORKFLOW = WorkflowRecipe(
    "Full Takeout processing", (
        "validate_full_plan", "extract_archives", "discover_media", "organize_media",
        "read_embedded_dates", "resolve_dates", "write_embedded_metadata",
        "verify_embedded_metadata", "sync_filesystem_timestamps", "archive_json_sidecars",
        "write_full_reports",
    ),
)
REPAIR_PREVIEW_WORKFLOW = WorkflowRecipe(
    "Date repair preview", (
        "load_repair_inventory", "read_embedded_dates", "resolve_dates", "snapshot_repair_plan",
    ),
)
REPAIR_LIVE_WORKFLOW = WorkflowRecipe(
    "Date repair", (
        "validate_repair_plan", "write_embedded_metadata", "verify_embedded_metadata",
        "sync_filesystem_timestamps", "archive_json_sidecars", "write_repair_reports",
    ),
)


def configured_workflow(recipe: WorkflowRecipe, config: Config) -> WorkflowRecipe:
    """Apply Config choices to the recipe before running its ordered operation blocks."""
    selected = tuple(
        block for block in recipe.blocks
        if not (block == "archive_json_sidecars" and not config.move_json)
    )
    return WorkflowRecipe(recipe.name, selected)


def run_pass(config: Config, stats: RunStats, is_dry: bool, plan: Optional[RunPlan] = None) -> Optional[RunPlan]:
    """Run the selected full-processing recipe; dry preview state is reused for LIVE."""
    label = "DRY PREVIEW" if is_dry else "LIVE"
    if DASHBOARD:
        DASHBOARD.message(f"{label} RUN — {config.target_dir}", "stage")
    else:
        say(f"\n{INDENT}{C}{B}{label} RUN{R} {D}— {config.target_dir}{R}")
    context = PipelineContext(config=config, mode=label, stats=stats)
    if plan is not None:
        context.state["plan"] = plan
    recipe = FULL_DRY_WORKFLOW if is_dry else FULL_LIVE_WORKFLOW
    execute_workflow(context, configured_workflow(recipe, config))
    return context.state.get("plan")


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

def _run_android_recipe(context: PipelineContext, recipe: WorkflowRecipe) -> PipelineContext:
    """Execute an Android recipe with the same optional live terminal dashboard as GTMO."""
    global DASHBOARD
    if PLAIN_MODE:
        return execute_workflow(context, recipe)
    ui = LiveDashboard()
    with ui:
        if ui.rich_ok:
            DASHBOARD = ui
        else:
            msg("Rich is unavailable; using standard terminal progress.", "warning")
        try:
            return execute_workflow(context, recipe)
        finally:
            DASHBOARD = None


def run_android_preview(
    config: Config, adb_path: Path, device_serial: str, destination: str,
    cutoff: Optional[date], batch_size: int, metadata_root: Optional[Path] = None,
    source_roots: Optional[list[Path]] = None, all_albums: bool = True,
    transfer_loop: bool = False, inter_batch_wait_seconds: int = 60,
) -> AndroidTransferPlan:
    """Build an ADB preview; date lookup runs only when a cutoff requires it."""
    context = PipelineContext(config=config, mode="ANDROID PREVIEW")
    context.state.update({
        "android_only_snapshot": True,
        "adb_path": adb_path, "android_device": device_serial,
        "android_destination": destination, "android_cutoff": cutoff,
        "android_cutoff_only": cutoff is not None, "android_batch_size": batch_size,
        "android_transfer_loop": transfer_loop, "android_inter_batch_wait": inter_batch_wait_seconds,
        "android_metadata_root": metadata_root or config.target_dir,
        "android_source_roots": source_roots or [config.target_dir],
        "android_all_albums": all_albums,
    })
    recipe = ANDROID_PREVIEW_WORKFLOW if cutoff else ANDROID_PREVIEW_NO_CUTOFF_WORKFLOW
    _run_android_recipe(context, recipe)
    return context.state["android_plan"]


def run_android_live(plan: AndroidTransferPlan) -> AndroidTransferPlan:
    """Validate the previewed source inventory, then execute the ADB-only transfer recipe."""
    config = Config(target_dir=plan.repair_plan.json_index.target_dir)
    context = PipelineContext(config=config, mode="ANDROID LIVE")
    context.state.update({
        "plan": plan.repair_plan,
        "android_plan": plan,
    })
    _run_android_recipe(context, ANDROID_LIVE_WORKFLOW)
    return plan


def discover_flattened_album_folders(target_root: Path) -> list[tuple[Path, int]]:
    """Find direct child folders that contain flattened media files.

    GTMO places flattened media directly inside target_root/<album name>.
    Takeout archives/extraction roots and GTMO support folders are deliberately
    excluded so they cannot be mistaken for album choices.
    """
    ignored = {"json", "duplicates", "google photos", "bin"}
    found: list[tuple[Path, int]] = []
    if not target_root.is_dir():
        return found
    try:
        children = sorted(target_root.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        return found
    for folder in children:
        if not folder.is_dir():
            continue
        name = folder.name.casefold()
        if (name in ignored or name.startswith("_stage_") or name.startswith("takeout")
                or name.startswith(".")):
            continue
        try:
            count = sum(
                1 for file in folder.iterdir()
                if file.is_file() and file.suffix.casefold() in MEDIA_EXTS
            )
        except OSError:
            continue
        if count:
            found.append((folder.resolve(), count))
    return found


def prompt_android_album_folders(target_root: Path, albums: list[tuple[Path, int]]) -> list[Path]:
    """Automatically choose the sole flattened album or prompt for one/all."""
    if len(albums) == 1:
        folder, count = albums[0]
        msg(f"One flattened album found; selected automatically: {folder.name} ({count:,} files)", "success")
        return [folder]

    total = sum(count for _, count in albums)
    say(f"\n  {C}{B}FLATTENED ALBUM FOLDERS{R}")
    for index, (folder, count) in enumerate(albums, 1):
        say(f"    [{index}] {folder.name}  {D}({count:,} media files){R}")
    say(f"    [A] All albums  {D}({total:,} media files){R}")
    say("    [0] Cancel")
    while True:
        try:
            choice = input(f"  {C}?{R} Select album: ").strip().casefold()
        except KeyboardInterrupt:
            say("\nCancelled.")
            sys.exit(0)
        if choice in ("0", "q", "quit", "cancel"):
            return []
        if choice in ("a", "all"):
            return [folder for folder, _ in albums]
        if choice.isdigit() and 1 <= int(choice) <= len(albums):
            return [albums[int(choice) - 1][0]]
        msg(f"Enter a number from 1 to {len(albums)}, A for all albums, or 0 to cancel.", "warning")


def prompt_android_source(default_source: Path) -> Path:
    """Choose an existing local folder to scan for Android transfer."""
    shown = str(default_source).replace(str(Path.home()), "$HOME")
    while True:
        try:
            raw = input(f"  {C}?{R} Android source folder [{D}Enter = {shown}{R}]: ").strip()
        except KeyboardInterrupt:
            say("\nCancelled.")
            sys.exit(0)
        if not raw:
            return default_source.resolve()
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = default_source / path
        path = path.resolve()
        if path.is_dir():
            return path
        msg(f"Source folder not found or not a directory: {path}", "warning")


def prompt_android_destination(default: str = "/sdcard/DCIM") -> str:
    """Choose and validate the Android-side destination directory."""
    while True:
        try:
            raw = input(f"  {C}?{R} Android destination [{D}{default}{R}]: ").strip()
        except KeyboardInterrupt:
            say("\nCancelled.")
            sys.exit(0)
        try:
            return normalize_android_destination(raw or default)
        except ValueError as exc:
            msg(str(exc), "warning")


def prompt_android_cutoff() -> Optional[date]:
    """Optional inclusive-format date input; blank deliberately means no filter."""
    while True:
        try:
            raw = input(
                f"  {C}?{R} Transfer files dated before (YYYY-MM-DD) "
                f"[{D}Enter = no date limit{R}]: "
            ).strip()
        except KeyboardInterrupt:
            say("\nCancelled.")
            sys.exit(0)
        if not raw:
            return None
        try:
            parsed = datetime.strptime(raw, "%Y-%m-%d").date()
            if parsed.isoformat() != raw:
                raise ValueError
            return parsed
        except ValueError:
            msg("Enter a valid date in YYYY-MM-DD format, or press ENTER for no date limit.", "warning")


def prompt_positive_int(label: str, default: int) -> int:
    """Read a positive integer, accepting the displayed default on Enter."""
    while True:
        try:
            raw = input(f"  {C}?{R} {label} [{default}]: ").strip()
        except KeyboardInterrupt:
            say("\nCancelled.")
            sys.exit(0)
        if not raw:
            return default
        if raw.isdigit() and int(raw) > 0:
            return int(raw)
        msg("Enter a positive whole number.", "warning")


def prompt_int_range(label: str, default: int, minimum: int, maximum: int) -> int:
    """Read an integer within an inclusive range; Enter accepts the default."""
    while True:
        try:
            raw = input(f"  {C}?{R} {label} [{default}; {minimum}-{maximum}]: ").strip()
        except KeyboardInterrupt:
            say("\nCancelled.")
            sys.exit(0)
        if not raw:
            return default
        if raw.isdigit() and minimum <= int(raw) <= maximum:
            return int(raw)
        msg(f"Enter a whole number from {minimum} to {maximum}.", "warning")


def prompt_nonnegative_int(label: str, default: int) -> int:
    """Read a non-negative whole number; zero disables the wait."""
    while True:
        try:
            raw = input(f"  {C}?{R} {label} [{default} seconds; 0 = no wait]: ").strip()
        except KeyboardInterrupt:
            say("\nCancelled.")
            sys.exit(0)
        if not raw:
            return default
        if raw.isdigit():
            return int(raw)
        msg("Enter zero or a positive whole number of seconds.", "warning")


def choose_adb_device(adb_path: Path) -> str:
    """Select one authorized device; never guess between multiple devices."""
    ready, unavailable = adb_devices(adb_path)
    if not ready:
        if unavailable:
            say(f"\n  {Y}ADB devices found but not ready:{R}")
            for serial, state in unavailable:
                say(f"    {serial}: {state}")
        raise RuntimeError(
            "No authorized Android device is connected. Connect the phone, enable USB debugging, "
            "accept its authorization prompt, and try again."
        )
    if len(ready) == 1:
        serial, details = ready[0]
        msg(f"Selected Android device: {serial} {details}".strip(), "success")
        return serial
    say(f"\n  {C}{B}Authorized Android devices{R}")
    for index, (serial, details) in enumerate(ready, 1):
        say(f"    [{index}] {serial} {details}".rstrip())
    choice = prompt_int("device number", 1, "/".join(str(i) for i in range(1, len(ready) + 1)))
    serial = ready[choice - 1][0]
    msg(f"Selected Android device: {serial}", "success")
    return serial


def print_android_summary(plan: AndroidTransferPlan, mode: str = "PREVIEW") -> None:
    """Print a compact selection or transfer summary to the terminal."""
    eligible = [record for record in plan.records if record.selection_status == "eligible"]
    selected_sources = ", ".join(path.name for path in plan.repair_plan.media_roots) or str(plan.repair_plan.json_index.target_dir)
    pbul([
        ("Source root", str(plan.repair_plan.json_index.target_dir)),
        ("Selected album folder(s)", selected_sources),
        ("Android device", plan.device_serial),
        ("Android destination", plan.destination),
        ("Date cutoff", plan.cutoff_date.isoformat() if plan.cutoff_date else "No limit"),
        ("Media files scanned", f"{len(plan.records):,}"),
        ("Eligible for transfer", f"{len(eligible):,}"),
        ("Excluded by cutoff", f"{sum(1 for r in plan.records if r.selection_status == 'excluded_after_cutoff'):,}"),
        ("Unknown date excluded", f"{sum(1 for r in plan.records if r.selection_status == 'excluded_unknown_date'):,}"),
        ("Batch size", f"{plan.initial_batch_size:,}"),
        ("Automatic transfer loop", "Yes" if plan.transfer_loop_enabled else "No — manual continuation"),
        ("Wait between batches", f"{plan.inter_batch_wait_seconds:,} seconds" if plan.transfer_loop_enabled else "Not applicable"),
        ("Audit and summary", str(plan.repair_plan.json_index.target_dir)),
    ])
    if mode == "LIVE":
        pbul([
            ("Pushed", f"{sum(1 for r in eligible if r.transfer_status == 'pushed'):,}"),
            ("Already present", f"{sum(1 for r in eligible if r.transfer_status == 'already_present'):,}"),
            ("Verified and deleted locally", f"{sum(1 for r in eligible if r.source_delete_status == 'deleted_after_verification'):,}"),
            ("Retained locally", f"{sum(1 for r in eligible if r.source_delete_status != 'deleted_after_verification'):,}"),
        ])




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
    if tool_type == "adb":
        if chosen and chosen.is_file():
            return chosen
        if chosen and chosen.is_dir():
            for fn in ("adb.exe", "adb"):
                if (chosen / fn).is_file():
                    return (chosen / fn).resolve()
        found = find_adb()
        if found:
            return found
        msg("ADB was not found. Install Android SDK Platform-Tools or provide the adb executable path.", "error")
        return None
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
    archive_csv_count = 0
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




def main() -> None:
    """Interactive GTMO workflows, including verified ADB-only Android transfer."""
    enable_vt()
    say(f"\n  {C}{B}{APP} {VER}{R}")
    say(f"  {D}{SUB}{R}\n")

    target_dir = prompt_target(Path(__file__).resolve().parent)
    get_state_store(target_dir)
    show_recovery_assessment(target_dir)

    say(f"\n  {C}{B}Choose a workflow{R}")
    say("    [1] Process all media — preview, then confirm LIVE (default)")
    say("    [2] Process one album — preview, then confirm LIVE")
    say(f"    [3] {G}Repair dates on remaining files — no re-extraction or flattening{R}")
    say(f"    [4] {C}Transfer media to Android — ADB only{R}")
    say("    [5] Tools & reports")
    mode = prompt_int("choice", 1, "1/2/3/4/5")

    if mode == 4:
        say(f"\n  {C}{B}Android transfer (ADB){R}")
        album_folders = discover_flattened_album_folders(target_dir)
        if album_folders:
            source_roots = prompt_android_album_folders(target_dir, album_folders)
            if not source_roots:
                msg("Android transfer cancelled. No files were selected.", "success")
                return
            all_albums = len(source_roots) > 1 and len(source_roots) == len(album_folders)
            source_dir = target_dir
            metadata_root = target_dir
        else:
            msg("No flattened album folders were detected; using the folder selector instead.", "warning")
            source_dir = prompt_android_source(target_dir)
            source_roots = [source_dir]
            metadata_root = target_dir
            all_albums = True
        adb_path = prompt_path("ADB executable (required)", find_adb(), tool_type="adb")
        if not adb_path:
            msg("Android transfer cancelled: ADB is required for this workflow.", "error")
            return
        try:
            device_serial = choose_adb_device(adb_path)
            verify_adb_device(adb_path, device_serial)
        except Exception as exc:
            msg(f"Android preflight failed: {exc}", "error")
            return

        destination = prompt_android_destination("/sdcard/DCIM")
        cutoff = prompt_android_cutoff()
        transfer_loop = prompt_bool("Use an automatic transfer loop?", default=False)
        if transfer_loop:
            batch_size = prompt_int_range("Files per transfer batch (maximum 500)", 100, 1, 500)
            inter_batch_wait = prompt_nonnegative_int("Wait between batches", 60)
        else:
            # Preserve the previous manual batch workflow when automatic looping is declined.
            batch_size = prompt_positive_int("Files per batch", 100)
            inter_batch_wait = 0
        exiftool_path = None
        if cutoff:
            exiftool_path = prompt_path(
                "ExifTool (optional; fallback for files with no other capture date)",
                find_exiftool(), tool_type="exiftool",
            )
        else:
            msg("No cutoff; skipping date scan.", "info")
        cfg = Config(target_dir=source_dir, exiftool_path=exiftool_path)
        try:
            plan = run_android_preview(
                cfg, adb_path, device_serial, destination, cutoff, batch_size,
                metadata_root=metadata_root, source_roots=source_roots, all_albums=all_albums,
                transfer_loop=transfer_loop, inter_batch_wait_seconds=inter_batch_wait,
            )
        except Exception as exc:
            msg(f"Android transfer preview stopped: {exc}", "error")
            return

        say(f"\n  {C}{B}ANDROID TRANSFER PREVIEW{R}")
        print_android_summary(plan, "PREVIEW")
        if not any(record.selection_status == "eligible" for record in plan.records):
            msg("No files meet the selected transfer criteria. Nothing was transferred.", "warning")
            return
        if not prompt_bool(
            "Proceed with LIVE ADB transfer? Local files are deleted only after remote SHA-256 and timestamp verification",
            default=False,
        ):
            msg("Android transfer not approved. No media files were transferred or deleted.", "success")
            return
        try:
            run_android_live(plan)
        except Exception as exc:
            plan.stopped_reason = f"stopped safely: {exc}"
            write_android_reports(plan, "STOPPED")
            msg(f"Android transfer stopped safely: {exc}", "error")
            return
        say(f"\n  {C}{B}ANDROID TRANSFER RESULTS{R}")
        print_android_summary(plan, "LIVE")
        if plan.stopped_reason.startswith("stopped after failure"):
            msg(plan.stopped_reason, "error")
        elif plan.stopped_reason.startswith("paused by user"):
            msg(plan.stopped_reason, "warning")
        else:
            msg(plan.stopped_reason or "Android transfer finished.", "success")
        return

    if mode == 5:
        say(f"\n  {C}{B}Tools & reports{R}")
        say("    [1] Verify metadata.csv")
        say("    [2] Generate full manifest (optional export)")
        say("    [3] Reconcile albums (CSV vs manifest)")
        tool_mode = prompt_int("choice", 1, "1/2/3")
        if tool_mode == 1:
            msg("Check metadata.csv", "stage")
            cfg = Config(target_dir=target_dir)
            records, files = load_metadata_records(cfg)
            archive_records, archive_count = ([], 0)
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
            # metadata.csv is always downloaded separately; ZIPs are not searched for it.
            records, duplicate_csv_copies = deduplicate_identical_metadata_inventories(records)
            if duplicate_csv_copies:
                msg(f"Ignored {duplicate_csv_copies:,} exact duplicate metadata.csv inventory copy/copies", "info")
            msg("Scan archives", "stage")
            summary, entries = build_manifest(cfg, sevenzip)
            write_manifest_files(cfg, summary, entries)
            msg(f"Optional manifest export written to {cfg.target_dir}", "success")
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
        video_meta = prompt_bool("Embed video metadata (slower)?", default=True)
        move_json = prompt_bool("Move successfully applied JSON sidecars into ./json?", default=True)
        cfg = Config(
            target_dir=target_dir, exiftool_path=exiftool_path,
            write_video_metadata=video_meta, move_json=move_json,
        )
        exiftool = ExifToolImpl(exiftool_path, chunk_size=cfg.chunk_size)
        try:
            plan = run_repair_with_ui(cfg, exiftool, is_dry=True)
            print_repair_summary(cfg, plan, "DRY PREVIEW")
        except Exception as exc:
            msg(f"Date repair preview stopped: {exc}", "error")
            return
        if not prompt_bool("Proceed with LIVE date repair? Only existing media dates will be changed", default=False):
            msg("Date repair not approved. Media files were not changed; preview audit was saved.", "success")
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

    exiftool_path = prompt_path("ExifTool (required to write and verify embedded dates)", find_exiftool(), tool_type="exiftool")
    if not exiftool_path:
        msg("Full processing requires ExifTool to normalize and verify embedded date fields. Nothing was changed.", "error")
        return
    sevenzip_path = prompt_path("7-Zip (optional; Python fallback available)", find_7zip(), tool_type="7z")
    say(f"\n  {C}{B}Duplicate handling{R}")
    say("    [1] Keep and rename collisions (default)")
    say("    [2] Move duplicates into each album's Duplicates folder")
    say(f"    [3] {RD}Delete duplicate files permanently{R}")
    duplicate_mode = prompt_int("choice", 1, "1/2/3")
    if duplicate_mode == DuplicateMode.DELETE and not prompt_bool("Permanently delete duplicate files?", default=False):
        msg("Duplicate deletion was not approved; using keep-and-rename.", "warning")
        duplicate_mode = DuplicateMode.RENAME

    video_meta = prompt_bool("Embed video metadata (slower)?", default=True)
    move_json = prompt_bool("Move successfully applied JSON sidecars into ./json?", default=True)
    cfg = Config(
        target_dir=target_dir, exiftool_path=exiftool_path, sevenzip_path=sevenzip_path,
        duplicate_mode=duplicate_mode, write_video_metadata=video_meta,
        album_filter=album_filter, move_json=move_json,
    )

    preview_stats = RunStats()
    try:
        plan = run_with_ui(cfg, preview_stats, is_dry=True)
    except Exception as exc:
        msg(f"Dry preview stopped: {exc}", "error")
        return
    print_summary(cfg, preview_stats, "DRY PREVIEW")

    if not prompt_bool("Proceed with LIVE processing? This will extract/move media and apply dates", default=False):
        msg("Live run not approved. Media files were not changed; preview summary was saved.", "success")
        return

    live_stats = RunStats()
    try:
        run_with_ui(cfg, live_stats, is_dry=False, plan=plan)
    except Exception as exc:
        msg(f"LIVE stopped safely: {exc}", "error")
        return
    print_summary(cfg, live_stats, "LIVE")
    msg("Processing finished.", "success")


def pause_before_exit() -> None:
    """Keep the interactive console open until a key is pressed.

    On Windows, msvcrt reads one key immediately (no Enter required). On
    POSIX terminals, temporarily switch stdin to raw mode for the same
    behaviour. Non-interactive runs are never blocked.
    """
    if sys.stdin is None or not sys.stdin.isatty():
        return

    try:
        print(f"\n  {C}?{R} Press any key to exit...", end="", flush=True)
        if os.name == "nt":
            import msvcrt
            msvcrt.getwch()
        else:
            import termios
            import tty
            fd = sys.stdin.fileno()
            previous = termios.tcgetattr(fd)
            try:
                tty.setraw(fd)
                sys.stdin.read(1)
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, previous)
        print()
    except (EOFError, KeyboardInterrupt, OSError):
        print()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n  Interrupted by user.")
    finally:
        pause_before_exit()
