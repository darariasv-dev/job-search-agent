"""Token-set title matching (Section G1.1, gap-register remediation Tier 1, 2026-09-12).

Replaces `app/workers/board_sourcing.py`'s old `_title_matches` substring check, which let a
bare "ai" fragment (produced by a taxonomy title's internal comma being split on) match almost
any AI-adjacent posting -- confirmed live: 136 false-positive matches out of ~1,337 real
postings across 18 companies, collapsing to 1 genuine match once the comma bug alone was
fixed. Substring matching is still too blunt even after that fix (1/1337 is a recall failure,
not a market signal), so this module is a deliberately more structured matcher.

Two phases, kept deliberately separate for cost reasons -- Phase A is free (title text only,
already in hand for every posting); Phase B needs a short description snippet, which costs one
fetch per posting, so callers should only run it on Phase-A survivors, not on all ~1,337
postings up front:

- Phase A (`passes_title_and_seniority_filter`): normalize (lowercase, strip punctuation,
  expand a small abbreviation map), require a core-role token, reject an exclusion token,
  and check the seniority band from title tokens.
- Phase B (`has_domain_signal`): does the title OR a short description snippet mention an
  AI/ML/platform/agentic/enterprise-adjacent domain term -- many real postings only say "AI"
  in the body, not the title.

`matches_role_family` runs both phases together for callers that already have a description
snippet in hand (e.g. an eval script scoring against full posting text).
"""
from __future__ import annotations

import re
from typing import Optional

# sr/jr/pm/mgr/vp are the common real-world title abbreviations seen in this project's own
# sourced postings; expand before matching so "Sr. PM, AI Platform" reads as
# "senior product manager ai platform" for the core-role check below.
_ABBREVIATIONS = {
    "sr": "senior",
    "jr": "junior",
    "pm": "product manager",
    "mgr": "manager",
    "vp": "vice president",
}

# Family A -- AI Product Manager / Product Owner. Taxonomy v2 (2026-09-12, retargeted to the
# real candidate's ~1-3 years of experience): "product analyst"/"ai product analyst" are now
# explicit core-role phrases, not excluded -- is_core_role_match below checks these BEFORE the
# generic "analyst" exclusion token, so a real "Data Analyst"/"Financial Analyst" (no
# "product" qualifier) still correctly excludes, while "Product Analyst"/"AI Product Analyst"
# doesn't.
_FAMILY_A_CORE_ROLE_TOKENS = (
    "group product manager",
    "principal product manager",
    "head of product",
    "product manager",
    "product owner",
    "product lead",
    "product analyst",
)

# Short acronyms need word-boundary matching, not the plain substring check the *_CORE_ROLE_
# TOKENS tuples use above (a bare "apm" substring could appear inside an unrelated word).
_FAMILY_A_CORE_ROLE_WORD_TOKENS = ("apm",)

# Family B (taxonomy v3, 2026-09-12): AI Product Engineer / Forward Deployed / Solutions
# Engineer. Deliberately includes "engineer" phrases the generic _EXCLUSION_TOKENS list would
# otherwise reject -- same precedence fix as family A's "product analyst": is_core_role_match
# checks ALL core-role tokens (both families) before ever applying the generic exclusion list.
_FAMILY_B_CORE_ROLE_TOKENS = (
    "forward deployed engineer",
    "forward deployed ai engineer",
    "forward deployed",
    "solutions engineer",
    "ai solutions engineer",
    "applied ai engineer",
    "ai implementation engineer",
    "ai product engineer",
)

_EXCLUSION_TOKENS = ("engineer", "scientist", "analyst", "designer", "marketing", "driver")

