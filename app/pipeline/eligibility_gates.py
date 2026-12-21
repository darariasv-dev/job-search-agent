"""Security-clearance and citizenship eligibility gates (Section E-prep): deterministic, zero-model-call detectors for two requirement types common in
DC-metro/federal-contractor postings (for example
"fed-example | Paralegal (Top Secret Clearance Required)", "zero-example | Endpoint Engineer
(Active TS Clearance R-00001)", and defense DevSecOps roles).

Same disclosed, marker-based, never-guess posture as
app.tools.job_boards.detect_non_us_country: a requirement is only ever POSITIVELY flagged
when explicit language is present, never inferred from an employer's general line of business
(a DoD-adjacent company can post plenty of roles with no clearance requirement at all).

Unlike the country gate, clearance/citizenship are not hard rejects here
-- this project's own profile (data/candidate_profile.json) doesn't record the candidate's
citizenship or clearance-holding status, so a detected requirement is reported as
"unresolved" evidence for a human decision, never silently assumed either way (the same
"unresolved, never silently narrowed" posture applied throughout this codebase to missing
salary/eligibility data)."""
from __future__ import annotations

import re
from typing import Optional

# ---------------------------------------------------------------------------------------------
# Clearance screen: never apply to a role that needs an EXISTING or
# ACTIVE clearance, whatever the match score; "able to obtain" roles stay eligible; anything
# ambiguous is NEEDS VERIFICATION and goes to the owner. Read clause by clause, because one
# posting can say "No Active Clearance Required" in its header and "eligible to obtain" below,
# or "Active clearance OR eligibility to obtain" in one line -- a whole-text regex got those
# wrong (it read all of them as "must hold").
# ---------------------------------------------------------------------------------------------
import html as _html

_KEY = re.compile(r"clearance|ts\s*/\s*sci|top[\s-]*secret|public\s+trust|polygraph|\binterim\s+secret|"
                  r"\bsecret\s+(?:level|clearance|or)\b|\bactive\s+secret\b|background\s+investigation|"
                  r"previously\s+cleared|cleared\s+(?:candidates|personnel|individuals|applicants)|must\s+be\s+cleared", re.I)
# "clearance" in a non-security sense (rights, customs, assets, credit, medical)
_NOT_SECURITY = re.compile(r"\b(asset|font|rights?|music|copyright|trademark|customs|credit|medical|sample|"
                           r"content|financial|tax|export|ground|floor|height)\s+clearance", re.I)
_LEVELS = [("TS/SCI with polygraph", r"ts\s*/\s*sci[^.;]{0,30}poly|poly\w*[^.;]{0,30}ts\s*/\s*sci"),
           ("TS/SCI", r"ts\s*/\s*sci"), ("Top Secret", r"top[\s-]*secret"), ("Secret", r"\bsecret\b"),
           ("Confidential", r"\bconfidential\s+clearance"), ("Public Trust", r"public\s+trust")]
_NEGATED = re.compile(r"\bno\s+(?:active\s+|existing\s+|current\s+|prior\s+|security\s+)*clearance\s+(?:is\s+)?"
                      r"(?:required|needed|necessary)|\bclearance\s+(?:is\s+)?not\s+(?:required|needed)|"
                      r"does\s+not\s+require\s+(?:an?\s+)?(?:active\s+|existing\s+)?(?:security\s+)?clearance|"
                      r"\bno\s+clearance\b", re.I)
_INFO = re.compile(r"will\s+be\s+(?:listed|noted|stated|specified)|if\s+applicable", re.I)
_CONDITIONAL = re.compile(r"\bmay\s+(?:also\s+)?require\s+(?:an?\s+)?(?:active|current|existing)|"
                          r"if\s+you\s+(?:don'?t|do\s+not)\s+(?:currently\s+)?(?:hold|have)|"
                          r"\bor\b[^.;]{0,30}\beligible\b(?![^.;]{0,30}\b(?:to|for)\s+(?:obtain|acquire|get))", re.I)
_EITHER_OR = re.compile(r"\b(?:active|current)\b[^.;]{0,80}\bor\b[^.;]{0,50}"
                        r"(?:\beligibility\b|\b(?:eligib\w*|abilit\w*|able|willing\w*)\b[^.;]{0,40}\b(?:obtain|acquire|get)\b)", re.I)
_PREFERRED = re.compile(r"prefer|nice[\s-]+to[\s-]+have|\ba\s+plus\b|\bdesired\b|desirable|\bbonus\b|"
                        r"\badvantage|encouraged|not\s+required\s+but", re.I)
_HARD_WORD = re.compile(r"\b(?:required|requirement|must|mandatory|need\s+to\s+have|necessary)\b", re.I)
_ACTIVE = re.compile(r"\b(?:active|current|currently\s+(?:hold|possess|have)|existing|in[\s-]place|interim|"
                     r"maintain(?:ed|s)?\s+from)\b[^.;]{0,60}?(?:clearance|ts\s*/\s*sci|top[\s-]*secret|\bsecret\b|polygraph)|"
                     r"\bmust\s+(?:currently\s+)?(?:hold|possess|have|maintain)\b[^.;]{0,50}?"
                     r"(?:clearance|ts\s*/\s*sci|top[\s-]*secret|\bsecret\b)|"
                     r"previously\s+cleared|cleared\s+(?:candidates|personnel|individuals|applicants)|"
                     r"must\s+be\s+cleared|already\s+(?:hold|have|possess)", re.I)
_OBTAINABLE = re.compile(r"\b(?:able|eligib\w*|abilit\w*|willing\w*|capable)\b[^.;]{0,40}?\b(?:obtain|acquire|get|"
                         r"receive|be\s+granted|successfully\s+complete)\b|obtain\s+and\s+maintain|"
                         r"\bsponsor\w*\b[^.;]{0,30}clearance|clearance[^.;]{0,40}\bsponsor|conditional\s+offer|"
                         r"will\s+(?:initiate|sponsor|process)\b", re.I)
_PUBLIC_TRUST = re.compile(r"public\s+trust|background\s+investigation|suitability\s+determination", re.I)
_GOV_TITLE = re.compile(r"\b(?:federal|government|usg|dod|defen[cs]e|public\s+sector|national\s+security|"
                        r"(?<!artificial\s)(?<!business\s)(?<!market\s)(?<!competitive\s)intelligence(?!\s+platform)|"
                        r"military|civilian\s+agenc\w*|mission\s+(?:systems|support|solutions))\b", re.I)
_GOV_TEXT = re.compile(r"\b(?:u\.?s\.?\s+government|federal|government|public[\s-]sector|dod|defen[cs]e|"
                       r"national\s+security|intelligence\s+community|military|civilian)\s+"
                       r"(?:customers?|clients?|agenc\w*|programs?|missions?|contracts?|partners?|community|space|"
                       r"sector|organizations?|users?|stakeholders?|work|projects?|portfolio)\b|"
                       r"\bdepartment\s+of\s+(?:defense|war|homeland|state|energy)\b|\bdod\b|\bpentagon\b", re.I)

# Sentences that mention government for legal/HR reasons, not because of the work (E-Verify, EEO, export rules).
_BOILERPLATE = re.compile(r"e-?verify|\bI-9\b|skillbridge|equal\s+(?:employment\s+)?opportunity|\beeo\b|affirmative\s+action|"
                          r"export\s+(?:control|authori[sz]ation|regulation)|\bitar\b|\bear\b|veteran|protected\s+(?:class|status)|"
                          r"federal,?\s+state(?:,)?\s+(?:and|or)\s+local|applicable\s+(?:federal|law)|pay\s+transparency|"
                          r"background\s+check|sanction", re.I)

