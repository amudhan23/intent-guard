"""Service and API behaviour against a real Postgres: ledger state machine, approvals,
expiry workers, dry-run, freeze, idempotency, fail-closed, receipts and the verifier."""
import json
from datetime import timedelta

from intentguard.receipts import verify_export
from intentguard.testing import DEFAULT_NOW


def test_allow_capture_duplicate_approve_budget_deny(hp):
    it = hp.intent()
    d1 = hp.decide(intent_id=it["intent_id"], key="ua-1", metadata={"dates": ["2026-12-12", "2026-12-14"]})
    assert d1["outcome"] == "allow" and d1["ledger"]["per_intent_remaining"] == 58000 and d1["receipt_id"]
    assert hp.ledger()["daily"]["pending"] == 41000
    r = hp.report(d1["decision_id"], "captured", 41000)
    assert r["state"] == "captured" and r["flags"] == []
    assert hp.ledger()["daily"] == {"captured": 41000, "pending": 0, "held": 0, "refunded": 0, "consumed": 41000}
    d2 = hp.decide(intent_id=it["intent_id"], key="ua-2", metadata={"dates": ["2026-12-12", "2026-12-14"]})
    assert d2["outcome"] == "hold" and {x["rule"] for x in d2["reasons"]} == {"duplicates.window", "duplicates.semantic"}
    assert d2["approval"]["tier"] == "review" and d2["approval"]["approvals_required"] == 1
    assert hp.ledger()["daily"]["held"] == 41000
    assert hp.report(d2["decision_id"])["_status"] == 409  # held: cannot report yet
    res = hp.resolve(d2["approval"]["id"], "amudhan@acme.com")
    assert res["result"] == "approved" and res["outcome"] == "allow" and res["state"] == "pending"
    hp.report(d2["decision_id"], "captured")
    d3 = hp.decide(intent_id=it["intent_id"], key="ua-3", amount=30000)
    assert d3["outcome"] == "deny" and d3["reasons"][0]["rule"] == "budget_exceeded"
    assert d3["reasons"][0]["matched"] == {"window": "per_intent", "remaining": 17000}


def test_idempotent_replay_returns_current_state(hp):
    it = hp.intent()
    d = hp.decide(intent_id=it["intent_id"], key="same", amount=90000)
    assert d["outcome"] == "hold"  # review_over 80000
    again = hp.decide(intent_id=it["intent_id"], key="same", amount=90000)
    assert again["idempotent_replay"] and again["decision_id"] == d["decision_id"] and again["outcome"] == "hold"
    hp.resolve(d["approval"]["id"], "amudhan@acme.com")
    again = hp.decide(intent_id=it["intent_id"], key="same", amount=90000)
    assert again["idempotent_replay"] and again["outcome"] == "allow" and again["state"] == "pending"


def test_over_capture_flag_refund_and_failed(hp):
    it = hp.intent()
    d = hp.decide(intent_id=it["intent_id"])
    r = hp.report(d["decision_id"], "captured", 42000)
    assert "capture_over_reserved" in r["flags"]
    assert hp.ledger()["daily"]["consumed"] == 42000
    r = hp.report(d["decision_id"], "refunded", 2000)
    assert r["state"] == "refunded" and hp.ledger()["daily"]["consumed"] == 40000
    d2 = hp.decide(intent_id=it["intent_id"], counterparty="marriott.com", amount=20000)
    assert hp.report(d2["decision_id"], "failed")["state"] == "failed"
    assert hp.ledger()["daily"]["consumed"] == 40000


def test_pending_expiry_then_late_report_is_a_correction(hp, clock):
    it = hp.intent()
    d = hp.decide(intent_id=it["intent_id"])
    clock.advance(minutes=61)
    out = hp.workers()
    assert out["pending_expired"] == 1
    assert hp.get(d["decision_id"])["state"] == "expired" and hp.ledger()["daily"]["consumed"] == 0
    r = hp.report(d["decision_id"], "captured")
    assert "late_report" in r["flags"] and r["state"] == "captured"
    exp = hp.export()
    kinds = [x["kind"] for x in exp["receipts"]]
    assert kinds[-2:] == ["settlement", "correction"] and exp["receipts"][-2]["status"] == "expired_unreported"
    assert hp.ledger()["daily"]["consumed"] == 41000


