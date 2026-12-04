"""Slack inbox and alerts, with a fake Slack Web API."""
import hashlib
import hmac
import json
import time
from urllib.parse import quote_plus

import pytest

from intentguard.config import settings

SECRET = "test-signing-secret"


class FakeSlack:
    calls: list = []

    def __init__(self, token):
        self.token = token
        self._ts = 0

    def post_message(self, channel, text, blocks):
        FakeSlack.calls.append(("post", channel, text, blocks))
        return f"171.{len(FakeSlack.calls)}"

    def update_message(self, channel, ts, text, blocks):
        FakeSlack.calls.append(("update", channel, ts, text, blocks))

    def post_ephemeral(self, channel, user, text):
        FakeSlack.calls.append(("ephemeral", channel, user, text))

    def open_view(self, trigger_id, view):
        FakeSlack.calls.append(("view", trigger_id, view))


@pytest.fixture
def hs(hp, monkeypatch):
    FakeSlack.calls = []
    hp.app.state.slack_factory = FakeSlack
    monkeypatch.setattr(settings, "slack_signing_secret", SECRET)
    hp.c.put("/v1/tenant/slack", json={"bot_token": "xoxb-test", "channel": "C0APPROVALS"}, headers=hp.H)
    return hp


def _signed(body: str, secret: str = SECRET, ts: int | None = None) -> dict:
    ts = ts or int(time.time())
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
    return {"x-slack-signature": sig, "x-slack-request-timestamp": str(ts), "content-type": "application/x-www-form-urlencoded"}


def _interaction(h, payload: dict, secret: str = SECRET):
    body = "payload=" + quote_plus(json.dumps(payload))
    return h.c.post("/slack/interactions", content=body, headers=_signed(body, secret))


def _block_action(approval_id: str, action_id: str, user: str = "U0123", channel: str = "C0APPROVALS") -> dict:
    return {"type": "block_actions", "user": {"id": user}, "channel": {"id": channel}, "trigger_id": "trig_1",
            "message": {"ts": "171.1"}, "actions": [{"action_id": action_id, "value": approval_id}]}


def test_hold_is_posted_with_buttons_and_context(hs):
    it = hs.intent(expected_total=100000, purpose="Book SFO->NYC")
    d = hs.decide(intent_id=it["intent_id"], amount=90000)
    assert d["outcome"] == "hold"
    posts = [c for c in FakeSlack.calls if c[0] == "post"]
    assert len(posts) == 1 and posts[0][1] == "C0APPROVALS"
    text, blocks = posts[0][2], posts[0][3]
    assert "travel-bot" in text and "900.00" in text and "united.com" in text
    actions = [b for b in blocks if b["type"] == "actions"][0]["elements"]
    assert [a["action_id"] for a in actions] == ["ig_approve", "ig_deny", "ig_approve_limit"]
    assert all(a["value"] == d["approval"]["id"] for a in actions)
    fields = " ".join(f["text"] for f in blocks[1]["fields"])
    assert "Book SFO->NYC" in fields and "Daily budget left" in fields
    assert "<@U0123>" in blocks[3]["elements"][0]["text"] and "<@U0456>" in blocks[3]["elements"][0]["text"]


def test_approve_button_resolves_and_updates_message(hs):
    it = hs.intent(expected_total=100000)
    d = hs.decide(intent_id=it["intent_id"], amount=90000)
    r = _interaction(hs, _block_action(d["approval"]["id"], "ig_approve", user="U0123"))
    assert r.status_code == 200
    g = hs.get(d["decision_id"])
    assert g["outcome"] == "allow" and g["state"] == "pending"
    assert g["approval"]["resolutions"][0]["approver_id"] == "amudhan@acme.com"
    assert g["approval"]["resolutions"][0]["channel"] == "slack:U0123"
    upd = [c for c in FakeSlack.calls if c[0] == "update"][-1]
    assert upd[2] == "171.1" and upd[3].startswith("Approved:") and not any(b["type"] == "actions" for b in upd[4])


def test_deny_button_releases(hs):
    it = hs.intent(expected_total=100000)
    d = hs.decide(intent_id=it["intent_id"], amount=90000)
    _interaction(hs, _block_action(d["approval"]["id"], "ig_deny", user="U0456"))
    g = hs.get(d["decision_id"])
    assert g["state"] == "denied" and hs.ledger()["daily"]["consumed"] == 0


def test_bad_signature_and_stale_timestamp_rejected(hs):
    it = hs.intent(expected_total=100000)
    d = hs.decide(intent_id=it["intent_id"], amount=90000)
    r = _interaction(hs, _block_action(d["approval"]["id"], "ig_approve"), secret="wrong")
    assert r.status_code == 401
    body = "payload=" + quote_plus(json.dumps(_block_action(d["approval"]["id"], "ig_approve")))
    r = hs.c.post("/slack/interactions", content=body, headers=_signed(body, SECRET, ts=int(time.time()) - 3600))
    assert r.status_code == 401
    assert hs.get(d["decision_id"])["state"] == "held"


def test_unlisted_slack_user_is_rejected_with_receipt_and_ephemeral(hs):
    it = hs.intent(expected_total=100000)
    d = hs.decide(intent_id=it["intent_id"], amount=90000)
    r = _interaction(hs, _block_action(d["approval"]["id"], "ig_approve", user="U9999"))
    assert r.status_code == 200
    assert hs.get(d["decision_id"])["state"] == "held"
    eph = [c for c in FakeSlack.calls if c[0] == "ephemeral"]
    assert eph and eph[0][2] == "U9999" and "not an approver" in eph[0][3]
    last = hs.export()["receipts"][-1]
    assert last["kind"] == "resolution" and last["result"] == "rejected_resolution" and last["approver_id"] == "slack:U9999"


