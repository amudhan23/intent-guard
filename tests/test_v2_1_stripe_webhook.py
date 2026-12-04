"""v2.1: IntentGuard decides inside Stripe Issuing's real-time authorization webhook."""
import json
import time

import pytest

from intentguard import stripe_webhook as sw
from intentguard.receipts import iso

SECRET = "whsec_test_secret_1"
CARD_BOT = {
    "agents": {
        "card-bot": {
            "action_types": ["payment"], "intents": "optional", "per_transaction": 50000,
            "budgets": {"daily": 100000},
            "counterparties": {"mode": "allow", "allow": ["*.amazon.com", "figma.com", "openai.com", "hetzner.com"], "deny": ["*.ru"]},
            "velocity": {"per_minute": 10, "per_hour": 100, "per_day": 500, "new_counterparties_per_day": 10},
            "review_over": 30000,
        }
    }
}


def _auth_event(auth_id="iauth_1", amount=1999, merchant=None, card_meta=None, controllable=False, api_version="2025-03-31.basil"):
    md = merchant or {"name": "Figma Inc", "url": "https://figma.com", "category": "computer_software_stores", "country": "US"}
    return {
        "id": f"evt_{auth_id}", "object": "event", "api_version": api_version, "type": "issuing_authorization.request",
        "data": {"object": {
            "id": auth_id, "object": "issuing.authorization", "amount": 0, "currency": "usd", "status": "pending",
            "pending_request": {"amount": amount, "currency": "usd", "is_amount_controllable": controllable},
            "merchant_data": md,
            "card": {"id": "ic_1", "cardholder": "ich_1", "metadata": card_meta if card_meta is not None else {"intentguard_agent": "card-bot"}},
        }},
    }


def _tx_event(auth_id, amount, kind="capture", tx_id="ipi_1"):
    return {"id": f"evt_{tx_id}", "object": "event", "api_version": "2025-03-31.basil", "type": "issuing_transaction.created",
            "data": {"object": {"id": tx_id, "object": "issuing.transaction", "type": kind, "authorization": auth_id,
                                "amount": -amount if kind == "capture" else amount, "currency": "usd"}}}


def _reversed_event(auth_id):
    return {"id": f"evt_rev_{auth_id}", "object": "event", "api_version": "2025-03-31.basil", "type": "issuing_authorization.updated",
            "data": {"object": {"id": auth_id, "object": "issuing.authorization", "status": "reversed"}}}


def _post(h, event, secret=SECRET, ts=None, raw=None):
    body = raw if raw is not None else json.dumps(event).encode()
    sig = sw.sign_for_test(secret, body, ts=ts)
    return h.c.post(f"/stripe/{h.tenant_id}/issuing", content=body, headers={"stripe-signature": sig, "content-type": "application/json"})


@pytest.fixture
def hs(h):
    h.publish(overrides=CARD_BOT)
    r = h.c.put("/v1/tenant/stripe", json={"webhook_secrets": [SECRET], "default_agent": "card-bot"}, headers=h.H)
    assert r.status_code == 200, r.text
    assert r.json()["endpoint"] == f"/stripe/{h.tenant_id}/issuing"
    return h


# ----------------------------------------------------------------------------- signature

def test_signature_roundtrip_tolerance_and_rotation():
    body = b'{"x":1}'
    sig = sw.sign_for_test("s1", body, ts=1_000_000)
    assert sw.verify_signature(["s1"], sig, body, now=1_000_100)
    assert sw.verify_signature(["old", "s1"], sig, body, now=1_000_100)        # rotation: any configured secret
    assert not sw.verify_signature(["s2"], sig, body, now=1_000_100)
    assert not sw.verify_signature(["s1"], sig, body + b" ", now=1_000_100)    # body changed
    assert not sw.verify_signature(["s1"], sig, body, now=1_000_000 + 301)    # too old
    assert not sw.verify_signature([], sig, body, now=1_000_100)
    assert not sw.verify_signature(["s1"], None, body)
    assert not sw.verify_signature(["s1"], "garbage", body)


