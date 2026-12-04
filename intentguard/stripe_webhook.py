"""v2.1: decide inside Stripe Issuing's real-time authorization webhook.

Stripe sends `issuing_authorization.request` to a synchronous endpoint and waits up to two
seconds for `{"approved": true|false}`. Pointing that endpoint at IntentGuard puts the full
decision chain (policy, ledger, receipts, holds) under every agent card a team already has,
with no SDK call. Captures and reversals arrive later as ordinary events and become reports.

Mapping (card metadata is set by the SDK's Stripe adapter, or by hand in the dashboard):
  card.metadata.intentguard_agent        -> agent_id   (else the tenant's stripe_default_agent)
  card.metadata.intentguard_intent       -> intent_id  (optional)
  card.metadata.intentguard_action_type  -> action_type (default: payment)
  pending_request.amount / currency      -> amount, currency (minor units)
  merchant_data.name (normalized)        -> counterparty; merchant_data.category -> counterparty_category
  authorization id                       -> idempotency_key and rail_ref

A hold cannot be answered synchronously, so a held authorization is declined; when a human
approves the hold, the next authorization for the same card, counterparty and amount is
matched to that approved decision and approved instead of being evaluated again.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import service
from .db.models import Decision, RailRef, Tenant
from .engine import ActionIn

RAIL = "stripe_issuing"
MATCH_WINDOW_MINUTES = 30


class StripeSignatureError(ValueError):
    pass


def verify_signature(secrets: list[str], header: Optional[str], body: bytes, tolerance: int = 300, now: Optional[float] = None) -> bool:
    """Stripe-Signature: t=<unix>,v1=<hex hmac-sha256(secret, f"{t}.{body}")>. Any configured secret may match."""
    if not header or not secrets:
        return False
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    ts, sigs = parts.get("t"), [v for k, v in (p.split("=", 1) for p in header.split(",") if "=" in p) if k == "v1"]
    if not ts or not sigs:
        return False
    try:
        if abs((now or time.time()) - int(ts)) > tolerance:
            return False
    except ValueError:
        return False
    signed = f"{ts}.".encode() + body
    for secret in secrets:
        expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
        if any(hmac.compare_digest(expected, s) for s in sigs):
            return True
    return False


def sign_for_test(secret: str, body: bytes, ts: Optional[int] = None) -> str:
    ts = ts or int(time.time())
    return f"t={ts},v1={hmac.new(secret.encode(), f'{ts}.'.encode() + body, hashlib.sha256).hexdigest()}"


def normalize_merchant(md: dict) -> str:
    """A stable counterparty id for a merchant: the URL if present, else a slug of the name."""
    url = (md.get("url") or "").strip().lower()
    if url:
        return re.sub(r"^https?://(www\.)?", "", url).split("/")[0]
    name = (md.get("name") or "merchant").strip().lower()
    return re.sub(r"[^a-z0-9.]+", "-", name).strip("-")[:120]


def action_from_authorization(auth: dict, tenant: Tenant) -> ActionIn:
    card = auth.get("card") or {}
    meta = card.get("metadata") or {}
    pr = auth.get("pending_request") or {}
    md = auth.get("merchant_data") or {}
    agent_id = meta.get("intentguard_agent") or tenant.stripe_default_agent
    if not agent_id:
        raise ValueError("card has no intentguard_agent metadata and the tenant has no stripe_default_agent")
    return ActionIn(
        agent_id=agent_id, action_type=meta.get("intentguard_action_type") or "payment",
        amount=int(pr.get("amount") or auth.get("amount") or 0), currency=str(pr.get("currency") or auth.get("currency") or "usd").upper(),
        counterparty=normalize_merchant(md), rail=RAIL, idempotency_key=auth["id"], intent_id=meta.get("intentguard_intent") or None,
        counterparty_category=md.get("category"),
        metadata={"stripe": {"authorization": auth["id"], "card": card.get("id"), "cardholder": card.get("cardholder") if isinstance(card.get("cardholder"), str) else (card.get("cardholder") or {}).get("id"),
                             "merchant": {k: md.get(k) for k in ("name", "category", "category_code", "network_id", "city", "country", "url")},
                             "is_amount_controllable": bool(pr.get("is_amount_controllable"))}},
    )


def _find_sdk_decision(s: Session, tenant_id: str, a: ActionIn, auth: dict) -> Optional[Decision]:
    """The SDK's Stripe adapter writes the decision id onto the card before it authorizes (set_limit), so
    that authorization is attached to the decision already made instead of being evaluated again."""
    did = ((auth.get("card") or {}).get("metadata") or {}).get("intentguard_decision")
    if not did:
        return None
    d = s.get(Decision, did)
    if d is None or d.tenant_id != tenant_id or d.agent_id != a.agent_id or d.state != "pending" or d.outcome != "allow":
        return None
    if a.amount > d.amount:
        return None
    has_ref = s.execute(select(RailRef.id).where(RailRef.decision_id == d.id, RailRef.status == "authorized")).first()
    return None if has_ref else d


def _find_approved_pending(s: Session, tenant_id: str, a: ActionIn, now: datetime) -> Optional[Decision]:
    """A hold approved by a human whose retry this authorization is: same agent, counterparty and amount,
    pending, on this rail, without a rail reference yet, inside the match window."""
    rows = s.execute(select(Decision).where(
        Decision.tenant_id == tenant_id, Decision.agent_id == a.agent_id, Decision.state == "pending",
        Decision.outcome == "allow", Decision.amount == a.amount, Decision.counterparty == a.counterparty,
        Decision.decided_at >= now - timedelta(minutes=MATCH_WINDOW_MINUTES), Decision.approval_id.is_not(None),
    ).order_by(Decision.decided_at.desc())).scalars().all()
    for d in rows:
        has_ref = s.execute(select(RailRef.id).where(RailRef.decision_id == d.id, RailRef.status == "authorized")).first()
        if not has_ref:
            return d
    return None


def handle_authorization_request(SessionLocal, scorer, tenant_id: str, event: dict, now: datetime, after_decision=None) -> dict:
    """Returns the body to send back to Stripe plus IntentGuard's view of the decision."""
    auth = event["data"]["object"]
    with SessionLocal() as s:
        tenant = s.get(Tenant, tenant_id)
    a = action_from_authorization(auth, tenant)
    with SessionLocal() as s, s.begin():
        sdk = _find_sdk_decision(s, tenant_id, a, auth)
        prior = sdk or _find_approved_pending(s, tenant_id, a, now)
        if prior is not None:
            s.add(RailRef(tenant_id=tenant_id, decision_id=prior.id, rail=RAIL, ref=auth["id"], status="authorized", amount=a.amount, updated_at=now))
            resp = service.decision_response(s, prior)
            resp["matched_sdk_decision" if sdk is not None else "matched_approved_hold"] = True
        else:
            resp = service.decide(s, tenant_id, a, now, scorer=scorer)
            if resp.get("outcome") == "allow" and resp.get("decision_id") and not resp.get("idempotent_replay"):
                s.add(RailRef(tenant_id=tenant_id, decision_id=resp["decision_id"], rail=RAIL, ref=auth["id"], status="authorized",
                              amount=a.amount, updated_at=now))
    if after_decision and not resp.get("idempotent_replay") and not resp.get("matched_approved_hold") and not resp.get("matched_sdk_decision"):
        after_decision(tenant_id, resp, now)
    approved = resp.get("outcome") == "allow" or (resp.get("enforced") is False)
    body: dict[str, Any] = {"approved": bool(approved),
                            "metadata": {"intentguard_decision": resp.get("decision_id") or "", "intentguard_outcome": resp.get("outcome", ""),
                                         "intentguard_enforced": "true" if resp.get("enforced", True) else "false",
                                         "intentguard_reason": ",".join(r.get("rule", "") for r in (resp.get("reasons") or []))[:450]}}
    if approved and (auth.get("pending_request") or {}).get("is_amount_controllable"):
        body["amount"] = a.amount
    return {"stripe": body, "decision": resp}


