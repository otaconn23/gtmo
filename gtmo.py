from __future__ import annotations

APP_VERSION = "0.3.0"

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed


DEFAULT_QUOTA_DIR = str(Path.home() / "Desktop" / "Quota")
DEFAULT_EXIFTOOL = str(Path.home() / "Downloads" / "exiftool" / "exiftool.exe")

MAX_WORKERS = 8
EXIF_WRITE_WORKERS = 3
PHOTO_BATCH_FILES = 1500
VIDEO_BATCH_FILES = 100
READ_CHUNK_SIZE = 250
EXIF_TIMEOUT_SEC = 45.0
PROGRESS_INTERVAL_SEC = 5.0

SKIP_EMBEDDED_READ_IN_DRY_RUN = True
DELETE_PROCESSED_ZIPS = False

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".wmv", ".webm"}

FN_DATE_RE = re.compile(
    r"(?<!\d)(20\d{2}|19\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])_([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?!\d)"
)
PHOTO_TAKEN_TS_RE = re.compile(r'"photoTakenTime"\s*:\s*\{[^}]*?"timestamp"\s*:\s*"(\d+)"')
CREATION_TS_RE = re.compile(r'"creationTime"\s*:\s*\{[^}]*?"timestamp"\s*:\s*"(\d+)"')



def _enable_ansi_and_check() -> bool:
    if os.environ.get("NO_COLOR") is not None or not sys.stdout.isatty():
        return False
    if os.name == "nt":
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = k32.GetStdHandle(-11)
            mode = wintypes.DWORD()
            if k32.GetConsoleMode(handle, ctypes.byref(mode)):
                k32.SetConsoleMode(handle, mode.value | 0x0004)
                return True
        except Exception:
            return False
    return True


_USE_COLOR = _enable_ansi_and_check()


class C:
    RESET = "\x1b[0m" if _USE_COLOR else ""
    BOLD = "\x1b[1m" if _USE_COLOR else ""
    DIM = "\x1b[2m" if _USE_COLOR else ""
    CYAN = "\x1b[36m" if _USE_COLOR else ""
    GREEN = "\x1b[32m" if _USE_COLOR else ""
    YELLOW = "\x1b[33m" if _USE_COLOR else ""
    RED = "\x1b[31m" if _USE_COLOR else ""
    BLUE = "\x1b[34m" if _USE_COLOR else ""
    MAGENTA = "\x1b[35m" if _USE_COLOR else ""
    CLEAR_LINE = "\x1b[K" if _USE_COLOR else ""


def log_stage(msg: str) -> None:
    print(f"  {C.CYAN}{C.BOLD}▸{C.RESET} {C.BOLD}{msg}{C.RESET}", flush=True)


def log_bullet(label: str, value: str | None = None) -> None:
    if value is None:
        print(f"    {C.CYAN}•{C.RESET} {C.BOLD}{label}{C.RESET}", flush=True)
    else:
        print(f"    {C.CYAN}•{C.RESET} {C.DIM}{label}:{C.RESET} {value}", flush=True)


def log_subbullet(label: str, value: str) -> None:
    print(f"      {C.DIM}◦ {label}:{C.RESET} {value}", flush=True)


def log_info(msg: str) -> None:
    print(f"    {C.DIM}{msg}{C.RESET}", flush=True)


def log_warn(msg: str) -> None:
    print(f"\n    {C.YELLOW}! {msg}{C.RESET}", flush=True)


def log_err(msg: str) -> None:
    print(f"\n    {C.RED}✕ {msg}{C.RESET}", flush=True)


if os.name == "nt":
    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _CreateFileW = _KERNEL32.CreateFileW
    _CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _CreateFileW.restype = wintypes.HANDLE

    _SetFileTime = _KERNEL32.SetFileTime
    _SetFileTime.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    _SetFileTime.restype = wintypes.BOOL

    _CloseHandle = _KERNEL32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL

    _FILE_WRITE_ATTRIBUTES = 0x0100
    _OPEN_EXISTING = 3
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    _EPOCH_1601_UTC = datetime(1601, 1, 1, tzinfo=timezone.utc)


@dataclass
class MediaItem:
    path: str
    name: str
    size: int
    is_nested: bool
    fn_dt: datetime | None = None
    json_path: str | None = None
    sha256: str | None = None
    resolved_dt: datetime | None = None
    from_json: bool = False




