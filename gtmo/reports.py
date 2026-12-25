"""Report generation and inventory accounting for GTMO workflows."""

from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from .data import _album_key, _filename_aliases, _item_csv_identity, metadata_unique_count

AUDIT_FILE_NAME = "audit.csv"
SUMMARY_FILE_NAME = "summary.txt"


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

    has_takeout_reference = "FULL PROCESSING" in label.upper()
    audit_path = write_unified_audit(config, records, items, label, accounts=accounts)
    successful_pct = stats.dated_output / stats.output_media * 100 if stats.output_media else 0.0
    is_preview = "PREVIEW" in label.upper()
    summary_path = config.report_dir / SUMMARY_FILE_NAME
    if has_takeout_reference:
        inventory_pct = stats.csv_matched / stats.csv_inventory_expected * 100 if stats.csv_inventory_expected else 0.0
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
    else:
        photo_count = sum(item.media_type == MediaType.PHOTO for item in output_items)
        video_count = sum(item.media_type == MediaType.VIDEO for item in output_items)
        lines = [
            f"{APP} {VER} — {label}",
            f"Completed: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"Target: {config.target_dir}", "",
            "MEDIA FOLDER INVENTORY",
            f"Media files scanned: {stats.output_media:,}",
            f"Photo files: {photo_count:,}",
            f"Video files: {video_count:,}",
            f"Reference metadata.csv rows read: {stats.metadata_rows:,}",
            f"JSON sidecars inventoried: {stats.jsons:,}",
            f"JSON sidecars associated with media: {stats.json_associated:,}",
            f"JSON sidecars archived in json/: {stats.json_archived_total:,}",
            f"JSON sidecars not associated with discovered media: {stats.json_unassociated:,}",
            "Reference CSV data is optional. Dates can also come from filenames, JSON sidecars and embedded metadata.",
            "",
        ]
    if is_preview:
        if has_takeout_reference:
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
            source_counts = Counter(str(item.date_source or "unknown") for item in output_items if item.capture_dt)
            lines.extend([
                "DATE RESOLUTION PREVIEW — NOT YET APPLIED",
                f"Files with a capture date resolved: {sum(source_counts.values()):,}",
                f"Files still without a capture date: {sum(1 for item in output_items if not item.capture_dt):,}",
                "Resolved date sources: " + " | ".join(
                    f"{name}: {source_counts.get(key, 0):,}"
                    for name, key in (("reference CSV", "csv"), ("filename", "fn"), ("JSON sidecar", "json"), ("embedded metadata", "exif"))
                ),
                "",
                "No embedded metadata or filesystem timestamps were changed during this preview.",
            ])
    else:
        if has_takeout_reference:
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
        else:
            source_line = " | ".join(f"{name}: {stats.successful_changed_by_source.get(key, 0):,}"
                                     for name, key in (("reference CSV", "csv"), ("filename", "fn"),
                                                       ("JSON sidecar", "json"), ("embedded metadata", "exif")))
            lines.extend([
                "DATE PROCESSING RESULTS",
                f"Dates corrected and verified: {stats.successful_changed:,}",
                f"Already correct and verified: {stats.already_correct:,}",
                f"Unresolved / not successfully applied: {stats.skipped_unresolved:,}",
                f"Failed date operations: {stats.processing_failed:,}",
                f"Files with successful date processing: {stats.dated_output:,} / {stats.output_media:,} ({successful_pct:.2f}%)",
                f"Date sources for successful changes: {source_line}",
            ])
    lines.extend(["", f"Detailed row-level audit: {audit_path}"])
    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    say(f"{INDENT}{G}Summary written: {summary_path}{R}")
    return audit_path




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
            alb_key = _album_key(e.album or "")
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
        alb_key = _album_key(album or "")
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


from .engine import (
    APP, B, C, G, R, Y, INDENT, VER,
    AndroidTransferPlan, AndroidTransferRecord, Config, MediaItem, MediaType,
    MetadataAccount, MetadataRecord, Progress, RunStats, SevenZip,
    build_manifest, deduplicate_identical_metadata_inventories,
    index_metadata_records, load_metadata_records, msg, pbul,
    write_manifest_files, MEDIA_EXTS, say, serialize_embedded_date_fields,
)
