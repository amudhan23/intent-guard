"""v2: passkey-signed approvals, verified offline, with a software authenticator."""
import json
import os

from intentguard.passkeys import b64u, verify_approver_signature
from intentguard.receipts import verify_export
from intentguard.testing import SoftAuthenticator


def _register(h, approver="amudhan@acme.com"):
    H = h.approver_headers(approver)
    auth = SoftAuthenticator()
    opts = h.c.post("/v1/passkeys/register/options", headers=H).json()
    r = h.c.post("/v1/passkeys/register/verify", json={"credential": auth.register(opts), "label": "test"}, headers=H)
    assert r.status_code == 201, r.text
    return auth, r.json()


def _resolve_with_passkey(h, auth, approval_id, approver="amudhan@acme.com", resolution="approve", new_limit=None, submit_as=None):
    H = h.approver_headers(approver)
    ch = h.c.post(f"/v1/approvals/{approval_id}/passkey/challenge", json={"resolution": resolution, "new_limit": new_limit}, headers=H)
    assert ch.status_code == 200, ch.text
    assertion = auth.sign(ch.json()["options"])
    body = {"resolution": submit_as or resolution, "new_limit": new_limit, "channel": "web", "passkey": assertion}
    r = h.c.post(f"/v1/approvals/{approval_id}/resolve", json=body, headers=H)
    return r.status_code, (r.json() if r.content else {}), assertion


def test_register_lists_and_emits_webhook(hp):
    hp.c.post("/v1/webhooks", json={"url": "https://example.test/h", "events": ["passkey.registered"]}, headers=hp.H)
    auth, out = _register(hp)
    assert out["approver_id"] == "amudhan@acme.com" and out["fingerprint"].startswith("sha256:")
    keys = hp.c.get("/v1/passkeys", headers=hp.H).json()["keys"]
    assert [k["credential_id"] for k in keys] == [b64u(auth.cred_id)]
    from sqlalchemy import select
    from intentguard.db.models import WebhookDelivery
    with hp.app.state.SessionLocal() as s:
        ev = s.execute(select(WebhookDelivery).where(WebhookDelivery.event == "passkey.registered")).scalars().all()
    assert len(ev) == 1 and ev[0].payload["fingerprint"] == out["fingerprint"]
    assert hp.c.get("/inbox").status_code == 200


def test_passkey_signed_resolution_verifies_offline_and_tamper_fails(hp):
    auth, _ = _register(hp)
    it = hp.intent(expected_total=100000)
    d = hp.decide(intent_id=it["intent_id"], amount=90000)
    status, out, _ = _resolve_with_passkey(hp, auth, d["approval"]["id"])
    assert status == 200 and out["result"] == "approved" and out["approval"]["resolutions"][0]["passkey_signed"] is True
    hp.c.post("/v1/receipts/heads/publish", headers=hp.H)
    exp = hp.export()
    res = verify_export(exp)
    assert res.ok and res.approver_signatures_checked == 1, res.summary()
    rec = next(r for r in exp["receipts"] if r["kind"] == "resolution")
    assert rec["approver_signature"]["scheme"] == "webauthn" and rec["passkey_signed"] is True
    # the signature alone (no trust in the server): recompute from the receipt and the approver's key
    assert verify_approver_signature(rec["approver_signature"], rec, {"amudhan@acme.com": {b64u(auth.cred_id)}}) == []
    # a changed resolution no longer matches the signed content
    t = json.loads(json.dumps(rec))
    t["resolution"] = "deny"
    assert any("content does not match" in e for e in verify_approver_signature(t["approver_signature"], t))
    # a forged signature fails
    t = json.loads(json.dumps(rec))
    t["approver_signature"]["signature"] = b64u(os.urandom(70))
    assert any("invalid" in e or "could not be checked" in e for e in verify_approver_signature(t["approver_signature"], t))
    # a key the verifier does not trust is flagged
    assert any("not a trusted key" in e for e in verify_approver_signature(rec["approver_signature"], rec, {"amudhan@acme.com": {"other"}}))