def test_unsigned_or_badly_signed_requests_are_rejected(hs):
    ev = _auth_event()
    r = _post(hs, ev, secret="wrong")
    assert r.status_code == 401 and r.json()["error"]["code"] == "bad_stripe_signature"
    r = hs.c.post(f"/stripe/{hs.tenant_id}/issuing", json=ev)
    assert r.status_code == 401
    r = _post(hs, ev, ts=int(time.time()) - 3600)
    assert r.status_code == 401
    r = _post(hs, None, raw=b"not json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_event"
    # nothing was decided
    assert [r for r in hs.export()["receipts"] if r["kind"] == "decision"] == []


def test_unknown_tenant_has_no_secrets_and_is_rejected(hs):
    body = json.dumps(_auth_event()).encode()
    r = hs.c.post("/stripe/nobody/issuing", content=body, headers={"stripe-signature": sw.sign_for_test(SECRET, body)})
    assert r.status_code == 401


# ----------------------------------------------------------------------------- authorization decisions

def test_allow_approves_and_records_rail_ref(hs):
    r = _post(hs, _auth_event("iauth_ok", amount=1999))
    assert r.status_code == 200, r.text
    assert r.headers["stripe-version"] == "2025-03-31.basil"
    out = r.json()
    assert out["approved"] is True
    assert out["metadata"]["intentguard_outcome"] == "allow"
    assert "amount" not in out                                   # not amount-controllable
    did = out["metadata"]["intentguard_decision"]
    d = hs.get(did)
    assert d["outcome"] == "allow" and d["state"] == "pending"
    # the action carries the Stripe mapping
    body = hs.c.get(f"/v1/receipts/{d['receipt_id']}", headers=hs.H).json()
    assert body["action"]["rail"] == "stripe_issuing" and body["action"]["idempotency_key"] == "iauth_ok"
    assert body["action"]["counterparty"] == "figma.com" and body["action"]["agent_id"] == "card-bot"
    assert body["timing_ms"]["total_ms"] >= 0
    # the reserve is on the ledger
    assert hs.ledger("card-bot")["daily"]["pending"] == 1999


def test_same_authorization_replayed_is_idempotent(hs):
    a = _post(hs, _auth_event("iauth_dup", amount=1000)).json()
    b = _post(hs, _auth_event("iauth_dup", amount=1000)).json()
    assert a["metadata"]["intentguard_decision"] == b["metadata"]["intentguard_decision"]
    assert hs.ledger("card-bot")["daily"]["pending"] == 1000


def test_deny_declines_with_reason_metadata(hs):
    r = _post(hs, _auth_event("iauth_bad", amount=1000, merchant={"name": "Shady Shop", "url": "https://shop.example.ru"}))
    out = r.json()
    assert out["approved"] is False
    assert out["metadata"]["intentguard_outcome"] == "deny"
    assert "counterparty" in out["metadata"]["intentguard_reason"]
    assert hs.get(out["metadata"]["intentguard_decision"])["state"] == "denied"


def test_over_limit_declines(hs):
    out = _post(hs, _auth_event("iauth_big", amount=60000)).json()
    assert out["approved"] is False and "per_transaction" in out["metadata"]["intentguard_reason"]


def test_amount_controllable_echoes_the_amount(hs):
    out = _post(hs, _auth_event("iauth_ctl", amount=2500, controllable=True)).json()
    assert out["approved"] is True and out["amount"] == 2500


def test_default_agent_used_when_card_has_no_metadata(hs):
    out = _post(hs, _auth_event("iauth_noagent", amount=500, card_meta={})).json()
    assert out["approved"] is True
    assert hs.get(out["metadata"]["intentguard_decision"])["outcome"] == "allow"


def test_no_agent_anywhere_fails_closed_and_journals(hs, tmp_path):
    hs.c.put("/v1/tenant/stripe", json={"webhook_secrets": [SECRET], "default_agent": ""}, headers=hs.H)
    out = _post(hs, _auth_event("iauth_orphan", amount=500, card_meta={})).json()
    assert out["approved"] is False and out["metadata"]["intentguard_reason"] == "fail_closed"
    # the journal line is backfilled into a fail_closed receipt that names the authorization
    assert hs.workers()["journal_backfilled"] == 1
    fc = [r for r in hs.export()["receipts"] if r["kind"] == "fail_closed"]
    assert len(fc) == 1 and fc[0]["action"]["idempotency_key"] == "iauth_orphan" and fc[0]["action"]["rail"] == "stripe_issuing"


def test_store_outage_fails_closed(hs):
    hs.break_store()
    try:
        r = _post(hs, _auth_event("iauth_outage", amount=500))
        assert r.status_code == 200
        assert r.json() == {"approved": False, "metadata": {"intentguard_outcome": "deny", "intentguard_reason": "fail_closed"}}
        # a capture event during the outage is a 503 so Stripe retries it later
        assert _post(hs, _tx_event("iauth_outage", 500)).status_code == 503
    finally:
        hs.fix_store()
    assert hs.workers()["journal_backfilled"] == 1
    fc = [r for r in hs.export()["receipts"] if r["kind"] == "fail_closed"]
    assert fc[0]["action"]["idempotency_key"] == "iauth_outage"


def test_dry_run_approves_but_records_the_would_be_outcome(hs):
    hs.set_dry_run("card-bot", True)
    out = _post(hs, _auth_event("iauth_dry", amount=60000)).json()
    assert out["approved"] is True
    assert out["metadata"]["intentguard_outcome"] == "deny" and out["metadata"]["intentguard_enforced"] == "false"


# ----------------------------------------------------------------------------- holds

def test_hold_declines_then_approved_hold_matches_the_retry(hs):
    first = _post(hs, _auth_event("iauth_hold1", amount=40000)).json()
    assert first["approved"] is False and first["metadata"]["intentguard_outcome"] == "hold"
    did = first["metadata"]["intentguard_decision"]
    d = hs.get(did)
    assert d["state"] == "held" and d["approval"]["status"] == "open"
    # an approver clears it
    res = hs.resolve(d["approval"]["id"], "amudhan@acme.com")
    assert res["result"] == "approved"
    # the agent (or a human) retries the card; Stripe sends a new authorization
    second = _post(hs, _auth_event("iauth_hold2", amount=40000)).json()
    assert second["approved"] is True
    assert second["metadata"]["intentguard_decision"] == did          # the approved decision, not a new one
    # a third identical attempt is a new decision (the approval was consumed)
    third = _post(hs, _auth_event("iauth_hold3", amount=40000)).json()
    assert third["metadata"]["intentguard_decision"] != did
    assert third["metadata"]["intentguard_outcome"] == "hold"
    # capture on the retried authorization settles the approved decision
    cap = _post(hs, _tx_event("iauth_hold2", 40000, tx_id="ipi_hold")).json()
    assert cap["handled"] is True and cap["decision_id"] == did and cap["state"] == "captured"


def test_approved_hold_does_not_match_a_different_amount_or_merchant(hs):
    first = _post(hs, _auth_event("iauth_h1", amount=40000)).json()
    did = first["metadata"]["intentguard_decision"]
    hs.resolve(hs.get(did)["approval"]["id"], "amudhan@acme.com")
    other = _post(hs, _auth_event("iauth_h2", amount=40001)).json()
    assert other["metadata"]["intentguard_decision"] != did
    other2 = _post(hs, _auth_event("iauth_h3", amount=40000, merchant={"name": "OpenAI", "url": "https://openai.com"})).json()
    assert other2["metadata"]["intentguard_decision"] != did


def test_denied_hold_is_not_matched(hs):
    first = _post(hs, _auth_event("iauth_d1", amount=40000)).json()
    did = first["metadata"]["intentguard_decision"]
    hs.resolve(hs.get(did)["approval"]["id"], "amudhan@acme.com", resolution="deny")
    again = _post(hs, _auth_event("iauth_d2", amount=40000)).json()
    assert again["metadata"]["intentguard_decision"] != did and again["approved"] is False


def test_sdk_decided_authorization_attaches_instead_of_deciding_twice(hs):
    # the SDK path decided already and tagged the card (set_limit); Stripe then asks the webhook
    d = hs.decide(agent_id="card-bot", amount=2000, counterparty="figma.com", action_type="payment", rail="stripe_issuing", key="sdk-1")
    assert d["outcome"] == "allow"
    meta = {"intentguard_agent": "card-bot", "intentguard_decision": d["decision_id"]}
    out = _post(hs, _auth_event("iauth_sdk", amount=2000, card_meta=meta)).json()
    assert out["approved"] is True and out["metadata"]["intentguard_decision"] == d["decision_id"]
    assert hs.ledger("card-bot")["daily"]["pending"] == 2000            # reserved once, not twice
    # the same tag cannot be reused for a second authorization
    out2 = _post(hs, _auth_event("iauth_sdk2", amount=2000, card_meta=meta)).json()
    assert out2["metadata"]["intentguard_decision"] != d["decision_id"]
    assert hs.ledger("card-bot")["daily"]["pending"] == 4000
    # a stale tag for more than the decision approved is not honoured
    d3 = hs.decide(agent_id="card-bot", amount=100, counterparty="figma.com", action_type="payment", rail="stripe_issuing", key="sdk-3")
    out3 = _post(hs, _auth_event("iauth_sdk3", amount=5000, card_meta={**meta, "intentguard_decision": d3["decision_id"]})).json()
    assert out3["metadata"]["intentguard_decision"] != d3["decision_id"]


# ----------------------------------------------------------------------------- follow-up events

def test_capture_refund_and_reversal_become_reports(hs):
    out = _post(hs, _auth_event("iauth_cap", amount=1999)).json()
    did = out["metadata"]["intentguard_decision"]
    cap = _post(hs, _tx_event("iauth_cap", 1999, tx_id="ipi_cap")).json()
    assert cap["handled"] and cap["state"] == "captured"
    L = hs.ledger("card-bot")["daily"]
    assert L["captured"] == 1999 and L["pending"] == 0
    dup = _post(hs, _tx_event("iauth_cap", 1999, tx_id="ipi_cap")).json()
    assert dup.get("duplicate") is True
    ref = _post(hs, _tx_event("iauth_cap", 500, kind="refund", tx_id="ipi_ref")).json()
    assert ref["handled"] and ref["state"] == "refunded"
    L = hs.ledger("card-bot")["daily"]
    assert L["captured"] == 1999 and L["refunded"] == 500 and L["consumed"] == 1499
    # reversal of a different, still-pending authorization releases its reserve
    out2 = _post(hs, _auth_event("iauth_rev", amount=700)).json()
    assert hs.ledger("card-bot")["daily"]["pending"] == 700
    rev = _post(hs, _reversed_event("iauth_rev")).json()
    assert rev["handled"] and rev["state"] == "failed"
    assert hs.ledger("card-bot")["daily"]["pending"] == 0
    assert hs.get(out2["metadata"]["intentguard_decision"])["state"] == "failed"


def test_events_for_unknown_authorizations_are_ignored(hs):
    out = _post(hs, _tx_event("iauth_nope", 100)).json()
    assert out["handled"] is False
    out = _post(hs, {"id": "evt_x", "type": "customer.created", "api_version": "2025-03-31.basil", "data": {"object": {}}}).json()
    assert out["handled"] is False


# ----------------------------------------------------------------------------- mapping helpers

def test_merchant_normalization():
    assert sw.normalize_merchant({"url": "https://www.Figma.com/pricing"}) == "figma.com"
    assert sw.normalize_merchant({"name": "Amazon Web Services"}) == "amazon-web-services"
    assert sw.normalize_merchant({"name": "  SQ *COFFEE  SHOP #12 "}) == "sq-coffee-shop-12"
    assert sw.normalize_merchant({}) == "merchant"
