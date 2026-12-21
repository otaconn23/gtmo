#!/usr/bin/env python3
"""GTMO — Google Takeout Media Organizer.

Unpacks Google Takeout ZIP archives (via 7-Zip or Python zipfile), generates a
manifest (JSON, CSV entries table, and readable summary text) using 7-Zip
(`7z l -slt`) when available, reads `manifest.csv` back in and builds a
unified `list.csv` ledger with attention items floated to the top, flattens
media into album folders with duplicate handling, resolves true capture dates
from GPTK CSV / filename / JSON sidecars / embedded EXIF tags, stamps metadata
only when missing or differing, and syncs OS timestamps.
"""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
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

APP, VER = "GTMO — Google Takeout Media Organizer", "2.14.0"
SUB = "Unpacks Takeout exports, flattens folders, stamps true dates, and cleans duplicates."

MNF_JSON = "manifest.json"
MNF_CSV = "manifest.csv"
MNF_TXT = "manifest_summary.txt"
LIST_CSV = "list.csv"
DEFAULT_LOG_NAME = "log.txt"

PEXT = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif",
    ".tif", ".tiff", ".bmp", ".dng", ".cr2", ".nef", ".arw",
}
VEXT = {
    ".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".webm", ".wmv",
}
AEXT = PEXT | VEXT

ENTRY_COLUMNS = [
    "src", "archive", "path", "name", "ext",
    "size", "modified", "crc", "album", "is_json",
]

LIST_COLS = [
    "item_id", "needs_attention", "status", "date_source", "target_date",
    "current_date", "name", "ext", "album", "archive", "rel_path",
    "staged_path", "sidecar_path", "size", "crc", "notes",
]

# ANSI terminal styling
R = "\033[0m"
B = "\033[1m"
D = "\033[2m"
C = "\033[36m"
G = "\033[32m"
Y = "\033[33m"
RD = "\033[31m"
W = "\033[97m"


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


def say(s="", end="\n", flush=False):
    """Print safely even if stdout encoding cannot represent a character."""
    try:
        print(s, end=end, flush=flush)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        safe = s.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, end=end, flush=flush)


def msg(text, t="i"):
    """Print a status line with icon/color according to message type."""
    if t == "s":
        say(f"  {C}▸{R} {text}")
    elif t == "w":
        say(f"  {Y}▲{R} {text}")
    elif t == "e":
        say(f"  {RD}✕{R} {text}")
    elif t == "ok":
        say(f"  {G}✓{R} {text}")
    else:
        say(f"    {D}{text}{R}")


def pbul(items):
    """Print aligned bulleted key/value pairs."""
    if not items:
        return
    kw = max(len(k) for k, _ in items)
    for k, v in items:
        say(f"  {D}•{R} {k:<{kw}} : {W}{v}{R}")


def tf(fn, *args, d=None, **kwargs):
    """Call a function safely and return fallback `d` on OS/value errors."""
    try:
        return fn(*args, **kwargs)
    except (OSError, ValueError, TypeError):
        return d


def fsize(sz):
    """Format byte size into human-readable KB/MB/GB string."""
    if sz is None or sz < 0:
        return "? B"
    if sz < 1024:
        return f"{sz:,} B"
    if sz < 1024 * 1024:
        return f"{sz / 1024:,.1f} KB"
    if sz < 1024 ** 3:
        return f"{sz / (1024 * 1024):,.1f} MB"
    return f"{sz / (1024 ** 3):,.2f} GB"


def fdur(sec):
    """Format elapsed/remaining seconds into compact human duration."""
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def cpath(p):
    """Add Windows extended-length prefix when needed for long paths."""
    if os.name == "nt" and p:
        ap = os.path.abspath(p)
        if len(ap) >= 240 and not ap.startswith("\\\\?\\"):
            return "\\\\?\\" + ap
    return p


def strip_ext_prefix(p):
    """Strip Windows extended-length `\\\\?\\` prefix if present."""
    if p and p.startswith("\\\\?\\"):
        return p[4:]
    return p


def nkey(p):
    """Normalize a file path consistently for dictionary lookups."""
    if not p:
        return ""
    return os.path.normcase(os.path.abspath(strip_ext_prefix(str(p))))


def exp_user_path(raw):
    """Expand `~`, `$HOME`, and environment variables from user input safely."""
    if not raw:
        return ""
    s = raw.strip().strip('"').strip("'")
    home = os.path.expanduser("~")
    s = re.sub(r"(?i)\$home\b", lambda _m: home, s)
    s = os.path.expandvars(s)
    s = os.path.expanduser(s)
    return os.path.abspath(s)


def find_tool(candidates, env_var=None):
    """Locate an executable on PATH or in candidate directories."""
    if env_var:
        ev = os.environ.get(env_var)
        if ev:
            ex = exp_user_path(ev)
            if os.path.isfile(ex):
                return ex
            if os.path.isdir(ex):
                for c in candidates:
                    fp = os.path.join(ex, c)
                    if os.path.isfile(fp):
                        return fp
    for c in candidates:
        found = shutil.which(c)
        if found:
            return found
        if os.path.isfile(c):
            return c
        if os.path.isdir(c):
            base = os.path.basename(c).lower()
            if base.startswith("exiftool"):
                exe = os.path.join(c, "exiftool.exe")
                if os.path.isfile(exe):
                    return exe
            if base.startswith("7-zip"):
                exe = os.path.join(c, "7z.exe")
                if os.path.isfile(exe):
                    return exe
    return None


def ask_path(label, default_path, must_exist=False, is_dir=True, tool_type=None):
    """Prompt user for a directory or executable path with a default fallback."""
    shown_def = default_path.replace(os.path.expanduser("~"), "$HOME")
    while True:
        try:
            raw = input(f"  {C}?{R} {label} [{D}{shown_def}{R}]: ").strip()
        except KeyboardInterrupt:
            say("\nCancelled.")
            sys.exit(0)

        chosen = exp_user_path(raw) if raw else exp_user_path(default_path)
        if tool_type == "exiftool":
            if os.path.isfile(chosen):
                return chosen
            if os.path.isdir(chosen):
                for fn in ("exiftool.exe", "exiftool"):
                    fp = os.path.join(chosen, fn)
                    if os.path.isfile(fp):
                        return fp
            found = find_tool(["exiftool.exe", "exiftool", chosen], "EXIFTOOL_PATH")
            if found:
                return found
            if not raw:
                return None
            msg(f"ExifTool not found at '{chosen}', continuing without it.", t="w")
            return None

        if tool_type == "7z":
            if os.path.isfile(chosen):
                return chosen
            if os.path.isdir(chosen):
                for fn in ("7z.exe", "7za.exe", "7z"):
                    fp = os.path.join(chosen, fn)
                    if os.path.isfile(fp):
                        return fp
            found = find_tool(["7z.exe", "7za.exe", "7z", chosen], "SEVENZIP_PATH")
            if found:
                return found
            if not raw:
                return None
            msg(f"7-Zip not found at '{chosen}', using Python zipfile fallback.", t="w")
            return None

        if must_exist:
            if is_dir and os.path.isdir(chosen):
                return chosen
            if (not is_dir) and os.path.isfile(chosen):
                return chosen
            msg(f"Path does not exist: {chosen}", t="w")
            continue

        if is_dir and not os.path.exists(chosen):
            try:
                os.makedirs(cpath(chosen), exist_ok=True)
            except OSError as ex:
                msg(f"Could not create directory '{chosen}': {ex}", t="e")
                continue
        return chosen


