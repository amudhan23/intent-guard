"""Inputs and outputs of the rule engine. Everything here is plain data; the engine is pure."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from ..policy.schema import EffectiveAgent, Policy


@dataclass(frozen=True)
class ActionIn:
    agent_id: str
    action_type: str
    amount: int
    currency: str
    counterparty: str
    rail: str
    idempotency_key: str
    intent_id: Optional[str] = None
    counterparty_category: Optional[str] = None
    metadata: dict = field(default_factory=dict)

    @property
    def booking_dates(self) -> Optional[list[str]]:
        d = self.metadata.get("dates") if isinstance(self.metadata, dict) else None
        if isinstance(d, list) and len(d) == 2 and all(isinstance(x, str) for x in d):
            return sorted(d)
        return None


@dataclass(frozen=True)
class IntentSnap:
    id: str
    agent_id: str
    expected_total: int
    currency: str
    expected_counterparties: list[str]
    counterparties_closed: bool
    deadline: Optional[datetime]
    status: str


@dataclass(frozen=True)
class LedgerSnapshot:
    """Amount already consumed (captured + pending + held) per window, before this action."""

    used_day: int = 0
    used_week: int = 0
    used_month: int = 0
    used_intent: int = 0
    # v2: the same agent's spend at this counterparty, and the whole tenant's spend
    used_cp_day: int = 0
    used_cp_week: int = 0
    used_cp_month: int = 0
    used_tenant_day: int = 0
    used_tenant_week: int = 0
    used_tenant_month: int = 0


@dataclass(frozen=True)
class HistorySnapshot:
    actions_last_minute: int = 0
    actions_last_hour: int = 0
    actions_last_day: int = 0
    distinct_counterparties_today: frozenset = frozenset()
    new_counterparties_today: frozenset = frozenset()  # first seen today, not on the allow list
    seen_before_today: frozenset = frozenset()
    known_counterparties: frozenset = frozenset()  # approved by a human (FR-7)
    # Non-denied decisions inside the duplicate window: (decision_id, counterparty, amount)
    recent_similar: tuple = ()
    # Non-denied bookings under the same intent: (decision_id, [start, end])
    intent_bookings: tuple = ()


@dataclass(frozen=True)
class EvalContext:
    action: ActionIn
    agent: EffectiveAgent
    policy: Policy
    now: datetime
    intent: Optional[IntentSnap] = None
    tenant_frozen: bool = False
    agent_frozen: bool = False
    ledger: LedgerSnapshot = LedgerSnapshot()
    history: HistorySnapshot = HistorySnapshot()


@dataclass
class Reason:
    rule: str
    message: str
    matched: Any = None

    def as_dict(self) -> dict:
        return {"rule": self.rule, "message": self.message, "matched": self.matched}


@dataclass
class Evaluation:
    outcome: str  # allow | hold | deny
    reasons: list[Reason] = field(default_factory=list)
    tier: Optional[str] = None
    approvals_required: int = 0
    eligible_approvers: list[str] = field(default_factory=list)
    remaining: dict = field(default_factory=dict)  # window -> remaining after this action
    stopped_at: Optional[str] = None  # the step that produced a deny

    def as_reasons(self) -> list[dict]:
        return [r.as_dict() for r in self.reasons]
