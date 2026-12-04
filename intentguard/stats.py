"""Read-side aggregates for the dashboard and the CLI (FR-41)."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .db.models import Approval, Decision, Receipt
from .receipts import iso

NET = (func.coalesce(func.sum(Decision.captured_amount), 0) - func.coalesce(func.sum(Decision.refunded_amount), 0))
RESERVED = func.coalesce(func.sum(Decision.reserved_amount), 0)


def _since(now: datetime, days: int) -> datetime:
    return (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)


def spend(s: Session, tenant_id: str, now: datetime, days: int = 30, by: str = "agent") -> dict:
    col = {"agent": Decision.agent_id, "intent": Decision.intent_id, "policy": Decision.policy_version}.get(by, Decision.agent_id)
    rows = s.execute(
        select(Decision.window_day, col, NET, RESERVED, func.count())
        .where(Decision.tenant_id == tenant_id, Decision.decided_at >= _since(now, days))
        .group_by(Decision.window_day, col).order_by(Decision.window_day)
    ).all()
    series: dict[str, dict[str, dict]] = {}
    for day, key, net, reserved, n in rows:
        k = str(key) if key is not None else "none"
        series.setdefault(k, {})[day] = {"captured_net": int(net), "reserved": int(reserved), "decisions": int(n)}
    days_list = sorted({day for day, *_ in rows})
    return {"by": by, "days": days_list, "series": series}


def outcomes(s: Session, tenant_id: str, now: datetime, days: int = 30) -> dict:
    rows = s.execute(
        select(Decision.window_day, Decision.outcome, func.count())
        .where(Decision.tenant_id == tenant_id, Decision.decided_at >= _since(now, days))
        .group_by(Decision.window_day, Decision.outcome).order_by(Decision.window_day)
    ).all()
    per_day: dict[str, dict[str, int]] = {}
    totals = {"allow": 0, "hold": 0, "deny": 0}
    for day, outcome, n in rows:
        per_day.setdefault(day, {"allow": 0, "hold": 0, "deny": 0})[outcome] = int(n)
        totals[outcome] = totals.get(outcome, 0) + int(n)
    return {"days": sorted(per_day), "per_day": per_day, "totals": totals}


def counterparties(s: Session, tenant_id: str, now: datetime, days: int = 30, limit: int = 10) -> list[dict]:
    rows = s.execute(
        select(Decision.counterparty, NET, func.count())
        .where(Decision.tenant_id == tenant_id, Decision.decided_at >= _since(now, days))
        .group_by(Decision.counterparty).order_by(NET.desc()).limit(limit)
    ).all()
    out = []
    for cp, net, n in rows:
        denies = int(s.execute(select(func.count()).select_from(Decision).where(
            Decision.tenant_id == tenant_id, Decision.counterparty == cp, Decision.outcome == "deny",
            Decision.decided_at >= _since(now, days))).scalar_one())
        out.append({"counterparty": cp, "captured_net": int(net), "decisions": int(n), "denies": denies})
    return out


def open_holds(s: Session, tenant_id: str, now: datetime) -> list[dict]:
    rows = s.execute(select(Approval, Decision).join(Decision, Decision.id == Approval.decision_id)
                     .where(Approval.tenant_id == tenant_id, Approval.status == "open").order_by(Approval.created_at)).all()
    return [{"approval_id": ap.id, "decision_id": d.id, "agent_id": d.agent_id, "amount": d.amount, "counterparty": d.counterparty,
             "rules": [r.get("rule") for r in (d.reasons or [])], "age_minutes": int((now - ap.created_at).total_seconds() // 60),
             "expires_at": iso(ap.expires_at), "approvals": f"{len([r for r in ap.resolutions if r.get('resolution') == 'approve'])}/{ap.approvals_required}",
             "slack": bool(ap.slack_ts)} for ap, d in rows]


def summary(s: Session, tenant_id: str, now: datetime) -> dict:
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today = s.execute(select(Decision.outcome, func.count(), NET).where(Decision.tenant_id == tenant_id, Decision.decided_at >= day0)
                      .group_by(Decision.outcome)).all()
    counts = {o: int(n) for o, n, _ in today}
    spend_today = sum(int(net) for _, _, net in today)
    holds = int(s.execute(select(func.count()).select_from(Approval).where(Approval.tenant_id == tenant_id, Approval.status == "open")).scalar_one())
    receipts = int(s.execute(select(func.count()).select_from(Receipt).where(Receipt.tenant_id == tenant_id)).scalar_one())
    return {"as_of": iso(now), "decisions_today": sum(counts.values()), "by_outcome_today": counts, "captured_net_today": spend_today,
            "open_holds": holds, "receipts": receipts}


def search_receipts(s: Session, tenant_id: str, q: str, limit: int = 50) -> list[dict]:
    q = (q or "").strip()
    if not q:
        return []
    conds = [Receipt.id == q, Receipt.decision_id == q, Receipt.hash == q, Receipt.counterparty.ilike(f"%{q}%")]
    if q.isdigit():
        amt = int(q)
        dec_ids = select(Decision.id).where(Decision.tenant_id == tenant_id, or_(Decision.amount == amt, Decision.captured_amount == amt))
        conds.append(Receipt.decision_id.in_(dec_ids))
    rows = s.execute(select(Receipt).where(Receipt.tenant_id == tenant_id, or_(*conds)).order_by(Receipt.seq.desc()).limit(limit)).scalars().all()
    return [r.body for r in rows]
