"""Slack approval inbox (FR-23, FR-24, FR-26): post holds with buttons, verify interactions
with the signing secret, resolve through the same service function the API uses, and keep
the message in step with the approval's state. One Slack app serves every tenant; each tenant
stores its own bot token and channel."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime
from typing import Any, Callable, Optional

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from . import service
from .db.models import Approval, Decision, Intent, Tenant
from .ledger import totals
from .receipts import iso

SlackFactory = Callable[[str], "SlackClient"]


class SlackClient:
    """Thin Web API client; swap it for a fake in tests."""

    def __init__(self, token: str, http: Optional[httpx.Client] = None):
        self.token = token
        self.http = http or httpx.Client(base_url="https://slack.com/api", timeout=5.0)

    def _call(self, method: str, body: dict) -> dict:
        r = self.http.post(f"/{method}", json=body, headers={"authorization": f"Bearer {self.token}"})
        data = r.json() if r.content else {}
        if not data.get("ok"):
            raise RuntimeError(f"slack {method} failed: {data.get('error', r.status_code)}")
        return data

    def post_message(self, channel: str, text: str, blocks: list) -> str:
        return self._call("chat.postMessage", {"channel": channel, "text": text, "blocks": blocks})["ts"]

    def update_message(self, channel: str, ts: str, text: str, blocks: list) -> None:
        self._call("chat.update", {"channel": channel, "ts": ts, "text": text, "blocks": blocks})

    def post_ephemeral(self, channel: str, user: str, text: str) -> None:
        self._call("chat.postEphemeral", {"channel": channel, "user": user, "text": text})

    def open_view(self, trigger_id: str, view: dict) -> None:
        self._call("views.open", {"trigger_id": trigger_id, "view": view})


def verify_signature(secret: str, timestamp: str, body: bytes, signature: str, now: Optional[float] = None) -> bool:
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs((now or time.time()) - ts) > 300:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")


def money(amount: int, currency: str) -> str:
    return f"{currency} {amount / 100:,.2f}" if currency not in ("USDC", "USDT") else f"{amount / 1_000_000:,.2f} {currency}"


def approver_for_slack_user(policy, user_id: str):
    for a in policy.approvers:
        if f"slack:{user_id}" in (a.channels or []):
            return a
    return None


# ----------------------------------------------------------------------------- message building

def _context(s: Session, ap: Approval, d: Decision, now: datetime) -> dict:
    intent = s.get(Intent, d.intent_id) if d.intent_id else None
    pol, _ = service.policy_version(s, d.tenant_id, d.policy_version)
    eff = pol.agent(d.agent_id)
    tz = eff.timezone if eff else pol.defaults.timezone
    led = totals(s, d.tenant_id, d.agent_id, now, tz)
    daily_limit = eff.policy.budgets.daily if eff else None
    day_ago = now.replace(hour=0, minute=0, second=0, microsecond=0)
    agent_recent = int(s.execute(select(func.count()).select_from(Decision).where(
        Decision.tenant_id == d.tenant_id, Decision.agent_id == d.agent_id, Decision.decided_at >= day_ago)).scalar_one())
    cp_recent = int(s.execute(select(func.count()).select_from(Decision).where(
        Decision.tenant_id == d.tenant_id, Decision.agent_id == d.agent_id, Decision.counterparty == d.counterparty,
        Decision.outcome != "deny")).scalar_one())
    return {"intent": intent, "daily_remaining": (daily_limit - led["daily"]["consumed"]) if daily_limit is not None else None,
            "agent_today": agent_recent, "counterparty_history": cp_recent, "approvers": pol.approvers}


def build_blocks(s: Session, ap: Approval, d: Decision, now: datetime, currency: str) -> tuple[str, list]:
    ctx = _context(s, ap, d, now)
    text = f"Hold: {d.agent_id} wants to spend {money(d.amount, currency)} at {d.counterparty}"
    rules = ", ".join(f"`{r.get('rule')}`" for r in (d.reasons or [])) or "—"
    why = "\n".join(f"• {r.get('message')}" for r in (d.reasons or []))
    fields = [
        f"*Amount*\n{money(d.amount, currency)}", f"*Counterparty*\n{d.counterparty}",
        f"*Agent*\n{d.agent_id}", f"*Type*\n{d.action_type}",
        f"*Intent*\n{(ctx['intent'].purpose if ctx['intent'] else 'none')}",
        f"*Daily budget left*\n{money(ctx['daily_remaining'], currency) if ctx['daily_remaining'] is not None else '—'}",
        f"*Agent today*\n{ctx['agent_today']} decisions", f"*This counterparty*\n{ctx['counterparty_history']} prior non-denied",
    ]
    mentions = " ".join(f"<@{c.split(':', 1)[1]}>" for a in ctx["approvers"] if a.id in (ap.eligible or [])
                        for c in (a.channels or []) if c.startswith("slack:"))
    status_line = f"Needs {ap.approvals_required} approval(s) · rule(s): {rules} · expires {iso(ap.expires_at)}"
    so_far = len([r for r in ap.resolutions if r["resolution"] == "approve"])
    if ap.status == "open" and so_far:
        status_line += f" · {so_far} of {ap.approvals_required} so far"
        text += f" ({so_far} of {ap.approvals_required} approvals so far)"
    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": text[:150]}},
        {"type": "section", "fields": [{"type": "mrkdwn", "text": f} for f in fields]},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*Why it is held*\n{why}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": status_line + (f" · {mentions}" if mentions else "")}]},
    ]
    if ap.status == "open":
        blocks.append({"type": "actions", "block_id": f"ig_actions_{ap.id}", "elements": [
            {"type": "button", "action_id": "ig_approve", "value": ap.id, "style": "primary",
             "text": {"type": "plain_text", "text": "Approve"}},
            {"type": "button", "action_id": "ig_deny", "value": ap.id, "style": "danger",
             "text": {"type": "plain_text", "text": "Deny"}},
            {"type": "button", "action_id": "ig_approve_limit", "value": ap.id,
             "text": {"type": "plain_text", "text": "Approve with new limit"}},
        ]})
    else:
        who = ", ".join(f"{r['approver_id']} ({r['resolution']})" for r in ap.resolutions) or "nobody"
        label = {"approved": "Approved", "denied": "Denied", "expired": "Expired (denied)",
                 "expired_to_allow": "Expired to allow", "captured_in_dry_run": "Captured in dry-run"}.get(ap.status, ap.status)
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*{label}* · {who} · {iso(ap.resolved_at)}"}})
        text = f"{label}: {text}"
    return text, blocks


def limit_modal(ap_id: str, currency: str) -> dict:
    return {"type": "modal", "callback_id": "ig_approve_limit_submit", "private_metadata": ap_id,
            "title": {"type": "plain_text", "text": "Approve with new limit"},
            "submit": {"type": "plain_text", "text": "Approve"},
            "blocks": [{"type": "input", "block_id": "limit", "label": {"type": "plain_text", "text": f"One-time ceiling for this decision ({currency}, minor units)"},
                        "element": {"type": "plain_text_input", "action_id": "value"}}]}


# ----------------------------------------------------------------------------- posting and refreshing

def tenant_slack(s: Session, tenant_id: str) -> Optional[tuple[str, str]]:
    t = s.get(Tenant, tenant_id)
    if t is None or not t.slack_bot_token or not t.slack_channel:
        return None
    return t.slack_bot_token, t.slack_channel


def notify_hold(SessionLocal: sessionmaker, factory: SlackFactory, tenant_id: str, approval_id: str, now: datetime) -> bool:
    """Post the hold to the tenant's channel (after the decision transaction committed)."""
    with SessionLocal() as s, s.begin():
        cfg = tenant_slack(s, tenant_id)
        ap = s.get(Approval, approval_id)
        if cfg is None or ap is None or not ap.enforced or ap.slack_ts:
            return False
        d = s.get(Decision, ap.decision_id)
        currency = s.get(Intent, d.intent_id).currency if d.intent_id and s.get(Intent, d.intent_id) else "USD"
        text, blocks = build_blocks(s, ap, d, now, currency)
        token, channel = cfg
        try:
            ts = factory(token).post_message(channel, text, blocks)
        except Exception as e:  # noqa: BLE001
            ap.slack_error = str(e)[:300]
            return False
        ap.slack_channel, ap.slack_ts = channel, ts
        return True


