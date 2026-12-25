"""Google Takeout archive inventory, manifest caching and resumable extraction."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import zipfile
import zlib
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Optional

from .data import (
    Config, ManifestEntry, ManifestSummary, MEDIA_EXTS, METADATA_CSV_NAME,
    _candidate_sidecar_names,
)
from .store import StateStore
from .tools import SevenZip


MANIFEST_CACHE_SCHEMA = 1
CHECKPOINT_SCHEMA = 1
TAKEOUT_PART_RE = re.compile(r"^(?P<group>.+)-(?P<part>\d{3,})$", re.IGNORECASE)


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

def _member_album_name(rel: Path) -> str:
    """Return the original album spelling for the flattened output folder."""
    return _album_from_directory_components(list(rel.parts[:-1])) or "Unsorted"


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
                        album_name = _member_album_name(rel)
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
                    album_name = _member_album_name(rel)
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
            album_missing = _member_album_name(rel_missing)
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


def discover_archives(target_dir: Path) -> list[Path]:
    """Find Takeout ZIP parts. Numbered volumes are grouped for inventory/progress, not concatenated."""
    return sorted(
        (p for p in target_dir.iterdir() if p.is_file() and p.suffix.lower() == ".zip"),
        key=lambda p: p.name.lower(),
    )


from .engine import (
    APP, VER, Progress, detect_album, get_state_store,
    _album_from_directory_components, msg, safe_member_path, walk,
)
