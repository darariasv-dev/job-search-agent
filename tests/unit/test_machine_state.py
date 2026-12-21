"""app.tools.machine_state: read-only probes, degrade to allow-with-reason, never crash."""
from unittest.mock import patch

from app.tools import machine_state as ms


def test_awake_when_unlocked_and_active():
    with patch.object(ms, "screen_locked", return_value=False), patch.object(ms, "user_session_active", return_value=True):
        ok, why = ms.machine_is_awake()
    assert ok is True and "unlocked" in why and "active" in why


def test_locked_screen_blocks():
    with patch.object(ms, "screen_locked", return_value=True), patch.object(ms, "user_session_active", return_value=True):
        ok, why = ms.machine_is_awake()
    assert ok is False and "locked" in why


def test_inactive_session_blocks():
    with patch.object(ms, "screen_locked", return_value=False), patch.object(ms, "user_session_active", return_value=False):
        ok, why = ms.machine_is_awake()
    assert ok is False and "no active user session" in why


def test_unknown_probes_allow_with_reason():
    with patch.object(ms, "screen_locked", return_value=None), patch.object(ms, "user_session_active", return_value=None):
        ok, why = ms.machine_is_awake()
    assert ok is True and "unknown" in why


def test_probe_failures_never_crash():
    with patch.object(ms, "_run", return_value=None):
        assert ms.screen_locked() in (None, False) or ms.screen_locked() is None
        assert ms.user_session_active() is None


def test_keep_awake_is_a_noop_without_caffeinate():
    with patch.object(ms.shutil, "which", return_value=None):
        with ms.keep_awake() as started:
            assert started is False
