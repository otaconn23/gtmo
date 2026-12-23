"""Interactive command-line interface for GTMO.

The CLI is an adapter over the shared processing engine. It owns prompts and
terminal interaction; media discovery, repair, recovery and transfer stay in
the engine.
"""

from __future__ import annotations

import ctypes
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from .tools import resolve_tool_path
from .reports import AUDIT_FILE_NAME, SUMMARY_FILE_NAME

from .engine import (
    B, C, D, G, INDENT, R, RD, VER, W, Y, METADATA_CSV_NAME, DateSource, MediaType,
    AndroidTransferPlan, Config, DuplicateMode, ExifToolImpl, RunStats,
    SevenZipImpl, FlattenedAlbumIndex, adb_devices, build_manifest, discover_archives, group_takeout_archives,
    deduplicate_identical_metadata_inventories, find_adb, get_state_store,
    index_metadata_records, load_metadata_records, msg,
    normalize_android_destination, pbul, filesystem_date_alignment, _repair_preview_status,
    reconcile_albums, run_android_live, run_android_preview, run_repair_with_ui,
    run_with_ui, say, verify_adb_device,
    write_android_reports, write_manifest_files, MEDIA_EXTS,
)

APP = "GTMO — Google Takeout Media Organizer"
SUB = "Reuses verified processing results, reports concise date outcomes, and repairs only outstanding work."
APP_ROOT = Path(__file__).resolve().parents[1]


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

def _prompt_integer(
    label: str,
    default: int,
    *,
    suffix: str = "",
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
    allowed: Optional[set[int]] = None,
    invalid_message: str = "Enter a valid whole number.",
) -> int:
    """Shared validated integer input for numeric options and menu choices."""
    while True:
        try:
            raw = input(f"  {C}?{R} {label} [{default}{suffix}]: ").strip()
        except KeyboardInterrupt:
            say("\\nCancelled.")
            sys.exit(0)
        if not raw:
            return default
        if raw.isdigit():
            value = int(raw)
            within_minimum = minimum is None or value >= minimum
            within_maximum = maximum is None or value <= maximum
            within_choices = not allowed or value in allowed
            if within_minimum and within_maximum and within_choices:
                return value
        msg(invalid_message, "warning")


def prompt_positive_int(label: str, default: int) -> int:
    """Read a positive integer, accepting the displayed default on Enter."""
    return _prompt_integer(label, default, minimum=1,
                           invalid_message="Enter a positive whole number.")

def prompt_int_range(label: str, default: int, minimum: int, maximum: int) -> int:
    """Read an integer within an inclusive range; Enter accepts the default."""
    return _prompt_integer(
        label, default, suffix=f"; {minimum}-{maximum}",
        minimum=minimum, maximum=maximum,
        invalid_message=f"Enter a whole number from {minimum} to {maximum}.",
    )

def prompt_nonnegative_int(label: str, default: int) -> int:
    """Read a non-negative whole number; zero disables the wait."""
    return _prompt_integer(
        label, default, suffix=" seconds; 0 = no wait", minimum=0,
        invalid_message="Enter zero or a positive whole number of seconds.",
    )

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

def find_exiftool() -> Optional[Path]:
    return resolve_tool_path(
        ["exiftool.exe", "exiftool"], "EXIFTOOL_PATH",
        Path.home() / "Downloads" / "exiftool"
    )

def find_7zip() -> Optional[Path]:
    return resolve_tool_path(
        ["7z.exe", "7za.exe", "7z"], "SEVENZIP_PATH",
        Path(r"C:\Program Files\7-Zip") if os.name == "nt" else Path("/usr/bin/7z"),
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
        found = resolve_tool_path(["exiftool.exe", "exiftool"], "EXIFTOOL_PATH", None)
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
        found = resolve_tool_path(["7z.exe", "7za.exe", "7z"], "SEVENZIP_PATH", None)
        if found:
            return found
        msg("7-Zip not found; using the built-in Python ZIP reader.", "warning")
        return None
    return chosen

def prompt_int(label: str, default: int, choices: str) -> int:
    """Read a validated menu choice; Enter accepts the displayed default."""
    allowed = {int(value.strip()) for value in choices.split("/") if value.strip().isdigit()}
    return _prompt_integer(
        label, default, allowed=allowed, minimum=0 if not allowed else None,
        invalid_message=f"Choose one of: {choices}",
    )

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


def print_repair_summary(config: Config, plan: RepairPlan, mode: str,
                         metadata_written: int = 0, metadata_unchanged: int = 0,
                         synced: int = 0, json_moved: int = 0) -> None:
    unresolved = sum(1 for item in plan.items if not item.capture_dt)
    source_counts = [
        ("Dates from reference CSV", sum(1 for i in plan.items if i.date_source == DateSource.CSV)),
        ("Dates found in filenames", sum(1 for i in plan.items if i.date_source == DateSource.FILENAME)),
        ("Dates found in JSON sidecars", sum(1 for i in plan.items if i.date_source == DateSource.JSON)),
        ("Dates found in embedded metadata", sum(1 for i in plan.items if i.date_source == DateSource.EXIF)),
    ]
    say(f"\n{INDENT}{C}{B}Date repair summary ({mode}):{R}")
    rows = [
        ("Media files scanned", f"{len(plan.items):,}"),
        ("Photo files", f"{sum(1 for i in plan.items if i.media_type == MediaType.PHOTO):,}"),
        ("Video files", f"{sum(1 for i in plan.items if i.media_type == MediaType.VIDEO):,}"),
        *[(label, f"{count:,}") for label, count in source_counts],
        ("Files still without a date", f"{unresolved:,}"),
    ]
    if plan.metadata_records or plan.metadata_files:
        rows.extend([
            ("CSV matches with secondary-field warnings", f"{sum(1 for i in plan.items if i.csv_warning):,}"),
            ("Ambiguous CSV filename matches", f"{sum(1 for i in plan.items if i.csv_match == 'ambiguous'):,}"),
        ])
    pbul(rows)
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


def main() -> None:
    """Interactive GTMO workflows, including verified ADB-only Android transfer."""
    enable_vt()
    say(f"\n  {C}{B}{APP} {VER}{R}")
    say(f"  {D}{SUB}{R}\n")

    target_dir = prompt_target(APP_ROOT)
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



