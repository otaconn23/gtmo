"""Filename conventions for locating Google Photos JSON sidecars."""

from __future__ import annotations

import re
from pathlib import Path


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