def test_hold_expires_to_deny_and_releases(hp, clock):
    it = hp.intent()
    d = hp.decide(intent_id=it["intent_id"], amount=90000)
    assert d["outcome"] == "hold" and hp.ledger()["daily"]["held"] == 90000
    clock.advance(minutes=16)
    assert hp.workers()["holds_expired"] == 1
    g = hp.get(d["decision_id"])
    assert g["outcome"] == "deny" and g["state"] == "denied" and g["approval"]["status"] == "expired"
    assert hp.ledger()["daily"]["consumed"] == 0
    assert hp.resolve(d["approval"]["id"], "amudhan@acme.com")["_status"] == 403  # approval after expiry is rejected


def test_hold_expires_to_allow_under_ceiling(h, clock):
    h.publish(overrides={"defaults": {"expire_to": "allow", "expire_to_allow_under": 100000}})
    it = h.intent()
    d = h.decide(intent_id=it["intent_id"], amount=90000)
    assert d["outcome"] == "hold"
    clock.advance(minutes=16)
    h.workers()
    g = h.get(d["decision_id"])
    assert g["outcome"] == "allow" and g["state"] == "pending" and g["pending_expires_at"]


def test_approvals_rules(h):
    h.publish(overrides={"agents": {"travel-bot": {"per_transaction": 1000000, "budgets": {"daily": 2000000, "weekly": 6000000},
                                                   "max_intent_total": 2000000}},
                         "approvers": [{"id": "amudhan@acme.com", "max_amount": 500000, "owner_of": []},
                                       {"id": "cfo@acme.com", "max_amount": None},
                                       {"id": "owner@acme.com", "max_amount": None, "owner_of": ["travel-bot"]}]})
    it = h.intent(expected_total=800000)
    d = h.decide(intent_id=it["intent_id"], amount=600000)
    assert d["outcome"] == "hold" and d["approval"]["approvals_required"] == 2
    assert set(d["approval"]["eligible"]) == {"amudhan@acme.com", "cfo@acme.com"}
    aid = d["approval"]["id"]
    assert h.resolve(aid, "owner@acme.com")["_status"] == 403  # self-approval ban
    assert h.resolve(aid, "stranger@acme.com")["_status"] == 403  # unlisted identity
    r = h.resolve(aid, "amudhan@acme.com")
    assert r["result"] == "recorded" and r["outcome"] == "hold"
    assert h.resolve(aid, "amudhan@acme.com")["_status"] == 403  # same approver twice
    r = h.resolve(aid, "cfo@acme.com")
    assert r["result"] == "approved" and r["state"] == "pending"
    d2 = h.decide(intent_id=it["intent_id"], amount=100000, counterparty="marriott.com")
    assert d2["outcome"] == "hold" and d2["approval"]["approvals_required"] == 1
    assert "amudhan@acme.com" in d2["approval"]["eligible"]


def test_single_approver_below_tier_is_rejected(h):
    # two_approvers_over removed, so a 600,000 hold needs one approver who covers it: only the CFO.
    h.publish(overrides={"rules": {"two_approvers_over": None},
                         "agents": {"travel-bot": {"per_transaction": 1000000, "budgets": {"daily": 2000000, "weekly": 6000000},
                                                   "max_intent_total": 2000000}}})
    it = h.intent(expected_total=800000)
    d = h.decide(intent_id=it["intent_id"], amount=600000)
    assert d["outcome"] == "hold" and d["approval"]["approvals_required"] == 1 and d["approval"]["eligible"] == ["cfo@acme.com"]
    assert h.resolve(d["approval"]["id"], "amudhan@acme.com")["_status"] == 403
    assert h.resolve(d["approval"]["id"], "cfo@acme.com")["result"] == "approved"


