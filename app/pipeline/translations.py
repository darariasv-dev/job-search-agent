"""Approved bullet translations (2026-09-14). A FACT stays the truth, verbatim, forever; a
TRANSLATION is that fact's bullet wording, rewritten per the cheat sheet -- toward one posting
(`for_link`) or as the default for every posting (`for_link` None). The draft stage uses an
approved translation in place of the fact statement; the fabrication lint still grounds the
translation in the fact (every number and capitalized token must trace), so a translation can
change wording, never claims. Suggestions (from app.pipeline.translate or the user) are
stored unapproved until `approve` -- nothing reaches a draft without approval.

JSON file under data/ (gitignored): a list of {fact_id, text, for_link, approved, source,
created_at, approved_at}."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

STORE_PATH = Path("data/pipeline/bullet_translations.json")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load(path: Optional[Path] = None) -> list:
    target = path or STORE_PATH
    if not target.exists():
        return []
    try:
        data = json.loads(target.read_text())
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def save(records: list, path: Optional[Path] = None) -> None:
    target = path or STORE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(records, indent=2))


def get_for(fact_id: str, link: Optional[str] = None, path: Optional[Path] = None) -> Optional[str]:
    """The approved translation to use: posting-specific first, then the default. None means
    'use the fact statement verbatim'."""
    records = [r for r in load(path) if r.get("fact_id") == fact_id and r.get("approved") and not r.get("omit")]
    for r in reversed(records):
        if link and r.get("for_link") == link:
            return r["text"]
    for r in reversed(records):
        if not r.get("for_link"):
            return r["text"]
    return None


def is_omitted(fact_id: str, link: Optional[str], path: Optional[Path] = None) -> bool:
    """The user's per-posting decision (2026-10-30) to leave a fact out of that posting's
    resume -- e.g. a bullet with no real number to give. Posting-specific only; never a default."""
    return bool(link) and any(r.get("fact_id") == fact_id and r.get("for_link") == link and r.get("omit")
                              and r.get("approved") for r in load(path))


def omit(fact_id: str, link: str, path: Optional[Path] = None) -> dict:
    records = load(path)
    entry = {"fact_id": fact_id, "text": "", "for_link": link, "approved": True, "omit": True, "source": "user",
             "created_at": _now(), "approved_at": _now()}
    records.append(entry)
    save(records, path)
    return entry


def add(fact_id: str, text: str, link: Optional[str] = None, source: str = "model", approved: bool = False,
        path: Optional[Path] = None) -> dict:
    records = load(path)
    # One suggestion per (fact, link): a newer one replaces an older unapproved one.
    records = [r for r in records if not (r.get("fact_id") == fact_id and r.get("for_link") == link and not r.get("approved"))]
    entry = {"fact_id": fact_id, "text": text.strip(), "for_link": link, "approved": bool(approved), "source": source,
             "created_at": _now(), "approved_at": _now() if approved else None}
    records.append(entry)
    save(records, path)
    return entry


def pending(link: Optional[str] = None, path: Optional[Path] = None) -> list:
    return [r for r in load(path) if not r.get("approved") and (link is None or r.get("for_link") == link)]


def approve(link: Optional[str] = None, fact_ids: Optional[list] = None, path: Optional[Path] = None) -> list:
    """Approve pending suggestions for a posting (or every posting when link is None),
    optionally only the given fact ids. Returns the approved entries."""
    records = load(path)
    out = []
    for r in records:
        if r.get("approved") or (link is not None and r.get("for_link") != link) or (fact_ids and r.get("fact_id") not in fact_ids):
            continue
        r["approved"], r["approved_at"] = True, _now()
        out.append(r)
    save(records, path)
    return out
