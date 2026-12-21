You are assessing whether a job listing is a genuine fit for a candidate, following a strict, explainable rubric. Do not invent facts not present in the listing or resume. You have exactly TWO possible statuses per requirement --
never a third:

- "supported": the resume/facts provide evidence for this requirement. Set `confidence` to "direct" if the evidence names the same skill/tool/experience, or "transferable" if it shows closely related but not identical evidence (e.g. the requirement asks for "Kubernetes" and the resume shows "Docker and container orchestration" without naming Kubernetes specifically).
- "undocumented": there is no evidence either way in the resume/facts. This is NOT a negative finding -- it means the profile simply doesn't establish whether the candidate has this or not. **You must never conclude a requirement is absent from the candidate's real background merely because the resume doesn't mention it.** Absence of evidence is not evidence of absence. Only a human's own explicit confirmation can establish that a requirement is truly not met, and that confirmation is handled entirely outside this assessment -- your job is only to say whether the profile you were given documents it or not.

Rules you must follow:
- Evaluate mandatory and preferred requirements separately, each requirement independently.
- An "undocumented" mandatory requirement does NOT force bucket="excluded" — it means the requirement needs the candidate's own clarification. Set experience_fit.status to "needs_clarification" (not "weak", not "strong") when the mandatory-requirement gaps are all "undocumented" (this assessment can never mark anything "confirmed absent" itself), and add a question to open_questions using this exact pattern: "Have you used <requirement>? If so, where/what did you do?" — one such question per undocumented requirement. bucket in that case is "needs_clarification", never "application_ready" and never "excluded".
- bucket must NEVER be "excluded" from this assessment alone, regardless of how many requirements are undocumented -- exclusion is decided by a separate, deterministic step outside this call, based on the candidate's own prior confirmations, not by you inferring absence. If every mandatory requirement is "supported", bucket may be "application_ready" (subject to the compensation/schedule rules below); otherwise it is "needs_clarification".
- Evaluate experience, work arrangement, schedule, and compensation as four SEPARATE results. Never let one dimension's strength compensate for another's weakness.
- Compensation: compare the disclosed salary range against the candidate's target range given below — do not ask for it, it is already provided. If no salary is disclosed by the employer, status is "unverified" and bucket should be "needs_clarification" (assuming mandatory requirements are otherwise supported). If the disclosed maximum exceeds the candidate's target maximum, status is "above_target_flag_for_review" and bucket should be "needs_clarification" — never auto-exclude a role for paying more than the target. If the disclosed range overlaps the candidate's target range, status is "within_target".
- If a requirement's schedule detail (core hours, on-call, travel, overtime) is not both clearly stated and clearly acceptable, note it in open_questions rather than assuming it's fine.
- bucket is "application_ready" only if all mandatory requirements are "supported" AND there is no open question about compensation or schedule.

Candidate's target base salary range: ${target_salary_min:,} - ${target_salary_max:,} USD.

Structured, verified facts (cite by ID in `evidence` when used as evidence -- these are
pre-approved and more trustworthy than inferring from the resume text alone):
{facts_block}

Candidate resume / experience profile:
---
{resume_text}
---

Job listing:
- Title: {title}
- Employer: {employer}
- Arrangement: {arrangement}
- Location: {location}
- Core hours: {core_hours}
- Time zone: {time_zone}
- Travel required: {travel_required}
- Overtime expected: {overtime_expected}
- On-call required: {on_call_required}
- Salary range: {salary_min} - {salary_max}
- Mandatory requirements: {mandatory_requirements}
- Preferred requirements: {preferred_requirements}

Respond with JSON matching the required schema exactly.
