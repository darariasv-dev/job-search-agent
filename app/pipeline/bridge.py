"""Release 3 (APPLY), S3.1 -- the bridge from the new pipeline's draft package to the OLD
path's application record, so the existing, gate-enforced filling and submission machinery
(app/workers/form_filler.py, app/workers/submission.py -- supervised fill, hash-bound review
package, recon prerequisite, fresh per-package approval) runs on it unchanged.

Every write to data/agent.db goes through an already-declared writer:
  listings          -> app.workers.sourcing._filter_and_upsert (the single listing writer;
                       applies the source-trust gate and the deterministic filter exactly as
                       for a sourced listing)
  fit_assessments   -> app.workers.fit.save_assessment
  resume_versions   -> app.workers.tailoring.save_resume_version
  application_records -> app.workers.applications.create_prepared_application
Idempotent: a listing already bridged returns its existing application.

Eligibility to bridge: the stored assessment's status is `eligible` or `apply_with_gaps`, or
`band_unclear` or `skip_recommended` WITH a recorded per-listing user override
(app.pipeline.overrides). Anything
else is refused here -- the bridge never widens what the gates decided."""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Optional

from app.pipeline import overrides, search_cache
from app.pipeline.scoring import STATUS_APPLY_WITH_GAPS, STATUS_BAND_UNCLEAR, STATUS_ELIGIBLE, STATUS_SKIP_RECOMMENDED
from app.workers import applications, fit, sourcing, tailoring
from app.workers.intake import ExperienceProfile

STATUS_BRIDGED = "bridged"
STATUS_ALREADY_BRIDGED = "already_bridged"
STATUS_REFUSED = "refused"


def _raw_listing(result: dict) -> dict:
    a = result.get("assessment") or {}
    meta = a.get("listing_metadata") or {}
    return {
        "employer": result.get("employer") or a.get("employer"),
        "title": result.get("title") or a.get("title"),
        "requisition_id": a.get("provider_job_id"),
        "application_link": result["canonical_url"],
        "location": a.get("location_raw"),
        "arrangement": meta.get("arrangement") or a.get("workplace_type"),
        "remote_eligible_locations": meta.get("remote_eligible_locations") or [],
        "salary_min": meta.get("salary_min"), "salary_max": meta.get("salary_max"),
        "posted_at": meta.get("posted_at"),
    }


def _fit_assessment_dict(result: dict) -> dict:
    def items(kind: str) -> list[dict]:
        return [{"requirement": r["text"], "status": r["state"], "evidence": ", ".join(r.get("fact_ids") or []) or "none"}
                for r in result.get("requirements") or [] if r.get("kind") == kind]
    open_questions = [r["text"] for r in result.get("requirements") or [] if r.get("kind") == "must" and r.get("state") == "undocumented"]
    gates = result.get("gates") or []
    return {
        "mandatory_requirements": items("must"),
        "preferred_requirements": items("preferred"),
        "experience_fit": {"status": result.get("status"), "notes": f"pipeline score {result.get('score')}"},
        "work_arrangement_fit": {"status": "eligible", "notes": "passed pipeline eligibility gates"},
        "schedule_fit": {"status": "unknown", "notes": "not assessed by the pipeline"},
        "compensation_fit": {"status": "unknown", "notes": "not assessed by the pipeline"},
        "bucket": "application_ready",
        "open_questions": open_questions + [f"gate: {g.get('name')} -> {'pass' if g.get('passed') else 'FAIL'}" for g in gates if not g.get("passed")],
    }


def bridge_package(conn: sqlite3.Connection, canonical_url: str, cache_conn: sqlite3.Connection, profile: ExperienceProfile) -> dict:
    stored = search_cache.load_assessment_by_link(cache_conn, canonical_url)
    if stored is None:
        return {"status": STATUS_REFUSED, "reason": "no stored assessment for this link"}
    result = stored["result"]
    status = result.get("status")
    override = overrides.get(canonical_url, overrides.KIND_YEARS_GATE)
    # Scoring policy v4: skip_recommended is bridgeable only with the user's own recorded
    # per-listing override, exactly like band_unclear (commands.draft_listing applies the same rule).
    if status == STATUS_SKIP_RECOMMENDED:
        override = overrides.get(canonical_url, overrides.KIND_SKIP_RECOMMENDED)
    overridable = status in (STATUS_BAND_UNCLEAR, STATUS_SKIP_RECOMMENDED)
    if status not in (STATUS_ELIGIBLE, STATUS_APPLY_WITH_GAPS) and not (overridable and override):
        return {"status": STATUS_REFUSED, "reason": f"assessment status {status!r} is not bridgeable"
                + (f" ({status} needs a recorded per-listing override: jobs override)" if overridable else "")}
    package = result.get("draft_package") or {}
    resume_path = package.get("resume_path")
    if not resume_path or not Path(resume_path).exists():
        return {"status": STATUS_REFUSED, "reason": "the package has no rendered resume file on disk"}
    sha = hashlib.sha256(Path(resume_path).read_bytes()).hexdigest()
    if package.get("resume_sha256") and package["resume_sha256"] != sha:
        return {"status": STATUS_REFUSED, "reason": f"resume file changed since the package was built (sha256 {sha[:12]} != {package['resume_sha256'][:12]})"}

    kept, excluded = sourcing._filter_and_upsert(conn, profile, [_raw_listing(result)])
    if not kept:
        return {"status": STATUS_REFUSED, "reason": f"listing writer excluded it: {excluded}"}
    listing_id = kept[0]
    existing = applications.get_application_for_listing(conn, listing_id)
    if existing is not None:
        return {"status": STATUS_ALREADY_BRIDGED, "listing_id": listing_id, "application_id": existing["id"],
                "application_status": existing["status"], "resume_version": existing.get("resume_version")}

    fit_id = fit.save_assessment(conn, listing_id, f"pipeline:{stored.get('id')}", _fit_assessment_dict(result))
    from app.pipeline import docx_render
    content = (f"Rendered from {resume_path} (sha256 {sha})\n"
               f"Pipeline assessment {stored.get('id')}; status {status}; score {result.get('score')}\n\n"
               + docx_render.rendered_text(Path(resume_path)))
    version_label = tailoring.save_resume_version(conn, listing_id, content)
    next_action = "Bridged from the pipeline draft. Next: supervised form fill (jobs fill <link>), then review the hash-bound package."
    if override and override.get("kind") == overrides.KIND_SKIP_RECOMMENDED:
        next_action += " Note: skip recommendation overridden by the user for this listing only."
    elif override:
        next_action += " Note: band_unclear years gate overridden by the user for this listing only."
    app = applications.create_prepared_application(conn, listing_id, version_label, next_action=next_action)
    return {"status": STATUS_BRIDGED, "listing_id": listing_id, "application_id": app["id"], "application_status": app["status"],
            "fit_assessment_id": fit_id, "resume_version": version_label, "resume_sha256": sha,
            "override": {k: override[k] for k in ("kind", "decided_by", "at")} if override else None}
