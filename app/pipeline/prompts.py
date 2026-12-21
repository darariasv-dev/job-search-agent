"""Loader for this project's versioned prompt files under prompts/ (Section D, 2026-09-12).
Same "versioned + content-hashed" convention as every other policy file (role_taxonomy.json,
scoring_policy.v1.json, policy/sources.yaml) -- a prompt's content_hash is one of the two
fields app.pipeline.cache.compute_cache_key reserved space for (prompt_hash), so a prompt
edit invalidates exactly the cache entries it should and none it shouldn't.

Extracted from app/workers/fit.py's own inline triple-quoted template strings (no wording
changed -- diffed byte-identical against the extracted files at extraction time) so both the
existing production call site and app.pipeline.router's new one load the exact same prompt
text from one place, not two copies that can drift."""
from __future__ import annotations

import hashlib
from pathlib import Path

PROMPTS_DIR = Path("prompts")


def load_prompt(name: str, version: str = "v1", prompts_dir: Path = PROMPTS_DIR) -> tuple[str, str]:
    """Returns (text, content_hash) for prompts/<name>.<version>.md. Raises FileNotFoundError
    if the file doesn't exist -- a missing prompt is a real bug, never silently defaulted."""
    path = prompts_dir / f"{name}.{version}.md"
    text = path.read_text()
    return text, hashlib.sha256(text.encode()).hexdigest()
