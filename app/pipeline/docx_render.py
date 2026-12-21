"""Release 2 (DECIDE), S2.4: render a DraftPackage into a .docx in the layout of the user's own
profile/resume_base.docx. Rules (user-set): experience bullets may be REORDERED or OMITTED,
never rewritten without a fact ID; titles, employers and dates are never touched; the
summary paragraph may be re-emphasized only with approved-fact statements. The rendered text
is what gets linted (fabrication + denylist) by the caller, not this module's opinion of it.

How the base document is read: section headings are the resume's own all-caps lines
(SUMMARY, PROFESSIONAL EXPERIENCE, SELECTED PROJECTS, EDUCATION & CERTIFICATIONS); a role
line is a paragraph inside PROFESSIONAL EXPERIENCE that carries a year range; bullets are the
paragraphs between a role line and the next role/heading. Bullets under a role are replaced
by the draft's bullets whose fact carries that same employer AND role (matched
case-insensitively); a draft bullet whose fact has no role is appended to the summary as a
sentence. If the base document's structure isn't recognized, a minimal document is written
from scratch and the result says so (`layout_preserved: False`) -- never a silent guess.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from docx import Document

DRAFTS_DIR = Path("data/pipeline/drafts")
BASE_RESUME_PATH = Path("profile/resume_base.docx")
SECTION_HEADINGS = ("SUMMARY", "PROFILE", "CORE SKILLS", "CORE CAPABILITIES", "PROFESSIONAL EXPERIENCE", "SELECTED PROJECTS",
                    "SELECTED AI & AUTOMATION PROJECTS", "EDUCATION & CERTIFICATIONS", "EDUCATION & TRAINING")
# The summary paragraph sits under whichever of these the base resume uses.
SUMMARY_HEADINGS = ("SUMMARY", "PROFILE")
_YEAR_RANGE_RE = re.compile(r"(19|20)\d{2}\s*[–—-]\s*((19|20)\d{2}|present)", re.IGNORECASE)
_BULLET_PREFIX_RE = re.compile(r"^\s*[•\-•▪◦]\s*")


@dataclass
class RenderResult:
    path: Path
    layout_preserved: bool
    bullets_placed: int
    bullets_appended_to_summary: int
    roles_seen: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _is_heading(text: str) -> bool:
    t = text.strip().upper()
    return any(t.startswith(h) for h in SECTION_HEADINGS)


def _is_role_line(text: str) -> bool:
    return bool(_YEAR_RANGE_RE.search(text)) and not _is_heading(text)


def _role_key(text: str) -> str:
    """'Solutions Engineer2020 – 2022' -> 'solutions engineer'."""
    return re.sub(r"\s+", " ", _YEAR_RANGE_RE.split(text)[0]).strip().lower()


def _set_paragraph_text(paragraph, text: str) -> None:
    """Replace a paragraph's text while keeping its style and first run's formatting."""
    if paragraph.runs:
        first = paragraph.runs[0]
        first.text = text
        for run in paragraph.runs[1:]:
            run.text = ""
    else:
        paragraph.add_run(text)


def _delete_paragraph(paragraph) -> None:
    element = paragraph._element
    element.getparent().remove(element)


def _bullet_text_of(paragraph) -> str:
    return _BULLET_PREFIX_RE.sub("", paragraph.text).strip()


def _group_bullets(bullets_by_fact: list[dict], facts_by_id: dict) -> tuple[dict[str, list[str]], list[str]]:
    """{role_key: [bullet texts in draft order]} for facts with a role; role-less bullets separately."""
    by_role: dict[str, list[str]] = {}
    roleless: list[str] = []
    for b in bullets_by_fact:
        fact = facts_by_id.get(b["fact_id"]) or {}
        role = (fact.get("role") or "").strip().lower()
        if role:
            by_role.setdefault(role, []).append(b["bullet"])
        else:
            roleless.append(b["bullet"])
    return by_role, roleless


def render_draft_docx(
    base_path: Path,
    bullet_provenance: list[dict],
    facts_by_id: dict,
    employer: str,
    title: str,
    out_dir: Path = DRAFTS_DIR,
    now: Optional[datetime] = None,
) -> RenderResult:
    """`bullet_provenance` items are {"bullet": text, "fact_id": "EXP-nnn"} in the draft's
    order (DraftPackage.bullet_provenance as dicts). Returns where the file was written and
    what was done to the layout."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d_%H%M")
    safe = re.sub(r"[^A-Za-z0-9]+", "_", f"{employer}_{title}").strip("_")[:80]
    out_path = out_dir / f"{safe}_{stamp}.docx"
    by_role, roleless = _group_bullets(bullet_provenance, facts_by_id)
    notes: list[str] = []

    if not base_path.exists():
        return _render_minimal(out_path, bullet_provenance, employer, title, notes + ["base resume not found; wrote a minimal document"])

    doc = Document(str(base_path))
    paragraphs = list(doc.paragraphs)
    roles_seen: list[str] = []
    placed = 0
    in_experience = False
    summary_paragraph = None
    i = 0
    # First pass: locate the summary paragraph (first non-empty paragraph after SUMMARY).
    for idx, p in enumerate(paragraphs):
        if p.text.strip().upper().startswith(SUMMARY_HEADINGS):
            for q in paragraphs[idx + 1:]:
                if q.text.strip():
                    summary_paragraph = q
                    break
            break

    while i < len(paragraphs):
        p = paragraphs[i]
        text = p.text.strip()
        if _is_heading(text):
            in_experience = text.upper().startswith("PROFESSIONAL EXPERIENCE")
            i += 1
            continue
        if in_experience and _is_role_line(text):
            role_key = _role_key(text)
            roles_seen.append(role_key)
            # collect this role's bullet paragraphs
            j = i + 1
            bullet_paras = []
            while j < len(paragraphs):
                q = paragraphs[j]
                qt = q.text.strip()
                if not qt:
                    j += 1
                    continue
                is_bullet = bool(_BULLET_PREFIX_RE.match(q.text)) or "List" in (q.style.name if q.style is not None else "")
                if not is_bullet:
                    break  # the next employer line, role line, or heading ends this role's bullets
                bullet_paras.append(q)
                j += 1
            wanted = by_role.get(role_key)
            if wanted is not None and bullet_paras:
                template_prefix = _BULLET_PREFIX_RE.match(bullet_paras[0].text)
                prefix = template_prefix.group(0) if template_prefix else ""
                for k, para in enumerate(bullet_paras):
                    if k < len(wanted):
                        _set_paragraph_text(para, f"{prefix}{wanted[k]}")
                        placed += 1
                    else:
                        _delete_paragraph(para)  # omitted, never rewritten
                if len(wanted) > len(bullet_paras):
                    notes.append(f"{len(wanted) - len(bullet_paras)} draft bullet(s) for role '{role_key}' had no slot in the base layout and were not placed")
            i = j
            continue
        i += 1

    appended = 0
    if roleless and summary_paragraph is not None:
        extra = " ".join(s if s.endswith(".") else s + "." for s in roleless)
        _set_paragraph_text(summary_paragraph, f"{summary_paragraph.text.strip()} {extra}".strip())
        appended = len(roleless)
    elif roleless:
        notes.append(f"{len(roleless)} role-less bullet(s) not placed: no SUMMARY paragraph found")

    if not roles_seen:
        notes.append("no PROFESSIONAL EXPERIENCE role lines recognized; layout kept but no bullets replaced")
    doc.core_properties.title = f"{employer} — {title}"
    doc.save(str(out_path))
    return RenderResult(path=out_path, layout_preserved=bool(roles_seen), bullets_placed=placed,
                        bullets_appended_to_summary=appended, roles_seen=roles_seen, notes=notes)