class Prog:
    """Lightweight terminal progress bar with ETA and elapsed timer."""

    def __init__(self, label, total):
        """Initialize progress bar state."""
        self.label = label
        self.total = max(1, int(total))
        self.cur = 0
        self.t0 = time.monotonic()
        self.last_draw = 0.0
        self.is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)()) or (os.name == "nt")
        self._draw(force=True)

    def _draw(self, force=False):
        """Render current progress line cleanly in-place."""
        now = time.monotonic()
        if not force and (now - self.last_draw) < 0.05 and self.cur < self.total:
            return
        self.last_draw = now
        pct = min(100.0, (self.cur / self.total) * 100.0)
        elapsed = now - self.t0
        if 0 < self.cur < self.total:
            eta = fdur((elapsed / self.cur) * (self.total - self.cur))
        elif self.cur >= self.total:
            eta = "0s"
        else:
            eta = "--"
        line = (
            f"  {C}▸{R} {W}{self.label:<23}{R} {G}{pct:5.1f}%{R} "
            f"{D}({self.cur:,}/{self.total:,}){R}  {D}ETA{R} {Y}{eta:<6}{R} {D}{fdur(elapsed)}{R}"
        )
        if self.is_tty:
            say("\r" + line + "\x1b[K", end="", flush=True)
        elif force or self.cur == self.total:
            say(line, end="\n", flush=True)

    def step(self, n=1):
        """Advance completed count by `n`."""
        self.cur = min(self.total, self.cur + n)
        self._draw(force=False)

    def done(self):
        """Complete bar at 100% and print newline if on a TTY."""
        self.cur = self.total
        self._draw(force=True)
        if self.is_tty:
            say("", end="\n", flush=True)


class MItem:
    """Represents a single media file tracked through the pipeline."""

    __slots__ = (
        "pth", "orig_pth", "rel_path", "name", "stem", "ext", "album",
        "sz", "sha", "is_dup", "dt", "src", "err_code", "fl_ok", "sync_ok",
        "sidecar_path",
    )

    def __init__(self, pth, album, sz, rel_path="", sidecar_path=""):
        """Initialize media item attributes."""
        self.pth = pth
        self.orig_pth = pth
        self.rel_path = rel_path
        self.name = os.path.basename(pth)
        self.stem, ext = os.path.splitext(self.name)
        self.ext = ext.lower()
        self.album = album
        self.sz = sz
        self.sha = None
        self.is_dup = False
        self.dt = None
        self.src = None
        self.err_code = 0
        self.fl_ok = True
        self.sync_ok = True
        self.sidecar_path = sidecar_path


def _fmt_zip_dt(dt_tuple):
    """Format a `ZipInfo.date_time` 6-tuple into `YYYY-MM-DD HH:MM:SS`."""
    try:
        y, mo, d, h, mi, s = dt_tuple
        return f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}"
    except Exception:
        return None


def detslb(qd, fp):
    """Detect the album folder name for a file located under `qd`."""
    try:
        rel = os.path.relpath(strip_ext_prefix(fp), strip_ext_prefix(qd))
    except ValueError:
        return None
    parts = [p for p in rel.replace("\\", "/").split("/") if p and p != "."]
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


def discover_sources(qd):
    """Return `(zips, takeout_folders)` sorted by name under target folder `qd`."""
    zps, tos = [], []
    for entry in sorted(os.scandir(cpath(qd)), key=lambda x: x.name.lower()):
        if entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".zip"):
            zps.append(strip_ext_prefix(entry.path))
        elif entry.is_dir(follow_symlinks=False):
            low = entry.name.lower()
            if not low.startswith("_stage_") and (low == "takeout" or low.startswith("takeout-")):
                tos.append(strip_ext_prefix(entry.path))
    return zps, tos


def bmanifest(qd, z7e=None):
    """Build manifest summary & entries from ZIPs (via 7z -slt when available) and Takeout folders."""
    entries, zstats = [], []

    def parse_7z_slt(zpath):
        """Run `7z l -slt` on `zpath` and return parsed non-directory entry dicts."""
        proc = subprocess.run(
            [z7e, "l", "-slt", cpath(zpath)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or "").strip() or f"7z exit {proc.returncode}")
        parsed, cur = [], {}
        for raw_ln in proc.stdout.splitlines():
            line = raw_ln.strip()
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

    for e in sorted(os.scandir(cpath(qd)), key=lambda x: x.name.lower()):
        if e.is_file(follow_symlinks=False) and e.name.lower().endswith(".zip"):
            used_7z = False
            if z7e:
                try:
                    blocks = parse_7z_slt(e.path)
                    sizes = [int(b["Size"]) for b in blocks if b.get("Size", "").isdigit()]
                    zstats.append({
                        "archive": e.name,
                        "tool": "7z -slt",
                        "archive_bytes": tf(os.path.getsize, e.path, d=0),
                        "file_count": len(blocks),
                        "uncompressed_bytes": sum(sizes),
                    })
                    pb_m = Prog(f"Manifest {e.name[:14]}", len(blocks) or 1)
                    for b in blocks:
                        nm = b["Path"].replace("\\", "/").strip("/")
                        ps = [p for p in nm.split("/") if p]
                        fn = ps[-1] if ps else nm
                        ext = os.path.splitext(fn)[1].lower()
                        sz = int(b["Size"]) if b.get("Size", "").isdigit() else None
                        entries.append({
                            "src": "zip",
                            "archive": e.name,
                            "path": nm,
                            "name": fn,
                            "ext": ext,
                            "size": sz,
                            "modified": b.get("Modified"),
                            "crc": b.get("CRC"),
                            "album": detslb(qd, os.path.join(qd, *ps)) if len(ps) > 1 else None,
                            "is_json": ext == ".json",
                        })
                        pb_m.step(1)
                    pb_m.done()
                    used_7z = True
                except Exception as ex:
                    msg(f"7z manifest fallback for {e.name}: {ex}", t="w")

            if not used_7z:
                try:
                    with zipfile.ZipFile(cpath(e.path), "r") as zf:
                        infos = [inf for inf in zf.infolist() if not inf.is_dir()]
                        zstats.append({
                            "archive": e.name,
                            "tool": "zipfile",
                            "archive_bytes": tf(os.path.getsize, e.path, d=0),
                            "file_count": len(infos),
                            "uncompressed_bytes": sum(inf.file_size for inf in infos),
                        })
                        pb_m = Prog(f"Manifest {e.name[:14]}", len(infos) or 1)
                        for inf in infos:
                            nm = inf.filename.replace("\\", "/").strip("/")
                            ps = [p for p in nm.split("/") if p]
                            fn = ps[-1] if ps else nm
                            ext = os.path.splitext(fn)[1].lower()
                            entries.append({
                                "src": "zip",
                                "archive": e.name,
                                "path": nm,
                                "name": fn,
                                "ext": ext,
                                "size": inf.file_size,
                                "modified": _fmt_zip_dt(inf.date_time),
                                "crc": f"{inf.CRC:08X}",
                                "album": detslb(qd, os.path.join(qd, *ps)) if len(ps) > 1 else None,
                                "is_json": ext == ".json",
                            })
                            pb_m.step(1)
                        pb_m.done()
                except Exception as ex:
                    zstats.append({"archive": e.name, "error": str(ex)})
        elif e.is_dir(follow_symlinks=False):
            low = e.name.lower()
            if not low.startswith("_stage_") and (low == "takeout" or low.startswith("takeout-")):
                for dp, _, fs in os.walk(cpath(e.path)):
                    dp_clean = strip_ext_prefix(dp)
                    for fn in sorted(fs, key=str.lower):
                        fp = os.path.join(dp_clean, fn)
                        rel = os.path.relpath(fp, strip_ext_prefix(qd)).replace("\\", "/")
                        ext = os.path.splitext(fn)[1].lower()
                        st = tf(os.stat, cpath(fp))
                        mod_str = (
                            datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                            if st else None
                        )
                        entries.append({
                            "src": "folder",
                            "archive": e.name,
                            "path": rel,
                            "name": fn,
                            "ext": ext,
                            "size": st.st_size if st else None,
                            "modified": mod_str,
                            "crc": None,
                            "album": detslb(qd, fp),
                            "is_json": ext == ".json",
                        })

    ext_c, alb_m, alb_j, j_pat, cols = Counter(), Counter(), Counter(), Counter(), defaultdict(list)
    j_ex, m_ex = [], []
    for it in entries:
        ext_c[it["ext"] or "<none>"] += 1
        ak = it["album"] or "<ROOT>"
        cols[it["name"].lower()].append({"path": it["path"], "size": it["size"], "album": it["album"]})
        if it["is_json"]:
            alb_j[ak] += 1
            if len(j_ex) < 40:
                j_ex.append(it["path"])
            low = it["name"].lower()
            if ".supplemental-metadata" in low:
                j_pat[low[low.index(".supplemental-metadata"):]] += 1
            elif low.endswith(".json"):
                parts = it["name"].split(".")
                j_pat[("." + ".".join(parts[-2:]) if len(parts) >= 3 else ".json").lower()] += 1
        else:
            alb_m[ak] += 1
            if len(m_ex) < 40:
                m_ex.append(it["path"])

    rep_f = {k: v for k, v in cols.items() if len(v) > 1}
    summary = {
        "target_dir": os.path.abspath(qd),
        "archives": zstats,
        "total_entries": len(entries),
        "total_json": sum(1 for x in entries if x["is_json"]),
        "total_media": sum(1 for x in entries if not x["is_json"]),
        "extensions": dict(ext_c.most_common()),
        "json_patterns": dict(j_pat.most_common()),
        "albums_media": dict(alb_m.most_common()),
        "albums_json": dict(alb_j.most_common()),
        "repeated_filename_count": len(rep_f),
        "sample_repeated_filenames": dict(sorted(rep_f.items(), key=lambda kv: len(kv[1]), reverse=True)[:15]),
        "sample_json_paths": j_ex,
        "sample_media_paths": m_ex,
    }
    return summary, entries