class StageTracker:
    """Single-line '▸ Label ... XX.X% (done/total)  ETA Xs  Ys' tracker."""

    def __init__(self, label: str, total: int, interval_sec: float = PROGRESS_INTERVAL_SEC):
        self.label = label
        self.total = max(0, total)
        self.interval_sec = interval_sec
        self.start_time = time.monotonic()
        self.last_print = 0.0
        self.finished = False
        self.lock = threading.Lock()

    @staticmethod
    def _fmt_sec(sec_val: float) -> str:
        sec = max(0, int(round(sec_val)))
        if sec < 60:
            return f"{sec}s"
        mins, rem = divmod(sec, 60)
        if mins < 60:
            return f"{mins}m{rem:02d}s"
        hrs, mins = divmod(mins, 60)
        return f"{hrs}h{mins:02d}m"

    def _draw(self, done: int, now: float, finalize: bool) -> None:
        pct = (done / self.total) * 100.0
        elapsed = now - self.start_time
        if finalize or done >= self.total:
            eta_str = "ETA 0s"
        elif done > 0 and elapsed >= 0.25:
            rate = done / elapsed
            eta_str = f"ETA {self._fmt_sec((self.total - done) / rate)}"
        else:
            eta_str = "ETA --"

        pct_color = C.GREEN if finalize or done >= self.total else C.YELLOW
        sys.stdout.write(
            f"\r  {C.CYAN}{C.BOLD}▸{C.RESET} {C.BLUE}{self.label:<26}{C.RESET} "
            f"{pct_color}{C.BOLD}{pct:5.1f}%{C.RESET} "
            f"{C.DIM}({done:,}/{self.total:,}){C.RESET}  "
            f"{C.MAGENTA}{eta_str:<9}{C.RESET}  "
            f"{C.DIM}{self._fmt_sec(elapsed)}{C.RESET}"
            f"{C.CLEAR_LINE}"
        )
        sys.stdout.flush()
        if finalize:
            sys.stdout.write("\n")
            sys.stdout.flush()

    def update(self, done: int, force: bool = False) -> None:
        if self.total <= 0 or self.finished:
            return
        clamped = max(0, min(done, self.total))
        now = time.monotonic()
        with self.lock:
            if self.finished:
                return
            complete = clamped >= self.total
            if not force and not complete and (now - self.last_print) < self.interval_sec:
                return
            self.last_print = now
            if complete:
                self.finished = True
            self._draw(clamped, now, finalize=complete)

    def finish(self) -> None:
        if self.total <= 0 or self.finished:
            return
        now = time.monotonic()
        with self.lock:
            if self.finished:
                return
            self.finished = True
            self._draw(self.total, now, finalize=True)




def find_exiftool() -> str | None:
    if os.path.isfile(DEFAULT_EXIFTOOL):
        return DEFAULT_EXIFTOOL
    return shutil.which("exiftool") or shutil.which("exiftool.exe")


def find_7z() -> str | None:
    for p in (r"C:\Program Files\7-Zip\7z.exe", r"C:\Program Files (x86)\7-Zip\7z.exe"):
        if os.path.isfile(p):
            return p
    return shutil.which("7z") or shutil.which("7z.exe")