def test_approve_with_new_limit_is_an_exception_not_a_policy_change(hp):
    it = hp.intent()
    d = hp.decide(intent_id=it["intent_id"], amount=90000)
    r = hp.resolve(d["approval"]["id"], "cfo@acme.com", new_limit=95000)
    assert r["result"] == "approved"
    exp = hp.export()
    res = [x for x in exp["receipts"] if x["kind"] == "resolution"][-1]
    assert res["exception"] == {"per_transaction": 95000} and res["approver_id"] == "cfo@acme.com"
    assert hp.c.get("/v1/policies", headers=hp.H).json()["policies"][-1]["version"] == 1


def test_denied_resolution_releases(hp):
    it = hp.intent()
    d = hp.decide(intent_id=it["intent_id"], amount=90000)
    r = hp.resolve(d["approval"]["id"], "cfo@acme.com", "deny")
    assert r["result"] == "denied" and r["state"] == "denied" and hp.ledger()["daily"]["consumed"] == 0


def test_known_only_counterparty_becomes_known_after_approval(hp):
    it = hp.intent(counterparties=[], closed=False)
    d = hp.decide(intent_id=it["intent_id"], counterparty="unitedd.com", amount=5000)
    assert [x["rule"] for x in d["reasons"]] == ["first_time_counterparty"]
    hp.resolve(d["approval"]["id"], "amudhan@acme.com")
    d2 = hp.decide(intent_id=it["intent_id"], counterparty="unitedd.com", amount=6000)
    assert d2["outcome"] == "allow"


def test_dry_run_records_but_does_not_enforce(hp):
    hp.set_dry_run("travel-bot", True)
    it = hp.intent()
    d = hp.decide(intent_id=it["intent_id"], amount=160000)
    assert d["outcome"] == "deny" and d["enforced"] is False
    d2 = hp.decide(intent_id=it["intent_id"], amount=90000)
    assert d2["outcome"] == "hold" and d2["enforced"] is False
    r = hp.report(d2["decision_id"], "captured")  # the agent went ahead in dry-run
    assert r["state"] == "captured" and "captured_while_held_dry_run" in r["flags"]


def test_freeze_denies_and_writes_exception_receipt(hp):
    it = hp.intent()
    hp.freeze("travel-bot")
    d = hp.decide(intent_id=it["intent_id"])
    assert d["outcome"] == "deny" and d["reasons"][0]["rule"] == "frozen"
    hp.freeze("travel-bot", frozen=False)
    assert hp.decide(intent_id=it["intent_id"])["outcome"] == "allow"
    kinds = [x["kind"] for x in hp.export()["receipts"]]
    assert kinds.count("exception") == 2


def test_policy_pinning_and_version_publish(hp):
    it = hp.intent()
    d = hp.decide(intent_id=it["intent_id"], amount=90000)
    assert d["policy_version"] == 1
    out = hp.publish(overrides={"version": 2, "defaults": {"risk_scorer": {"enabled": True}}})
    assert out["version"] == 2 and out["signature"].startswith("ed25519:")
    r = hp.resolve(d["approval"]["id"], "amudhan@acme.com")
    assert r["result"] == "approved" and r["policy_version"] == 1
    assert hp.decide(intent_id=it["intent_id"], counterparty="marriott.com", amount=1000)["policy_version"] == 2
    assert hp.publish(overrides={"version": 2})["status"] == 409  # not newer


def test_unknown_agent_fails_closed_with_receipt(hp):
    d = hp.decide(agent_id="ghost-bot", intent_id=None)
    assert d["outcome"] == "deny" and d["reasons"][0]["rule"] == "fail_closed" and d["receipt_id"]


def test_currency_mismatch(hp):
    it = hp.intent()
    d = hp.decide(intent_id=it["intent_id"], currency="EUR")
    assert d["outcome"] == "deny" and d["reasons"][0]["rule"] == "currency_mismatch"


def test_intent_bounding(hp):
    assert hp.intent(expected_total=500000)["_status"] == 422
    assert hp.intent(agent_id="load-test-bot", expected_total=1, counterparties=["evil.com"])["_status"] == 422  # allow-mode subset


