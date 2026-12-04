"""Alerts (FR-40): budget 80% and 100% consumed, hold older than half its timeout, pending
reservation about to expire, deny-rate spike, policy published, freeze set. Each alert is
written once (deduplicated on kind + key), sent as a webhook event and posted to Slack."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from . import slack
from .db.models import Alert, Approval, Decision, Tenant
from .ledger import totals
from .receipts import iso
from .service import active_policy, enqueue_event

EVENT_FOR = {"budget_80": "budget.threshold", "budget_100": "budget.threshold"}


def _record(s: Session, tenant_id: str, kind: str, key: str, message: str, payload: dict, now: datetime) -> bool:
    """Insert the alert if it is new; returns whether it was new."""
    exists = s.execute(select(Alert.id).where(Alert.tenant_id == tenant_id, Alert.kind == kind, Alert.key == key)).first()
    if exists:
        return False
    s.execute(pg_insert(Alert).values(tenant_id=tenant_id, kind=kind, key=key, message=message, payload=payload,
                                      created_at=now).on_conflict_do_nothing(index_elements=["tenant_id", "kind", "key"]))
    s.flush()
    if not s.execute(select(Alert.id).where(Alert.tenant_id == tenant_id, Alert.kind == kind, Alert.key == key,
                                           Alert.created_at == now)).first():
        return False  # lost a race; the other writer delivers it
    enqueue_event(s, tenant_id, EVENT_FOR.get(kind, f"alert.{kind}"), {"kind": kind, "key": key, "message": message, **payload}, now)
    return True


def fire(SessionLocal: sessionmaker, factory, tenant_id: str, kind: str, key: str, message: str, payload: dict,
         now: datetime) -> bool:
    with SessionLocal() as s, s.begin():
        new = _record(s, tenant_id, kind, key, message, payload, now)
    if new:
        if slack.post_alert(SessionLocal, factory, tenant_id, f":warning: {message}"):
            with SessionLocal() as s, s.begin():
                row = s.execute(select(Alert).where(Alert.tenant_id == tenant_id, Alert.kind == kind, Alert.key == key)).scalar_one()
                row.delivered_slack = True
    return new


def after_decision(SessionLocal: sessionmaker, factory, tenant_id: str, resp: dict, now: datetime) -> list[str]:
    """Budget thresholds and deny-rate spikes, evaluated after every decision."""
    fired: list[str] = []
    agent_id = None
    with SessionLocal() as s:
        d = s.get(Decision, resp.get("decision_id")) if resp.get("decision_id") else None
        if d is None:
            return fired
        agent_id = d.agent_id
        pol, _ = active_policy(s, tenant_id)
        eff = pol.agent(agent_id)
        checks: list[tuple[str, str, str, int, int]] = []
        if eff is not None:
            led = totals(s, tenant_id, agent_id, now, eff.timezone)
            for window, limit in (("daily", eff.policy.budgets.daily), ("weekly", eff.policy.budgets.weekly),
                                  ("monthly", eff.policy.budgets.monthly)):
                if limit:
                    wkey = led["windows"]["day" if window == "daily" else "week" if window == "weekly" else "month"]
                    checks.append((window, wkey, "consumed", led[window]["consumed"], limit))
        tenant = s.get(Tenant, tenant_id)
        denies = int(s.execute(select(func.count()).select_from(Decision).where(
            Decision.tenant_id == tenant_id, Decision.agent_id == agent_id, Decision.outcome == "deny",
            Decision.decided_at >= now - timedelta(minutes=5))).scalar_one())
        threshold = tenant.alert_deny_rate_threshold or 10
    for window, wkey, _, consumed, limit in checks:
        pct = consumed * 100 // limit if limit else 0
        for level in (100, 80):
            if pct >= level:
                key = f"{agent_id}:{window}:{wkey}:{level}"
                msg = f"{agent_id} has consumed {pct}% of its {window} budget ({consumed} of {limit}) for {wkey}"
                if fire(SessionLocal, factory, tenant_id, f"budget_{level}", key, msg,
                        {"agent_id": agent_id, "window": window, "consumed": consumed, "limit": limit}, now):
                    fired.append(key)
                break
    if denies >= threshold:
        bucket = now.strftime("%Y-%m-%dT%H:") + f"{(now.minute // 5) * 5:02d}"
        key = f"{agent_id}:{bucket}"
        if fire(SessionLocal, factory, tenant_id, "deny_spike", key,
                f"{agent_id}: {denies} denies in the last 5 minutes (threshold {threshold}); consider freezing it",
                {"agent_id": agent_id, "denies": denies}, now):
            fired.append(key)
    return fired


def worker_checks(SessionLocal: sessionmaker, factory, now: datetime) -> int:
    """Hold older than half its timeout; pending reservation expiring within 10 minutes."""
    n = 0
    with SessionLocal() as s:
        stale = s.execute(select(Approval).where(Approval.status == "open", Approval.half_alerted.is_(False))).scalars().all()
        due = [(ap.id, ap.tenant_id, ap.agent_id, ap.decision_id) for ap in stale
               if now >= ap.created_at + (ap.expires_at - ap.created_at) / 2]
        soon = s.execute(select(Decision).where(Decision.state == "pending", Decision.pending_expires_at.is_not(None),
                                                Decision.pending_expires_at <= now + timedelta(minutes=10),
                                                Decision.pending_expires_at > now)).scalars().all()
        soon_rows = [(d.id, d.tenant_id, d.agent_id, d.amount, iso(d.pending_expires_at)) for d in soon]
    for aid, tid, agent_id, did in due:
        if fire(SessionLocal, factory, tid, "hold_half_timeout", aid, f"Hold {aid} for {agent_id} (decision {did}) is past half its timeout with no resolution",
                {"approval_id": aid, "agent_id": agent_id}, now):
            n += 1
        with SessionLocal() as s, s.begin():
            ap = s.get(Approval, aid)
            if ap:
                ap.half_alerted = True
    for did, tid, agent_id, amount, exp in soon_rows:
        if fire(SessionLocal, factory, tid, "pending_expiring", did,
                f"Decision {did} ({agent_id}, {amount}) was allowed but not reported; its reservation expires at {exp}",
                {"decision_id": did, "agent_id": agent_id}, now):
            n += 1
    return n


def list_alerts(s: Session, tenant_id: str, limit: int = 100) -> list[dict]:
    rows = s.execute(select(Alert).where(Alert.tenant_id == tenant_id).order_by(Alert.created_at.desc(), Alert.id.desc())
                     .limit(limit)).scalars().all()
    return [{"kind": a.kind, "key": a.key, "message": a.message, "payload": a.payload, "created_at": iso(a.created_at),
             "delivered_slack": a.delivered_slack} for a in rows]