def test_approve_with_new_limit_modal_flow(hs):
    it = hs.intent(expected_total=100000)
    d = hs.decide(intent_id=it["intent_id"], amount=90000)
    aid = d["approval"]["id"]
    _interaction(hs, _block_action(aid, "ig_approve_limit", user="U0456"))
    view = [c for c in FakeSlack.calls if c[0] == "view"][0][2]
    assert view["callback_id"] == "ig_approve_limit_submit" and view["private_metadata"] == aid
    r = _interaction(hs, {"type": "view_submission", "user": {"id": "U0456"},
                          "view": {"callback_id": "ig_approve_limit_submit", "private_metadata": aid,
                                   "state": {"values": {"limit": {"value": {"value": "95,000"}}}}}})
    assert r.json() == {"response_action": "clear"}
    g = hs.get(d["decision_id"])
    assert g["outcome"] == "allow" and g["approval"]["resolutions"][0]["exception"] == {"per_transaction": 95000}


def test_two_approvers_message_shows_progress(h, monkeypatch):
    FakeSlack.calls = []
    h.app.state.slack_factory = FakeSlack
    monkeypatch.setattr(settings, "slack_signing_secret", SECRET)
    h.publish(overrides={"agents": {"travel-bot": {"per_transaction": 1000000, "max_intent_total": 2000000,
                                                   "budgets": {"daily": 2000000, "weekly": 6000000}}}})
    h.c.put("/v1/tenant/slack", json={"bot_token": "xoxb-test", "channel": "C0APPROVALS"}, headers=h.H)
    it = h.intent(expected_total=800000)
    d = h.decide(intent_id=it["intent_id"], amount=600000)
    _interaction(h, _block_action(d["approval"]["id"], "ig_approve", user="U0123"))
    upd = [c for c in FakeSlack.calls if c[0] == "update"][-1]
    assert "1 of 2 so far" in upd[4][3]["elements"][0]["text"] and any(b["type"] == "actions" for b in upd[4])
    assert "(1 of 2 approvals so far)" in upd[3]
    _interaction(h, _block_action(d["approval"]["id"], "ig_approve", user="U0456"))
    assert h.get(d["decision_id"])["outcome"] == "allow"


def test_expiry_updates_slack_message(hs, clock):
    it = hs.intent(expected_total=100000)
    d = hs.decide(intent_id=it["intent_id"], amount=90000)
    clock.advance(minutes=16)
    hs.workers()
    upd = [c for c in FakeSlack.calls if c[0] == "update"][-1]
    assert upd[3].startswith("Expired (denied):")


def test_dry_run_holds_are_not_posted(hs):
    hs.set_dry_run("travel-bot", True)
    it = hs.intent(expected_total=100000)
    hs.decide(intent_id=it["intent_id"], amount=90000)
    assert not [c for c in FakeSlack.calls if c[0] == "post"]


def test_budget_alerts_fire_once_per_window(hs):
    it = hs.intent(expected_total=200000)
    hs.decide(intent_id=it["intent_id"], amount=100000)
    hs.decide(intent_id=it["intent_id"], amount=70000, counterparty="marriott.com")   # 170,000 of 200,000 = 85%
    budget = lambda: [a for a in hs.c.get("/v1/alerts", headers=hs.H).json()["alerts"] if a["kind"].startswith("budget")]  # noqa: E731
    alerts = budget()
    assert [a["kind"] for a in alerts] == ["budget_80"] and alerts[0]["delivered_slack"]
    hs.decide(intent_id=it["intent_id"], amount=10000, counterparty="marriott.com")   # 90%, same level: no new alert
    assert len(budget()) == 1
    hs.decide(intent_id=it["intent_id"], amount=20000, counterparty="delta.com")      # exactly 100%
    assert [a["kind"] for a in budget()] == ["budget_100", "budget_80"]
    posts = [c for c in FakeSlack.calls if c[0] == "post" and "budget" in c[2]]
    assert len(posts) == 2


def test_deny_spike_hold_age_pending_and_policy_alerts(hs, clock):
    hs.c.put("/v1/tenant/slack", json={"channel": "C0APPROVALS"}, headers=hs.H)
    it = hs.intent(expected_total=200000)
    for i in range(10):
        hs.decide(intent_id=it["intent_id"], amount=160000, key=f"big-{i}")   # per_transaction denies
    kinds = {a["kind"] for a in hs.c.get("/v1/alerts", headers=hs.H).json()["alerts"]}
    assert "deny_spike" in kinds
    clock.advance(minutes=2)   # clear the per-minute velocity window
    d = hs.decide(intent_id=it["intent_id"], amount=41000)                   # allow -> pending
    assert d["outcome"] == "allow"
    h2 = hs.decide(intent_id=it["intent_id"], amount=90000, counterparty="marriott.com")  # hold (review_over)
    assert h2["outcome"] == "hold"
    clock.advance(minutes=8)
    out = hs.workers()
    assert out["alerts_fired"] >= 1
    kinds = {a["kind"] for a in hs.c.get("/v1/alerts", headers=hs.H).json()["alerts"]}
    assert "hold_half_timeout" in kinds
    clock.advance(minutes=45)   # pending expires at +60; now at +53
    hs.workers()
    kinds = {a["kind"] for a in hs.c.get("/v1/alerts", headers=hs.H).json()["alerts"]}
    assert "pending_expiring" in kinds
    hs.publish(overrides={"version": 2})
    hs.freeze("travel-bot")
    kinds = [a["kind"] for a in hs.c.get("/v1/alerts", headers=hs.H).json()["alerts"]]
    assert "policy_published" in kinds and "freeze_set" in kinds