def test_store_down_fails_closed_journals_and_backfills(hp, clock):
    it = hp.intent()
    hp.break_store()
    d = hp.decide(intent_id=it["intent_id"], key="during-outage")
    assert d["outcome"] == "deny" and d["reasons"][0]["rule"] == "fail_closed" and d["journal_id"] and d["receipt_id"] is None
    hp.fix_store()
    out = hp.workers()
    assert out["journal_backfilled"] == 1
    exp = hp.export()
    assert exp["receipts"][-1]["kind"] == "fail_closed" and exp["receipts"][-1]["action"]["idempotency_key"] == "during-outage"
    assert hp.ledger()["daily"]["consumed"] == 0  # nothing leaked
    again = hp.decide(intent_id=it["intent_id"], key="during-outage")
    assert again["outcome"] == "allow" and not again["idempotent_replay"]  # the key re-evaluates


def test_export_verify_and_tamper(hp):
    it = hp.intent()
    d = hp.decide(intent_id=it["intent_id"])
    hp.report(d["decision_id"])
    assert hp.c.post("/v1/receipts/heads/publish", headers=hp.H).json()["head"]["seq"] == 2
    exp = hp.export()
    assert exp["complete"] and verify_export(exp).ok
    # alter one amount
    t = json.loads(json.dumps(exp))
    t["receipts"][0]["action"]["amount"] = 1
    r = verify_export(t)
    assert not r.ok and "hash mismatch" in r.errors[0]
    # drop the last receipt
    t = json.loads(json.dumps(exp))
    t["receipts"].pop()
    assert not verify_export(t).ok
    # re-sign with another key is caught by the public key
    t = json.loads(json.dumps(exp))
    t["public_keys"] = {k: "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=" for k in t["public_keys"]}
    assert not verify_export(t).ok
    # filtered export verifies what it holds and warns
    f = hp.export(agent_id="travel-bot")
    res = verify_export(f)
    assert res.ok and res.receipts_checked == 2
    csv = hp.c.get("/v1/receipts/export", params={"format": "csv"}, headers=hp.H).text
    assert csv.splitlines()[0].startswith("seq,receipt_id,kind")


def test_webhook_delivery_and_chain_head(hp, monkeypatch):
    calls = []

    class FakeResp:
        status_code = 200

    class FakeClient:
        def post(self, url, content, headers):
            calls.append((url, headers["x-intentguard-event"], json.loads(content)))
            return FakeResp()

        def close(self):
            pass

    import intentguard.workers as W
    monkeypatch.setattr(W.httpx, "Client", lambda timeout: FakeClient())
    hp.c.post("/v1/webhooks", json={"url": "https://example.test/hook", "events": ["chain_head.published", "decision.created"]}, headers=hp.H)
    it = hp.intent()
    hp.decide(intent_id=it["intent_id"])
    out = hp.workers(heads=True)
    assert out["heads_published"] == 1 and out["webhooks_delivered"] == 2
    events = {c[1] for c in calls}
    assert events == {"decision.created", "chain_head.published"}
    head = [c[2] for c in calls if c[1] == "chain_head.published"][0]
    assert head["seq"] == 1 and head["signature"].startswith("ed25519:")


def test_scopes(hp):
    r = hp.c.post("/v1/keys", json={"scopes": ["decide"]}, headers=hp.H).json()
    H = {"authorization": f"Bearer {r['api_key']}"}
    assert hp.c.get("/v1/receipts/export", headers=H).status_code == 403
    assert hp.c.put("/v1/policies", json={"source": "x"}, headers=H).status_code == 403
    hp.c.delete(f"/v1/keys/{r['key_id']}", headers=hp.H)
    assert hp.c.post("/v1/intents", json={"agent_id": "travel-bot", "expected_total": 1}, headers=H).status_code == 401


def test_statement(hp):
    it = hp.intent()
    d = hp.decide(intent_id=it["intent_id"])
    hp.report(d["decision_id"])
    st = hp.c.get("/v1/receipts/statement", params={"agent_id": "travel-bot", "month": "2026-12"}, headers=hp.H).json()
    assert st["decisions"] == 1 and st["captured_net"] == 41000
