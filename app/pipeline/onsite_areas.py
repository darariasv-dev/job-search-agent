"""The user's standing on-site agreement by area. The areas below are examples. It is a personal
preference, so it lives in the gitignored data/pipeline/onsite_areas.json -- never in git.
sourcing.deterministic_filter treats an on-site posting whose location names one of these
areas exactly like a per-role `jobs override --kind onsite`; anywhere else still needs the
per-role agreement. A location that names no recognizable place never matches.

File shape: {"areas": ["raleigh", "charlotte", "washington_dc", "new_jersey", "new_york_city"],
             "decided_by": "user", "at": "..."}"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

PATH = Path("data/pipeline/onsite_areas.json")

# Per-area location patterns -- names a place in that area; deliberately conservative.
AREA_PATTERNS = {
    "raleigh": re.compile(r"raleigh|chapel hill|durham|cary|apex, nc|morrisville|knightdale|"
                               r"garner|clayton|wake forest|hillsborough|zebulon|wendell, nc|holly springs", re.I),
    "charlotte": re.compile(r"charlotte|concord, nc|matthews|gastonia, nc|huntersville|york, sc|lancaster, sc", re.I),
    "washington_dc": re.compile(r"washington,? d\.?c\.?|washington dc|\bdc\b|arlington, va|alexandria, va|mclean|tysons|"
                                r"reston|herndon|bethesda|rockville|silver spring|fairfax|chantilly|northern virginia", re.I),
    "new_jersey": re.compile(r"new jersey|, nj\b|\bnj\b|jersey city|hoboken|newark, nj|princeton|livingston|"
                             r"morristown|parsippany|berkeley heights|iselin|edison, nj|camden|cherry hill", re.I),
    "maryland": re.compile(r"maryland|, md\b|baltimore|towson|columbia, md|annapolis|gaithersburg|"
                           r"germantown, md|frederick, md|hunt valley|owings mills|linthicum|fort meade", re.I),
    "massachusetts": re.compile(r"massachusetts|, ma\b|boston|cambridge, ma|somerville|waltham|burlington, ma|"
                                r"worcester|lexington, ma|newton, ma|quincy, ma|woburn|framingham|needham|bedford, ma", re.I),
    "new_york_city": re.compile(r"new york,? ny|new york city|\bnyc\b|manhattan|brooklyn|new york$|^new york\b|\bny\s*-\s*new york\b", re.I),
}


def load(path: Optional[Path] = None) -> list[str]:
    p = path or PATH
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text())
    except json.JSONDecodeError:
        return []
    return [a for a in (data.get("areas") or []) if a in AREA_PATTERNS]


def save(areas: list[str], path: Optional[Path] = None) -> dict:
    unknown = [a for a in areas if a not in AREA_PATTERNS]
    if unknown:
        raise ValueError(f"unknown area(s): {unknown}; known: {sorted(AREA_PATTERNS)}")
    data = {"areas": list(areas), "decided_by": "user", "at": datetime.now(timezone.utc).isoformat()}
    p = path or PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2) + "\n")
    return data


def agreed_area_for(location: Optional[str], path: Optional[Path] = None) -> Optional[str]:
    """The agreed area this location names, or None."""
    text = (location or "").strip()
    if not text:
        return None
    for area in load(path):
        if AREA_PATTERNS[area].search(text):
            return area
    return None
