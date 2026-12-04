"""Scheduler-loop workers (no queue in v1): hold expiry, pending expiry, chain heads,
webhook delivery, fail-closed journal backfill. `run_once(now)` is what tests and the
eval harness call to move time forward deterministically."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Callable, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from . import ledger as L
from .canonical import canonicalize
from .config import settings
from .db.models import Approval, ChainHead, Decision, Tenant, Webhook, WebhookDelivery
from .journal import backfill
from .receipts import append_receipt, iso, lock_tenant
from .service import enqueue_event, policy_version

log = logging.getLogger("intentguard.workers")


def expire_pending(s: Session, now: datetime) -> int:
    """FR-20: release allows that were never reported."""
    due = s.execute(select(Decision.id).where(Decision.state == "pending", Decision.pending_expires_at.is_not(None),
                                              Decision.pending_expires_at < now)).scalars().all()
    n = 0
    for did in due:
        d0 = s.get(Decision, did)
        L.lock_agent(s, d0.tenant_id, d0.agent_id, create=False)
        if d0.intent_id:
            L.lock_intent(s, d0.tenant_id, d0.intent_id)
        d = s.execute(select(Decision).where(Decision.id == did).with_for_update().execution_options(populate_existing=True)).scalar_one()
        if d.state != "pending":
            continue
        reserved = d.reserved_amount
        L.release(s, d, now, kind="expired")
        d.state, d.pending_expires_at = "expired", None
        tenant = lock_tenant(s, d.tenant_id)
        append_receipt(s, tenant, "settlement", now, d.id, {"status": "expired_unreported", "amount": reserved, "rail_ref": None,
                                                            "flags": ["expired_unreported"], "state": d.state,
                                                            "captured_total": d.captured_amount, "refunded_total": d.refunded_amount,
                                                            "reported_by": "worker", "reported_at": iso(now)},
                       agent_id=d.agent_id, intent_id=d.intent_id, counterparty=d.counterparty)
        n += 1
    return n


def expire_holds(s: Session, now: datetime, expired: Optional[list[str]] = None) -> int:
    """FR-12: a hold past its deadline expires to deny, or to allow under the policy's ceiling."""
    due = s.execute(select(Approval.id).where(Approval.status == "open", Approval.expires_at < now)).scalars().all()
    n = 0
    for aid in due:
        ap0 = s.get(Approval, aid)
        L.lock_agent(s, ap0.tenant_id, ap0.agent_id, create=False)
        d0 = s.get(Decision, ap0.decision_id)
        if d0.intent_id:
            L.lock_intent(s, d0.tenant_id, d0.intent_id)
        ap = s.execute(select(Approval).where(Approval.id == aid).with_for_update().execution_options(populate_existing=True)).scalar_one()
        if ap.status != "open":
            continue
        d = s.execute(select(Decision).where(Decision.id == ap.decision_id).with_for_update().execution_options(populate_existing=True)).scalar_one()
        pol, _ = policy_version(s, d.tenant_id, d.policy_version)
        to_allow = (pol.defaults.expire_to == "allow" and pol.defaults.expire_to_allow_under is not None
                    and d.amount < pol.defaults.expire_to_allow_under)
        ap.status, ap.resolved_at = ("expired_to_allow" if to_allow else "expired"), now
        if to_allow:
            eff = pol.agent(d.agent_id)
            d.outcome, d.state = "allow", "pending"
            d.pending_expires_at = now + timedelta(minutes=eff.pending_timeout_minutes if eff else 60)
            result = "expired_to_allow"
        else:
            d.outcome, d.state = "deny", "denied"
            L.release(s, d, now, kind="expired")
            result = "expired"
        tenant = lock_tenant(s, d.tenant_id)
        append_receipt(s, tenant, "resolution", now, d.id, {"approval_id": ap.id, "approver_id": None, "channel": "worker",
                                                            "resolution": result, "resolved_at": iso(now), "exception": None,
                                                            "result": result, "approvals_so_far": len([r for r in ap.resolutions if r.get("resolution") == "approve"]),
                                                            "approvals_required": ap.approvals_required},
                       agent_id=d.agent_id, intent_id=d.intent_id, counterparty=d.counterparty)
        enqueue_event(s, d.tenant_id, "approval.resolved", {"approval_id": ap.id, "decision_id": d.id, "status": ap.status}, now)
        if expired is not None:
            expired.append(ap.id)
        n += 1
    return n


