"""Caught live 2026-09-13: a supervised fill stopped with SIGTERM left .workflow.lock held by
a dead pid, and the next run was refused as "not stale" for 30 minutes because staleness was
elapsed time only. Two fixes, both pinned here: (1) a lock whose holder pid is not alive is
stale immediately; (2) SIGTERM while the lock is held releases it on the way out."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from harness_core.lock import LockHeldByAnotherSession, WorkflowLock, _pid_alive


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid  # reaped: guaranteed not running right now


def _write_lock(path: Path, pid: int, age_seconds: float = 0.0) -> None:
    path.write_text(json.dumps({"session_id": "other-session", "pid": pid, "paths": [], "acquired_at": time.time() - age_seconds}))


def test_pid_alive_probe():
    assert _pid_alive(os.getpid()) is True
    assert _pid_alive(_dead_pid()) is False


def test_lock_held_by_a_dead_pid_is_stale_immediately_and_taken_over(tmp_path):
    lock = WorkflowLock(path=tmp_path / ".workflow.lock")
    _write_lock(lock.path, _dead_pid(), age_seconds=5)  # fresh by time, dead by pid
    assert lock.is_held() is False
    lock.acquire("session-b")  # no LockHeldByAnotherSession
    assert json.loads(lock.path.read_text())["session_id"] == "session-b"


def test_lock_held_by_a_live_pid_is_still_refused_until_the_time_limit(tmp_path):
    lock = WorkflowLock(path=tmp_path / ".workflow.lock")
    _write_lock(lock.path, os.getpid(), age_seconds=5)  # this very process: alive
    assert lock.is_held() is True
    try:
        lock.acquire("session-b")
    except LockHeldByAnotherSession as exc:
        assert exc.holder["pid"] == os.getpid()
    else:
        raise AssertionError("a live holder's fresh lock must be refused")
    _write_lock(lock.path, os.getpid(), age_seconds=31 * 60)  # alive but past the time limit
    assert lock.is_held() is False


def test_clear_if_stale_removes_only_a_stale_lock(tmp_path):
    lock = WorkflowLock(path=tmp_path / ".workflow.lock")
    assert lock.clear_if_stale() is None  # no file
    _write_lock(lock.path, os.getpid())
    assert lock.clear_if_stale() is None and lock.path.exists()  # live holder kept
    dead = _dead_pid()
    _write_lock(lock.path, dead)
    removed = lock.clear_if_stale()
    assert removed["pid"] == dead and not lock.path.exists()


def test_sigterm_while_holding_the_lock_releases_it(tmp_path):
    lock_path = tmp_path / ".workflow.lock"
    code = (
        "import sys, time, pathlib; sys.path.insert(0, %r)\n"
        "from harness_core.lock import workflow_lock\n"
        "with workflow_lock('term-test', path=pathlib.Path(%r)):\n"
        "    print('held', flush=True)\n"
        "    time.sleep(30)\n"
    ) % (str(Path.cwd()), str(lock_path))
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "held"
    assert lock_path.exists()
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=10)
    assert proc.returncode == 128 + signal.SIGTERM or proc.returncode == -signal.SIGTERM
    assert not lock_path.exists(), "SIGTERM must release the lock on the way out"