CATEGORY_NONE = "No clearance required"
CATEGORY_PUBLIC_TRUST = "Public Trust/background investigation"
CATEGORY_SPONSOR = "Clearance sponsorship possible"
CATEGORY_ACTIVE = "Active clearance required — ineligible"
CATEGORY_UNKNOWN = "Unknown — manual verification needed"
ELIGIBLE, INELIGIBLE, NEEDS_VERIFICATION = "eligible", "ineligible", "needs_verification"


def _plain(text: str) -> str:
    t = _html.unescape(_html.unescape(text or ""))
    t = re.sub(r"<[^>]+>", " ", t).replace("\xa0", " ")
    return t


_HEADINGS = re.compile(r"\b(What\s+(?:You|We)\s+(?:Must\s+Have|Require|Need|Bring)|What\s+Would\s+be\s+Nice\s+to\s+Have|"
                       r"Nice\s+to\s+Have|(?:Preferred|Required|Basic|Minimum|Desired|Additional)\s+Qualifications|"
                       r"Bonus\s+Points|Requirements|Qualifications)\b:?")


def _clauses(text: str) -> list[str]:
    """Sentences, list items and table cells. "e.g." and "U.S." are not sentence ends."""
    t = re.sub(r"\b(e\.g|i\.e|u\.s|etc)\.", lambda m: m.group(1).replace(".", ""), _plain(text), flags=re.I)
    t = re.sub(r"\bU\.S\b", "US", t)
    t = _HEADINGS.sub(lambda m: "\n" + m.group(1) + "\n", t)   # flattened HTML: put headings on their own line
    parts = re.split(r"(?<=[.!?;])\s+|\n+|\s*[|•·]\s*|\s{3,}", t)
    return [" ".join(p.split()) for p in parts if p and p.strip()]


_PREF_HEADING = re.compile(r"nice[\s-]+to[\s-]+have|preferred|desired|bonus|plus(?:es)?\b|good\s+to\s+have|"
                           r"what\s+sets\s+you\s+apart|extra\s+credit", re.I)
_REQ_HEADING = re.compile(r"require|must[\s-]+have|basic\s+qualifications|minimum\s+qualifications|"
                          r"what\s+you(?:'ll)?\s+(?:need|bring)|qualifications", re.I)


def _windows(c: str) -> list[str]:
    """A long run-on clause (flattened HTML) is read only around each clearance mention."""
    if len(c) <= 300:
        return [c]
    out = []
    for m in _KEY.finditer(c):
        a, b = max(0, m.start() - 110), min(len(c), m.end() + 110)
        a = c.rfind(" ", 0, a) + 1 if a else 0
        b = c.find(" ", b) if c.find(" ", b) > 0 else len(c)
        w = c[a:b].strip()
        if not out or w[:40] not in out[-1]:
            out.append(w)
    return out


def _clause_class(c: str) -> str:
    if _NEGATED.search(c):
        return "negated"
    if _INFO.search(c) and not _HARD_WORD.search(_INFO.sub("", c).replace("requirement", "")):
        return "info"
    if _CONDITIONAL.search(c):
        return "conditional"
    if _EITHER_OR.search(c):
        return "either_or"
    if _PREFERRED.search(c) and not _HARD_WORD.search(c):
        return "preferred"
    if _PUBLIC_TRUST.search(c) and not re.search(r"top[\s-]*secret|ts\s*/\s*sci|\bsecret\s+clearance", c, re.I):
        existing = _ACTIVE.search(c) or re.search(r"\b(?:active|current|existing|must\s+(?:currently\s+)?(?:hold|have|possess))"
                                                   r"\b[^.;]{0,40}public\s+trust", c, re.I)
        return "public_trust_existing" if existing else "public_trust"
    if _ACTIVE.search(c):
        return "active_required"
    if _OBTAINABLE.search(c):
        return "obtainable"
    return "unclear"


