"""Budget ledger: reservations, captures, releases and window totals.

Every function here runs inside the caller's transaction. Lock order is fixed everywhere
(FR-6, section 6): agent row, then intent row, then tenant row (receipt sequence).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from .db.models import Action, Agent, Decision, Intent, KnownCounterparty, LedgerEntry
from .engine.types import HistorySnapshot, LedgerSnapshot
from .engine.rules import window_keys

CONSUMING_STATES = ("pending", "held", "captured", "settled", "refunded")


def lock_agent(session: Session, tenant_id: str, agent_id: str, create: bool = True) -> Optional[Agent]:
    """Row-lock the agent (creating the row if it is the first time we see it)."""
    if create:
        stmt = pg_insert(Agent).values(
            id=f"{tenant_id}:{agent_id}", tenant_id=tenant_id, agent_id=agent_id,
            created_at=datetime.now().astimezone(),
        ).on_conflict_do_nothing(index_elements=["tenant_id", "agent_id"])
        session.execute(stmt)
    return session.execute(
        select(Agent).where(Agent.tenant_id == tenant_id, Agent.agent_id == agent_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()


def lock_intent(session: Session, tenant_id: str, intent_id: str) -> Optional[Intent]:
    return session.execute(
        select(Intent).where(Intent.tenant_id == tenant_id, Intent.id == intent_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _window_sum(session: Session, tenant_id: str, agent_id: str, column, key: str) -> int:
    return int(session.execute(
        select(func.coalesce(func.sum(LedgerEntry.signed_amount), 0)).where(
            LedgerEntry.tenant_id == tenant_id, LedgerEntry.agent_id == agent_id, column == key
        )
    ).scalar_one())


def intent_sum(session: Session, tenant_id: str, intent_id: str) -> int:
    return int(session.execute(
        select(func.coalesce(func.sum(LedgerEntry.signed_amount), 0)).where(
            LedgerEntry.tenant_id == tenant_id, LedgerEntry.intent_id == intent_id
        )
    ).scalar_one())


def _cp_sum(session: Session, tenant_id: str, agent_id: str, counterparty: str, column, key: str) -> int:
    return int(session.execute(
        select(func.coalesce(func.sum(LedgerEntry.signed_amount), 0)).where(
            LedgerEntry.tenant_id == tenant_id, LedgerEntry.agent_id == agent_id,
            func.lower(LedgerEntry.counterparty) == counterparty.lower(), column == key
        )
    ).scalar_one())


def _tenant_sum(session: Session, tenant_id: str, column, key: str) -> int:
    return int(session.execute(
        select(func.coalesce(func.sum(LedgerEntry.signed_amount), 0)).where(LedgerEntry.tenant_id == tenant_id, column == key)
    ).scalar_one())


def ledger_snapshot(session: Session, tenant_id: str, agent_id: str, keys: tuple[str, str, str],
                    intent_id: Optional[str], counterparty: Optional[str] = None, tenant_wide: bool = False) -> LedgerSnapshot:
    day, week, month = keys
    snap = dict(
        used_day=_window_sum(session, tenant_id, agent_id, LedgerEntry.window_day, day),
        used_week=_window_sum(session, tenant_id, agent_id, LedgerEntry.window_week, week),
        used_month=_window_sum(session, tenant_id, agent_id, LedgerEntry.window_month, month),
        used_intent=intent_sum(session, tenant_id, intent_id) if intent_id else 0,
    )
    if counterparty:
        snap.update(used_cp_day=_cp_sum(session, tenant_id, agent_id, counterparty, LedgerEntry.window_day, day),
                    used_cp_week=_cp_sum(session, tenant_id, agent_id, counterparty, LedgerEntry.window_week, week),
                    used_cp_month=_cp_sum(session, tenant_id, agent_id, counterparty, LedgerEntry.window_month, month))
    if tenant_wide:
        snap.update(used_tenant_day=_tenant_sum(session, tenant_id, LedgerEntry.window_day, day),
                    used_tenant_week=_tenant_sum(session, tenant_id, LedgerEntry.window_week, week),
                    used_tenant_month=_tenant_sum(session, tenant_id, LedgerEntry.window_month, month))
    return LedgerSnapshot(**snap)


def totals(session: Session, tenant_id: str, agent_id: str, now: datetime, tz: str) -> dict:
    """Captured, pending and held totals per window for GET /v1/ledger/{agent_id}."""
    day, week, month = window_keys(now, tz)
    out: dict = {"windows": {"day": day, "week": week, "month": month}}
    for name, col, lcol, key in (("daily", Decision.window_day, LedgerEntry.window_day, day),
                                 ("weekly", Decision.window_week, LedgerEntry.window_week, week),
                                 ("monthly", Decision.window_month, LedgerEntry.window_month, month)):
        rows = session.execute(
            select(Decision.state, func.coalesce(func.sum(Decision.reserved_amount), 0),
                   func.coalesce(func.sum(Decision.captured_amount), 0),
                   func.coalesce(func.sum(Decision.refunded_amount), 0))
            .where(Decision.tenant_id == tenant_id, Decision.agent_id == agent_id, col == key)
            .group_by(Decision.state)
        ).all()
        agg = {"captured": 0, "pending": 0, "held": 0, "refunded": 0}
        for state, reserved, captured, refunded in rows:
            if state == "pending":
                agg["pending"] += int(reserved)
            elif state == "held":
                agg["held"] += int(reserved)
            elif state in ("captured", "settled", "refunded"):
                agg["captured"] += int(captured)
                agg["refunded"] += int(refunded)
        agg["consumed"] = _window_sum(session, tenant_id, agent_id, lcol, key)
        out[name] = agg
    return out


def history_snapshot(session: Session, tenant_id: str, agent_id: str, now: datetime, keys: tuple[str, str, str],
                     intent_id: Optional[str], dup_window_minutes: int, allow_list: list[str]) -> HistorySnapshot:
    day = keys[0]
    base = select(Decision).where(Decision.tenant_id == tenant_id, Decision.agent_id == agent_id)

    def count_since(delta: timedelta) -> int:
        return int(session.execute(
            select(func.count()).select_from(Action).where(
                Action.tenant_id == tenant_id, Action.agent_id == agent_id, Action.created_at >= now - delta
            )
        ).scalar_one())

    today_cps = {
        r[0].lower() for r in session.execute(
            select(Decision.counterparty).where(Decision.tenant_id == tenant_id, Decision.agent_id == agent_id,
                                                Decision.window_day == day).distinct()
        ).all()
    }
    before_today = {
        r[0].lower() for r in session.execute(
            select(Decision.counterparty).where(Decision.tenant_id == tenant_id, Decision.agent_id == agent_id,
                                                Decision.window_day < day).distinct()
        ).all()
    }
    known = {
        r[0].lower() for r in session.execute(
            select(KnownCounterparty.counterparty).where(KnownCounterparty.tenant_id == tenant_id,
                                                         KnownCounterparty.agent_id == agent_id)
        ).all()
    }
    allow_l = {x.lower() for x in allow_list}
    new_today = {c for c in today_cps if c not in before_today and c not in known and c not in allow_l}

    recent = session.execute(
        base.where(Decision.outcome != "deny", Decision.decided_at >= now - timedelta(minutes=dup_window_minutes))
        .order_by(Decision.decided_at.desc())
    ).scalars().all()
    recent_similar = tuple((d.id, d.counterparty, d.amount) for d in recent)

    bookings: tuple = ()
    if intent_id:
        rows = session.execute(
            base.where(Decision.intent_id == intent_id, Decision.outcome != "deny", Decision.booking_dates.is_not(None))
        ).scalars().all()
        bookings = tuple((d.id, d.booking_dates) for d in rows)

    return HistorySnapshot(
        actions_last_minute=count_since(timedelta(minutes=1)),
        actions_last_hour=count_since(timedelta(hours=1)),
        actions_last_day=count_since(timedelta(days=1)),
        distinct_counterparties_today=frozenset(today_cps),
        new_counterparties_today=frozenset(new_today),
        seen_before_today=frozenset(before_today),
        known_counterparties=frozenset(known),
        recent_similar=recent_similar,
        intent_bookings=bookings,
    )


def _entry(session: Session, d: Decision, kind: str, signed_amount: int, now: datetime) -> LedgerEntry:
    e = LedgerEntry(
        tenant_id=d.tenant_id, agent_id=d.agent_id, intent_id=d.intent_id, decision_id=d.id,
        counterparty=d.counterparty, kind=kind, signed_amount=signed_amount,
        window_day=d.window_day, window_week=d.window_week, window_month=d.window_month, created_at=now,
    )
    session.add(e)
    return e


def reserve(session: Session, d: Decision, now: datetime) -> None:
    """Reserve the decision's amount (allow -> pending, hold -> held)."""
    d.reserved_amount = d.amount
    _entry(session, d, "reserved", d.amount, now)


