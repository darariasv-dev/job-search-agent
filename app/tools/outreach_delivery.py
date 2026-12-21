"""The fake delivery adapter (2026-09-11, outreach workflow MVP). This is the ONLY place a
"send" conceptually happens for outreach, and it never sends anything real -- no
httpx/requests/smtplib/playwright import anywhere in this file, checked both structurally
(tests/unit/test_outreach_isolation.py) and at runtime (app/tools/offline_guard.py would
catch a violation here too even if the structural check were ever bypassed).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional


@dataclass
class SimulatedDeliveryResult:
    simulated: bool
    channel: str
    delivered_at: str
    label: str = "SIMULATED DELIVERY — no real message was ever sent"


def simulate_delivery(contact: dict, channel: str, message_text: str, as_of: Optional[datetime] = None) -> SimulatedDeliveryResult:
    """A future real adapter's result would need a DIFFERENT dataclass, not this one with
    `simulated` flipped to False -- a simulated result can never be mistaken for a real one by
    type alone, only by inspecting a field on the same shape."""
    as_of = as_of or datetime.now(timezone.utc)
    return SimulatedDeliveryResult(simulated=True, channel=channel, delivered_at=as_of.isoformat())