def publish_heads(s: Session, now: datetime, force: bool = False) -> int:
    """FR-31: sign the chain head of every tenant whose chain moved since the last head."""
    n = 0
    for tid in s.execute(select(Tenant.id)).scalars().all():
        tenant = lock_tenant(s, tid)
        if not tenant.receipt_seq:
            continue
        last = s.execute(select(ChainHead).where(ChainHead.tenant_id == tid).order_by(ChainHead.seq.desc())).scalars().first()
        if last is not None and last.seq == tenant.receipt_seq and not force:
            continue
        from .receipts import publish_head
        head = publish_head(s, tenant, now)
        if head is not None:
            enqueue_event(s, tid, "chain_head.published", head.body, now)
            head.delivered_at = now
            n += 1
    return n


def _sign_payload(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def deliver_webhooks(s: Session, now: datetime, client: Optional[httpx.Client] = None) -> int:
    """Best-effort delivery with backoff for 24 hours (FR-43)."""
    due = s.execute(select(WebhookDelivery).where(WebhookDelivery.status == "pending", WebhookDelivery.next_attempt_at <= now)
                    .order_by(WebhookDelivery.id).limit(200)).scalars().all()
    own = client is None
    client = client or httpx.Client(timeout=5.0)
    n = 0
    try:
        for dlv in due:
            hook = s.get(Webhook, dlv.webhook_id)
            body = canonicalize(dlv.payload)
            try:
                resp = client.post(hook.url, content=body, headers={"content-type": "application/json",
                                                                     "x-intentguard-event": dlv.event,
                                                                     "x-intentguard-signature": _sign_payload(hook.secret, body)})
                ok = 200 <= resp.status_code < 300
                err = None if ok else f"http {resp.status_code}"
            except Exception as e:  # noqa: BLE001
                ok, err = False, str(e)[:300]
            dlv.attempts += 1
            if ok:
                dlv.status = "delivered"
                n += 1
            else:
                dlv.last_error = err
                if now - dlv.created_at > timedelta(hours=24):
                    dlv.status = "failed"
                else:
                    dlv.next_attempt_at = now + timedelta(seconds=min(3600, 30 * 2 ** min(dlv.attempts, 7)))
    finally:
        if own:
            client.close()
    return n


def run_once(SessionLocal: sessionmaker, now: Optional[datetime] = None, deliver: bool = True, heads: bool = False,
             slack_factory=None) -> dict:
    now = now or settings.now()
    out = {}
    expired: list[str] = []
    with SessionLocal() as s, s.begin():
        out["holds_expired"] = expire_holds(s, now, expired)
    if slack_factory is not None:
        from . import slack as _slack
        for aid in expired:
            try:
                _slack.refresh_message(SessionLocal, slack_factory, aid, now)
            except Exception:  # noqa: BLE001
                log.exception("slack refresh failed for %s", aid)
    with SessionLocal() as s, s.begin():
        out["pending_expired"] = expire_pending(s, now)
    with SessionLocal() as s, s.begin():
        out["journal_backfilled"] = backfill(s, now)
    if slack_factory is not None:
        from . import alerts as _alerts
        try:
            out["alerts_fired"] = _alerts.worker_checks(SessionLocal, slack_factory, now)
        except Exception:  # noqa: BLE001
            log.exception("alert checks failed")
    if heads:
        with SessionLocal() as s, s.begin():
            out["heads_published"] = publish_heads(s, now)
    if deliver:
        with SessionLocal() as s, s.begin():
            out["webhooks_delivered"] = deliver_webhooks(s, now)
    return out


class WorkerLoop:
    """Background thread used by the service process."""

    def __init__(self, SessionLocal: sessionmaker, interval: int, head_interval: int, now: Callable[[], datetime],
                 slack_factory=None):
        self.SessionLocal, self.interval, self.head_interval, self.now = SessionLocal, interval, head_interval, now
        self.slack_factory = slack_factory
        self._stop = threading.Event()
        self._last_heads = 0.0
        self.thread = threading.Thread(target=self._run, name="ig-workers", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                heads = (time.time() - self._last_heads) >= self.head_interval
                run_once(self.SessionLocal, self.now(), deliver=True, heads=heads, slack_factory=self.slack_factory)
                if heads:
                    self._last_heads = time.time()
            except Exception:  # noqa: BLE001
                log.exception("worker loop iteration failed")