# "platform" and "enterprise" were in the original G1.1 spec's domain-signal list, but
# measurement against the real eval set (tests/fixtures/title_eval.jsonl, 2026-09-12) showed
# they're too generic standalone -- "Senior Product Manager, Platform" and "..., Cloud
# Platform Services" both matched but were labeled "adjacent," not "in_family," dragging
# precision from 1.0 down to 0.50 on the measured set. Removed per that measurement (G1.2's
# whole point is tuning against evidence, not intuition) -- "ai"/"ml"/"agentic"/"llm" alone
# already catch every real in_family title in the eval set (recall stays 1.0).
#
# Section A2 (2026-09-12) considered restoring them "gated on co-occurrence with a core-role
# token" -- checked precisely against this module's actual call graph
# (matches_role_family calls has_domain_signal only AFTER passes_title_and_seniority_filter
# already returned True) and found that gate is ALREADY satisfied in every real invocation,
# including the exact 4 false-positive titles that caused the precision drop (each one IS a
# real "Product Manager, ..." title). Restoring them under that specific condition would
# reproduce the same regression, not fix it -- see
# test_platform_enterprise_would_regress_precision_even_gated_on_core_role in
# tests/unit/test_title_matching.py. Kept out. If real recall pressure shows up later (a
# genuine in_family title missed for lack of "platform"/"enterprise"), that's the evidence to
# revisit this with -- not restoring them speculatively now.
_DOMAIN_SIGNAL_TOKENS = ("ai", "ml", "agentic", "llm")
# 2026-10-01 (: "are there roles like this" -- a payments-network PM role; the
# profile's target industries already list fintech/payments): payments/fintech vocabulary
# counts as a domain signal alongside AI. Health, media, retail etc. still don't.
_PAYMENTS_DOMAIN_TOKENS = (
    "payment", "payments", "fintech", "payouts", "money movement", "card issuing", "issuing",
    "acquiring", "settlement", "interchange", "chargebacks", "disputes", "checkout", "card network",
    "payment network", "merchant acquiring", "real-time payments", "stablecoin", "stablecoins",
)
_DOMAIN_SIGNAL_TOKENS = _DOMAIN_SIGNAL_TOKENS + _PAYMENTS_DOMAIN_TOKENS

# Common to both families: intern/director/VP-equivalent are always closed regardless of
# family. "forward deployed" is deliberately NOT here -- it's a family-B CORE ROLE, not a
# seniority modifier; for family A it's handled as its own family-A-only closed word below
# (an ambiguous "Forward Deployed Product Manager" reads as more senior/specialized under
# family A's own PM-ladder framing, per the original v2 taxonomy).
_CLOSED_SENIORITY_WORDS_COMMON = ("intern", "director")

# Family A (taxonomy v2, 2026-09-12): the example candidate has ~1-3 years of experience, not PM
# II/Senior -- this INVERTS the earlier band assignment. "Associate" moved OUT of closed (an
# Associate Product Manager title is now exactly the target level); "Senior"/"Staff"/
# "Principal"/"Lead"/"Head of"/"Forward Deployed" moved IN. "Product Manager II" alone is
# unclear -- everything else that isn't in _FAMILY_A_CLOSED_WORDS defaults to open (Associate
# PM, PM I, unqualified "Product Manager", Product Owner, Junior PM, Technical PM, Product
# Analyst, AI Product Analyst, APM program all fall through here).
_FAMILY_A_CLOSED_WORDS = ("senior", "staff", "principal", "lead", "head of", "forward deployed")
_FAMILY_A_UNCLEAR_PHRASES = ("product manager ii",)

# Family B (taxonomy v3, 2026-09-12): AI startups commonly title 2-3-year engineer/FDE/SE
# roles "Senior" -- unlike family A, "Senior" here is UNCLEAR (let the years gate decide),
# never auto-closed. "III" (a level-III IC title) is unclear for the same reason. Staff/
# Principal/Lead/Head of/Director+ (director covered by the common list above) are closed.
_FAMILY_B_CLOSED_WORDS = ("staff", "principal", "lead", "head of")
_FAMILY_B_UNCLEAR_WORDS = ("senior", "iii")

_PUNCTUATION_RE = re.compile(r"[^\w\s]")
_WHITESPACE_RE = re.compile(r"\s+")


# "pm"/"am" next to a shift/time word is a clock designation ("Cookie Delivery Driver (PM
# Shift)"), not a role abbreviation -- confirmed against real Lever/Greenhouse titles that
# would otherwise expand to "product manager shift" and match family A.
_TIME_CONTEXT_WORDS = frozenset({"shift", "shifts", "hours", "am", "pm", "weekend", "weekends", "overnight", "availability"})
_TIME_AMBIGUOUS_ABBREVIATIONS = frozenset({"pm", "am"})
# 2026-10-01: paging Workday boards (hospital and retail tenants) surfaced "PM Grill Cook" and
# "RN ... 3pm - 11 pm" expanding to "product manager" and landing in family A. "pm" stays a
# clock designation next to a number, and is never a role abbreviation in a title that names
# a non-office occupation.
_NON_OFFICE_OCCUPATION_WORDS = frozenset({
    "cook", "chef", "grill", "kitchen", "dishwasher", "server", "cashier", "barista", "bartender",
    "driver", "courier", "nurse", "rn", "lpn", "cna", "patient", "clinical", "therapist", "technician",
    "tech", "housekeeper", "housekeeping", "janitor", "custodian", "security", "guard", "attendant",
    "warehouse", "picker", "packer", "loader", "forklift", "mechanic", "electrician", "plumber", "caregiver",
    "phlebotomist", "pharmacy", "dietary", "food", "retail", "sales associate", "stocker", "crew",
})


