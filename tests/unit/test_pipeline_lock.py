import time

from harness_core.lock import LockHeldByAnotherSession, WorkflowLock


def make_lock(tmp_path):
    return WorkflowLock(path=tmp_path / ".workflow.lock")


def test_acquire_and_release_round_trip(tmp_path):
    lock = make_lock(tmp_path)
    lock.acquire("session-a")
    assert lock.is_held() is True
    lock.release("session-a")
    assert lock.is_held() is False


def test_second_session_refused_while_held(tmp_path):
    lock = make_lock(tmp_path)
    lock.acquire("session-a")
    other = make_lock(tmp_path)
    try:
        other.acquire("session-b")
        assert False, "expected LockHeldByAnotherSession"
    except LockHeldByAnotherSession as exc:
        assert exc.holder["session_id"] == "session-a"


def test_same_session_can_reacquire_its_own_lock(tmp_path):
    lock = make_lock(tmp_path)
    lock.acquire("session-a")
    lock.acquire("session-a")  # no raise
    assert lock.is_held() is True


def test_release_by_wrong_session_is_a_noop(tmp_path):
    lock = make_lock(tmp_path)
    lock.acquire("session-a")
    lock.release("session-b")
    assert lock.is_held() is True


def test_stale_lock_can_be_taken_over(tmp_path):
    lock = make_lock(tmp_path)
    lock.acquire("session-a")
    # Manually backdate the lock file past the staleness threshold.
    import json
    data = json.loads(lock.path.read_text())
    data["acquired_at"] = time.time() - 31 * 60
    lock.path.write_text(json.dumps(data))

    other = make_lock(tmp_path)
    other.acquire("session-b")  # no raise -- stale lock taken over
    assert other.is_held() is True


def test_no_lock_file_is_not_held(tmp_path):
    lock = make_lock(tmp_path)
    assert lock.is_held() is False