def refresh_message(SessionLocal: sessionmaker, factory: SlackFactory, approval_id: str, now: datetime) -> bool:
    with SessionLocal() as s, s.begin():
        ap = s.get(Approval, approval_id)
        if ap is None or not ap.slack_ts:
            return False
        cfg = tenant_slack(s, ap.tenant_id)
        if cfg is None:
            return False
        d = s.get(Decision, ap.decision_id)
        currency = s.get(Intent, d.intent_id).currency if d.intent_id and s.get(Intent, d.intent_id) else "USD"
        text, blocks = build_blocks(s, ap, d, now, currency)
        try:
            factory(cfg[0]).update_message(ap.slack_channel, ap.slack_ts, text, blocks)
        except Exception as e:  # noqa: BLE001
            ap.slack_error = str(e)[:300]
            return False
        return True


def post_alert(SessionLocal: sessionmaker, factory: SlackFactory, tenant_id: str, text: str) -> bool:
    with SessionLocal() as s:
        cfg = tenant_slack(s, tenant_id)
    if cfg is None:
        return False
    try:
        factory(cfg[0]).post_message(cfg[1], text, [{"type": "section", "text": {"type": "mrkdwn", "text": text}}])
        return True
    except Exception:  # noqa: BLE001
        return False


# ----------------------------------------------------------------------------- interaction handling