def _render_minimal(out_path: Path, bullet_provenance: list[dict], employer: str, title: str, notes: list[str]) -> RenderResult:
    doc = Document()
    doc.add_heading(f"Candidate profile for {title} @ {employer}", level=1)
    for b in bullet_provenance:
        doc.add_paragraph(b["bullet"], style="List Bullet")
    doc.save(str(out_path))
    return RenderResult(path=out_path, layout_preserved=False, bullets_placed=len(bullet_provenance),
                        bullets_appended_to_summary=0, roles_seen=[], notes=notes)


def rendered_text(path: Path) -> str:
    """Plain text of a rendered .docx, for the lint pass."""
    return "\n".join(p.text for p in Document(str(path)).paragraphs)


@dataclass
class InPlaceEditResult:
    summary_replaced: bool
    bullets_replaced: int
    notes: list[str] = field(default_factory=list)


def apply_edits_in_place(path: Path, summary_text: Optional[str] = None, bullet_replacements: Optional[dict] = None) -> InPlaceEditResult:
    """Rewrite the
    SUMMARY paragraph (the first non-empty paragraph after the SUMMARY heading) and/or replace
    specific bullet paragraphs -- `bullet_replacements` maps the EXACT current bullet text (as
    rendered, without its bullet marker) to its new text -- keeping each paragraph's style,
    runs' formatting and bullet prefix, exactly as render_draft_docx does. Saves in place. The
    caller lints/denylist-scans the result; this function only edits."""
    doc = Document(str(path))
    paragraphs = list(doc.paragraphs)
    notes: list[str] = []
    summary_replaced = False
    if summary_text is not None:
        for idx, p in enumerate(paragraphs):
            if p.text.strip().upper().startswith(SUMMARY_HEADINGS):
                for q in paragraphs[idx + 1:]:
                    if q.text.strip():
                        _set_paragraph_text(q, summary_text.strip())
                        summary_replaced = True
                        break
                break
        if not summary_replaced:
            notes.append("no SUMMARY paragraph found; summary not written")
    replaced = 0
    wanted = dict(bullet_replacements or {})
    for p in paragraphs:
        current = _bullet_text_of(p)
        if current in wanted:
            prefix_match = _BULLET_PREFIX_RE.match(p.text)
            prefix = prefix_match.group(0) if prefix_match else ""
            _set_paragraph_text(p, f"{prefix}{wanted.pop(current)}")
            replaced += 1
    for missing in wanted:
        notes.append(f"bullet not found in document: {missing[:80]!r}")
    doc.save(str(path))
    return InPlaceEditResult(summary_replaced=summary_replaced, bullets_replaced=replaced, notes=notes)
