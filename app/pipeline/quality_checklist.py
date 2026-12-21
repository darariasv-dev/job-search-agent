"""Draft-stage resume quality checklist (user spec 2026-09-13). Runs after the .docx is
rendered and before the package is shown. Every check is deterministic code -- zero model
calls -- and stays inside the provenance rules: nothing here adds a claim or rewrites a
bullet; it verifies, reorders (the one allowed adjustment, done in stages.draft), and FLAGS.
Anything that needs a content change is the user's edit, exactly as the SUMMARY is.

Sections of the returned dict (see `run_checklist`):
  ats              -- pass/fail per structural rule on the rendered .docx
  keyword_alignment-- per requirement, whether its key terms appear in the resume text;
                      musts with zero presence are flagged (never auto-inserted);
                      bullet_ordering confirms must-supporting bullets come first
  company_signal   -- curated tone/domain terms found in the posting text and whether the
                      current bullet selection / approved facts reflect them (report only)
  bullet_craft     -- opener verb, numbers retained from the source fact, length
  summary          -- counts for the one-line report
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9+#./-]*")
_NUMBER_RE = re.compile(r"\d+\+|\d[\d,.]*%?")  # "40+" before the plain form, or the '+' is dropped
_YEAR_RANGE_RE = re.compile(r"(19|20)\d{2}\s*[–—-]\s*((19|20)\d{2}|present)", re.IGNORECASE)
_PDF_PREFERRED_RE = re.compile(r"\bpdf\b[^.\n]{0,40}\b(preferred|required|only)\b|\b(preferred|required|only)\b[^.\n]{0,40}\bpdf\b", re.IGNORECASE)

STOPWORDS = frozenset("""a an the of in and or to with for on at into during by from as is are be been have has
having ability able experience experienced strong proven track record skills skill years year working work knowledge
familiarity familiar understanding excellent exceptional demonstrated background role roles environment environments
including include across within etc plus who that this these those such using use used""".split())

WEAK_OPENERS = ("responsible for", "worked on", "helped", "assisted", "involved in", "duties included", "tasked with", "participated in")
ACTION_VERBS = frozenset("""led built owned drove reduced shipped designed architected launched delivered created developed
implemented managed defined scaled improved increased grew cut automated migrated established negotiated partnered
coached mentored analyzed prioritized executed orchestrated deployed integrated rebuilt refactored optimized
streamlined standardized secured governed authored presented pitched closed sold advised consulted trained
translated aligned facilitated ran spearheaded piloted productized instrumented measured validated tested
researched mapped modeled forecast forecasted sourced hired accelerated unblocked won saved generated""".split())

COMPANY_SIGNAL_TERMS = (
    "fast-paced", "startup", "start-up", "high-growth", "scale", "enterprise", "regulated", "compliance", "governance",
    "security", "rbac", "privacy", "customer-first", "customer-obsessed", "customer-facing", "mission-driven",
    "remote-first", "ownership", "collaborative", "data-driven", "healthcare", "financial services", "fintech",
    "payments", "saas", "agentic", "ai-native", "llm", "automation", "consultative", "stakeholder", "executive",
    "cross-functional", "ambiguity", "bias for action", "first-principles", "contact center", "crm",
)

MAX_BULLET_CHARS = 220  # ~2 lines at standard margins, 11pt


def _tokens(text: str) -> list[str]:
    return [t for t in _WORD_RE.findall((text or "").lower()) if t not in STOPWORDS and len(t) >= 3]


def key_terms(requirement_text: str) -> list[str]:
    seen: list[str] = []
    for t in _tokens(requirement_text):
        if t not in seen:
            seen.append(t)
    return seen


def _present(term: str, haystack_lower: str) -> bool:
    stem = term[:-1] if term.endswith("s") and len(term) > 4 else term
    return re.search(r"\b" + re.escape(stem), haystack_lower) is not None


# --- 1. ATS formatting ----------------------------------------------------------------------

def _headings(doc) -> list[str]:
    out = []
    for p in doc.paragraphs:
        t = p.text.strip()
        letters = re.sub(r"[^A-Za-z]", "", t)
        if 3 <= len(letters) <= 40 and t == t.upper() and not any(ch.isdigit() for ch in t):
            out.append(t)
    return out


def _fonts(doc) -> set:
    names = set()
    for p in doc.paragraphs:
        if p.style is not None and p.style.font is not None and p.style.font.name:
            names.add(p.style.font.name)
        for r in p.runs:
            if r.font is not None and r.font.name:
                names.add(r.font.name)
    return names


def _header_footer_text(doc) -> str:
    parts = []
    for s in doc.sections:
        for part in (s.header, s.footer):
            try:
                parts.extend(p.text for p in part.paragraphs)
            except Exception:  # a section without that part
                continue
    return " ".join(x.strip() for x in parts if x and x.strip())


def ats_checks(docx_path: Optional[Path], base_path: Optional[Path], description_text: str) -> list[dict]:
    items: list[dict] = []

    def add(rule: str, passed: Optional[bool], detail: str) -> None:
        items.append({"rule": rule, "passed": passed, "detail": detail})

    if docx_path is None or not Path(docx_path).exists():
        add("rendered .docx present", False, "no rendered file to check (render skipped or blocked)")
        return items
    from docx import Document

    doc = Document(str(docx_path))
    body_xml = doc.element.body.xml
    add("file format is .docx", Path(docx_path).suffix.lower() == ".docx", Path(docx_path).suffix)
    add("no tables holding content", len(doc.tables) == 0, f"{len(doc.tables)} table(s)")
    textboxes = body_xml.count("txbxContent")
    add("no text boxes", textboxes == 0, f"{textboxes} text box container(s)")
    images = len(doc.inline_shapes) + body_xml.count("<w:pict") + body_xml.count("<w:drawing")
    add("no images/drawings in the body", images == 0, f"{images} drawing/image element(s)")
    hf = _header_footer_text(doc)
    add("headers/footers carry no content", not hf, "empty" if not hf else f"header/footer text present ({len(hf)} chars)")

    draft_headings = _headings(doc)
    if base_path is not None and Path(base_path).exists():
        base_headings = set(_headings(Document(str(base_path))))
        new = [h for h in draft_headings if h not in base_headings]
        add("section headers match the base resume", not new, "same headers as the base" if not new else f"new header(s): {new}")
        base_fonts = _fonts(Document(str(base_path)))
        draft_fonts = _fonts(doc)
        extra = sorted(draft_fonts - base_fonts)
        add("fonts inherited from the base (no substitution)", not extra, "same fonts" if not extra else f"fonts not in base: {extra}")
        base_dates = [m.group(0) for m in _YEAR_RANGE_RE.finditer("\n".join(p.text for p in Document(str(base_path)).paragraphs))]
        draft_dates = [m.group(0) for m in _YEAR_RANGE_RE.finditer("\n".join(p.text for p in doc.paragraphs))]
        add("dates unchanged and parseable", base_dates == draft_dates,
            f"{len(draft_dates)} date range(s), identical to base" if base_dates == draft_dates else f"base {base_dates} vs draft {draft_dates}")
    else:
        add("section headers match the base resume", None, "base resume not available for comparison")
    pdf = _PDF_PREFERRED_RE.search(description_text or "")
    add("posting does not ask for PDF", pdf is None, "no PDF preference in the posting" if pdf is None else f"posting says: {pdf.group(0)!r} -- consider exporting a PDF as well")
    return items


# --- 2. Requirement-keyword alignment --------------------------------------------------------

def keyword_alignment(requirements: list[dict], bullet_provenance: list[dict], resume_text: str) -> dict:
    hay = (resume_text or "").lower()
    rows = []
    musts_without = []
    for r in requirements or []:
        terms = key_terms(r.get("text", ""))
        matched = [t for t in terms if _present(t, hay)]
        share = (len(matched) / len(terms)) if terms else None
        # Present = at least half of the requirement's key terms, or at least two specific
        # terms, appear in the resume text (stemmed, word-anchored). One generic shared word
        # is never enough; two specific ones ("agent", "workflow") are real evidence.
        present = bool(matched) and ((share or 0) >= 0.5 or len(matched) >= 2)
        rows.append({"kind": r.get("kind"), "state": r.get("state"), "requirement": r.get("text"),
                     "present": present, "matched": matched, "missing": [t for t in terms if t not in matched]})
        # "Zero keyword presence" means below the presence threshold -- a single generic
        # word ("platform") in common must not hide a must whose specific terms are absent.
        if r.get("kind") == "must" and not present:
            musts_without.append(r.get("text"))

    must_facts = {fid for r in requirements or [] if r.get("kind") == "must" and r.get("state") == "supported" for fid in (r.get("fact_ids") or [])}
    pref_facts = {fid for r in requirements or [] if r.get("kind") == "preferred" and r.get("state") == "supported" for fid in (r.get("fact_ids") or [])}
    ranks = [bullet_rank(b.get("fact_id"), must_facts, pref_facts) for b in bullet_provenance or []]
    ordered = all(ranks[i] <= ranks[i + 1] for i in range(len(ranks) - 1))
    return {
        "requirements": rows,
        "musts_without_keywords": musts_without,
        "bullet_ordering": {"passed": ordered, "ranks": ranks,
                            "detail": "must-supporting bullets come first" if ordered else "a bullet supporting only preferred/none precedes a must-supporting bullet"},
    }


def bullet_rank(fact_id: Optional[str], must_facts: set, pref_facts: set) -> int:
    """0 = supports a must on this posting, 1 = supports only a preferred, 2 = neither."""
    if fact_id in must_facts:
        return 0
    if fact_id in pref_facts:
        return 1
    return 2


def order_bullets_must_first(bullets: list, requirements: list) -> list:
    """Stable sort of already-selected bullets by `bullet_rank` -- reordering only, the one
    tailoring adjustment the spec allows. `bullets` items expose `.fact_ids`; `requirements`
    expose `.kind`, `.state`, `.fact_ids` (records.RequirementAssessment)."""
    must_facts = {fid for r in requirements if r.kind == "must" and r.state == "supported" for fid in r.fact_ids}
    pref_facts = {fid for r in requirements if r.kind == "preferred" and r.state == "supported" for fid in r.fact_ids}
    return sorted(bullets, key=lambda b: bullet_rank(b.fact_ids[0] if b.fact_ids else None, must_facts, pref_facts))


# --- 3. Company-specific signal --------------------------------------------------------------

def company_signal(description_text: str, resume_text: str, facts_by_id: dict) -> dict:
    jd = (description_text or "").lower()
    resume = (resume_text or "").lower()
    facts_text = " ".join((f.get("statement") or "") for f in (facts_by_id or {}).values()).lower()
    found = []
    for term in COMPANY_SIGNAL_TERMS:
        if re.search(r"\b" + re.escape(term.replace("-", " ")).replace(r"\ ", r"[\s-]"), jd):
            in_resume = re.search(r"\b" + re.escape(term.replace("-", " ")).replace(r"\ ", r"[\s-]"), resume) is not None
            in_facts = re.search(r"\b" + re.escape(term.replace("-", " ")).replace(r"\ ", r"[\s-]"), facts_text) is not None
            status = "reflected in draft" if in_resume else ("in approved facts but not in this draft" if in_facts else "not in approved facts -- no action")
            found.append({"term": term, "in_draft": in_resume, "in_facts": in_facts, "status": status})
    return {"terms": found, "reflected": sum(1 for t in found if t["in_draft"]), "found": len(found)}


# --- 4. Bullet craft --------------------------------------------------------------------------

def bullet_craft(bullet_provenance: list[dict], facts_by_id: dict, resume_text: str) -> dict:
    flags = []
    rows = []
    resume_lower = (resume_text or "").lower()
    for b in bullet_provenance or []:
        text = (b.get("bullet") or "").strip()
        lower = text.lower()
        first = re.sub(r"[^a-z]", "", lower.split(" ", 1)[0]) if lower else ""
        weak = next((w for w in WEAK_OPENERS if lower.startswith(w)), None)
        strong = first in ACTION_VERBS or (first.endswith("ed") and len(first) > 3 and weak is None)
        fact = (facts_by_id or {}).get(b.get("fact_id")) or {}
        source_numbers = _NUMBER_RE.findall(fact.get("statement") or "")
        lost = [n for n in source_numbers if n.lower() not in lower and n.lower() not in resume_lower]
        too_long = len(text) > MAX_BULLET_CHARS
        row = {"fact_id": b.get("fact_id"), "opener": text.split(" ", 1)[0] if text else "", "action_verb": strong and weak is None,
               "weak_opener": weak, "numbers_in_source": source_numbers, "numbers_lost": lost, "chars": len(text), "too_long": too_long}
        rows.append(row)
        if weak:
            flags.append(f"{b.get('fact_id')}: weak opener {weak!r} -- rewrite (your edit)")
        elif not strong:
            flags.append(f"{b.get('fact_id')}: does not start with a past-tense action verb ({row['opener']!r}) -- consider rewording (your edit)")
        if lost:
            flags.append(f"{b.get('fact_id')}: number(s) {lost} from the source fact are missing in the rendered text")
        if too_long:
            flags.append(f"{b.get('fact_id')}: {len(text)} chars (> {MAX_BULLET_CHARS}, ~2 lines) -- trim (your edit)")
    return {"bullets": rows, "flags": flags}


# --- 5. Package output -------------------------------------------------------------------------

def run_checklist(
    docx_path: Optional[Path],
    base_path: Optional[Path],
    requirements: list[dict],
    bullet_provenance: list[dict],
    facts_by_id: dict,
    description_text: str,
    resume_text: Optional[str] = None,
) -> dict:
    if resume_text is None and docx_path is not None and Path(docx_path).exists():
        from app.pipeline import docx_render
        resume_text = docx_render.rendered_text(Path(docx_path))
    resume_text = resume_text or "\n".join((b.get("bullet") or "") for b in bullet_provenance or [])
    ats = ats_checks(docx_path, base_path, description_text)
    align = keyword_alignment(requirements, bullet_provenance, resume_text)
    signal = company_signal(description_text, resume_text, facts_by_id)
    craft = bullet_craft(bullet_provenance, facts_by_id, resume_text)
    ats_failed = [i["rule"] for i in ats if i["passed"] is False]
    return {
        "ats": ats,
        "keyword_alignment": align,
        "company_signal": signal,
        "bullet_craft": craft,
        "summary": {
            "ats_passed": sum(1 for i in ats if i["passed"] is True), "ats_total": sum(1 for i in ats if i["passed"] is not None),
            "ats_failed": ats_failed,
            "musts_without_keywords": len(align["musts_without_keywords"]),
            "bullet_ordering_ok": align["bullet_ordering"]["passed"],
            "company_terms_found": signal["found"], "company_terms_reflected": signal["reflected"],
            "craft_flags": len(craft["flags"]),
        },
    }


def format_checklist(qc: dict) -> list[str]:
    """Plain-text lines for the CLI; the match panel renders the same dict."""
    s = qc["summary"]
    lines = [f"quality checklist: ATS {s['ats_passed']}/{s['ats_total']} passed"
             + (f" (failed: {', '.join(s['ats_failed'])})" if s["ats_failed"] else "")
             + f" · bullet order {'ok' if s['bullet_ordering_ok'] else 'NOT must-first'}"
             + f" · musts with no keywords: {s['musts_without_keywords']} · company terms {s['company_terms_reflected']}/{s['company_terms_found']} reflected"
             + f" · craft flags: {s['craft_flags']}"]
    for i in qc["ats"]:
        mark = "pass" if i["passed"] else ("FAIL" if i["passed"] is False else "n/a ")
        lines.append(f"    ats [{mark}] {i['rule']}: {i['detail']}")
    for r in qc["keyword_alignment"]["requirements"]:
        mark = "present" if r["present"] else "ABSENT "
        lines.append(f"    kw  [{mark}] [{r['kind']}/{r['state']}] {str(r['requirement'])[:80]}" + (f" -- missing: {', '.join(r['missing'][:5])}" if r["missing"] else ""))
    for m in qc["keyword_alignment"]["musts_without_keywords"]:
        lines.append(f"    FLAG must with zero keyword presence (not inserted): {m[:90]}")
    for t in qc["company_signal"]["terms"]:
        lines.append(f"    co  {t['term']!r}: {t['status']}")
    for f in qc["bullet_craft"]["flags"]:
        lines.append(f"    craft FLAG {f}")
    return lines