def _is_time_neighbor(word: str) -> bool:
    return word in _TIME_CONTEXT_WORDS or any(ch.isdigit() for ch in word)


def _expand_abbreviations(words: list[str]) -> list[str]:
    non_office = any(w in _NON_OFFICE_OCCUPATION_WORDS for w in words)
    expanded = []
    for i, word in enumerate(words):
        if word in _TIME_AMBIGUOUS_ABBREVIATIONS:
            neighbors = [w for w in (words[i - 1] if i > 0 else None, words[i + 1] if i + 1 < len(words) else None) if w]
            if non_office or any(_is_time_neighbor(n) for n in neighbors):
                expanded.append(word)
                continue
        expanded.append(_ABBREVIATIONS.get(word, word))
    return expanded


def normalize_title(title: str) -> str:
    """Lowercase, strip punctuation, expand the abbreviation map, one space between words."""
    text = (title or "").lower()
    text = _PUNCTUATION_RE.sub(" ", text)
    words = _expand_abbreviations(text.split())
    return _WHITESPACE_RE.sub(" ", " ".join(words)).strip()


def _contains_word_or_phrase(haystack: str, needle: str) -> bool:
    return re.search(rf"(?:^|\s){re.escape(needle)}(?:$|\s)", haystack) is not None


def matched_family(normalized_title: str) -> Optional[str]:
    """Returns "A", "B", or None. normalized_title should already be the output of
    normalize_title(). Family A is checked first -- the only overlap between the two lists
    would be a title matching both, which doesn't currently happen, but family A (the
    original, better-measured family) wins any future ambiguity by this ordering."""
    if any(token in normalized_title for token in _FAMILY_A_CORE_ROLE_TOKENS):
        return "A"
    if any(_contains_word_or_phrase(normalized_title, token) for token in _FAMILY_A_CORE_ROLE_WORD_TOKENS):
        return "A"
    if any(token in normalized_title for token in _FAMILY_B_CORE_ROLE_TOKENS):
        return "B"
    return None


# Release 1 / S1.2 (2026-09-12): adjacent family-B titles for SEARCH only -- surfaced with an
# `adjacent` flag so the user sees them, never admitted by matched_family()/screen(), so
# assess keeps its stricter core-only rule. Checked explicitly, so the generic "engineer"
# exclusion token never blocks "AI Engineer"/"Customer Engineer" here.
_FAMILY_B_ADJACENT_TOKENS = (
    "technical program manager",
    "ai engineer",
    "implementation consultant",
    "implementation engineer",
    "solutions consultant",
    "customer engineer",
    "product operations",
)
# The spec writes these two as "(AI)": they count only when the title itself carries a real
# domain signal, otherwise a generic TPM / product-ops title would flood the list.
_FAMILY_B_ADJACENT_TOKENS_REQUIRING_AI_SIGNAL = ("technical program manager", "product operations")


def matched_family_or_adjacent(normalized_title: str, raw_title: str) -> tuple[Optional[str], bool]:
    """Returns (family, is_adjacent). A core-role match wins first with is_adjacent=False;
    otherwise an adjacent token yields ("B", True); else (None, False). `raw_title` is the
    un-normalized title, needed only for the AI-signal check on the "(AI)"-qualified tokens."""
    core = matched_family(normalized_title)
    if core is not None:
        return core, False
    for token in _FAMILY_B_ADJACENT_TOKENS:
        if token in normalized_title:
            if token in _FAMILY_B_ADJACENT_TOKENS_REQUIRING_AI_SIGNAL and not has_domain_signal(raw_title):
                continue
            return "B", True
    return None, False


def is_core_role_match(normalized_title: str) -> bool:
    """normalized_title should already be the output of normalize_title(). An explicit
    core-role phrase from EITHER family always wins, checked BEFORE the generic exclusion
    tokens -- otherwise "analyst" would also wrongly reject "Product Analyst" (family A), and
    "engineer" would wrongly reject every family-B title (all of which contain "engineer")."""
    if matched_family(normalized_title) is not None:
        return True
    if any(_contains_word_or_phrase(normalized_title, token) for token in _EXCLUSION_TOKENS):
        return False
    return False


