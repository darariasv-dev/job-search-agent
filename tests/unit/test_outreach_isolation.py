"""Proves the outreach workflow's isolation guarantees are actively enforced, not just
documented. Two layers: Layer 1 (structural import guard) below checks every outreach module
never imports a forbidden name, regardless of whether that code path runs. Layer 2
(app/tools/offline_guard.py) is exercised directly here, proving it actually raises for a
real network call, a real model call, a real browser call, a real credential read, and a real
subprocess launch (the gap found and closed 2026-09-12 -- the named-function patches alone
never stopped a direct subprocess.run/Popen call).
"""
import socket
import subprocess

import httpx
import pytest

from app.tools import (
    browser_automation,
    claude_headless,
    credentials,
    offline_guard,
    outreach_delivery,
    outreach_lint,
)
from app.workers import (
    outreach,
    outreach_contacts,
    outreach_drafting,
    outreach_messages,
    outreach_ranking,
    outreach_response,
)
from tests.helpers.outreach_isolation import assert_module_isolated

OUTREACH_MODULES = [
    outreach_contacts, outreach_ranking, outreach_drafting, outreach_messages,
    outreach_response, outreach, outreach_lint, outreach_delivery,
]


@pytest.mark.parametrize("module", OUTREACH_MODULES, ids=[m.__name__ for m in OUTREACH_MODULES])
def test_outreach_modules_never_import_forbidden_names(module):
    assert_module_isolated(module)


def test_offline_guard_blocks_real_socket_and_httpx_calls():
    with offline_guard.offline_guard():
        with pytest.raises(offline_guard.OfflineViolation):
            socket.socket()
        with pytest.raises(offline_guard.OfflineViolation):
            httpx.get("https://example.invalid")


def test_offline_guard_blocks_claude_headless_invocation(db_conn):
    with offline_guard.offline_guard():
        with pytest.raises(offline_guard.OfflineViolation):
            claude_headless.call_headless(db_conn, "prompt", purpose="test")


def test_offline_guard_blocks_real_browser_submission():
    with offline_guard.offline_guard():
        with pytest.raises(offline_guard.OfflineViolation):
            browser_automation.submit_form("https://example.invalid", headless=True, field_values={})


def test_offline_guard_blocks_credential_read():
    with offline_guard.offline_guard():
        with pytest.raises(offline_guard.OfflineViolation):
            credentials.keyring.get_password("service", "username")


def test_offline_guard_blocks_subprocess_popen_directly():
    """The real gap found 2026-09-12: the guard patched specific named functions
    (browser_automation.submit_form, claude_headless.call_headless, etc.) but never blocked
    subprocess.Popen itself, so any OTHER code path launching a process -- a browser, a model
    CLI, an external sender, a network utility -- would have gone straight through."""
    with offline_guard.offline_guard():
        with pytest.raises(offline_guard.OfflineViolation):
            subprocess.Popen(["echo", "should never run"])


def test_offline_guard_blocks_subprocess_run_via_the_same_popen_backstop():
    """subprocess.run/call/check_output/check_call all create a Popen internally -- proves
    the backstop catches them uniformly, not just a direct Popen(...) call."""
    with offline_guard.offline_guard():
        with pytest.raises(offline_guard.OfflineViolation):
            subprocess.run(["echo", "should never run"], capture_output=True)
        with pytest.raises(offline_guard.OfflineViolation):
            subprocess.check_output(["echo", "should never run"])


def test_offline_guard_blocks_extract_form_structure_supervised():
    """The manual-CAPTCHA-hand-off browser path -- also a real browser launch, and was
    missing from the original named-function patch list."""
    with offline_guard.offline_guard():
        with pytest.raises(offline_guard.OfflineViolation):
            browser_automation.extract_form_structure_supervised("https://example.invalid")


def test_offline_guard_subprocess_backstop_releases_on_exit():
    with offline_guard.offline_guard():
        pass
    result = subprocess.run(["echo", "fine now"], capture_output=True, text=True)
    assert result.stdout.strip() == "fine now"


def test_offline_guard_releases_all_patches_on_exit():
    """Once the `with` block exits, normal (still-mocked-by-the-test-itself) behavior
    resumes -- the guard must not leak a patch past its own scope."""
    with offline_guard.offline_guard():
        pass
    # socket.socket is restored to the real class -- constructing one (without connecting)
    # must not raise OfflineViolation anymore.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.close()
