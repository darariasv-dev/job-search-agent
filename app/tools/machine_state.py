"""Is this machine on, awake and unlocked? (User policy 2026-09-13: the agent may fill an
application on the user's behalf "as long as the computer is active and on".) Read-only
probes of macOS state; every probe failure degrades to "unknown -> allow" with the reason
returned, never to a crash, and nothing here changes a system setting. `keep_awake` wraps a
long step in `caffeinate -i` so the machine does not idle-sleep mid-fill."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from typing import Optional

PROBE_TIMEOUT_SECONDS = 5


def _run(cmd: list[str]) -> Optional[str]:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


def screen_locked() -> Optional[bool]:
    """True/False when determinable (macOS), None when unknown."""
    if sys.platform != "darwin":
        return None
    text = _run(["ioreg", "-n", "Root", "-d1", "-a"])
    if text is None:
        return None
    if "CGSSessionScreenIsLocked" not in text:
        return False
    idx = text.find("CGSSessionScreenIsLocked")
    tail = text[idx: idx + 200].lower()
    return "<true/>" in tail or ">true<" in tail or "= true" in tail or "yes" in tail


def user_session_active() -> Optional[bool]:
    """macOS power assertions report `UserIsActive 1` while the console user is active
    (display on, recent input). None when the probe is unavailable."""
    if sys.platform != "darwin":
        return None
    text = _run(["pmset", "-g", "assertions"])
    if text is None:
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("UserIsActive"):
            parts = stripped.split()
            return len(parts) >= 2 and parts[1] == "1"
    return None


def machine_is_awake() -> tuple[bool, str]:
    """(ok, reason). Blocks only on a POSITIVE finding that the machine is not usable (screen
    locked, or user session reported inactive); unknown probes allow, with the reason saying so."""
    locked = screen_locked()
    if locked is True:
        return False, "screen is locked"
    active = user_session_active()
    if active is False:
        return False, "no active user session (display asleep or user idle)"
    parts = []
    parts.append("screen unlocked" if locked is False else "lock state unknown")
    parts.append("user session active" if active is True else "session activity unknown")
    return True, ", ".join(parts)


@contextmanager
def keep_awake(reason: str = "agent-attended form fill"):
    """Runs `caffeinate -i -w <our pid>` for the duration of the block (prevents idle sleep
    only; never prevents the user from sleeping/locking on purpose). No-op without caffeinate."""
    binary = shutil.which("caffeinate")
    proc = None
    if binary is not None:
        try:
            proc = subprocess.Popen([binary, "-i", "-w", str(os.getpid())], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            proc = None
    try:
        yield proc is not None
    finally:
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass
