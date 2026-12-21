"""Pure capture-date parsing rules shared by CLI and desktop workflows."""

from __future__ import annotations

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
