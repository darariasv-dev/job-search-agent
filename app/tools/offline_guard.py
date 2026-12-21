"""Active, enforced offline-isolation guard (2026-09-11, outreach workflow MVP; subprocess
backstop added 2026-09-12 after a real gap was found). Two layers exist for this feature: a
structural import guard (tests/helpers/outreach_isolation.py, catches a forbidden import
regardless of whether that code path ever runs -- same pattern already proven in
tests/unit/test_recon.py) and this runtime monkeypatch guard, which catches what the
structural check cannot: an inline call reached through some indirection.

This module is production code, not test-only, because scripts/demo_outreach.py needs the
same active protection the tests do -- not a docstring promise, an enforced one. It is exempt
from its own structural guard by necessity: it exists specifically to reach into
browser_automation/claude_headless/credentials/httpx/subprocess and intercept them, so it
must import them; the outreach domain modules must not.

**What this guard actually is, stated plainly**: an application-level monkeypatch of specific
Python callables (stdlib network/process primitives, plus this project's own real-network and
real-process entry points). It is NOT an operating-system sandbox, a container, a seccomp
filter, or any other kernel-enforced boundary, and it does not defend against arbitrary code
execution. A sufficiently low-level bypass -- a compiled C extension calling execve directly,
os.fork combined with a raw syscall, ctypes into libc, or any code path that reaches a process
or network primitive this guard does not know about -- would not be caught. What it DOES
reliably catch: every network/process/model/credential path this codebase's own dependencies
(the stdlib socket/subprocess/smtplib/urllib modules, httpx, Playwright, and this project's
own claude_headless/browser_automation/credentials modules) actually use, because
subprocess.Popen specifically is the single low-level primitive that subprocess.run/call/
check_output/check_call and Playwright's own browser launcher all funnel through -- patching
it there is a structural backstop for "some other, not-yet-imagined code path reaches a
process launch," not just the named functions patched below.

Section F (2026-09-12): the generic stdlib/httpx/subprocess.Popen layer is now
harness_core.guards.network_guard -- this module composes its own project-specific patches
(browser-automation, headless-Claude, credentials) on top of that generic layer's yielded
ExitStack, rather than re-implementing it.
"""
from __future__ import annotations

import contextlib
from typing import Iterator
from unittest.mock import patch

from harness_core.guards import OfflineViolation, network_guard

__all__ = ["OfflineViolation", "offline_guard"]


def _blocked(what: str):
    def _raise(*args, **kwargs):
        raise OfflineViolation(what)
    return _raise


@contextlib.contextmanager
def offline_guard() -> Iterator[None]:
    """Blocks, for the duration of the `with` block: raw sockets, urllib, smtplib, httpx
    (via harness_core.guards.network_guard's generic layer); PLUS this project's own real
    browser-automation and headless-Claude entry points, and credential-store reads/writes --
    each replaced with a callable that raises OfflineViolation naming exactly what was
    attempted, so a caller sees precisely which boundary was crossed."""
    from app.tools import browser_automation, claude_headless, credentials

    with network_guard() as stack:
        # Named-function patches stay as a second layer even though network_guard's own
        # subprocess.Popen patch already blocks their actual process launch -- a caller
        # hitting one of these gets a clearer, more specific error naming the real
        # higher-level action attempted, rather than a generic "a process was launched"
        # message.
        stack.enter_context(patch.object(browser_automation, "submit_form", side_effect=_blocked("browser_automation.submit_form (real submission)")))
        stack.enter_context(patch.object(browser_automation, "fill_form", side_effect=_blocked("browser_automation.fill_form (real browser)")))
        stack.enter_context(patch.object(browser_automation, "extract_form_structure", side_effect=_blocked("browser_automation.extract_form_structure (real browser)")))
        stack.enter_context(patch.object(browser_automation, "extract_form_structure_supervised", side_effect=_blocked("browser_automation.extract_form_structure_supervised (real browser, manual hand-off)")))

        stack.enter_context(patch.object(claude_headless, "call_headless", side_effect=_blocked("claude_headless.call_headless (real model call)")))
        stack.enter_context(patch.object(claude_headless, "call_headless_web", side_effect=_blocked("claude_headless.call_headless_web (real model call)")))

        stack.enter_context(patch.object(credentials.keyring, "get_password", side_effect=_blocked("credentials keyring.get_password (account credential read)")))
        stack.enter_context(patch.object(credentials.keyring, "set_password", side_effect=_blocked("credentials keyring.set_password (account credential write)")))

        yield
