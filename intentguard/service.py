"""The decision service: everything that touches the store in one transaction per call.

Lock order everywhere: agent row -> intent row -> approval row -> tenant row.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ledger as L
from .canonical import sha256_hex
from .config import settings
from .crypto import generate_keypair, hash_api_key, new_api_key, new_id, sign
from .db.models import (
    Action, Agent, ApiKey, Approval, ChainHead, Decision, Intent, KnownCounterparty, PolicyVersion, RailRef,
    Receipt, Tenant, Webhook, WebhookDelivery,
)
from .engine import ActionIn, EvalContext, IntentSnap, evaluate, window_keys
from .policy import Policy, PolicyValidationError, load_policy, policy_hash
from .policy.loader import policy_dict
from .policydiff import diff_bodies, render, summarize
from .receipts import append_receipt, iso, lock_tenant, public_keys, publish_head
from .scorer import CachedScorer, ScorerResult, build_payload, redact


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class NoActivePolicy(ServiceError):
    def __init__(self):
        super().__init__(409, "no_policy", "tenant has no published policy")


# ----------------------------------------------------------------------------- tenants, keys

ALL_SCOPES = ["decide", "report", "read", "approve", "admin"]


def create_tenant(s: Session, tenant_id: str, name: str, now: datetime) -> dict:
    if s.get(Tenant, tenant_id):
        raise ServiceError(409, "tenant_exists", f"tenant {tenant_id} exists")
    kp = generate_keypair(f"{tenant_id}-key-1")
    t = Tenant(id=tenant_id, name=name, signing_key_id=kp.key_id, signing_private_b64=kp.private_b64,
               signing_public_b64=kp.public_b64, key_history={}, receipt_seq=0, created_at=now)
    s.add(t)
    s.flush()
    key = new_api_key("ig_admin")
    s.add(ApiKey(id=new_id("key"), tenant_id=tenant_id, key_hash=hash_api_key(key), scopes=ALL_SCOPES, created_at=now))
    return {"tenant_id": tenant_id, "api_key": key, "signing_key_id": kp.key_id, "public_key": kp.public_b64}


def create_api_key(s: Session, tenant_id: str, scopes: list[str], approver_id: Optional[str], now: datetime) -> dict:
    bad = [x for x in scopes if x not in ALL_SCOPES]
    if bad:
        raise ServiceError(422, "bad_scope", f"unknown scopes {bad}")
    if "approve" in scopes and not approver_id:
        raise ServiceError(422, "approver_required", "an approve-scoped key needs approver_id")
    key = new_api_key("ig_live" if "decide" in scopes else "ig")
    row = ApiKey(id=new_id("key"), tenant_id=tenant_id, key_hash=hash_api_key(key), scopes=scopes,
                 approver_id=approver_id, created_at=now)
    s.add(row)
    return {"key_id": row.id, "api_key": key, "scopes": scopes, "approver_id": approver_id}


def revoke_api_key(s: Session, tenant_id: str, key_id: str) -> None:
    row = s.get(ApiKey, key_id)
    if row is None or row.tenant_id != tenant_id:
        raise ServiceError(404, "not_found", "key not found")
    row.revoked = True


def authenticate(s: Session, raw_key: str) -> Optional[ApiKey]:
    row = s.execute(select(ApiKey).where(ApiKey.key_hash == hash_api_key(raw_key))).scalar_one_or_none()
    if row is None or row.revoked:
        return None
    return row


# ----------------------------------------------------------------------------- policies

@lru_cache(maxsize=256)
def _policy_from_hash(h: str, body_json: str) -> Policy:
    return load_policy(body_json)


def upload_policy(s: Session, tenant_id: str, source: str, now: datetime) -> dict:
    try:
        pol = load_policy(source)
    except PolicyValidationError as e:
        raise ServiceError(422, "invalid_policy", str(e))
    if pol.tenant != tenant_id:
        raise ServiceError(422, "invalid_policy", f"policy.tenant is {pol.tenant!r}, key belongs to {tenant_id!r}")
    latest = s.execute(
        select(PolicyVersion.version).where(PolicyVersion.tenant_id == tenant_id).order_by(PolicyVersion.version.desc())
    ).scalars().first()
    if latest is not None and pol.version <= latest:
        raise ServiceError(409, "version_not_newer", f"version {pol.version} is not newer than {latest}")
    h = policy_hash(pol)
    row = PolicyVersion(id=new_id("pol"), tenant_id=tenant_id, version=pol.version, source=source,
                        body=policy_dict(pol), hash=h, status="draft", created_at=now)
    s.add(row)
    return policy_summary(row)


def publish_policy(s: Session, tenant_id: str, version: int, by: str, now: datetime) -> dict:
    row = s.execute(select(PolicyVersion).where(PolicyVersion.tenant_id == tenant_id, PolicyVersion.version == version)).scalar_one_or_none()
    if row is None:
        raise ServiceError(404, "not_found", f"policy version {version} not found")
    if row.status == "published":
        return policy_summary(row)
    pol = Policy.model_validate(row.body)
    tenant = lock_tenant(s, tenant_id)
    row.signature = sign(tenant.signing_private_b64, row.hash.encode())
    row.signing_key_id = tenant.signing_key_id
    row.status, row.published_by, row.published_at = "published", by, now
    for agent_id in pol.agents:
        L.lock_agent(s, tenant_id, agent_id)  # creates the row
    prev = s.execute(select(PolicyVersion).where(PolicyVersion.tenant_id == tenant_id, PolicyVersion.status == "published",
                                                 PolicyVersion.version < version).order_by(PolicyVersion.version.desc())).scalars().first()
    changes = diff_bodies(prev.body if prev else None, row.body)
    summary = summarize(changes)
    enqueue_event(s, tenant_id, "policy.published", {"version": version, "hash": row.hash, "published_by": by,
                                                      "from_version": prev.version if prev else None, "changes": summary}, now)
    return policy_summary(row) | {"from_version": prev.version if prev else None, "changes": changes, "change_summary": summary}


def policy_diff(s: Session, tenant_id: str, version: int, against: Optional[str]) -> dict:
    """v2: changes from `against` (a version number, or 'active'/'previous') to `version`."""
    row = s.execute(select(PolicyVersion).where(PolicyVersion.tenant_id == tenant_id, PolicyVersion.version == version)).scalar_one_or_none()
    if row is None:
        raise ServiceError(404, "not_found", f"policy version {version} not found")
    base = None
    if against in (None, "previous"):
        base = s.execute(select(PolicyVersion).where(PolicyVersion.tenant_id == tenant_id, PolicyVersion.status == "published",
                                                     PolicyVersion.version < version).order_by(PolicyVersion.version.desc())).scalars().first()
    elif against == "active":
        base = s.execute(select(PolicyVersion).where(PolicyVersion.tenant_id == tenant_id, PolicyVersion.status == "published")
                         .order_by(PolicyVersion.version.desc())).scalars().first()
    else:
        base = s.execute(select(PolicyVersion).where(PolicyVersion.tenant_id == tenant_id, PolicyVersion.version == int(against))).scalar_one_or_none()
        if base is None:
            raise ServiceError(404, "not_found", f"policy version {against} not found")
    changes = diff_bodies(base.body if base else None, row.body)
    return {"from_version": base.version if base else None, "to_version": version, "changes": changes,
            "summary": summarize(changes), "text": render(changes)}


def policy_summary(row: PolicyVersion) -> dict:
    return {"version": row.version, "hash": row.hash, "status": row.status, "signature": row.signature,
            "signing_key_id": row.signing_key_id, "published_by": row.published_by, "published_at": iso(row.published_at)}


def list_policies(s: Session, tenant_id: str) -> list[dict]:
    rows = s.execute(select(PolicyVersion).where(PolicyVersion.tenant_id == tenant_id).order_by(PolicyVersion.version)).scalars().all()
    return [policy_summary(r) for r in rows]


def active_policy(s: Session, tenant_id: str) -> tuple[Policy, PolicyVersion]:
    row = s.execute(
        select(PolicyVersion).where(PolicyVersion.tenant_id == tenant_id, PolicyVersion.status == "published")
        .order_by(PolicyVersion.version.desc())
    ).scalars().first()
    if row is None:
        raise NoActivePolicy()
    return _policy_for_row(row), row


def policy_version(s: Session, tenant_id: str, version: int) -> tuple[Policy, PolicyVersion]:
    row = s.execute(select(PolicyVersion).where(PolicyVersion.tenant_id == tenant_id, PolicyVersion.version == version)).scalar_one()
    return _policy_for_row(row), row


def _policy_for_row(row: PolicyVersion) -> Policy:
    import json
    return _policy_from_hash(row.hash, json.dumps(row.body))


# ----------------------------------------------------------------------------- intents

def create_intent(s: Session, tenant_id: str, data: dict, now: datetime) -> dict:
    pol, _ = active_policy(s, tenant_id)
    agent = pol.agent(data["agent_id"])
    if agent is None:
        raise ServiceError(422, "unknown_agent", f"agent {data['agent_id']} is not in the active policy")
    ap = agent.policy
    total = int(data["expected_total"])
    if ap.max_intent_total is not None and total > ap.max_intent_total:
        raise ServiceError(422, "intent_over_ceiling", f"expected_total {total} exceeds max_intent_total {ap.max_intent_total}")
    cps = [str(c) for c in (data.get("expected_counterparties") or [])]
    if ap.counterparties.mode == "allow":
        from .engine.rules import _matches_any
        outside = [c for c in cps if _matches_any(c, ap.counterparties.allow) is None]
        if outside:
            raise ServiceError(422, "intent_over_ceiling", f"expected counterparties {outside} are not on the allow list")
    deadline = data.get("deadline")
    if isinstance(deadline, str):
        deadline = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
    if ap.max_intent_days is not None:
        cap = now + timedelta(days=ap.max_intent_days)
        if deadline is None or deadline > cap:
            deadline = cap
    currency = data.get("currency") or agent.currency
    if currency != agent.currency:
        raise ServiceError(422, "currency_mismatch", f"agent budget is {agent.currency}")
    row = Intent(id=new_id("int"), tenant_id=tenant_id, agent_id=data["agent_id"], purpose=data.get("purpose", ""),
                 expected_total=total, currency=currency, expected_counterparties=cps,
                 counterparties_closed=bool(data.get("counterparties_closed", False)), deadline=deadline,
                 requester=data.get("requester"), status="active", created_at=now)
    s.add(row)
    return intent_dict(row)


def intent_dict(i: Intent) -> dict:
    return {"intent_id": i.id, "agent_id": i.agent_id, "purpose": i.purpose, "expected_total": i.expected_total,
            "currency": i.currency, "expected_counterparties": i.expected_counterparties,
            "counterparties_closed": i.counterparties_closed, "deadline": iso(i.deadline), "requester": i.requester,
            "status": i.status}


# ----------------------------------------------------------------------------- decisions

def _snap(i: Intent) -> IntentSnap:
    return IntentSnap(id=i.id, agent_id=i.agent_id, expected_total=i.expected_total, currency=i.currency,
                      expected_counterparties=list(i.expected_counterparties or []),
                      counterparties_closed=bool(i.counterparties_closed), deadline=i.deadline, status=i.status)


def decision_response(s: Session, d: Decision, replay: bool = False) -> dict:
    approval = s.get(Approval, d.approval_id) if d.approval_id else None
    receipt = s.execute(select(Receipt.id).where(Receipt.decision_id == d.id, Receipt.kind == "decision")).scalars().first()
    out = {
        "decision_id": d.id, "outcome": d.outcome, "state": d.state, "enforced": d.enforced, "degraded": d.degraded,
        "policy_version": d.policy_version, "reasons": d.reasons, "risk_score": d.risk_score,
        "pending_expires_at": iso(d.pending_expires_at), "receipt_id": receipt, "idempotent_replay": replay,
        "approval": None,
    }
    if approval is not None:
        out["approval"] = {"id": approval.id, "status": approval.status, "tier": approval.tier,
                           "approvals_required": approval.approvals_required, "eligible": approval.eligible,
                           "resolutions": [{**{k: v for k, v in r.items() if k not in ("signature", "approver_signature")},
                                            "passkey_signed": bool(r.get("approver_signature"))} for r in approval.resolutions],
                           "expires_at": iso(approval.expires_at)}
    return out


def decide(s: Session, tenant_id: str, a: ActionIn, now: datetime, scorer: Optional[CachedScorer] = None) -> dict:
    import time as _time
    t_start = _time.perf_counter()
    timing: dict[str, int] = {}
    tenant = s.get(Tenant, tenant_id)
    pol, prow = active_policy(s, tenant_id)
    eff = pol.agent(a.agent_id)
    agent_row = L.lock_agent(s, tenant_id, a.agent_id)

    existing = s.execute(select(Action).where(Action.tenant_id == tenant_id, Action.agent_id == a.agent_id,
                                              Action.idempotency_key == a.idempotency_key)).scalar_one_or_none()
    if existing is not None:
        d = s.execute(select(Decision).where(Decision.action_id == existing.id)).scalar_one()
        return decision_response(s, d, replay=True) | {"ledger": {}}

    intent_row = L.lock_intent(s, tenant_id, a.intent_id) if a.intent_id else None
    intent_snap = None
    if a.intent_id:
        intent_snap = _snap(intent_row) if intent_row is not None else IntentSnap(
            id=a.intent_id, agent_id="", expected_total=0, currency=a.currency, expected_counterparties=[],
            counterparties_closed=False, deadline=None, status="not_found")

    risk = ScorerResult(None, None, "disabled")
    if eff is None:
        # Unknown agent: the store is up, so this deny gets a normal receipt (reason fail_closed).
        tz = pol.defaults.timezone
        keys = window_keys(now, tz)
        ev_outcome, reasons = "deny", [{"rule": "fail_closed", "message": f"agent {a.agent_id} is not in policy version {prow.version}", "matched": a.agent_id}]
        tier, required, eligible, remaining = None, 0, [], {}
        pending_timeout = hold_timeout = 0
    else:
        keys = window_keys(now, eff.timezone)
        dup_window = eff.policy.duplicates.window_minutes if eff.policy.duplicates else 0
        if pol.tenant_budgets is not None:
            # A tenant-wide budget serializes the tenant's decisions: take the tenant lock now, in order
            # (agent -> intent -> tenant), so the tenant-wide sums cannot move under us.
            tenant = lock_tenant(s, tenant_id)
        b = eff.policy.budgets
        ledger_snap = L.ledger_snapshot(s, tenant_id, a.agent_id, keys, a.intent_id if intent_row is not None else None,
                                        counterparty=a.counterparty if (b.per_counterparty or b.counterparty_limits) else None,
                                        tenant_wide=pol.tenant_budgets is not None)
        hist = L.history_snapshot(s, tenant_id, a.agent_id, now, keys, a.intent_id if intent_row is not None else None,
                                  max(dup_window, 1), eff.policy.counterparties.allow)
        ctx = EvalContext(action=a, agent=eff, policy=pol, now=now, intent=intent_snap,
                          tenant_frozen=bool(tenant.frozen), agent_frozen=bool(agent_row.frozen),
                          ledger=ledger_snap, history=hist)
        t_eval = _time.perf_counter()
        ev = evaluate(ctx)
        timing["snapshot_ms"] = int((t_eval - t_start) * 1000)
        timing["evaluate_ms"] = int((_time.perf_counter() - t_eval) * 1000)
        ev_outcome, reasons = ev.outcome, ev.as_reasons()
        tier, required, eligible, remaining = ev.tier, ev.approvals_required, ev.eligible_approvers, ev.remaining
        pending_timeout, hold_timeout = eff.pending_timeout_minutes, eff.hold_timeout_minutes
        # Step 11: the scorer may raise an allow to a hold, never lower anything (FR-16).
        if ev_outcome == "allow" and eff.risk_scorer.enabled and scorer is not None:
            recent = [{"outcome": d.outcome, "amount": d.amount, "counterparty": d.counterparty, "decided_at": iso(d.decided_at)}
                      for d in s.execute(select(Decision).where(Decision.tenant_id == tenant_id, Decision.agent_id == a.agent_id)
                                         .order_by(Decision.decided_at.desc()).limit(10)).scalars().all()]
            payload = build_payload(
                {"agent_id": a.agent_id, "type": a.action_type, "amount": a.amount, "currency": a.currency,
                 "counterparty": a.counterparty, "rail": a.rail},
                ({"purpose": redact(intent_row.purpose, eff.risk_scorer.redact_names), "expected_total": intent_row.expected_total,
                  "expected_counterparties": intent_row.expected_counterparties, "counterparties_closed": intent_row.counterparties_closed}
                 if intent_row is not None else None),
                recent,
                {"per_transaction": eff.policy.per_transaction, "review_over": eff.policy.review_over,
                 "counterparty_mode": eff.policy.counterparties.mode, "allow_list": eff.policy.counterparties.allow},
                (a.metadata or {}).get("agent_message") if isinstance(a.metadata, dict) else None,
                eff.risk_scorer.redact_names,
            )
            t_sc = _time.perf_counter()
            risk = scorer.score_action((tenant_id, a.agent_id, a.idempotency_key), payload, eff.risk_scorer.timeout_ms)
            timing["scorer_ms"] = int((_time.perf_counter() - t_sc) * 1000)
            if risk.score is not None and risk.score >= eff.risk_scorer.hold_at:
                ev_outcome = "hold"
                reasons = reasons + [{"rule": "risk_score", "message": risk.rationale or "risk score above hold_at", "matched": risk.score}]
                elig, required = pol.eligible_approvers(a.agent_id, a.amount)
                tier, eligible = ("two_approvers" if required == 2 else "review"), [x.id for x in elig]

    enforced = not bool(agent_row.dry_run)
    action = Action(id=new_id("act"), tenant_id=tenant_id, agent_id=a.agent_id,
                    intent_id=a.intent_id if intent_row is not None else None, action_type=a.action_type,
                    amount=a.amount, currency=a.currency, counterparty=a.counterparty,
                    counterparty_category=a.counterparty_category, rail=a.rail, idempotency_key=a.idempotency_key,
                    metadata_=dict(a.metadata or {}), created_at=now)
    s.add(action)
    s.flush()
    state = {"allow": "pending", "hold": "held", "deny": "denied"}[ev_outcome]
    d = Decision(id=new_id("dec"), tenant_id=tenant_id, action_id=action.id, agent_id=a.agent_id,
                 intent_id=action.intent_id, policy_version=prow.version, policy_hash=prow.hash, outcome=ev_outcome,
                 reasons=reasons, tier=tier, approvals_required=required, state=state, enforced=enforced,
                 risk_score=risk.score, decided_at=now, window_day=keys[0], window_week=keys[1], window_month=keys[2],
                 counterparty=a.counterparty, amount=a.amount, action_type=a.action_type,
                 booking_dates=a.booking_dates)
    if ev_outcome == "allow":
        d.pending_expires_at = now + timedelta(minutes=pending_timeout)
    s.add(d)
    s.flush()
    if ev_outcome in ("allow", "hold"):
        L.reserve(s, d, now)
    approval = None
    if ev_outcome == "hold":
        approval = Approval(id=new_id("apr"), tenant_id=tenant_id, decision_id=d.id, agent_id=a.agent_id, status="open",
                            tier=tier or "review", approvals_required=required, eligible=eligible, resolutions=[],
                            rejected=[], enforced=enforced, expires_at=now + timedelta(minutes=hold_timeout), created_at=now)
        s.add(approval)
        d.approval_id = approval.id

    tenant = lock_tenant(s, tenant_id)
    timing["total_ms"] = int((_time.perf_counter() - t_start) * 1000)
    d.timing = timing
    r = append_receipt(s, tenant, "decision", now, d.id, {
        "policy_version": prow.version, "policy_hash": prow.hash, "timing_ms": timing,
        "ledger_remaining": remaining,  # v2.1: the system state the decision was made against (SAFR context metadata)
        "action": {"agent_id": a.agent_id, "intent_id": action.intent_id, "type": a.action_type, "amount": a.amount,
                   "currency": a.currency, "counterparty": a.counterparty, "rail": a.rail,
                   "idempotency_key": a.idempotency_key},
        "outcome": ev_outcome, "enforced": enforced, "degraded": False, "reasons": reasons,
        "risk": risk.as_dict(), "reserved": d.reserved_amount,
        "tier": tier, "approvals_required": required, "decided_at": iso(now),
        "pending_expires_at": iso(d.pending_expires_at),
        "approval_id": approval.id if approval else None,
        "approval_expires_at": iso(approval.expires_at) if approval else None,
    }, agent_id=a.agent_id, intent_id=action.intent_id, counterparty=a.counterparty)
    enqueue_event(s, tenant_id, "decision.created", {"decision_id": d.id, "outcome": ev_outcome, "agent_id": a.agent_id,
                                                      "amount": a.amount, "receipt_id": r.id}, now)
    resp = decision_response(s, d)
    resp["receipt_id"] = r.id
    resp["ledger"] = {f"{k}_remaining": v for k, v in remaining.items()}
    return resp


def get_decision(s: Session, tenant_id: str, decision_id: str) -> dict:
    d = s.get(Decision, decision_id)
    if d is None or d.tenant_id != tenant_id:
        raise ServiceError(404, "not_found", "decision not found")
    return decision_response(s, d)


def report(s: Session, tenant_id: str, decision_id: str, status: str, amount: Optional[int], rail_ref: Optional[str],
           reported_by: str, now: datetime) -> dict:
    d0 = s.get(Decision, decision_id)
    if d0 is None or d0.tenant_id != tenant_id:
        raise ServiceError(404, "not_found", "decision not found")
    L.lock_agent(s, tenant_id, d0.agent_id, create=False)
    if d0.intent_id:
        L.lock_intent(s, tenant_id, d0.intent_id)
    d = s.execute(select(Decision).where(Decision.id == decision_id).with_for_update().execution_options(populate_existing=True)).scalar_one()
    if d.state == "held" and d.enforced:
        raise ServiceError(409, "held", "decision is held; wait for approval before executing")
    if d.state == "denied":
        raise ServiceError(409, "denied", "decision was denied; nothing to report")
    try:
        flags = L.apply_report(s, d, status, amount, now)
    except L.ReportError as e:
        raise ServiceError(409, "bad_report", str(e))
    if d.approval_id and status in ("captured", "settled") and not d.enforced:
        ap = s.get(Approval, d.approval_id)
        if ap is not None and ap.status == "open":
            ap.status, ap.resolved_at = "captured_in_dry_run", now
            flags.append("captured_while_held_dry_run")
    s.add(RailRef(tenant_id=tenant_id, decision_id=d.id, rail=s.get(Action, d.action_id).rail, ref=rail_ref,
                  status=status, amount=amount if amount is not None else d.amount, updated_at=now))
    tenant = lock_tenant(s, tenant_id)
    kind = "correction" if "late_report" in flags else "settlement"
    r = append_receipt(s, tenant, kind, now, d.id, {
        "status": status, "amount": amount if amount is not None else d.amount, "rail_ref": rail_ref, "flags": flags,
        "state": d.state, "captured_total": d.captured_amount, "refunded_total": d.refunded_amount,
        "reported_by": reported_by, "reported_at": iso(now),
    }, agent_id=d.agent_id, intent_id=d.intent_id, counterparty=d.counterparty)
    resp = decision_response(s, d)
    resp["flags"], resp["settlement_receipt_id"] = flags, r.id
    return resp


# ----------------------------------------------------------------------------- approvals

def list_open_approvals(s: Session, tenant_id: str) -> list[dict]:
    rows = s.execute(select(Approval).where(Approval.tenant_id == tenant_id, Approval.status == "open")
                     .order_by(Approval.created_at)).scalars().all()
    out = []
    for ap in rows:
        d = s.get(Decision, ap.decision_id)
        out.append({"approval_id": ap.id, "decision_id": ap.decision_id, "agent_id": ap.agent_id, "amount": d.amount,
                    "counterparty": d.counterparty, "reasons": d.reasons, "tier": ap.tier,
                    "approvals_required": ap.approvals_required, "eligible": ap.eligible,
                    "resolutions": len(ap.resolutions), "expires_at": iso(ap.expires_at), "enforced": ap.enforced})
    return out


def resolve(s: Session, tenant_id: str, approval_id: str, approver_id: str, resolution: str, new_limit: Optional[int],
            channel: str, now: datetime, approver_signature: Optional[dict] = None) -> dict:
    if resolution not in ("approve", "deny"):
        raise ServiceError(422, "bad_resolution", "resolution must be approve or deny")
    ap0 = s.get(Approval, approval_id)
    if ap0 is None or ap0.tenant_id != tenant_id:
        raise ServiceError(404, "not_found", "approval not found")
    L.lock_agent(s, tenant_id, ap0.agent_id, create=False)
    d0 = s.get(Decision, ap0.decision_id)
    if d0.intent_id:
        L.lock_intent(s, tenant_id, d0.intent_id)
    ap = s.execute(select(Approval).where(Approval.id == approval_id).with_for_update().execution_options(populate_existing=True)).scalar_one()
    d = s.execute(select(Decision).where(Decision.id == ap.decision_id).with_for_update().execution_options(populate_existing=True)).scalar_one()
    pol, _ = policy_version(s, tenant_id, d.policy_version)  # FR-13: resolve under the decision's own version
    tenant = lock_tenant(s, tenant_id)

    def reject(why: str) -> dict:
        """Record the rejected resolution (FR-26) and return it; the caller commits and then answers 403."""
        rec = {"approver_id": approver_id, "channel": channel, "resolution": resolution, "resolved_at": iso(now), "rejected": why}
        ap.rejected = list(ap.rejected) + [rec]
        append_receipt(s, tenant, "resolution", now, d.id, {"approval_id": ap.id, **rec, "result": "rejected_resolution"},
                       agent_id=d.agent_id, intent_id=d.intent_id, counterparty=d.counterparty)
        out = decision_response(s, d)
        out["result"], out["error"] = "rejected_resolution", why
        return out

    if ap.status != "open":
        return reject(f"approval is {ap.status}")
    if now > ap.expires_at:
        return reject("approval has expired")
    approver = next((x for x in pol.approvers if x.id == approver_id), None)
    if approver is None:
        return reject(f"{approver_id} is not an approver in policy version {d.policy_version}")
    if d.agent_id in approver.owner_of:
        return reject(f"{approver_id} owns agent {d.agent_id} and may not resolve its holds")
    if any(r["approver_id"] == approver_id for r in ap.resolutions):
        return reject(f"{approver_id} has already resolved this approval")
    if ap.approvals_required == 1 and approver.max_amount is not None and approver.max_amount < d.amount:
        return reject(f"{approver_id} may approve alone only up to {approver.max_amount}")
    needs_passkey = approver.passkey_required or (pol.rules.passkey_required_over is not None and d.amount > pol.rules.passkey_required_over)
    if needs_passkey and not approver_signature:
        return reject(f"a passkey-signed resolution is required for {approver_id} on this amount")
    exception = {"per_transaction": new_limit} if new_limit is not None else None
    if approver_signature:
        want = (approver_signature.get("content") or {})
        if want.get("approval_id") != ap.id or want.get("resolution") != resolution or want.get("exception") != exception \
                or want.get("approver_id") != approver_id:
            return reject("the passkey signature covers a different resolution")

    signed = {"decision_id": d.id, "approver_id": approver_id, "resolution": resolution, "resolved_at": iso(now)}
    rec = {**signed, "channel": channel, "exception": exception,
           "signature": sign(tenant.signing_private_b64, sha256_hex(signed).encode()),
           "approver_signature": approver_signature}
    ap.resolutions = list(ap.resolutions) + [rec]
    result = "recorded"
    if resolution == "deny":
        ap.status, ap.resolved_at = "denied", now
        d.outcome, d.state = "deny", "denied"
        L.release(s, d, now)
        result = "denied"
    else:
        approvals = [r for r in ap.resolutions if r["resolution"] == "approve"]
        covers = any(
            (x := next((p for p in pol.approvers if p.id == r["approver_id"]), None)) is not None
            and (x.max_amount is None or x.max_amount >= d.amount) for r in approvals
        )
        if len(approvals) >= ap.approvals_required and covers:
            ap.status, ap.resolved_at = "approved", now
            d.outcome = "allow"
            if d.enforced:
                eff = pol.agent(d.agent_id)
                d.state = "pending"
                d.pending_expires_at = now + timedelta(minutes=eff.pending_timeout_minutes if eff else 60)
            result = "approved"
            exists = s.execute(select(KnownCounterparty).where(
                KnownCounterparty.tenant_id == tenant_id, KnownCounterparty.agent_id == d.agent_id,
                KnownCounterparty.counterparty == d.counterparty.lower())).scalar_one_or_none()
            if exists is None:
                s.add(KnownCounterparty(tenant_id=tenant_id, agent_id=d.agent_id, counterparty=d.counterparty.lower(),
                                        first_approved_decision_id=d.id, created_at=now))
        elif len(approvals) >= ap.approvals_required:
            result = "recorded_needs_covering_approver"
    append_receipt(s, tenant, "resolution", now, d.id, {"approval_id": ap.id, **{k: v for k, v in rec.items() if k != "signature"},
                                                       "resolution_signature": rec["signature"], "result": result,
                                                       "passkey_signed": bool(approver_signature),
                                                       "approvals_so_far": len([r for r in ap.resolutions if r["resolution"] == "approve"]),
                                                       "approvals_required": ap.approvals_required},
                   agent_id=d.agent_id, intent_id=d.intent_id, counterparty=d.counterparty)
    if result in ("approved", "denied"):
        enqueue_event(s, tenant_id, "approval.resolved", {"approval_id": ap.id, "decision_id": d.id, "status": ap.status}, now)
    resp = decision_response(s, d)
    resp["result"] = result
    return resp


# ----------------------------------------------------------------------------- freeze, dry-run, sync

def set_freeze(s: Session, tenant_id: str, agent_id: Optional[str], frozen: bool, by: str, now: datetime) -> dict:
    if agent_id is None:
        tenant = lock_tenant(s, tenant_id)
        tenant.frozen = frozen
        target = "tenant"
    else:
        row = L.lock_agent(s, tenant_id, agent_id)
        row.frozen = frozen
        tenant = lock_tenant(s, tenant_id)
        target = agent_id
    append_receipt(s, tenant, "exception", now, None, {"exception": "freeze" if frozen else "unfreeze", "target": target,
                                                      "by": by, "at": iso(now)}, agent_id=agent_id)
    return {"target": target, "frozen": frozen}


def set_dry_run(s: Session, tenant_id: str, agent_id: str, dry_run: bool) -> dict:
    row = L.lock_agent(s, tenant_id, agent_id)
    row.dry_run = dry_run
    return {"agent_id": agent_id, "dry_run": dry_run, "frozen": row.frozen}


def sync_degraded(s: Session, tenant_id: str, entries: list[dict], now: datetime) -> dict:
    """Record decisions the SDK made in degraded mode (FR-22). Idempotent on the action key."""
    recorded, skipped = 0, 0
    pol, prow = active_policy(s, tenant_id)
    for e in entries:
        agent_id = e["agent_id"]
        agent_row = L.lock_agent(s, tenant_id, agent_id)
        if s.execute(select(Action).where(Action.tenant_id == tenant_id, Action.agent_id == agent_id,
                                          Action.idempotency_key == e["idempotency_key"])).scalar_one_or_none():
            skipped += 1
            continue
        eff = pol.agent(agent_id)
        tz = eff.timezone if eff else pol.defaults.timezone
        decided_at = datetime.fromisoformat(e["decided_at"].replace("Z", "+00:00")) if e.get("decided_at") else now
        keys = window_keys(decided_at, tz)
        action = Action(id=new_id("act"), tenant_id=tenant_id, agent_id=agent_id, intent_id=None,
                        action_type=e["action_type"], amount=int(e["amount"]), currency=e["currency"],
                        counterparty=e["counterparty"], rail=e.get("rail", "custom"), idempotency_key=e["idempotency_key"],
                        metadata_=e.get("metadata") or {}, created_at=decided_at)
        s.add(action)
        s.flush()
        outcome = e["outcome"]
        d = Decision(id=new_id("dec"), tenant_id=tenant_id, action_id=action.id, agent_id=agent_id, intent_id=None,
                     policy_version=e.get("policy_version"), policy_hash=None, outcome=outcome, reasons=e.get("reasons") or [],
                     state="pending" if outcome == "allow" else "denied", enforced=True, degraded=True, decided_at=decided_at,
                     window_day=keys[0], window_week=keys[1], window_month=keys[2], counterparty=e["counterparty"],
                     amount=int(e["amount"]), action_type=e["action_type"])
        if outcome == "allow":
            d.pending_expires_at = now + timedelta(minutes=eff.pending_timeout_minutes if eff else 60)
        s.add(d)
        s.flush()
        if outcome == "allow":
            L.reserve(s, d, now)
        tenant = lock_tenant(s, tenant_id)
        append_receipt(s, tenant, "decision", now, d.id, {
            "policy_version": e.get("policy_version"), "policy_hash": None,
            "action": {"agent_id": agent_id, "intent_id": None, "type": e["action_type"], "amount": int(e["amount"]),
                       "currency": e["currency"], "counterparty": e["counterparty"], "rail": e.get("rail", "custom"),
                       "idempotency_key": e["idempotency_key"]},
            "outcome": outcome, "enforced": True, "degraded": True, "reasons": e.get("reasons") or [],
            "risk": {"score": None, "rationale": None}, "reserved": d.reserved_amount, "tier": None, "approvals_required": 0,
            "decided_at": iso(decided_at), "synced_at": iso(now), "pending_expires_at": iso(d.pending_expires_at),
            "approval_id": None, "approval_expires_at": None,
        }, agent_id=agent_id, counterparty=e["counterparty"])
        recorded += 1
    return {"recorded": recorded, "skipped": skipped}


# ----------------------------------------------------------------------------- receipts, export, heads

def get_receipt(s: Session, tenant_id: str, receipt_id: str) -> dict:
    r = s.get(Receipt, receipt_id)
    if r is None or r.tenant_id != tenant_id:
        raise ServiceError(404, "not_found", "receipt not found")
    return r.body


def export_receipts(s: Session, tenant_id: str, now: datetime, since: Optional[datetime] = None, until: Optional[datetime] = None,
                    agent_id: Optional[str] = None, intent_id: Optional[str] = None, counterparty: Optional[str] = None,
                    fmt: str = "json") -> Any:
    tenant = s.get(Tenant, tenant_id)
    q = select(Receipt).where(Receipt.tenant_id == tenant_id)
    filtered = False
    for cond, flag in ((since, Receipt.created_at >= since if since else None), (until, Receipt.created_at < until if until else None),
                       (agent_id, Receipt.agent_id == agent_id if agent_id else None),
                       (intent_id, Receipt.intent_id == intent_id if intent_id else None),
                       (counterparty, Receipt.counterparty == counterparty if counterparty else None)):
        if cond:
            q = q.where(flag)
            filtered = True
    rows = s.execute(q.order_by(Receipt.seq)).scalars().all()
    head = s.execute(select(ChainHead).where(ChainHead.tenant_id == tenant_id).order_by(ChainHead.seq.desc())).scalars().first()
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["seq", "receipt_id", "kind", "decision_id", "agent_id", "intent_id", "counterparty", "amount", "outcome_or_status", "created_at", "hash"])
        for r in rows:
            b = r.body
            amount = (b.get("action") or {}).get("amount", b.get("amount"))
            w.writerow([r.seq, r.id, r.kind, r.decision_id or "", r.agent_id or "", r.intent_id or "", r.counterparty or "",
                        amount if amount is not None else "", b.get("outcome") or b.get("status") or b.get("result") or b.get("exception") or "",
                        iso(r.created_at), r.hash])
        return buf.getvalue()
    complete = (not filtered) and head is not None and rows and rows[-1].seq == head.seq
    from .passkeys import list_keys
    return {"format": "intentguard-export/1", "tenant": tenant_id, "exported_at": iso(now), "complete": bool(complete),
            "filtered": filtered, "public_keys": public_keys(tenant), "head": head.body if head else None,
            "approver_keys": list_keys(s, tenant_id), "receipts": [r.body for r in rows]}


def list_heads(s: Session, tenant_id: str) -> list[dict]:
    rows = s.execute(select(ChainHead).where(ChainHead.tenant_id == tenant_id).order_by(ChainHead.seq)).scalars().all()
    return [r.body for r in rows]


def publish_chain_head(s: Session, tenant_id: str, now: datetime) -> Optional[dict]:
    tenant = lock_tenant(s, tenant_id)
    head = publish_head(s, tenant, now)
    if head is None:
        return None
    if head.delivered_at is None:
        enqueue_event(s, tenant_id, "chain_head.published", head.body, now)
    return head.body


def monthly_statement(s: Session, tenant_id: str, agent_id: str, month: str) -> dict:
    rows = s.execute(select(Decision).where(Decision.tenant_id == tenant_id, Decision.agent_id == agent_id,
                                            Decision.window_month == month).order_by(Decision.decided_at)).scalars().all()
    by_outcome: dict[str, int] = {}
    captured = 0
    for d in rows:
        by_outcome[d.outcome] = by_outcome.get(d.outcome, 0) + 1
        captured += d.captured_amount - d.refunded_amount
    return {"agent_id": agent_id, "month": month, "decisions": len(rows), "by_outcome": by_outcome,
            "captured_net": captured,
            "lines": [{"decision_id": d.id, "decided_at": iso(d.decided_at), "type": d.action_type, "counterparty": d.counterparty,
                       "amount": d.amount, "outcome": d.outcome, "state": d.state, "captured": d.captured_amount} for d in rows]}


# ----------------------------------------------------------------------------- webhooks, events

def register_webhook(s: Session, tenant_id: str, url: str, events: list[str], now: datetime) -> dict:
    import secrets
    row = Webhook(id=new_id("whk"), tenant_id=tenant_id, url=url, secret=secrets.token_hex(16), events=events, created_at=now)
    s.add(row)
    return {"webhook_id": row.id, "url": url, "events": events, "secret": row.secret}


def enqueue_event(s: Session, tenant_id: str, event: str, payload: dict, now: datetime) -> None:
    hooks = s.execute(select(Webhook).where(Webhook.tenant_id == tenant_id)).scalars().all()
    for h in hooks:
        if event in (h.events or []) or "*" in (h.events or []):
            s.add(WebhookDelivery(tenant_id=tenant_id, webhook_id=h.id, event=event, payload={"event": event, "at": iso(now), **payload},
                                  status="pending", attempts=0, next_attempt_at=now, created_at=now))