def handle_interaction(SessionLocal: sessionmaker, factory: SlackFactory, payload: dict, now: datetime) -> dict:
    """Resolve a block action or a modal submission. Returns the HTTP response body for Slack."""
    kind = payload.get("type")
    user_id = (payload.get("user") or {}).get("id", "")
    if kind == "block_actions":
        action = (payload.get("actions") or [{}])[0]
        action_id, approval_id = action.get("action_id"), action.get("value")
        channel = (payload.get("channel") or {}).get("id")
        if action_id == "ig_approve_limit":
            with SessionLocal() as s:
                ap = s.get(Approval, approval_id)
                cfg = tenant_slack(s, ap.tenant_id) if ap else None
                d = s.get(Decision, ap.decision_id) if ap else None
                currency = s.get(Intent, d.intent_id).currency if d and d.intent_id and s.get(Intent, d.intent_id) else "USD"
            if cfg and payload.get("trigger_id"):
                factory(cfg[0]).open_view(payload["trigger_id"], limit_modal(approval_id, currency))
            return {}
        resolution = "approve" if action_id == "ig_approve" else "deny" if action_id == "ig_deny" else None
        if resolution is None:
            return {}
        return _resolve_from_slack(SessionLocal, factory, approval_id, user_id, resolution, None, channel, now)
    if kind == "view_submission" and (payload.get("view") or {}).get("callback_id") == "ig_approve_limit_submit":
        view = payload["view"]
        approval_id = view.get("private_metadata")
        raw = ((view.get("state") or {}).get("values") or {}).get("limit", {}).get("value", {}).get("value", "")
        try:
            new_limit = int(str(raw).replace(",", "").strip())
        except ValueError:
            return {"response_action": "errors", "errors": {"limit": "Enter the ceiling in minor units, digits only"}}
        _resolve_from_slack(SessionLocal, factory, approval_id, user_id, "approve", new_limit, None, now)
        return {"response_action": "clear"}
    return {}


def _resolve_from_slack(SessionLocal: sessionmaker, factory: SlackFactory, approval_id: str, user_id: str,
                        resolution: str, new_limit: Optional[int], channel: Optional[str], now: datetime) -> dict:
    with SessionLocal() as s:
        ap = s.get(Approval, approval_id)
        if ap is None:
            return {}
        d = s.get(Decision, ap.decision_id)
        pol, _ = service.policy_version(s, ap.tenant_id, d.policy_version)
        approver = approver_for_slack_user(pol, user_id)
        cfg = tenant_slack(s, ap.tenant_id)
    approver_id = approver.id if approver else f"slack:{user_id}"
    outcome: dict[str, Any] = {"approval_id": approval_id, "approver_id": approver_id}
    try:
        with SessionLocal() as s, s.begin():
            res = service.resolve(s, ap.tenant_id, approval_id, approver_id, resolution, new_limit, f"slack:{user_id}", now)
        outcome["result"], outcome["error"] = res.get("result"), res.get("error")
    except service.ServiceError as e:
        outcome["result"], outcome["error"] = "rejected_resolution", e.message
    if outcome["result"] == "rejected_resolution" and cfg and channel:
        try:
            factory(cfg[0]).post_ephemeral(channel, user_id, f"IntentGuard did not accept that: {outcome['error']}")
        except Exception:  # noqa: BLE001
            pass
    refresh_message(SessionLocal, factory, approval_id, now)
    return outcome


def parse_payload(form_payload: str) -> dict:
    try:
        return json.loads(form_payload or "{}")
    except json.JSONDecodeError:
        return {}
