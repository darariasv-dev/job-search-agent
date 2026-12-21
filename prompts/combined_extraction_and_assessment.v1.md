You are extracting hiring requirements from a real job posting's FULL description AND assessing fit against a candidate profile, in ONE pass. Do not invent a requirement, or a number, that isn't present in the text below.

First, read the full description and identify:
- mandatory requirements: short phrases for skills/experience/qualifications stated as required or a minimum (e.g. "5+ years of Python", "AWS experience").
- preferred requirements: short phrases for skills/experience described as preferred, a plus, or nice-to-have.
- the disclosed base salary range, if explicitly stated anywhere in the text (plain integers, no currency symbols/commas; null if not disclosed).

Then assess each requirement you identified, and the four fit dimensions, against the candidate's resume and structured facts below. You have exactly TWO possible statuses per requirement -- never a third:

- "supported": the resume/facts provide evidence for this requirement. Set `confidence` to "direct" if the evidence names the same skill/tool/experience, or "transferable" if it shows closely related but not identical evidence.
- "undocumented": there is no evidence either way in the resume/facts. This is NOT a negative finding. **You must never conclude a requirement is absent from the candidate's real background merely because the resume doesn't mention it.** Only a human's own explicit confirmation can establish that a requirement is truly not met, and that confirmation is handled entirely outside this assessment.

Rules you must follow:
- Evaluate mandatory and preferred requirements separately, each requirement independently.
- An "undocumented" mandatory requirement does NOT force bucket="excluded" — set experience_fit.status to "needs_clarification" and add a question to open_questions using this exact pattern: "Have you used <requirement>? If so, where/what did you do?" — one per undocumented requirement.
- bucket must NEVER be "excluded" from this assessment alone -- exclusion is decided by a separate, deterministic step outside this call. If every mandatory requirement is "supported", bucket may be "application_ready" (subject to the compensation/schedule rules below); otherwise it is "needs_clarification".
- Evaluate experience, work arrangement, schedule, and compensation as four SEPARATE results. Never let one dimension's strength compensate for another's weakness.
- Compensation: compare the disclosed salary range you extracted against the candidate's target range given below. If no salary is disclosed anywhere in the text, status is "unverified" and bucket should be "needs_clarification" (assuming mandatory requirements are otherwise supported). If the disclosed maximum exceeds the candidate's target maximum, status is "above_target_flag_for_review" and bucket should be "needs_clarification" — never auto-exclude a role for paying more than the target. If the disclosed range overlaps the target range, status is "within_target".
- If a schedule detail (core hours, on-call, travel, overtime) is not both clearly stated and clearly acceptable, note it in open_questions rather than assuming it's fine.
- bucket is "application_ready" only if all mandatory requirements are "supported" AND there is no open question about compensation or schedule.

Candidate's target base salary range: ${target_salary_min:,} - ${target_salary_max:,} USD.

Structured, verified facts (cite by ID in `evidence` when used as evidence -- these are
pre-approved and more trustworthy than inferring from the resume text alone):
{facts_block}

Candidate resume / experience profile:
---
{resume_text}
---

Job posting:
- Title: {title}
- Employer: {employer}
- Arrangement: {arrangement}
- Location: {location}
- Core hours: {core_hours}
- Time zone: {time_zone}
- Travel required: {travel_required}
- Overtime expected: {overtime_expected}
- On-call required: {on_call_required}

Full description (may contain HTML markup -- read through it; this is your ONLY source for requirements and salary, do not use any list given elsewhere):
---
{description}
---

Respond with JSON matching the required schema exactly.