def write_manifest_files(qd, summary, entries):
    """Write manifest.json, manifest.csv, and manifest_summary.txt under `qd`."""
    mjp = os.path.join(qd, MNF_JSON)
    mcp = os.path.join(qd, MNF_CSV)
    mtp = os.path.join(qd, MNF_TXT)

    txt_lines = [
        f"Target: {summary['target_dir']}",
        f"Entries: {summary['total_entries']:,} | Media/Non-JSON: {summary['total_media']:,} | "
        f"JSON: {summary['total_json']:,} | Repeated names: {summary['repeated_filename_count']:,}",
        "",
        "[Archives]",
    ]
    for z in summary.get("archives", []):
        if "error" in z:
            txt_lines.append(f"  {z.get('archive')}: ERROR -> {z.get('error')}")
        else:
            txt_lines.append(
                f"  {z.get('archive')} ({z.get('tool', '?')}): "
                f"{z.get('file_count', 0):,} items | "
                f"zip={fsize(z.get('archive_bytes'))} | "
                f"raw={fsize(z.get('uncompressed_bytes'))}"
            )

    txt_lines.extend(["", "[Extensions]"])
    txt_lines.append("  " + ", ".join(f"{k}={v:,}" for k, v in summary.get("extensions", {}).items()))

    txt_lines.extend(["", "[JSON Patterns]"])
    txt_lines.append("  " + ", ".join(f"{k}={v:,}" for k, v in summary.get("json_patterns", {}).items()))

    txt_lines.extend(["", "[Albums - Media]"])
    txt_lines.append("  " + ", ".join(f"{k}={v:,}" for k, v in summary.get("albums_media", {}).items()))

    txt_lines.extend(["", "[Albums - JSON]"])
    txt_lines.append("  " + ", ".join(f"{k}={v:,}" for k, v in summary.get("albums_json", {}).items()))

    txt_lines.extend(["", "[Sample Repeated Filenames]"])
    for rep_name, occs in summary.get("sample_repeated_filenames", {}).items():
        loc_str = "; ".join(f"{o.get('album') or '<root>'} ({o.get('size')}B)" for o in occs)
        txt_lines.append(f"  {rep_name}: {loc_str}")

    txt_lines.extend(["", "[Sample Media Paths]"])
    for p in summary.get("sample_media_paths", [])[:25]:
        txt_lines.append(f"  {p}")

    txt_lines.extend(["", "[Sample JSON Paths]"])
    for p in summary.get("sample_json_paths", [])[:25]:
        txt_lines.append(f"  {p}")

    try:
        with open(cpath(mjp), "w", encoding="utf-8") as f:
            json.dump({"summary": summary, "entries": entries}, f, indent=2, ensure_ascii=False)
        with open(cpath(mcp), "w", encoding="utf-8", newline="") as cf:
            writer = csv.DictWriter(cf, fieldnames=ENTRY_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            for item in entries:
                writer.writerow({
                    col: ("" if item.get(col) is None else item.get(col))
                    for col in ENTRY_COLUMNS
                })
        with open(cpath(mtp), "w", encoding="utf-8") as tf_out:
            tf_out.write("\n".join(txt_lines) + "\n")
        return mjp, mcp, mtp
    except OSError as ex:
        msg(f"Failed writing manifest files: {ex}", t="w")
        return None, None, None


def read_manifest_csv(mcp):
    """Read manifest.csv back in so processing uses the generated CSV table directly."""
    rows = []
    if not mcp or not os.path.isfile(cpath(mcp)):
        return rows
    with open(cpath(mcp), "r", encoding="utf-8", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            sz_raw = (r.get("size") or "").strip()
            sz_val = int(sz_raw) if sz_raw.isdigit() else None
            is_j = str(r.get("is_json") or "").strip().lower() in ("true", "1", "yes")
            rows.append({
                "src": (r.get("src") or "").strip(),
                "archive": (r.get("archive") or "").strip(),
                "path": (r.get("path") or "").strip(),
                "name": (r.get("name") or "").strip(),
                "ext": (r.get("ext") or "").strip().lower(),
                "size": sz_val,
                "modified": (r.get("modified") or "").strip(),
                "crc": (r.get("crc") or "").strip().upper(),
                "album": (r.get("album") or "").strip() or None,
                "is_json": is_j,
            })
    return rows


def rmanifest(qd, write_files=True, z7e=None):
    """Run manifest discovery, write JSON/CSV/TXT, and read back manifest.csv."""
    say(f"\n  {C}{B}MANIFEST{R} {D}— inspecting Takeout ZIPs & folders{R}")
    if not os.path.isdir(cpath(qd)):
        msg(f"Folder not found: {qd}", t="e")
        return None, []
    summary, entries = bmanifest(qd, z7e=z7e)
    msg(
        f"Scanned {summary['total_entries']:,} entries "
        f"({summary['total_media']:,} non-JSON, {summary['total_json']:,} JSON, "
        f"{summary['repeated_filename_count']:,} repeated names)"
    )
    if write_files:
        mjp, mcp, mtp = write_manifest_files(qd, summary, entries)
        if mcp:
            pbul((("Manifest JSON", mjp), ("Manifest CSV", mcp), ("Manifest Summary", mtp)))
            return summary, read_manifest_csv(mcp)
    return summary, entries


def ext_zips(qd, zps, z7e):
    """Extract discovered ZIP archives into staging folders under `qd`."""
    sgs = []
    if not zps:
        return sgs

    total_items = 0
    zip_infos = []
    stamp = int(time.time())
    for idx, zp in enumerate(zps):
        base_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.splitext(os.path.basename(zp))[0])
        stage_dir = os.path.join(qd, f"_stage_{base_tag}_{stamp}_{idx}")
        os.makedirs(cpath(stage_dir), exist_ok=True)
        sgs.append(stage_dir)
        cnt = 0
        try:
            with zipfile.ZipFile(cpath(zp), "r") as zf:
                cnt = sum(1 for inf in zf.infolist() if not inf.is_dir())
        except Exception:
            cnt = 1
        total_items += max(1, cnt)
        zip_infos.append((zp, stage_dir, max(1, cnt)))

    pb = Prog("Extracting archives", total_items)
    for zp, stage_dir, est_cnt in zip_infos:
        extracted_ok = False
        if z7e:
            try:
                proc = subprocess.run(
                    [z7e, "x", "-y", f"-o{cpath(stage_dir)}", cpath(zp)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                if proc.returncode == 0:
                    extracted_ok = True
                    pb.step(est_cnt)
                else:
                    msg(f"7z extract failed for {os.path.basename(zp)}, trying Python zipfile", t="w")
            except Exception as ex:
                msg(f"7z error on {os.path.basename(zp)}: {ex}", t="w")

        if not extracted_ok:
            try:
                with zipfile.ZipFile(cpath(zp), "r") as zf:
                    members = [m for m in zf.infolist() if not m.is_dir()]
                    for m in members:
                        rel = m.filename.replace("\\", "/").lstrip("/")
                        target = os.path.join(stage_dir, *rel.split("/"))
                        os.makedirs(cpath(os.path.dirname(target)), exist_ok=True)
                        with zf.open(m, "r") as src, open(cpath(target), "wb") as dst:
                            shutil.copyfileobj(src, dst, length=1024 * 1024)
                        pb.step(1)
            except Exception as ex:
                msg(f"Failed extracting {os.path.basename(zp)}: {ex}", t="e")
                pb.step(est_cnt)
    pb.done()
    return sgs


def sha256_file(fp):
    """Compute SHA-256 hex digest of a file using buffered reads."""
    h = hashlib.sha256()
    with open(cpath(fp), "rb") as f:
        while True:
            buf = f.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def parse_taken_dt(raw_val, offset_ms=None):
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

    if offset_ms is not None and str(offset_ms).strip() not in ("", "None", "null"):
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


def ldcsv(qd, extra_roots=None):
    """Load GPTK metadata CSV rows indexed by lowercase filename across roots."""
    by_name = defaultdict(list)
    csv_files = []
    roots = [qd] + (list(extra_roots) if extra_roots else [])
    seen_roots = set()
    seen_files = set()

    for r in roots:
        rk = nkey(r)
        if not rk or rk in seen_roots or not os.path.exists(cpath(r)):
            continue
        seen_roots.add(rk)
        for dp, _, fs in os.walk(cpath(r)):
            dp_clean = strip_ext_prefix(dp)
            for fn in fs:
                low = fn.lower()
                if low in ("manifest.csv", "list.csv"):
                    continue
                if low == "metadata.csv" or (low.endswith(".csv") and "metadata" in low):
                    fp = os.path.join(dp_clean, fn)
                    fk = nkey(fp)
                    if fk not in seen_files:
                        seen_files.add(fk)
                        csv_files.append(fp)

    total_rows = 0
    for cp in sorted(csv_files):
        try:
            with open(cpath(cp), "r", encoding="utf-8-sig", errors="replace", newline="") as f:
                for row in csv.DictReader(f):
                    fn = (row.get("fileName") or row.get("filename") or row.get("name") or "").strip()
                    taken_raw = (
                        row.get("takenAt")
                        or row.get("photoTakenTime")
                        or row.get("creationTime")
                        or ""
                    ).strip()
                    if not fn or not taken_raw:
                        continue
                    dt = parse_taken_dt(taken_raw, row.get("timezoneOffsetMs"))
                    if dt is None:
                        continue
                    sz_raw = (row.get("sizeBytes") or row.get("size") or "").strip()
                    sz = int(sz_raw) if sz_raw.isdigit() else None
                    by_name[fn.lower()].append((dt, sz, row.get("albumTitle") or ""))
                    total_rows += 1
        except Exception as ex:
            msg(f"CSV read warning ({os.path.basename(cp)}): {ex}", t="w")

    return by_name, total_rows


def lkcsv_vals(csv_map, name, sz=None, album=None):
    """Look up best matching timestamp for given filename, size, and album from CSV index."""
    if not csv_map or not name:
        return None
    candidates = csv_map.get(name.lower())
    if not candidates:
        return None

    if sz is not None:
        exact = [dt for dt, c_sz, _ in candidates if c_sz == sz]
        if exact:
            return exact[0]

    if album:
        alb_low = album.lower()
        alb_matches = [(dt, c_sz) for dt, c_sz, alb in candidates if alb and alb.lower() == alb_low]
        if alb_matches:
            if sz is not None:
                with_sz = [(abs(c_sz - sz), dt) for dt, c_sz in alb_matches if c_sz is not None]
                if with_sz:
                    return min(with_sz, key=lambda x: x[0])[1]
            return alb_matches[0][0]

    if sz is not None:
        with_sz = [(abs(c_sz - sz), dt) for dt, c_sz, _ in candidates if c_sz is not None]
        if with_sz:
            return min(with_sz, key=lambda x: x[0])[1]

    return candidates[0][0]


def lkcsv(csv_map, it):
    """Look up best matching timestamp for media item `it` from CSV index."""
    return lkcsv_vals(csv_map, it.name, sz=it.sz, album=it.album)


_FN_PATTERNS = [
    re.compile(r"(?<!\d)(20\d{2}|19\d{2})[-_]?([01]\d)[-_]?([0-3]\d)[-_T ]?([0-2]\d)[:_-]?([0-5]\d)[:_-]?([0-5]\d)(?!\d)"),
    re.compile(r"(?<!\d)(20\d{2})[-_]([01]\d)[-_]([0-3]\d)(?!\d)"),
    re.compile(r"(?:IMG|VID|PXL|MVIMG|SNAP|WA|SCREENSHOT)[-_]?(20\d{2}|19\d{2})([01]\d)([0-3]\d)", re.I),
]


def fndate(name):
    """Extract a capture date from common photo/video filename conventions."""
    for pat in _FN_PATTERNS:
        m = pat.search(name)
        if not m:
            continue
        grp = m.groups()
        try:
            yr = int(grp[0])
            mo = int(grp[1])
            dy = int(grp[2])
            hr = int(grp[3]) if len(grp) > 3 else 12
            mi = int(grp[4]) if len(grp) > 4 else 0
            se = int(grp[5]) if len(grp) > 5 else 0
            if 1970 <= yr <= 2100 and 1 <= mo <= 12 and 1 <= dy <= 31 and 0 <= hr <= 23 and 0 <= mi <= 59 and 0 <= se <= 59:
                return datetime(yr, mo, dy, hr, mi, se)
        except ValueError:
            continue
    return None


def _candidate_sidecar_names(media_name):
    """Generate candidate JSON sidecar names (exact, numbered, edit/collage/frame variants)."""
    fn = os.path.basename(media_name)
    stem, ext = os.path.splitext(fn)
    fn_low = fn.lower()
    stem_low = stem.lower()

    cands = [
        f"{fn_low}.supplemental-metadata.json",
        f"{fn_low}.supplemental-metadata(1).json",
        f"{fn_low}.supplemental-metadata(2).json",
        f"{fn_low}.supplemental-metadata(3).json",
        f"{fn_low}.json",
        f"{stem_low}.supplemental-metadata.json",
        f"{stem_low}.json",
    ]

    trimmed_num = re.sub(r"\(\d+\)$", "", stem_low)
    stripped_edit = re.sub(r"[-_](?:edited|collage|photo_frame|~\d+)$", "", stem_low, flags=re.I)
    for alt_stem in (trimmed_num, stripped_edit):
        if alt_stem and alt_stem != stem_low:
            alt_fn = f"{alt_stem}{ext.lower()}"
            for suf in (
                ".supplemental-metadata.json",
                ".supplemental-metadata(1).json",
                ".supplemental-metadata(2).json",
                ".json",
            ):
                cands.append(alt_fn + suf)

    seen = set()
    ordered = []
    for c in cands:
        if c not in seen:
            seen.add(c)
            ordered.append(c)
    return ordered


def find_manifest_sidecar(manifest_rows, media_name, album=None):
    """Locate a matching JSON sidecar path from manifest rows for preflight `list.csv`."""
    if not manifest_rows or not media_name:
        return ""
    alb_low = (album or "").lower()
    by_alb_name = {}
    by_name = {}
    by_alb = defaultdict(list)

    for r in manifest_rows:
        if r.get("is_json") or r.get("ext") == ".json":
            jn = (r.get("name") or "").lower()
            jp = r.get("path") or ""
            ja = (r.get("album") or "").lower()
            if jn:
                by_alb_name[(ja, jn)] = jp
                by_name.setdefault(jn, jp)
                by_alb[ja].append((jn, jp))

    for cand in _candidate_sidecar_names(media_name):
        hit = by_alb_name.get((alb_low, cand)) or by_name.get(cand)
        if hit:
            return hit

    stem_low = os.path.splitext(os.path.basename(media_name))[0].lower()
    if len(stem_low) >= 12:
        pref = stem_low[:24]
        for jn, jp in by_alb.get(alb_low, []):
            if jn.startswith(pref):
                return jp
    return ""


def sort_attention_first(rows):
    """Sort `list.csv` rows so items needing attention appear at the top."""
    rows.sort(key=lambda r: (0 if r["needs_attention"] == "yes" else 1, int(r["item_id"])))
    return rows


def build_list_rows(manifest_rows, csv_map):
    """Build unified `list.csv` rows from `manifest.csv` + GPTK CSV, floating attention items first."""
    media_entries = [
        r for r in manifest_rows
        if not r.get("is_json") and (r.get("ext") or "").lower() in AEXT
    ]

    pb_l = Prog("Building work list", len(media_entries) or 1)
    list_rows = []
    for idx, m in enumerate(media_entries, start=1):
        name = m.get("name") or ""
        ext = (m.get("ext") or "").lower()
        album = m.get("album") or "Unsorted"
        archive = m.get("archive") or ""
        rel_path = m.get("path") or ""
        sz = m.get("size")
        crc = m.get("crc") or ""

        target_dt = None
        date_source = ""
        notes = []

        dt_csv = lkcsv_vals(csv_map, name, sz=sz, album=album)
        if dt_csv is not None:
            target_dt = dt_csv
            date_source = "csv"

        if target_dt is None:
            dt_fn = fndate(name)
            if dt_fn is not None:
                target_dt = dt_fn
                date_source = "fn"

        sidecar_rel = find_manifest_sidecar(manifest_rows, name, album=album)
        if target_dt is None and sidecar_rel:
            date_source = "json_pending"
            notes.append("awaiting_json_or_exif")
        elif target_dt is None:
            notes.append("no_csv_or_fn_date")

        needs_attn = "yes" if (target_dt is None or date_source == "json_pending") else "no"
        status = "needs_check" if target_dt is not None else "missing_date"

        list_rows.append({
            "item_id": str(idx),
            "needs_attention": needs_attn,
            "status": status,
            "date_source": date_source,
            "target_date": target_dt.strftime("%Y:%m:%d %H:%M:%S") if target_dt else "",
            "current_date": "",
            "name": name,
            "ext": ext,
            "album": album,
            "archive": archive,
            "rel_path": rel_path,
            "staged_path": "",
            "sidecar_path": sidecar_rel,
            "size": "" if sz is None else str(sz),
            "crc": crc,
            "notes": ";".join(notes),
        })
        pb_l.step(1)
    pb_l.done()

    return sort_attention_first(list_rows)


def write_list_csv(qd, list_rows):
    """Write `list.csv` under `qd` with attention items floated to the top."""
    lcp = os.path.join(qd, LIST_CSV)
    with open(cpath(lcp), "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=LIST_COLS)
        writer.writeheader()
        writer.writerows(list_rows)
    return lcp


class JIdx:
    """Indexes Google Takeout JSON sidecars across directories and albums."""

    def __init__(self, qd, roots=None):
        """Scan `qd` (and optional extra roots like `_stage_*`) for `.json` files."""
        self.qd = qd
        self.by_dir = defaultdict(list)
        self.by_album = defaultdict(list)
        scan_list = roots if roots else [qd]
        seen_roots = set()
        for r in scan_list:
            rk = nkey(r)
            if not rk or rk in seen_roots or not os.path.exists(cpath(r)):
                continue
            seen_roots.add(rk)
            for dp, _, fs in os.walk(cpath(r)):
                dp_clean = strip_ext_prefix(dp)
                dk = nkey(dp_clean)
                alb = (detslb(qd, dp_clean) or "").lower()
                for fn in fs:
                    if fn.lower().endswith(".json"):
                        fp = os.path.join(dp_clean, fn)
                        self.by_dir[dk].append(fp)
                        if alb:
                            self.by_album[alb].append(fp)

    def _match_from_list(self, sidecars, media_path):
        """Match best JSON sidecar path from a candidate list for `media_path`."""
        if not sidecars:
            return None

        fn = os.path.basename(media_path)
        stem, _ = os.path.splitext(fn)
        fn_low = fn.lower()
        stem_low = stem.lower()

        by_low = {os.path.basename(p).lower(): p for p in sidecars}
        for c in _candidate_sidecar_names(fn):
            if c in by_low:
                return by_low[c]

        trimmed = re.sub(r"\(\d+\)$", "", stem_low)
        stripped_edit = re.sub(r"[-_](?:edited|collage|photo_frame|~\d+)$", "", stem_low, flags=re.I)
        for sc_low, sc_path in by_low.items():
            if sc_low.startswith(fn_low + ".") or sc_low.startswith(stem_low + "."):
                return sc_path
            if trimmed and trimmed != stem_low and sc_low.startswith(trimmed + "."):
                return sc_path
            if stripped_edit and stripped_edit != stem_low and sc_low.startswith(stripped_edit + "."):
                return sc_path
        return None

    def fnd(self, media_path, album=None, orig_path=None):
        """Find best matching JSON sidecar across current dir, original dir, and album."""
        for candidate_p in (media_path, orig_path):
            if candidate_p:
                d = nkey(os.path.dirname(candidate_p))
                hit = self._match_from_list(self.by_dir.get(d), candidate_p)
                if hit:
                    return hit

        alb_key = (album or detslb(self.qd, orig_path or media_path) or "").lower()
        if alb_key:
            hit = self._match_from_list(self.by_album.get(alb_key), orig_path or media_path)
            if hit:
                return hit
        return None


def rjdate(jp):
    """Read photoTakenTime (or creationTime) from a Google Takeout JSON sidecar."""
    try:
        with open(cpath(jp), "r", encoding="utf-8", errors="replace") as f:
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


class ExifS:
    """Manages ExifTool CLI calls for reading and writing embedded metadata."""

    def __init__(self, exe):
        """Store path to ExifTool executable."""
        self.exe = exe

    @staticmethod
    def _parse_dt(val):
        """Parse ExifTool date string into naive `datetime`."""
        if not val:
            return None
        s = str(val).strip()
        if not s or s.startswith("0000:00:00"):
            return None
        s_clean = re.sub(r"([+-]\d{2}:?\d{2}|Z)$", "", s).strip()
        for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(s_clean[:19], fmt[:19])
            except ValueError:
                continue
        return None

    def read_dates(self, paths):
        """Batch-read embedded capture dates from `paths` via ExifTool JSON output."""
        res = {}
        if not self.exe or not paths:
            return res
        chunk_sz = 200
        for i in range(0, len(paths), chunk_sz):
            raw_slice = paths[i:i + chunk_sz]
            chunk = [cpath(p) for p in raw_slice]
            key_by_norm = {nkey(p): nkey(p) for p in raw_slice}
            try:
                proc = subprocess.run(
                    [
                        self.exe, "-j", "-fast2",
                        "-DateTimeOriginal", "-CreateDate", "-MediaCreateDate", "-TrackCreateDate",
                        *chunk,
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                if proc.stdout:
                    rows = json.loads(proc.stdout)
                    for row in rows:
                        src_file = row.get("SourceFile")
                        mapped_key = key_by_norm.get(nkey(src_file)) if src_file else None
                        if not mapped_key:
                            continue
                        for tag in ("DateTimeOriginal", "CreateDate", "MediaCreateDate", "TrackCreateDate"):
                            dt = self._parse_dt(row.get(tag))
                            if dt:
                                res[mapped_key] = dt
                                break
            except Exception:
                continue
        return res

    def write_dates(self, items_with_dt, is_video=False):
        """Write resolved capture timestamps to media files; returns set of failed normalized paths."""
        failed = set()
        if not self.exe or not items_with_dt:
            return failed

        for it in items_with_dt:
            dt_str = it.dt.strftime("%Y:%m:%d %H:%M:%S")
            if is_video:
                args = [
                    self.exe, "-m", "-overwrite_original",
                    f"-CreateDate={dt_str}",
                    f"-ModifyDate={dt_str}",
                    f"-MediaCreateDate={dt_str}",
                    f"-MediaModifyDate={dt_str}",
                    f"-TrackCreateDate={dt_str}",
                    f"-TrackModifyDate={dt_str}",
                    cpath(it.pth),
                ]
            else:
                args = [
                    self.exe, "-m", "-overwrite_original",
                    f"-DateTimeOriginal={dt_str}",
                    f"-CreateDate={dt_str}",
                    f"-ModifyDate={dt_str}",
                    cpath(it.pth),
                ]
            try:
                proc = subprocess.run(
                    args,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                if proc.returncode != 0:
                    failed.add(nkey(it.pth))
            except Exception:
                failed.add(nkey(it.pth))
        return failed


def udest(dest_dir, filename):
    """Return a non-colliding destination file path inside `dest_dir`."""
    os.makedirs(cpath(dest_dir), exist_ok=True)
    cand = os.path.join(dest_dir, filename)
    if not os.path.exists(cpath(cand)):
        return cand
    stem, ext = os.path.splitext(filename)
    idx = 1
    while True:
        alt = os.path.join(dest_dir, f"{stem}_{idx}{ext}")
        if not os.path.exists(cpath(alt)):
            return alt
        idx += 1


def setft(fp, dt):
    """Set OS last-modified/access time and (on Windows) creation time to `dt` in UTC."""
    local_dt = dt.astimezone() if dt.tzinfo is not None else dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    ts = local_dt.timestamp()
    cp = cpath(fp)
    os.utime(cp, (ts, ts))
    if os.name == "nt":
        try:
            utc_dt = local_dt.astimezone(timezone.utc).replace(tzinfo=None)
            ft_epoch = datetime(1601, 1, 1)
            hundred_ns = max(0, int((utc_dt - ft_epoch).total_seconds() * 10_000_000))
            low = hundred_ns & 0xFFFFFFFF
            high = (hundred_ns >> 32) & 0xFFFFFFFF

            class FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

            handle = ctypes.windll.kernel32.CreateFileW(
                cp, 256, 7, None, 3, 128, None
            )
            if handle and handle != -1:
                try:
                    c_ft = FILETIME(low, high)
                    ctypes.windll.kernel32.SetFileTime(handle, ctypes.byref(c_ft), None, ctypes.byref(c_ft))
                finally:
                    ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass


def wlog(qd, log_path, mode_label, items, stats):
    """Write skipped/error log file summarizing items with non-zero `err_code`."""
    logged_items = [it for it in items if it.err_code != 0]
    home = os.path.expanduser("~")
    lines = [
        f"ts={datetime.now().strftime('%Y-%m-%dT%H:%M:%S')} | mode={mode_label} | dir={qd} | "
        f"skipped={stats['skipped']} | logged={len(logged_items)}",
        "key: 1=no csv/fn/json/exif date | 4=flatten err | 5=sync err (note: dup mode 2 moves dups to Duplicates\\)",
    ]
    for it in logged_items:
        code_str = f"{it.err_code}____"
        disp_p = it.pth or it.orig_pth
        rel_p = disp_p.replace(home, "~") if disp_p.startswith(home) else disp_p
        sz_str = f"{(it.sz or 0) // 1024:,} KB" if it.sz is not None else "? KB"
        lines.append(f"{code_str} | {rel_p} | {sz_str}")

    os.makedirs(cpath(os.path.dirname(os.path.abspath(log_path))), exist_ok=True)
    with open(cpath(log_path), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def cleanup_stages(qd, stage_dirs):
    """Remove staging folders created during archive extraction."""
    for sd in stage_dirs:
        if os.path.exists(cpath(sd)):
            try:
                shutil.rmtree(cpath(sd), ignore_errors=True)
            except Exception as ex:
                msg(f"Could not clean staging folder '{sd}': {ex}", t="w")

    try:
        for entry in os.scandir(cpath(qd)):
            if entry.is_dir(follow_symlinks=False) and entry.name.lower().startswith("_stage_"):
                shutil.rmtree(cpath(entry.path), ignore_errors=True)
    except OSError:
        pass


def rpass(qd, e7, z7e, dry, dmod, vid_meta, log_mode, log_path):
    """Execute a single pass: manifest -> list.csv -> extract -> index/hash -> flatten/dedup -> dates -> stamp."""
    mode_lbl = "DRY" if dry else "LIVE"
    say(f"\n  {C}{B}{mode_lbl} RUN{R} {D}— unpacking, flattening, resolving dates & stamping{R}")

    stats = {
        "zips": 0, "takeouts": 0, "root_media": 0, "nested_media": 0, "jsons": 0,
        "kept": 0, "dups_dir": 0, "dups_del": 0, "renamed": 0, "pruned": 0,
        "from_csv": 0, "from_fn": 0, "from_json": 0, "from_exif": 0, "unresolved": 0,
        "synced": 0, "cleaned_jsons": 0, "skipped": 0, "needs_attn": 0,
    }

    if not dry:
        cleanup_stages(qd, [])

    msg("Discovering archives and Takeout folders", t="s")
    if not dry:
        _, manifest_rows = rmanifest(qd, write_files=True, z7e=z7e)
    else:
        summary, entries = bmanifest(qd, z7e=z7e)
        _, mcp, _ = write_manifest_files(qd, summary, entries)
        manifest_rows = read_manifest_csv(mcp) if mcp else entries

    try:
        zps, tos = discover_sources(qd)
    except OSError as ex:
        msg(f"Failed scanning target folder: {ex}", t="e")
        return

    stats["zips"] = len(zps)
    stats["takeouts"] = len(tos)

    csv_map, csv_rows = ldcsv(qd)
    if csv_rows:
        msg(f"Loaded GPTK CSV dates for {csv_rows:,} rows")

    list_rows = build_list_rows(manifest_rows, csv_map)
    lcp = write_list_csv(qd, list_rows)
    stats["needs_attn"] = sum(1 for r in list_rows if r["needs_attention"] == "yes")
    msg(f"Built {LIST_CSV} ({len(list_rows):,} media items, {stats['needs_attn']:,} floated to top for check)")

    if dry:
        stats["jsons"] = sum(1 for r in manifest_rows if r.get("is_json"))
        stats["unresolved"] = sum(1 for r in list_rows if not r["target_date"])
        stats["skipped"] = stats["unresolved"]

        if log_mode != "n" and log_path:
            wlog(qd, log_path, mode_lbl, [], stats)

        say(f"\n  {C}{B}Summary:{R}")
        pbul([
            ("Target folder", qd),
            ("ZIP archives", f"{stats['zips']:,}"),
            ("Takeout folders", f"{stats['takeouts']:,}"),
            ("Media in list.csv", f"{len(list_rows):,}"),
            ("JSON sidecars", f"{stats['jsons']:,}"),
            ("Needs attention", f"{stats['needs_attn']:,}"),
            ("Unresolved preflight", f"{stats['unresolved']:,}"),
            ("Manifest CSV", os.path.join(qd, MNF_CSV)),
            ("Work list CSV", lcp),
            ("Skip log", log_path if (log_mode != "n" and log_path) else "disabled"),
        ])
        return

    sgs = ext_zips(qd, zps, z7e) if zps else []

    csv_map, csv_rows = ldcsv(qd, extra_roots=sgs)
    if csv_rows:
        msg(f"Indexed GPTK CSV dates across {csv_rows:,} rows")

    msg("Indexing media, sidecars & hashing same-size files", t="s")
    scan_roots = [qd] + sgs
    jidx = JIdx(qd, roots=scan_roots)

    items = []
    json_count = 0
    qd_clean = strip_ext_prefix(qd)
    for sr in scan_roots:
        for dp, _, fs in os.walk(cpath(sr)):
            if os.path.basename(dp).lower() == "duplicates":
                continue
            dp_clean = strip_ext_prefix(dp)
            is_root_dir = (nkey(dp_clean) == nkey(qd))
            for fn in fs:
                ext = os.path.splitext(fn)[1].lower()
                if ext == ".json":
                    json_count += 1
                    continue
                if ext not in AEXT:
                    continue
                fp = os.path.join(dp_clean, fn)
                sz = tf(os.path.getsize, cpath(fp))
                alb = detslb(qd, fp)
                try:
                    rel_p = os.path.relpath(fp, qd_clean).replace("\\", "/")
                except ValueError:
                    rel_p = fn
                it = MItem(fp, alb, sz, rel_path=rel_p)
                items.append(it)
                if is_root_dir:
                    stats["root_media"] += 1
                else:
                    stats["nested_media"] += 1

    stats["jsons"] = json_count

    size_groups = defaultdict(list)
    for it in items:
        if it.sz is not None:
            size_groups[it.sz].append(it)
    same_size_items = [it for grp in size_groups.values() if len(grp) > 1 for it in grp]

    seen_hashes = {}
    if same_size_items:
        pb_h = Prog("Hashing same-size files", len(same_size_items))
        with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
            futs = {pool.submit(sha256_file, it.pth): it for it in same_size_items}
            for fut in as_completed(futs):
                it = futs[fut]
                try:
                    it.sha = fut.result()
                except Exception:
                    it.sha = None
                pb_h.step(1)
        pb_h.done()

        for it in same_size_items:
            if not it.sha:
                continue
            if it.sha in seen_hashes:
                it.is_dup = True
            else:
                seen_hashes[it.sha] = it

    msg("Step 1: Flattening into album folders & handling duplicates", t="s")
    nested_to_move = [it for it in items if nkey(os.path.dirname(it.pth)) != nkey(qd)]
    if nested_to_move:
        pb_f = Prog("Flattening nested media", len(nested_to_move))
        for it in nested_to_move:
            target_album = it.album or "Unsorted"
            dest_folder = os.path.join(qd, target_album)
            if it.is_dup and dmod == "2":
                dest_folder = os.path.join(dest_folder, "Duplicates")
            elif it.is_dup and dmod == "3":
                try:
                    os.remove(cpath(it.pth))
                    stats["dups_del"] += 1
                    it.pth = ""
                except Exception:
                    it.fl_ok = False
                    it.err_code = 4
                pb_f.step(1)
                continue

            dest_path = udest(dest_folder, it.name)
            if os.path.basename(dest_path) != it.name:
                stats["renamed"] += 1

            try:
                shutil.move(cpath(it.pth), cpath(dest_path))
                it.pth = dest_path
                if it.is_dup and dmod == "2":
                    stats["dups_dir"] += 1
                else:
                    stats["kept"] += 1
            except Exception:
                it.fl_ok = False
                it.err_code = 4
            pb_f.step(1)
        pb_f.done()
    else:
        stats["kept"] = len([it for it in items if not it.is_dup])
        if dmod == "2":
            stats["dups_dir"] = len([it for it in items if it.is_dup])

    for dp, _, _ in os.walk(cpath(qd), topdown=False):
        dp_clean = strip_ext_prefix(dp)
        if nkey(dp_clean) == nkey(qd):
            continue
        if any(nkey(dp_clean).startswith(nkey(s)) for s in sgs):
            continue
        try:
            if not os.listdir(dp):
                os.rmdir(dp)
                stats["pruned"] += 1
        except OSError:
            pass

    active_items = [it for it in items if it.pth and it.fl_ok]

    msg("Step 2: Resolving capture dates (GPTK CSV -> filename -> JSON -> EXIF)", t="s")
    need_json = []
    for it in active_items:
        dt = lkcsv(csv_map, it)
        if dt:
            it.dt = dt
            it.src = "csv"
            stats["from_csv"] += 1
            continue
        dt = fndate(it.name)
        if dt:
            it.dt = dt
            it.src = "fn"
            stats["from_fn"] += 1
            continue
        need_json.append(it)

    need_exif = []
    if need_json:
        pb_j = Prog("Reading JSON timestamps", len(need_json))
        for it in need_json:
            jp = jidx.fnd(it.pth, album=it.album, orig_path=it.orig_pth)
            it.sidecar_path = jp or ""
            dt = rjdate(jp) if jp else None
            if dt:
                it.dt = dt
                it.src = "json"
                stats["from_json"] += 1
            else:
                need_exif.append(it)
            pb_j.step(1)
        pb_j.done()

    if need_exif and e7:
        pb_e = Prog("Reading embedded dates", len(need_exif))
        exif_map = e7.read_dates([it.pth for it in need_exif])
        for it in need_exif:
            dt = exif_map.get(nkey(it.pth))
            if dt:
                it.dt = dt
                it.src = "exif"
                stats["from_exif"] += 1
            else:
                stats["unresolved"] += 1
                if it.err_code == 0:
                    it.err_code = 1
            pb_e.step(1)
        pb_e.done()
    else:
        for it in need_exif:
            stats["unresolved"] += 1
            if it.err_code == 0:
                it.err_code = 1

    resolved_items = [it for it in active_items if it.dt is not None]

    msg("Step 3: Stamping embedded metadata & syncing OS dates", t="s")
    if e7 and resolved_items:
        existing_dates = e7.read_dates([it.pth for it in resolved_items])
        photos_to_write = []
        videos_to_write = []
        for it in resolved_items:
            ex_dt = existing_dates.get(nkey(it.pth))
            already_matches = (ex_dt is not None and abs((ex_dt - it.dt).total_seconds()) <= 2.0)
            if already_matches:
                continue
            if it.ext in VEXT:
                if vid_meta:
                    videos_to_write.append(it)
            else:
                photos_to_write.append(it)

        if photos_to_write:
            pb_pw = Prog("Writing photo metadata", len(photos_to_write))
            failed_p = set()
            for idx_p in range(0, len(photos_to_write), 50):
                batch = photos_to_write[idx_p:idx_p + 50]
                failed_p.update(e7.write_dates(batch, is_video=False))
                pb_pw.step(len(batch))
            pb_pw.done()
            for it in photos_to_write:
                if nkey(it.pth) in failed_p:
                    it.sync_ok = False
                    if it.err_code == 0:
                        it.err_code = 5

        if videos_to_write:
            pb_vw = Prog("Writing video metadata", len(videos_to_write))
            failed_v = set()
            for idx_v in range(0, len(videos_to_write), 25):
                batch = videos_to_write[idx_v:idx_v + 25]
                failed_v.update(e7.write_dates(batch, is_video=True))
                pb_vw.step(len(batch))
            pb_vw.done()
            for it in videos_to_write:
                if nkey(it.pth) in failed_v:
                    it.sync_ok = False
                    if it.err_code == 0:
                        it.err_code = 5

    if resolved_items:
        pb_s = Prog("Syncing OS dates & JSONs", len(resolved_items))
        for it in resolved_items:
            try:
                setft(it.pth, it.dt)
                stats["synced"] += 1
                jp = jidx.fnd(it.pth, album=it.album, orig_path=it.orig_pth)
                if jp and os.path.exists(cpath(jp)):
                    try:
                        os.remove(cpath(jp))
                        stats["cleaned_jsons"] += 1
                    except OSError:
                        pass
            except Exception:
                it.sync_ok = False
                if it.err_code == 0:
                    it.err_code = 5
            pb_s.step(1)
        pb_s.done()

    if sgs:
        cleanup_stages(qd, sgs)

    by_rel = {}
    by_alb_name = defaultdict(list)
    by_name = defaultdict(list)
    for it in items:
        if it.rel_path:
            by_rel.setdefault(it.rel_path.lower(), []).append(it)
        by_alb_name[((it.album or "").lower(), it.name.lower())].append(it)
        by_name[it.name.lower()].append(it)

    for r in list_rows:
        r_rel = (r.get("rel_path") or "").replace("\\", "/").lower()
        r_alb = (r.get("album") or "").lower()
        r_name = (r.get("name") or "").lower()

        matched_it = None
        if r_rel and by_rel.get(r_rel):
            matched_it = by_rel[r_rel].pop(0)
        elif by_alb_name.get((r_alb, r_name)):
            matched_it = by_alb_name[(r_alb, r_name)].pop(0)
        elif by_name.get(r_name):
            matched_it = by_name[r_name].pop(0)

        if matched_it:
            r["staged_path"] = matched_it.pth
            if matched_it.sidecar_path:
                r["sidecar_path"] = matched_it.sidecar_path
            if matched_it.dt:
                r["target_date"] = matched_it.dt.strftime("%Y:%m:%d %H:%M:%S")
                r["current_date"] = r["target_date"]
                r["date_source"] = matched_it.src or r["date_source"]
            if matched_it.err_code != 0:
                r["status"] = f"err_{matched_it.err_code}"
                r["needs_attention"] = "yes"
            elif not matched_it.pth:
                r["status"] = "dup_removed"
                r["needs_attention"] = "no"
            elif matched_it.is_dup and dmod == "2":
                r["status"] = "dup_folder"
                r["needs_attention"] = "no"
            else:
                r["status"] = "done"
                r["needs_attention"] = "no"

    sort_attention_first(list_rows)
    write_list_csv(qd, list_rows)

    skipped_count = sum(1 for it in items if it.err_code != 0)
    stats["skipped"] = skipped_count

    if log_mode != "n" and log_path:
        wlog(qd, log_path, mode_lbl, items, stats)

    say(f"\n  {C}{B}Summary:{R}")
    pbul([
        ("Target folder", qd),
        ("ZIP archives", f"{stats['zips']:,}"),
        ("Takeout folders", f"{stats['takeouts']:,}"),
        ("Root media", f"{stats['root_media']:,}"),
        ("Nested media", f"{stats['nested_media']:,}"),
        ("JSON sidecars", f"{stats['jsons']:,}"),
        ("Flattened & kept", f"{stats['kept']:,}"),
        ("Duplicates in separate dir", f"{stats['dups_dir']:,}"),
        ("Duplicates removed", f"{stats['dups_del']:,}"),
        ("Renamed collisions", f"{stats['renamed']:,}"),
        ("Empty folders pruned", f"{stats['pruned']:,}"),
        ("From GPTK CSV", f"{stats['from_csv']:,}"),
        ("From filename", f"{stats['from_fn']:,}"),
        ("From JSON", f"{stats['from_json']:,}"),
        ("From embedded tags", f"{stats['from_exif']:,}"),
        ("Unresolved", f"{stats['unresolved']:,}"),
        ("Synced OS dates", f"{stats['synced']:,}"),
        ("Cleaned JSONs", f"{stats['cleaned_jsons']:,}"),
        ("Skipped", f"{stats['skipped']:,}"),
        ("Work list CSV", lcp),
        ("Skip log", log_path if (log_mode != "n" and log_path) else "disabled"),
    ])


def verify_csv(qd):
    """Inspect GPTK metadata.csv files in `qd` and report counts/samples."""
    say(f"\n  {C}{B}VERIFY CSV{R} {D}— checking metadata CSVs in target folder{R}")
    by_name, total_rows = ldcsv(qd)
    msg(f"Parsed {total_rows:,} dated entries across {len(by_name):,} distinct filenames")
    sample_keys = list(by_name.keys())[:10]
    for k in sample_keys:
        dt, sz, alb = by_name[k][0]
        say(f"    {D}{k} -> {dt} ({fsize(sz)}, album={alb or 'None'}){R}")


def main():
    """Interactive CLI workflow for GTMO."""
    enable_vt()
    say(f"\n  {C}{B}{APP} {VER}{R}")
    say(f"  {D}{SUB}{R}\n")

    home = os.path.expanduser("~")
    def_target = os.path.join(home, "Desktop", "Google Photos")
    def_exif = find_tool(["exiftool.exe", "exiftool"], "EXIFTOOL_PATH") or os.path.join(home, "Downloads", "exiftool")
    def_7z = (
        find_tool(["7z.exe", "7za.exe", "7z"], "SEVENZIP_PATH")
        or (r"C:\Program Files\7-Zip" if os.name == "nt" else "/usr/bin/7z")
    )

    qd = ask_path(
        "Target [$HOME\\Desktop\\Google Photos] (ensure contains takeout*.zip and metadata.csv)",
        def_target,
        must_exist=False,
        is_dir=True,
    )
    exif_exe = ask_path("ExifTool [$HOME\\Downloads\\exiftool]", def_exif, tool_type="exiftool")
    z7_exe = ask_path("7-Zip [C:\\Program Files\\7-Zip]", def_7z, tool_type="7z")

    say("\n  Mode:")
    say("    [1] Dry then live (default)")
    say("    [2] Live run only")
    say("    [3] Dry run only")
    say("    [4] Verify CSV")
    say("    [5] Generate manifest only")
    try:
        md = input("  ? [1/2/3/4/5]: ").strip() or "1"
    except KeyboardInterrupt:
        say("\nCancelled.")
        return

    if md == "4":
        verify_csv(qd)
        return
    if md == "5":
        rmanifest(qd, write_files=True, z7e=z7_exe)
        return

    def_log = os.path.join(qd, DEFAULT_LOG_NAME)
    try:
        log_raw = input(
            f"  ? Log skipped files [(Y)All [default]; (N)No; (#)Specify] "
            f"[File: {def_log.replace(home, '$HOME')}]: "
        ).strip()
    except KeyboardInterrupt:
        say("\nCancelled.")
        return

    if log_raw.lower() in ("n", "no"):
        log_mode, log_path = "n", None
    elif log_raw and log_raw.lower() not in ("y", "yes"):
        log_mode, log_path = "custom", exp_user_path(log_raw)
    else:
        log_mode, log_path = "y", def_log

    say("\n  Dups:")
    say("    [1] Keep and rename [*_1, *_2, etc] (default)")
    say("    [2] Duplicates folder in each album")
    say("    [3] Delete duplicates")
    try:
        dmod = input("  ? [1/2/3]: ").strip() or "1"
    except KeyboardInterrupt:
        say("\nCancelled.")
        return

    try:
        v_raw = input("  ? Embed video metadata (slower)? [Y/n]: ").strip().lower()
    except KeyboardInterrupt:
        say("\nCancelled.")
        return
    vid_meta = (v_raw != "n")

    e7 = ExifS(exif_exe) if exif_exe else None

    if md == "1":
        rpass(qd, e7, z7_exe, True, dmod, vid_meta, log_mode, log_path)
        rpass(qd, e7, z7_exe, False, dmod, vid_meta, log_mode, log_path)
    elif md == "2":
        rpass(qd, e7, z7_exe, False, dmod, vid_meta, log_mode, log_path)
    elif md == "3":
        rpass(qd, e7, z7_exe, True, dmod, vid_meta, log_mode, log_path)
    else:
        msg(f"Unknown mode '{md}', defaulting to Live run only.", t="w")
        rpass(qd, e7, z7_exe, False, dmod, vid_meta, log_mode, log_path)


if __name__ == "__main__":
    main()