def _decision_for_authorization(s: Session, tenant_id: str, auth_id: str) -> Optional[Decision]:
    ref = s.execute(select(RailRef).where(RailRef.tenant_id == tenant_id, RailRef.ref == auth_id).order_by(RailRef.id.desc())).scalars().first()
    if ref is not None:
        return s.get(Decision, ref.decision_id)
    from .db.models import Action
    act = s.execute(select(Action).where(Action.tenant_id == tenant_id, Action.idempotency_key == auth_id, Action.rail == RAIL)).scalar_one_or_none()
    return s.execute(select(Decision).where(Decision.action_id == act.id)).scalar_one_or_none() if act else None


def handle_event(SessionLocal, tenant_id: str, event: dict, now: datetime) -> dict:
    """Captures, refunds and reversals become reports on the matching decision."""
    kind = event.get("type")
    obj = (event.get("data") or {}).get("object") or {}
    with SessionLocal() as s, s.begin():
        if kind == "issuing_transaction.created":
            auth_id = obj.get("authorization") if isinstance(obj.get("authorization"), str) else (obj.get("authorization") or {}).get("id")
            d = _decision_for_authorization(s, tenant_id, auth_id) if auth_id else None
            if d is None:
                return {"handled": False, "reason": "no decision for this authorization"}
            amount = abs(int(obj.get("amount") or 0))
            if obj.get("type") == "refund":
                if d.state not in ("captured", "settled", "refunded"):
                    return {"handled": False, "reason": f"refund on a decision in state {d.state}"}
                out = service.report(s, tenant_id, d.id, "refunded", amount, obj.get("id"), "stripe", now)
            else:
                if d.state in ("captured", "settled"):
                    return {"handled": True, "duplicate": True, "decision_id": d.id}
                out = service.report(s, tenant_id, d.id, "captured", amount, obj.get("id"), "stripe", now)
            return {"handled": True, "decision_id": d.id, "state": out.get("state"), "flags": out.get("flags")}
        if kind == "issuing_authorization.updated":
            d = _decision_for_authorization(s, tenant_id, obj.get("id", ""))
            if d is None:
                return {"handled": False, "reason": "no decision for this authorization"}
            if obj.get("status") == "reversed" and d.state in ("pending", "held"):
                out = service.report(s, tenant_id, d.id, "failed", None, obj.get("id"), "stripe", now)
                return {"handled": True, "decision_id": d.id, "state": out.get("state")}
            return {"handled": True, "decision_id": d.id, "state": d.state, "noop": True}
    return {"handled": False, "reason": f"ignored event type {kind}"}


def parse_event(body: bytes) -> dict:
    try:
        ev = json.loads(body)
    except json.JSONDecodeError as e:
        raise ValueError(f"not JSON: {e}") from e
    if not isinstance(ev, dict) or "type" not in ev or "data" not in ev:
        raise ValueError("not a Stripe event")
    return ev
