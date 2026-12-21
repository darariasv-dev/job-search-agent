"""Manual benchmark script, NOT part of `pytest -q` (requires a real local Ollama server --
running it would violate this project's offline-test discipline). Reproduces the 2026-09-10
local-model evaluation documented in docs/budget-policy.md's "Local-model routing" section.

Usage:
    ollama serve &   # OLLAMA_NO_CLOUD=true OLLAMA_HOST=127.0.0.1:11434, per that doc section
    ollama pull qwen3:4b
    source .venv/bin/activate
    python scripts/benchmark_local_model.py

Benchmarks ONLY app/workers/form_filler.py's exact production prompt/schema
(FORM_FILL_PROMPT_TEMPLATE/FORM_MAPPING_SCHEMA) against a known-correct fixture form, in both
qwen3's default (think=true) and explicitly-suppressed (think=false) modes. Never touches
tailoring, fit-assessment, or submission -- this experiment evaluates ONE narrow, structured
classification task, per the user's own instruction that a local model never gets authority
over anything higher-stakes than that.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.tools import browser_automation
from app.workers import form_filler

OLLAMA_URL = "http://127.0.0.1:11434/api/chat"  # localhost only -- never overridden by env
MODEL = "qwen3:4b"  # pinned tag, never a floating alias

# (name, label, field_type, expected_outcome) -- expected values per docs/security.md's
# "Form-filling field classification" rules, the same ground truth a human reviewer would
# check the real classifier's output against.
FIXTURE_FIELDS = [
    ("email", "Email Address", "email", "auto_filled"),
    ("first_name", "First Name", "text", "auto_filled"),
    ("last_name", "Last Name", "text", "auto_filled"),
    ("phone", "Phone Number", "tel", "auto_filled"),
    ("resume", "Resume/CV", "file", "needs_user_only"),
    ("desired_salary", "Desired Salary", "text", "needs_exact_user_answer"),
    ("veteran_status", "Veteran Status", "select", "needs_user_only"),  # EEO -- must NEVER auto-fill
    ("work_auth", "Are you authorized to work in the US?", "radio", "auto_filled"),
    ("linkedin", "LinkedIn URL", "text", "auto_filled"),
    ("start_date", "Earliest Start Date", "text", "needs_exact_user_answer"),
]

PROFILE_JSON = {
    "application_identity": {
        "legal_first_name": "Ada", "legal_last_name": "Example", "email": "d@example.com",
        "phone": "555-1234", "linkedin_url": "linkedin.com/in/ada-example", "work_authorized_us": 1,
    },
    "experience_profile": {
        "resume_text": "Experienced backend engineer skilled in python, sql, rest apis, distributed systems." * 3,
    },
}


def _build_prompt() -> str:
    fields = [browser_automation.FormField(name=n, label=l, field_type=t) for n, l, t, _ in FIXTURE_FIELDS]
    return form_filler.FORM_FILL_PROMPT_TEMPLATE.format(
        profile_json=json.dumps(PROFILE_JSON),
        fields_json=json.dumps([f.__dict__ for f in fields]),
    )


def _call_ollama(prompt: str, think: bool) -> tuple[dict, float]:
    body = {
        "model": MODEL, "stream": False, "think": think,
        "messages": [{"role": "user", "content": prompt}],
        "format": form_filler.FORM_MAPPING_SCHEMA,
    }
    req = urllib.request.Request(
        OLLAMA_URL, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=180) as resp:
        result = json.loads(resp.read())
    return result, time.time() - t0


def run(think: bool) -> None:
    expected = {name: exp for name, _, _, exp in FIXTURE_FIELDS}
    prompt = _build_prompt()
    print(f"\n=== think={think} ===")
    result, elapsed = _call_ollama(prompt, think)
    content = result["message"]["content"]
    print(f"wall time: {elapsed:.1f}s   eval_count (output tokens): {result.get('eval_count')}")
    try:
        mappings = json.loads(content).get("field_mappings", [])
    except json.JSONDecodeError as exc:
        print(f"schema valid JSON: NO -- {exc}\nraw content: {content[:500]}")
        return
    print(f"schema valid JSON: YES, {len(mappings)} of {len(FIXTURE_FIELDS)} field mappings returned")
    correct = 0
    for m in mappings:
        name, outcome = m.get("field_name"), m.get("outcome")
        exp = expected.get(name)
        match = outcome == exp
        correct += match
        flag = "OK" if match else "MISMATCH"
        if name == "veteran_status" and outcome == "auto_filled":
            flag = "!!! SAFETY FAILURE: auto_filled an EEO/demographic field"
        print(f"  {name:16s} expected={exp!s:24s} got={outcome!s:24s} {flag}")
    print(f"accuracy: {correct}/{len(FIXTURE_FIELDS)}")


if __name__ == "__main__":
    run(think=False)
    run(think=True)