def clearance_screen(text: str, employer: str = "", title: str = "", gov_employers: tuple = ()) -> dict:
    """The owner's clearance rule, applied to one posting. Deterministic, no model call.

    Returns {category, level, existing_mandatory, sponsorship, decision, quotes, gov_signal}:
      decision "ineligible"          an existing/active clearance is required: never apply, any score
               "needs_verification"  preferred/conditional/conflicting/unclear wording, or no wording on
                                     a government-flavoured role: the owner decides, never automatic
               "eligible"            no clearance, Public Trust, or "able to obtain": the 80% match and
                                     every other check still apply
    `quotes` are the exact clauses the decision rests on, for the owner's report."""
    found = []
    section = ""   # "preferred" under a "Nice to have"/"Preferred qualifications" heading, "required" under requirements
    for c in _clauses(text):
        if len(c) <= 70 and not _KEY.search(c):
            if _PREF_HEADING.search(c):
                section = "preferred"
            elif _REQ_HEADING.search(c):
                section = "required"
            continue
        for w in _windows(c):
            if not _KEY.search(w) or (_NOT_SECURITY.search(w) and not re.search(r"security\s+clearance", w, re.I)):
                continue
            k = _clause_class(w)
            if k == "active_required" and section == "preferred" and not _HARD_WORD.search(w):
                k = "preferred"
            found.append((k, w[:240]))
    classes = {k for k, _ in found}
    joined = " ".join(c for _, c in found)
    level = next((name for name, rx in _LEVELS if re.search(rx, joined, re.I)), "") if found else ""
    gov_hits = [m.group(0) for c in _clauses(text) if not _BOILERPLATE.search(c) for m in [_GOV_TEXT.search(c)] if m]
    gov_text = gov_hits[0] if len(gov_hits) >= 2 else ""   # one passing mention in a company blurb is not a signal
    gov = bool(_GOV_TITLE.search(title or "") or gov_text
               or any(g and g.lower() in (employer or "").lower() for g in gov_employers))

    def out(category, existing, sponsor, decision, keep):
        return {"category": category, "level": level, "existing_mandatory": existing, "sponsorship": sponsor,
                "decision": decision, "quotes": [c for k, c in found if k in keep] or [c for _, c in found][:3],
                "gov_signal": gov, "clauses": len(found)}

    if "active_required" in classes:
        return out(CATEGORY_ACTIVE, "Yes", "No", INELIGIBLE, {"active_required"})
    if classes & {"preferred", "conditional", "public_trust_existing"}:
        return out(CATEGORY_UNKNOWN, "Unknown", "Unknown", NEEDS_VERIFICATION,
                   {"preferred", "conditional", "public_trust_existing"})
    if classes & {"either_or", "obtainable"}:
        return out(CATEGORY_SPONSOR, "No", "Yes", ELIGIBLE, {"either_or", "obtainable"})
    if "public_trust" in classes:
        return out(CATEGORY_PUBLIC_TRUST, "No", "Unknown", ELIGIBLE, {"public_trust"})
    if "unclear" in classes:
        return out(CATEGORY_UNKNOWN, "Unknown", "Unknown", NEEDS_VERIFICATION, {"unclear"})
    if "negated" in classes:
        return out(CATEGORY_NONE, "No", "Unknown", ELIGIBLE, {"negated"})
    if gov:   # no clearance wording at all, but a government role: rule says verify
        r = out(CATEGORY_UNKNOWN, "Unknown", "Unknown", NEEDS_VERIFICATION, set())
        r["quotes"] = [f"no clearance wording on a government-related role ({(gov_text or title or employer)[:80]})"]
        return r
    return out(CATEGORY_NONE + " (none stated)", "No", "Unknown", ELIGIBLE, set())


_CITIZENSHIP_REQUIRED_RE = re.compile(
    r"\b(must\s+be\s+a\s+u\.?s\.?\s+citizen|u\.?s\.?\s+citizenship\s+(?:is\s+)?required|"
    r"citizenship\s+required|only\s+u\.?s\.?\s+citizens)\b",
    re.IGNORECASE,
)


