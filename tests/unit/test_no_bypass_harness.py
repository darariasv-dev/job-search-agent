"""Standing rule from the project owner, applying to every project this user
works on, not just this one: every live Claude call routes through
harness_core (ledger-recorded, cache-checked, tier-routed) -- never a bare
`claude -p` subprocess call built directly in a project's own code.

This is the mechanical guardrail for that rule (blueprint G-05b; gap 0069
found this repo had none, modeled on sibling projects'
tests/test_no_bypass_harness.py). Adapted, not copy-pasted: this repo's real
code doesn't build a literal `["claude", ...]` list -- app/tools/claude_headless.py
holds the binary name in a constant (`CLAUDE_BINARY = "claude"`) and interpolates
it into the argv list elsewhere. A regex tuned only to a literal string next to a
comma would silently pass here and catch nothing (verified: it does not match
`CLAUDE_BINARY = "claude"` at all -- no trailing comma on that line). This
version matches BOTH shapes: a literal `"claude"` element inside a list/tuple,
and a bare `= "claude"` assignment -- either is a real binary-name
construction, wherever it appears.

app/tools/claude_headless.py is this project's one disclosed, deliberate
exception (needs real WebSearch/WebFetch tool access the harness router's
fixed `--restricted` flags don't allow -- see this repo's own CLAUDE.md).

Deliberately NOT a whole-file exclusion (harness-adoption-planning's review
correctly flagged that as too coarse: a second, unrelated bypass added
anywhere else in that same file would slip through uncaught). The regex below
matches exactly one real line in this file today
(`CLAUDE_BINARY = "claude"`, the disclosed binary-name constant) -- only that
EXACT line content is excluded by name below, not the file wholesale. Every
other line in claude_headless.py, including any future addition to it, is
still scanned like any other file.
"""
import re
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).parent.parent.parent / "app"
DISCLOSED_EXCEPTION = PACKAGE_ROOT / "tools" / "claude_headless.py"
# The exact disclosed line, not a file-level exclusion -- see module docstring.
DISCLOSED_EXCEPTION_LINE = 'CLAUDE_BINARY = "claude"'

# Matches the literal binary name as a Python string, either as a list/tuple
# element (`"claude",` / `"claude")`) or as a variable assignment (`= "claude"`).
# Deliberately does not match the bare word "claude" in prose/docstrings/comments
# without the quoting+assignment/list shape -- this is about a real binary-name
# construction, not every mention of the word.
_DIRECT_INVOCATION_RE = re.compile(r'["\']claude["\']\s*(?:,|\))|=\s*["\']claude["\']')


class NoBypassHarnessTests(unittest.TestCase):
    def test_app_package_exists_and_has_files(self):
        files = sorted(PACKAGE_ROOT.rglob("*.py"))
        self.assertTrue(files, f"no .py files found under {PACKAGE_ROOT} -- package not built yet")

    def test_disclosed_exception_file_actually_exists(self):
        # If this file ever gets renamed/removed, the exclusion below would
        # silently stop excluding anything real -- fail loudly instead.
        self.assertTrue(
            DISCLOSED_EXCEPTION.is_file(),
            f"{DISCLOSED_EXCEPTION} does not exist -- update this test's exclusion "
            "and this repo's own CLAUDE.md if the disclosed exception moved or was removed",
        )

    def test_no_line_outside_the_one_disclosed_exception_constructs_a_direct_claude_cli_command(self):
        offenders = []
        for path in sorted(PACKAGE_ROOT.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if path == DISCLOSED_EXCEPTION and line.strip() == DISCLOSED_EXCEPTION_LINE:
                    continue
                if _DIRECT_INVOCATION_RE.search(line):
                    offenders.append(f"{path.relative_to(PACKAGE_ROOT.parent)}:{lineno}: {line.strip()}")
        self.assertFalse(
            offenders,
            "Found a direct claude-CLI command construction outside the one disclosed "
            "exception line (app/tools/claude_headless.py's CLAUDE_BINARY constant) -- "
            "every other live call must go through app.pipeline.router.call_model instead:\n"
            + "\n".join(offenders),
        )

    def test_disclosed_exception_itself_still_builds_the_binary_name_as_expected(self):
        # A real, narrow positive control: confirms the regex actually matches real
        # code shape, not just that it happens to match nothing everywhere else.
        text = DISCLOSED_EXCEPTION.read_text(encoding="utf-8")
        matches = [line for line in text.splitlines() if _DIRECT_INVOCATION_RE.search(line)]
        self.assertTrue(
            matches,
            f"{DISCLOSED_EXCEPTION} no longer contains a claude-binary construction matching "
            "this regex -- either the regex needs updating or the exception is stale",
        )


if __name__ == "__main__":
    unittest.main()