def release(session: Session, d: Decision, now: datetime, kind: str = "released") -> None:
    """Give a reservation back (deny after hold, expiry, failed capture)."""
    if d.reserved_amount:
        _entry(session, d, kind, -d.reserved_amount, now)
        d.reserved_amount = 0


class ReportError(ValueError):
    pass


def apply_report(session: Session, d: Decision, status: str, amount: Optional[int], now: datetime) -> list[str]:
    """Apply a rail outcome to the ledger. Returns flags for the settlement receipt (FR-19, FR-20)."""
    flags: list[str] = []
    if status in ("captured", "settled"):
        amt = d.amount if amount is None else amount
        if d.state in ("pending", "held"):
            if amt > d.reserved_amount:
                flags.append("capture_over_reserved")
            _entry(session, d, "captured", amt, now)
            _entry(session, d, "released", -d.reserved_amount, now)
            d.reserved_amount = 0
            d.captured_amount = amt
            d.state = "settled" if status == "settled" else "captured"
        elif d.state == "captured" and status == "settled":
            if amount is not None and amount != d.captured_amount:
                flags.append("settled_amount_differs")
            d.state = "settled"
        elif d.state == "expired":
            # Late report after expired_unreported: count it again as a correction.
            flags.append("late_report")
            _entry(session, d, "correction", amt, now)
            d.captured_amount = amt
            d.state = "captured"
        else:
            raise ReportError(f"cannot report {status} on a decision in state {d.state}")
    elif status == "failed":
        if d.state not in ("pending", "held"):
            raise ReportError(f"cannot report failed on a decision in state {d.state}")
        release(session, d, now)
        d.state = "failed"
    elif status == "refunded":
        if d.state not in ("captured", "settled", "refunded"):
            raise ReportError(f"cannot refund a decision in state {d.state}")
        amt = d.captured_amount - d.refunded_amount if amount is None else amount
        if amt > d.captured_amount - d.refunded_amount:
            raise ReportError("refund exceeds the captured amount")
        _entry(session, d, "refunded", -amt, now)
        d.refunded_amount += amt
        d.state = "refunded"
    else:
        raise ReportError(f"unknown report status {status}")
    d.pending_expires_at = None
    return flags