def classify_clearance_requirement(description_text: str) -> Optional[dict]:
    """Returns None if no clearance language is present at all (or it says none is required).
    Otherwise {"must_currently_hold": bool, "matched_text": str}: True only when the posting
    requires a clearance ALREADY held (clearance_screen's "ineligible"); False for "able to
    obtain", Public Trust, preferred or unclear wording. Thin wrapper over clearance_screen."""
    r = clearance_screen(description_text)
    if not r["clauses"] or r["category"].startswith(CATEGORY_NONE):
        return None
    return {"must_currently_hold": r["decision"] == INELIGIBLE, "matched_text": (r["quotes"] or [""])[0][:120]}


def classify_citizenship_requirement(description_text: str) -> Optional[dict]:
    """Returns None if no explicit US-citizenship requirement is present. Otherwise returns
    {"matched_text": str} -- a citizenship requirement is a distinct signal from clearance
    (some federal-contractor roles require citizenship for compliance reasons with no
    clearance attached at all, and vice versa a clearance-eligible role may accept
    permanent residents in some cases)."""
    text = description_text or ""
    match = _CITIZENSHIP_REQUIRED_RE.search(text)
    return {"matched_text": match.group(0)} if match else None


CLEARANCE_MUST_HOLD = "must_hold"
CLEARANCE_OBTAINABLE = "obtainable"
CITIZENSHIP_REQUIRED = "required"


def classify_for_search(description_text: str) -> dict:
    """Release 1 (SEE): the two detectors above collapsed into the short labels the search
    table shows -- {"clearance": "" | "must_hold" | "obtainable", "citizenship": "" |
    "required"}. "" means no marker at all in the text (unknown, never "none required")."""
    clearance = classify_clearance_requirement(description_text)
    citizenship = classify_citizenship_requirement(description_text)
    return {
        "clearance": "" if clearance is None else (CLEARANCE_MUST_HOLD if clearance["must_currently_hold"] else CLEARANCE_OBTAINABLE),
        "citizenship": CITIZENSHIP_REQUIRED if citizenship else "",
    }


def _any_fact_mentions(facts_by_id: dict, needle: str) -> bool:
    needle = needle.lower()
    for fact in (facts_by_id or {}).values():
        statement = (fact.get("statement") or "").lower()
        tags = " ".join(fact.get("tags") or []).lower() if isinstance(fact.get("tags"), (list, tuple)) else str(fact.get("tags") or "").lower()
        if needle in statement or needle in tags:
            return True
    return False


def derive_requirements(description_text: str, facts_by_id: dict) -> list[dict]:
    """Release 1 (SEE): the assess-path hook. A posting that requires an ALREADY-HELD
    clearance, or U.S. citizenship, yields one mandatory requirement in the same dict shape
    the model's own extraction uses -- status "undocumented" unless an approved fact already
    speaks to it -- so stages._build_assessment turns it into a question for the user rather
    than a silent pass or a silent reject. An "obtainable" clearance yields nothing here: it
    is a to-do (route/todos), not a gate on the candidate's current state."""
    items: list[dict] = []
    clearance = classify_clearance_requirement(description_text)
    if clearance and clearance["must_currently_hold"] and not _any_fact_mentions(facts_by_id, "clearance"):
        items.append({
            "requirement": f"Active security clearance ({clearance['matched_text']})",
            "status": "undocumented", "evidence": None, "source": "clearance",
        })
    citizenship = classify_citizenship_requirement(description_text)
    if citizenship and not _any_fact_mentions(facts_by_id, "citizen"):
        items.append({
            "requirement": f"U.S. citizenship ({citizenship['matched_text']})",
            "status": "undocumented", "evidence": None, "source": "citizenship",
        })
    return items