def seniority_band(title: str, family: Optional[str] = None, allow_senior_leadership: bool = False) -> str:
    """Returns "open" | "closed" | "unclear" -- the single source of truth for seniority
    banding (seniority_band_open() below is a thin boolean wrapper over this, not a separate
    implementation). `family` ("A"/"B") selects which band rules apply; if omitted, it's
    inferred from the title itself via matched_family (defaulting to family A's rules if
    neither family's core-role tokens match, so a non-role title still gets a sensible
    answer rather than an error)."""
    if allow_senior_leadership:
        return "open"
    normalized = normalize_title(title)
    if family is None:
        family = matched_family(normalized) or "A"

    if any(_contains_word_or_phrase(normalized, word) for word in _CLOSED_SENIORITY_WORDS_COMMON):
        return "closed"
    if _contains_word_or_phrase(normalized, "vice president"):
        return "closed"
    # Abbreviated executive titles (AVP/RVP/SVP -- Assistant/Regional/Senior VP) don't go
    # through the "vp" -> "vice president" abbreviation expansion since they're each a single
    # different token, not the bare word "vp". Checked as whole words on the normalized text.
    if any(_contains_word_or_phrase(normalized, word) for word in ("avp", "rvp", "svp")):
        return "closed"

    if family == "B":
        if any(_contains_word_or_phrase(normalized, word) for word in _FAMILY_B_CLOSED_WORDS):
            return "closed"
        if any(_contains_word_or_phrase(normalized, word) for word in _FAMILY_B_UNCLEAR_WORDS):
            return "unclear"
        return "open"

    # Family A (default)
    if any(_contains_word_or_phrase(normalized, word) for word in _FAMILY_A_CLOSED_WORDS):
        return "closed"
    if any(phrase in normalized for phrase in _FAMILY_A_UNCLEAR_PHRASES):
        return "unclear"
    return "open"


def seniority_band_open(title: str, family: Optional[str] = None, allow_senior_leadership: bool = False) -> bool:
    """True only for band == "open" -- an "unclear" title (e.g. Product Manager II, or a
    family-B "Senior" title) is handled separately by passes_title_and_seniority_filter
    below, which passes it through for review rather than treating it the same as a
    confident open/closed."""
    return seniority_band(title, family=family, allow_senior_leadership=allow_senior_leadership) == "open"


def passes_title_and_seniority_filter(title: str, allow_senior_leadership: bool = False) -> tuple[bool, str]:
    """Phase A -- free, title text only. Returns (passed, reason). A "closed" band rejects;
    "open" and "unclear" both pass (unclear is surfaced in the reason text for the caller to
    route to review, not silently treated as confidently open). Family is inferred once here
    (matched_family) and threaded into seniority_band so the two never disagree about which
    family's rules apply."""
    normalized = normalize_title(title)
    family = matched_family(normalized)
    if family is None:
        if any(_contains_word_or_phrase(normalized, token) for token in _EXCLUSION_TOKENS):
            return False, "not a core role title, or an exclusion token is present"
        return False, "not a core role title, or an exclusion token is present"
    band = seniority_band(title, family=family, allow_senior_leadership=allow_senior_leadership)
    if band == "closed":
        return False, f"seniority band closed for family {family}"
    if band == "unclear":
        return True, f"core role token present (family {family}), seniority band unclear -- passed through for review"
    return True, f"core role token present (family {family}), seniority band open"


def has_domain_signal(title: str, description_snippet: str = "") -> bool:
    """Phase B -- checks the title OR a short description snippet (callers should pass at
    most ~600 chars, per Section G1.1's cost bound) for an AI/ML/platform/agentic/enterprise
    domain term. Many real postings only mention the domain in the body, not the title."""
    combined = f"{title or ''} {description_snippet or ''}".lower()
    return any(re.search(rf"\b{re.escape(token)}\b", combined) for token in _DOMAIN_SIGNAL_TOKENS)


def matches_role_family(
    title: str, description_snippet: str = "", allow_senior_leadership: bool = False
) -> tuple[bool, str]:
    """Both phases together, for a caller that already has a description snippet in hand
    (e.g. scoring against full posting text in an eval). Mirrors this codebase's existing
    (keep, reason) convention (app/workers/sourcing.deterministic_filter)."""
    passed, reason = passes_title_and_seniority_filter(title, allow_senior_leadership)
    if not passed:
        return False, reason
    if not has_domain_signal(title, description_snippet):
        return False, "no AI/ML/platform/agentic/enterprise/payments domain signal in title or description snippet"
    return True, "core role + open seniority band + domain signal"
