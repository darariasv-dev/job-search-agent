import pytest

from app.pipeline.failures import Budget, FailureClass, classify_headless_failure
from app.tools.claude_headless import HeadlessCallFailed


def test_budget_decrements_only_on_success():
    budget = Budget(total=2)
    budget.record_failure(FailureClass.TIMEOUT)
    budget.record_failure(FailureClass.RATE_LIMITED)
    budget.record_failure(FailureClass.INVALID_RESPONSE)
    budget.record_failure(FailureClass.UNAVAILABLE)
    assert budget.remaining == 2  # none of the 4 failure types consumed budget

    budget.record_success()
    assert budget.remaining == 1
    budget.record_success()
    assert budget.remaining == 0
    assert budget.has_remaining() is False


def test_budget_raises_on_success_past_exhaustion():
    budget = Budget(total=1)
    budget.record_success()
    with pytest.raises(RuntimeError):
        budget.record_success()


def test_failure_classes_matrix():
    """Section A5: timeout / rate_limited / invalid_response / unavailable each classify
    correctly from the shape of a real HeadlessCallFailed."""
    timeout_exc = HeadlessCallFailed("headless call timed out")
    assert classify_headless_failure(timeout_exc) == FailureClass.TIMEOUT

    quota_exc = HeadlessCallFailed("rate limit exceeded, try again later", likely_quota_exhausted=True)
    assert classify_headless_failure(quota_exc) == FailureClass.RATE_LIMITED

    invalid_exc = HeadlessCallFailed("fit assessment response missing required key: bucket")
    assert classify_headless_failure(invalid_exc) == FailureClass.INVALID_RESPONSE

    unavailable_exc = HeadlessCallFailed("claude binary not found on PATH")
    assert classify_headless_failure(unavailable_exc) == FailureClass.UNAVAILABLE