def set_windows_file_times(path: str, dt: datetime) -> None:
    if os.name != "nt":
        ts = dt.timestamp()
        os.utime(path, (ts, ts))
        return
    local_aware = dt.astimezone() if dt.tzinfo is None else dt
    utc_dt = local_aware.astimezone(timezone.utc)
    delta = utc_dt - _EPOCH_1601_UTC
    ft_100ns = ((delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds) * 10
    filetime = wintypes.FILETIME(ft_100ns & 0xFFFFFFFF, (ft_100ns >> 32) & 0xFFFFFFFF)

    handle = _CreateFileW(
        path,
        _FILE_WRITE_ATTRIBUTES,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if handle == _INVALID_HANDLE_VALUE:
        raise OSError(ctypes.get_last_error(), f"CreateFileW failed for {path}")
    try:
        if not _SetFileTime(handle, ctypes.byref(filetime), None, ctypes.byref(filetime)):
            raise OSError(ctypes.get_last_error(), f"SetFileTime failed for {path}")
    finally:
        _CloseHandle(handle)


def clear_exif_temp(root_dir: str) -> None:
    if not os.path.isdir(root_dir):
        return
    for dirpath, _, filenames in os.walk(root_dir):
        for fn in filenames:
            if "_exiftool_tmp" in fn:
                try:
                    os.remove(os.path.join(dirpath, fn))
                except OSError:
                    pass


class ExifToolSession:
    def __init__(self, exe_path: str, timeout_sec: float = EXIF_TIMEOUT_SEC):
        self.exe_path = exe_path
        self.timeout_sec = timeout_sec
        self.proc: subprocess.Popen | None = None
        self.last_timed_out = False
        self._start()

    def _start(self) -> None:
        self.last_timed_out = False
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            [self.exe_path, "-stay_open", "True", "-@", "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=flags,
        )

    def restart(self) -> None:
        self.close()
        self._start()

    def execute_args(self, lines: list[str]) -> str:
        self.last_timed_out = False
        if self.proc is None or self.proc.poll() is not None:
            self._start()
        assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None

        out: list[str] = []
        ready = threading.Event()
        proc_ref = self.proc

        def _reader() -> None:
            try:
                assert proc_ref.stdout is not None
                for line in proc_ref.stdout:
                    s = line.rstrip("\r\n")
                    if s.strip() == "{ready}":
                        ready.set()
                        return
                    out.append(s)
            except Exception:
                pass
            finally:
                ready.set()

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        try:
            for line in lines:
                self.proc.stdin.write(line + "\n")
            self.proc.stdin.write("-echo3\n{ready}\n-execute\n")
            self.proc.stdin.flush()
        except OSError:
            self.last_timed_out = True
            self.restart()
            return ""

        if not ready.wait(timeout=self.timeout_sec):
            self.last_timed_out = True
            log_warn("ExifTool timed out; restarting session...")
            self.restart()
            return ""

        t.join(timeout=1.0)
        return "\n".join(out)

    def close(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None and self.proc.stdin:
                self.proc.stdin.write("-stay_open\nFalse\n")
                self.proc.stdin.flush()
                self.proc.stdin.close()
                self.proc.wait(timeout=2.0)
        except Exception:
            pass
        if self.proc.poll() is None:
            try:
                self.proc.kill()
                self.proc.wait(timeout=2.0)
            except Exception:
                pass
        self.proc = None




class JsonFolderIndex:
    def __init__(self, json_entries: list[tuple[str, str]]):
        self.exact: dict[str, str] = {}
        self.by_stem: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for full_p, jn in json_entries:
            low = jn.lower()
            self.exact.setdefault(low, full_p)
            stem_key = low.split(".", 1)[0].split("(", 1)[0]
            if stem_key:
                self.by_stem[stem_key].append((full_p, low))

    def find(self, file_name: str, stem: str) -> str | None:
        n_low = file_name.lower()
        b_low = stem.lower()
        for cand in (
            f"{n_low}.supplemental-metadata.json",
            f"{n_low}.json",
            f"{b_low}.supplemental-metadata.json",
            f"{b_low}.json",
        ):
            hit = self.exact.get(cand)
            if hit:
                return hit

        for key in (n_low.split(".", 1)[0], b_low.split(".", 1)[0]):
            for full_p, jn_low in self.by_stem.get(key, ()):
                if len(jn_low) > len(n_low) and jn_low.startswith(n_low) and jn_low[len(n_low)] in (".", "("):
                    return full_p
                if len(jn_low) > len(b_low) and jn_low.startswith(b_low) and jn_low[len(b_low)] in (".", "("):
                    return full_p
        return None


def parse_filename_date(filename: str) -> datetime | None:
    m = FN_DATE_RE.search(filename)
    if not m:
        return None
    y, mo, d, h, mi, s = m.groups()
    try:
        return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s))
    except ValueError:
        return None


def parse_json_timestamp(json_path: str) -> int | None:
    try:
        with open(json_path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
        for pat in (PHOTO_TAKEN_TS_RE, CREATION_TS_RE):
            m = pat.search(raw)
            if m:
                ts = int(m.group(1))
                if ts > 0:
                    return ts
        data = json.loads(raw)
        for field in ("photoTakenTime", "creationTime"):
            ts = int(data.get(field, {}).get("timestamp", 0) or 0)
            if ts > 0:
                return ts
        return None
    except Exception:
        return None


def sha256_file(path: str) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(524288), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def claim_unique_dest(
    target_dir: str,
    file_name: str,
    used_lower: set[str],
    idx_cache: dict[str, int],
) -> str:
    candidate = os.path.join(target_dir, file_name)
    cand_low = candidate.lower()
    if cand_low not in used_lower:
        used_lower.add(cand_low)
        return candidate

    p = Path(file_name)
    stem, ext = p.stem, p.suffix
    key = f"{stem.lower()}|{ext.lower()}"
    idx = max(1, idx_cache.get(key, 1))
    while True:
        alt = os.path.join(target_dir, f"{stem}_{idx}{ext}")
        alt_low = alt.lower()
        idx += 1
        if alt_low not in used_lower:
            used_lower.add(alt_low)
            idx_cache[key] = idx
            return alt


def remove_empty_dirs(root_path: str, dry_run: bool) -> int:
    if not os.path.isdir(root_path):
        return 0
    removed = 0
    for dirpath, _, _ in os.walk(root_path, topdown=False):
        if dirpath == root_path:
            continue
        try:
            if not os.listdir(dirpath):
                removed += 1
                if not dry_run:
                    os.rmdir(dirpath)
        except OSError:
            removed -= 1
    try:
        if os.path.isdir(root_path) and not os.listdir(root_path):
            removed += 1
            if not dry_run:
                os.rmdir(root_path)
    except OSError:
        removed -= 1
    return removed




def _write_lines(ts_str: str, paths: list[str], is_video: bool) -> list[str]:
    tags = [
        f"-DateTimeOriginal={ts_str}",
        f"-CreateDate={ts_str}",
        f"-ModifyDate={ts_str}",
    ]
    if is_video:
        tags.extend([
            f"-TrackCreateDate={ts_str}",
            f"-TrackModifyDate={ts_str}",
            f"-MediaCreateDate={ts_str}",
            f"-MediaModifyDate={ts_str}",
        ])
    return ["-overwrite_original", "-q", "-m", *tags, *paths, "-execute"]


def _pack_chunks(buckets: dict[str, list[str]], max_files: int) -> list[list[tuple[str, list[str]]]]:
    chunks: list[list[tuple[str, list[str]]]] = []
    cur: list[tuple[str, list[str]]] = []
    cur_cnt = 0
    for ts_str, files in buckets.items():
        if not files:
            continue
        if cur and cur_cnt + len(files) > max_files:
            chunks.append(cur)
            cur = []
            cur_cnt = 0
        cur.append((ts_str, files))
        cur_cnt += len(files)
    if cur:
        chunks.append(cur)
    return chunks


def _run_photo_worker(exif_exe: str, timeout_sec: float, chunk_groups: list[tuple[str, list[str]]]) -> int:
    session = ExifToolSession(exif_exe, timeout_sec=timeout_sec)
    written = 0
    try:
        lines = ["-charset", "filename=UTF8"]
        for ts_str, files in chunk_groups:
            lines.extend(_write_lines(ts_str, files, is_video=False))
            written += len(files)
        session.execute_args(lines)
        if session.last_timed_out:
            for ts_str, files in chunk_groups:
                session.execute_args(["-charset", "filename=UTF8", *_write_lines(ts_str, files, is_video=False)])
    finally:
        session.close()
    return written


def invoke_exif_writes(
    date_buckets: dict[str, list[MediaItem]],
    exif_exe: str,
    timeout_sec: float,
    primary_session: ExifToolSession,
    include_videos: bool,
) -> None:
    photo_buckets: dict[str, list[str]] = defaultdict(list)
    video_buckets: dict[str, list[str]] = defaultdict(list)
    total_p = total_v = 0

    for ts_str, items in date_buckets.items():
        for it in items:
            ext = os.path.splitext(it.path)[1].lower()
            if ext in VIDEO_EXTS:
                if include_videos:
                    video_buckets[ts_str].append(it.path)
                    total_v += 1
            else:
                photo_buckets[ts_str].append(it.path)
                total_p += 1

    if photo_buckets:
        p_bar = StageTracker("Writing photo metadata", total_p)
        p_bar.update(0, force=True)
        chunks = _pack_chunks(photo_buckets, PHOTO_BATCH_FILES)
        done_p = 0
        with ThreadPoolExecutor(max_workers=min(EXIF_WRITE_WORKERS, len(chunks))) as pool:
            futs = [pool.submit(_run_photo_worker, exif_exe, timeout_sec, cg) for cg in chunks]
            for fut in as_completed(futs):
                done_p += fut.result()
                p_bar.update(done_p)
        p_bar.finish()

    if include_videos and video_buckets:
        v_bar = StageTracker("Writing video metadata", total_v)
        v_bar.update(0, force=True)
        done_v = 0
        for cg in _pack_chunks(video_buckets, VIDEO_BATCH_FILES):
            lines = ["-charset", "filename=UTF8"]
            cnt = 0
            for ts_str, files in cg:
                lines.extend(_write_lines(ts_str, files, is_video=True))
                cnt += len(files)
            primary_session.execute_args(lines)
            if primary_session.last_timed_out:
                for ts_str, files in cg:
                    primary_session.execute_args(["-charset", "filename=UTF8", *_write_lines(ts_str, files, is_video=True)])
            done_v += cnt
            v_bar.update(done_v)
        v_bar.finish()


def extract_archives(
    quota_dir: str,
    zip_files: list[str],
    seven_zip_exe: str | None,
) -> tuple[list[str], list[str], int, int]:
    staging_roots: list[str] = []
    extracted_zips: list[str] = []
    extracted_cnt = err_cnt = 0

    z_bar = StageTracker("Extracting archives", len(zip_files))
    z_bar.update(0, force=True)

    def _one_zip(zf: str) -> tuple[bool, str, str]:
        stage = os.path.join(quota_dir, f"_stage_{Path(zf).stem}_{uuid.uuid4().hex[:6]}")
        try:
            os.makedirs(stage, exist_ok=True)
            if seven_zip_exe:
                res = subprocess.run(
                    [seven_zip_exe, "x", zf, f"-o{stage}", "-y", "-bso0", "-bse1"],
                    capture_output=True,
                    text=True,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                if res.returncode != 0:
                    raise RuntimeError(f"7z exit {res.returncode}: {res.stderr.strip()}")
            else:
                with zipfile.ZipFile(zf, "r") as zf_obj:
                    zf_obj.extractall(stage)
            return True, stage, zf
        except Exception as exc:
            shutil.rmtree(stage, ignore_errors=True)
            return False, os.path.basename(zf), str(exc)

    done = 0
    with ThreadPoolExecutor(max_workers=min(3, len(zip_files))) as pool:
        for fut in as_completed([pool.submit(_one_zip, z) for z in zip_files]):
            ok, a, b = fut.result()
            done += 1
            if ok:
                extracted_cnt += 1
                staging_roots.append(a)
                extracted_zips.append(b)
            else:
                err_cnt += 1
                log_err(f"ZIP {a}: {b}")
            z_bar.update(done)
    z_bar.finish()
    return staging_roots, extracted_zips, extracted_cnt, err_cnt


def prompt_inputs() -> tuple[str, str, bool] | None:
    try:
        raw_dir = (
            input(f"  {C.CYAN}?{C.RESET} Takeout/Quota folder {C.DIM}[{DEFAULT_QUOTA_DIR}]{C.RESET}: ")
            .strip()
            .strip('"')
            .strip("'")
        )
        quota_dir = os.path.abspath(raw_dir) if raw_dir else os.path.abspath(DEFAULT_QUOTA_DIR)

        print(f"\n  {C.BOLD}Run mode:{C.RESET}")
        print(f"    {C.CYAN}[1]{C.RESET} Dry run first, then ask to run live pass {C.DIM}(default){C.RESET}")
        print(f"    {C.CYAN}[2]{C.RESET} Full live run immediately")
        print(f"    {C.CYAN}[3]{C.RESET} Dry run only")
        mode = input(f"  {C.CYAN}?{C.RESET} Choice [1/2/3]: ").strip()

        print(f"\n  {C.BOLD}Video metadata:{C.RESET} {C.DIM}(Photos always get metadata updated in live mode){C.RESET}")
        burn_vids = input(f"  {C.CYAN}?{C.RESET} Burn video metadata? [y/N]: ").strip().lower() in ("y", "yes")
        return quota_dir, mode, burn_vids
    except KeyboardInterrupt:
        print(f"{C.CLEAR_LINE}", flush=True)
        return None


def run_pass(quota_dir: str, dry_run: bool, burn_video_metadata: bool) -> bool:
    os.makedirs(quota_dir, exist_ok=True)
    clear_exif_temp(quota_dir)

    badge = (
        f"{C.YELLOW}{C.BOLD}DRY RUN{C.RESET} {C.DIM}— preview only, no files changed{C.RESET}"
        if dry_run
        else f"{C.GREEN}{C.BOLD}LIVE RUN{C.RESET} {C.DIM}— modifying files, metadata, timestamps & JSONs{C.RESET}"
    )
    print(f"\n  {badge}", flush=True)

    exif_exe = find_exiftool()
    needs_exif = (not dry_run) or (not SKIP_EMBEDDED_READ_IN_DRY_RUN)
    if needs_exif and not exif_exe:
        log_err(f"Missing ExifTool (expected at {DEFAULT_EXIFTOOL} or in PATH).")
        return False

    seven_zip_exe = find_7z()
    session: ExifToolSession | None = None

    try:
        if needs_exif and exif_exe:
            session = ExifToolSession(exif_exe, timeout_sec=EXIF_TIMEOUT_SEC)

        log_stage("Discovering archives and Takeout folders")
        zip_files: list[str] = []
        takeout_dirs: list[str] = []
        used_lower: set[str] = set()

        for entry in os.scandir(quota_dir):
            used_lower.add(entry.path.lower())
            if entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".zip"):
                zip_files.append(entry.path)
            elif entry.is_dir(follow_symlinks=False):
                low = entry.name.lower()
                if low.startswith("takeout-") or low == "takeout":
                    takeout_dirs.append(entry.path)

        log_bullet("ZIP archives", f"{len(zip_files):,}")
        log_bullet("Takeout folders", f"{len(takeout_dirs):,}")
        log_bullet("Target folder", quota_dir)

        staging_roots: list[str] = []
        extracted_zips: list[str] = []
        zips_extracted = zip_errors = 0

        if zip_files and not dry_run:
            staging_roots, extracted_zips, zips_extracted, zip_errors = extract_archives(
                quota_dir, zip_files, seven_zip_exe
            )
        elif zip_files and dry_run:
            zips_extracted = len(zip_files)
            log_info("Skipping ZIP extraction in dry run")

        source_trees = list(staging_roots)
        for d in takeout_dirs:
            if d not in source_trees:
                source_trees.append(d)

        log_stage("Indexing media, JSON sidecars, and filename dates")
        items: list[MediaItem] = []
        all_jsons: list[str] = []
        raw_dir_jsons: dict[str, list[tuple[str, str]]] = defaultdict(list)

        for entry in os.scandir(quota_dir):
            if not entry.is_file(follow_symlinks=False):
                continue
            low = entry.name.lower()
            if "_exiftool_tmp" in low or low.endswith(".zip"):
                continue
            if low.endswith(".json"):
                all_jsons.append(entry.path)
                raw_dir_jsons[quota_dir].append((entry.path, entry.name))
            else:
                try:
                    sz = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                items.append(MediaItem(path=entry.path, name=entry.name, size=sz, is_nested=False))

        for tree in source_trees:
            if not os.path.isdir(tree):
                continue
            for dirpath, _, filenames in os.walk(tree):
                for fn in filenames:
                    if "_exiftool_tmp" in fn:
                        continue
                    fp = os.path.join(dirpath, fn)
                    if fn.lower().endswith(".json"):
                        all_jsons.append(fp)
                        raw_dir_jsons[dirpath].append((fp, fn))
                    else:
                        try:
                            sz = os.path.getsize(fp)
                        except OSError:
                            continue
                        items.append(MediaItem(path=fp, name=fn, size=sz, is_nested=True))

        json_indexes = {d: JsonFolderIndex(entries) for d, entries in raw_dir_jsons.items()}
        fn_date_cnt = 0
        for it in items:
            it.fn_dt = parse_filename_date(it.name)
            if it.fn_dt is not None:
                fn_date_cnt += 1
            idx = json_indexes.get(os.path.dirname(it.path))
            if idx:
                it.json_path = idx.find(it.name, Path(it.path).stem)

        root_cnt = sum(1 for it in items if not it.is_nested)
        nested_cnt = len(items) - root_cnt
        log_bullet("Root media", f"{root_cnt:,}")
        log_bullet("Nested media", f"{nested_cnt:,}")
        log_bullet("JSON sidecars", f"{len(all_jsons):,}")
        log_bullet("Filename dates", f"{fn_date_cnt:,}")

        by_size: dict[int, list[MediaItem]] = defaultdict(list)
        for it in items:
            by_size[it.size].append(it)
        hash_targets = [it for grp in by_size.values() if len(grp) > 1 for it in grp]

        if hash_targets:
            h_bar = StageTracker("Hashing same-size files", len(hash_targets))
            h_bar.update(0, force=True)
            done_h = 0
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                futs = {pool.submit(sha256_file, it.path): it for it in hash_targets}
                for fut in as_completed(futs):
                    futs[fut].sha256 = fut.result()
                    done_h += 1
                    h_bar.update(done_h)
            h_bar.finish()

        claimed_hashes: set[str] = {it.sha256 for it in items if not it.is_nested and it.sha256}

        dest_idx_cache: dict[str, int] = {}
        moved = duplicates_removed = renamed = flatten_errors = 0
        active_sidecars: set[str] = set()
        kept_items: list[MediaItem] = [it for it in items if not it.is_nested]
        nested_items = [it for it in items if it.is_nested]

        if nested_items:
            f_bar = StageTracker("Flattening nested media", len(nested_items))
            f_bar.update(0, force=True)
            for idx, it in enumerate(nested_items, start=1):
                try:
                    if it.sha256:
                        if it.sha256 in claimed_hashes:
                            duplicates_removed += 1
                            if not dry_run:
                                os.remove(it.path)
                            f_bar.update(idx)
                            continue
                        claimed_hashes.add(it.sha256)

                    dst_file = claim_unique_dest(quota_dir, it.name, used_lower, dest_idx_cache)
                    if os.path.basename(dst_file) != it.name:
                        renamed += 1
                    moved += 1

                    if it.json_path:
                        active_sidecars.add(it.json_path)
                        if not dry_run:
                            dst_json = claim_unique_dest(
                                quota_dir, os.path.basename(it.json_path), used_lower, dest_idx_cache
                            )
                            if os.path.exists(it.json_path):
                                shutil.move(it.json_path, dst_json)
                                it.json_path = dst_json

                    if not dry_run:
                        shutil.move(it.path, dst_file)
                        it.path = dst_file
                        it.name = os.path.basename(dst_file)
                    kept_items.append(it)
                except Exception as exc:
                    flatten_errors += 1
                    log_err(f"Flatten {it.name}: {exc}")
                f_bar.update(idx)
            f_bar.finish()

        if not dry_run and all_jsons:
            for jp in all_jsons:
                if jp.startswith(quota_dir) and os.path.dirname(jp) != quota_dir and jp not in active_sidecars:
                    try:
                        os.remove(jp)
                    except OSError:
                        pass

        pruned_dirs = sum(remove_empty_dirs(t, dry_run) for t in source_trees)

        if not kept_items:
            log_warn(f"No media files found in {quota_dir}.")
            return False

        jsons_to_parse: list[str] = []
        seen_j: set[str] = set()
        for it in kept_items:
            if it.fn_dt is None and it.json_path and it.json_path not in seen_j:
                seen_j.add(it.json_path)
                jsons_to_parse.append(it.json_path)

        ts_by_json: dict[str, int | None] = {}
        if jsons_to_parse:
            j_bar = StageTracker("Reading JSON timestamps", len(jsons_to_parse))
            j_bar.update(0, force=True)
            done_j = 0
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                futs = {pool.submit(parse_json_timestamp, jp): jp for jp in jsons_to_parse}
                for fut in as_completed(futs):
                    ts_by_json[futs[fut]] = fut.result()
                    done_j += 1
                    j_bar.update(done_j)
            j_bar.finish()

        ready: list[MediaItem] = []
        fallback_items: list[MediaItem] = []
        from_fn = from_json = 0
        skip_bad_json = skip_no_date = skip_os_err = 0

        for it in kept_items:
            if it.fn_dt is not None:
                it.resolved_dt = it.fn_dt
                it.from_json = bool(it.json_path)
                from_fn += 1
                ready.append(it)
            elif it.json_path:
                ts_val = ts_by_json.get(it.json_path)
                if ts_val:
                    it.resolved_dt = datetime.fromtimestamp(ts_val)
                    it.from_json = True
                    from_json += 1
                    ready.append(it)
                else:
                    skip_bad_json += 1
            else:
                fallback_items.append(it)

        to_read = (
            [it.path for it in fallback_items]
            if (session and not (dry_run and SKIP_EMBEDDED_READ_IN_DRY_RUN))
            else []
        )
        embedded_map: dict[str, datetime] = {}
        if to_read and session:
            r_bar = StageTracker("Reading embedded dates", len(to_read))
            r_bar.update(0, force=True)
            for i in range(0, len(to_read), READ_CHUNK_SIZE):
                chunk = to_read[i : i + READ_CHUNK_SIZE]
                raw = session.execute_args([
                    "-charset", "filename=UTF8", "-json", "-fast2", "-m",
                    "-d", "%Y:%m:%d %H:%M:%S",
                    "-DateTimeOriginal", "-CreateDate", "-MediaCreateDate", "-TrackCreateDate", "-ModifyDate",
                    *chunk,
                ])
                if raw.strip():
                    try:
                        for row in json.loads(raw):
                            val = (
                                row.get("DateTimeOriginal")
                                or row.get("CreateDate")
                                or row.get("MediaCreateDate")
                                or row.get("TrackCreateDate")
                                or row.get("ModifyDate")
                            )
                            src = row.get("SourceFile")
                            if val and src:
                                try:
                                    embedded_map[os.path.abspath(src).lower()] = datetime.strptime(
                                        str(val).strip(), "%Y:%m:%d %H:%M:%S"
                                    )
                                except ValueError:
                                    pass
                    except Exception:
                        pass
                r_bar.update(min(i + len(chunk), len(to_read)))
            r_bar.finish()

        from_embedded = 0
        for it in fallback_items:
            emb = embedded_map.get(os.path.abspath(it.path).lower())
            if emb is not None:
                it.resolved_dt = emb
                from_embedded += 1
                ready.append(it)
            else:
                skip_no_date += 1

        os_synced = json_cleaned = 0
        if ready:
            by_date: dict[str, list[MediaItem]] = defaultdict(list)
            for it in ready:
                assert it.resolved_dt is not None
                by_date[it.resolved_dt.strftime("%Y:%m:%d %H:%M:%S")].append(it)

            if by_date and not dry_run and session and exif_exe:
                invoke_exif_writes(
                    by_date,
                    exif_exe=exif_exe,
                    timeout_sec=EXIF_TIMEOUT_SEC,
                    primary_session=session,
                    include_videos=burn_video_metadata,
                )
                clear_exif_temp(quota_dir)

            s_bar = StageTracker("Syncing OS dates & JSONs", len(ready))
            s_bar.update(0, force=True)

            def _sync_one(it: MediaItem) -> tuple[bool, bool, str, str]:
                assert it.resolved_dt is not None
                removed = False
                try:
                    if not dry_run:
                        set_windows_file_times(it.path, it.resolved_dt)
                        if it.from_json and it.json_path and os.path.exists(it.json_path):
                            os.remove(it.json_path)
                            removed = True
                    elif it.from_json and it.json_path:
                        removed = True
                    return True, removed, it.name, ""
                except Exception as exc:
                    return False, False, it.name, str(exc)

            done_s = 0
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                for fut in as_completed([pool.submit(_sync_one, it) for it in ready]):
                    ok, removed, mname, err = fut.result()
                    done_s += 1
                    if ok:
                        os_synced += 1
                        if removed:
                            json_cleaned += 1
                    else:
                        skip_os_err += 1
                        log_warn(f"SKIP ({err}): {mname}")
                    s_bar.update(done_s)
            s_bar.finish()

        if DELETE_PROCESSED_ZIPS and zip_errors == 0 and extracted_zips and not dry_run:
            for zf in extracted_zips:
                try:
                    if os.path.exists(zf):
                        os.remove(zf)
                except OSError:
                    pass

        total_skipped = skip_no_date + skip_bad_json + skip_os_err

        print(f"\n  {C.GREEN}{C.BOLD}Summary{C.RESET}", flush=True)
        log_bullet("Archives")
        log_subbullet("Extracted", f"{zips_extracted:,}")
        log_subbullet("Errors", f"{zip_errors:,}")
        log_bullet("Flatten & dedup")
        log_subbullet("Moved", f"{moved:,}")
        log_subbullet("Duplicates removed", f"{duplicates_removed:,}")
        log_subbullet("Renamed", f"{renamed:,}")
        log_subbullet("Errors", f"{flatten_errors:,}")
        log_subbullet("Empty dirs pruned", f"{pruned_dirs:,}")
        log_bullet("Dates from")
        log_subbullet("Filename", f"{from_fn:,}")
        log_subbullet("JSON", f"{from_json:,}")
        log_subbullet("Embedded", f"{from_embedded:,}")
        log_bullet("OS dates synced", f"{os_synced:,}")
        log_bullet("JSONs cleaned", f"{json_cleaned:,}")
        log_bullet("Skipped", f"{total_skipped:,}")
        log_subbullet("No date source", f"{skip_no_date:,}")
        log_subbullet("Bad or empty JSON", f"{skip_bad_json:,}")
        log_subbullet("OS sync error", f"{skip_os_err:,}")
        return True
    except KeyboardInterrupt:
        print(f"{C.CLEAR_LINE}", flush=True)
        return False
    finally:
        if session is not None:
            session.close()
        clear_exif_temp(quota_dir)


def run_pipeline(quota_dir: str, mode: str, burn_video_metadata: bool) -> bool:
    try:
        if mode == "2":
            return run_pass(quota_dir, dry_run=False, burn_video_metadata=burn_video_metadata)
        if mode == "3":
            return run_pass(quota_dir, dry_run=True, burn_video_metadata=burn_video_metadata)

        ok = run_pass(quota_dir, dry_run=True, burn_video_metadata=burn_video_metadata)
        if not ok:
            return False

        ans = input(f"\n  {C.CYAN}?{C.RESET} Dry run complete. Run full live pass now? [y/N]: ").strip().lower()
        if ans in ("y", "yes"):
            print(f"\n  {C.GREEN}▸ Starting full live pass...{C.RESET}", flush=True)
            return run_pass(quota_dir, dry_run=False, burn_video_metadata=burn_video_metadata)
        return True
    except KeyboardInterrupt:
        print(f"{C.CLEAR_LINE}", flush=True)
        return False


if __name__ == "__main__":
    try:
        print(f"\n  {C.BOLD}{C.CYAN}Google Photos Quota Cleanup v{APP_VERSION}{C.RESET} {C.DIM}(Windows NTFS + EXIF + Dedup){C.RESET}")
        inputs = prompt_inputs()
        if inputs is not None:
            q_dir, run_mode, burn_vids = inputs
            run_pipeline(q_dir, run_mode, burn_vids)
    except KeyboardInterrupt:
        print(f"{C.CLEAR_LINE}", flush=True)