def test_passkey_required_rules(h):
    h.publish(overrides={"rules": {"passkey_required_over": 50000},
                         "approvers": [{"id": "amudhan@acme.com", "channels": ["slack:U0123"], "max_amount": 500000, "owner_of": []},
                                       {"id": "cfo@acme.com", "channels": ["slack:U0456"], "max_amount": None, "passkey_required": True}]})
    auth, _ = _register(h)
    it = h.intent(expected_total=100000)
    d = h.decide(intent_id=it["intent_id"], amount=90000)
    r = h.resolve(d["approval"]["id"], "amudhan@acme.com")              # above 50,000 without a passkey
    assert r["_status"] == 403 and "passkey" in r["error"]["message"]
    assert h.get(d["decision_id"])["state"] == "held"
    status, out, _ = _resolve_with_passkey(h, auth, d["approval"]["id"])
    assert status == 200 and out["result"] == "approved"
    d2 = h.decide(intent_id=it["intent_id"], amount=1000, counterparty="unitedd.com")  # small, first-time -> hold
    assert d2["outcome"] == "hold"
    assert h.resolve(d2["approval"]["id"], "cfo@acme.com")["_status"] == 403        # cfo always needs a passkey
    assert h.resolve(d2["approval"]["id"], "amudhan@acme.com")["result"] == "approved"  # small amount, no passkey needed


def test_assertion_replay_and_content_mismatch_rejected(hp):
    auth, _ = _register(hp)
    it = hp.intent(expected_total=200000)
    d1 = hp.decide(intent_id=it["intent_id"], amount=90000)
    d2 = hp.decide(intent_id=it["intent_id"], amount=90000, counterparty="marriott.com")
    H = hp.approver_headers("amudhan@acme.com")
    # sign a "deny" challenge, submit it as "approve"
    status, out, _ = _resolve_with_passkey(hp, auth, d1["approval"]["id"], resolution="deny", submit_as="approve")
    assert status == 403 and "different resolution" in out["error"]["message"]
    assert hp.get(d1["decision_id"])["state"] == "held"
    # a valid assertion cannot be replayed
    status, out, assertion = _resolve_with_passkey(hp, auth, d1["approval"]["id"])
    assert status == 200
    r = hp.c.post(f"/v1/approvals/{d2['approval']['id']}/resolve", json={"resolution": "approve", "channel": "web", "passkey": assertion}, headers=H)
    assert r.status_code == 403 and "challenge" in r.json()["error"]["message"]
    # wrong origin in client data
    ch = hp.c.post(f"/v1/approvals/{d2['approval']['id']}/passkey/challenge", json={"resolution": "approve"}, headers=H).json()
    bad = auth.sign(ch["options"], origin="https://evil.example")
    r = hp.c.post(f"/v1/approvals/{d2['approval']['id']}/resolve", json={"resolution": "approve", "channel": "web", "passkey": bad}, headers=H)
    assert r.status_code == 403
    # an unregistered authenticator
    other = SoftAuthenticator()
    assert hp.c.post(f"/v1/approvals/{d2['approval']['id']}/passkey/challenge", json={"resolution": "approve"}, headers=H).status_code == 200
    ch = hp.c.post(f"/v1/approvals/{d2['approval']['id']}/passkey/challenge", json={"resolution": "approve"}, headers=H).json()
    r = hp.c.post(f"/v1/approvals/{d2['approval']['id']}/resolve", json={"resolution": "approve", "channel": "web", "passkey": other.sign(ch["options"])}, headers=H)
    assert r.status_code == 403 and "not registered" in r.json()["error"]["message"]


def test_approve_with_limit_is_covered_by_the_signature(hp):
    auth, _ = _register(hp, "cfo@acme.com")
    it = hp.intent(expected_total=100000)
    d = hp.decide(intent_id=it["intent_id"], amount=90000)
    status, out, _ = _resolve_with_passkey(hp, auth, d["approval"]["id"], approver="cfo@acme.com", new_limit=95000)
    assert status == 200 and out["result"] == "approved"
    rec = next(r for r in hp.export()["receipts"] if r["kind"] == "resolution")
    assert rec["exception"] == {"per_transaction": 95000} and rec["approver_signature"]["content"]["exception"] == {"per_transaction": 95000}
    assert verify_export(hp.export()).approver_signatures_checked == 1


def test_no_passkey_registered_is_a_clear_error(hp):
    it = hp.intent(expected_total=100000)
    d = hp.decide(intent_id=it["intent_id"], amount=90000)
    r = hp.c.post(f"/v1/approvals/{d['approval']['id']}/passkey/challenge", json={"resolution": "approve"}, headers=hp.approver_headers("amudhan@acme.com"))
    assert r.status_code == 409 and "no registered passkey" in r.json()["error"]["message"]
