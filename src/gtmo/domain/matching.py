"""Canonical Google Photos metadata-to-media matching rules."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Optional

from .models import MediaItem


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
