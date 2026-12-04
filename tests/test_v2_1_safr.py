"""v2.1: the SAFR-shaped audit export and the mapping page."""
import json
import subprocess
import sys
from pathlib import Path

from intentguard import safr
from intentguard.receipts import verify_export

ROOT = Path(__file__).resolve().parent.parent


def _safr(h, **params):
    r = h.c.get("/v1/receipts/export", headers=h.H, params={"format": "safr", **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_dispositions_map_and_entries_carry_the_envelope(hp, clock):
    it = hp.intent(expected_total=150000)
    ok = hp.decide(amount=41000, intent_id=it["intent_id"], key="ok")                      # allow
    bad = hp.decide(amount=41000, counterparty="evil.ru", intent_id=it["intent_id"], key="bad")  # deny (counterparty)
    big = hp.decide(amount=85000, intent_id=it["intent_id"], key="big")                   # hold (review_over)
    assert (ok["outcome"], bad["outcome"], big["outcome"]) == ("allow", "deny", "hold")
    hp.report(ok["decision_id"], "captured", 41000, rail_ref="pnr-123")
    clock.advance(minutes=3)
    res = hp.resolve(big["approval"]["id"], "amudhan@acme.com")
    assert res["result"] == "approved"
    hp.workers(heads=True)

    out = _safr(hp)
    assert out["format"] == "intentguard-safr-export/1" and out["framework"]["version"] == "1.1"
    assert out["counts"] == {"entries": 3, "Deny": 1, "Escalate": 1, "Auto-Execute": 1, "Observe": 0}
    by = {e["intentguard"]["decision_id"]: e for e in out["entries"]}

    e = by[ok["decision_id"]]
    assert e["disposition"] == "Auto-Execute" and e["disposition_final"] == "Auto-Execute"
    env = e["governance_envelope"]
    assert env["action"] == {"type": "booking", "amount": 41000, "currency": "USD", "counterparty": "united.com", "rail": "custom",
                             "idempotency_key": "ok", "scope": {"intent_id": it["intent_id"]}}
    assert env["context_metadata"]["agent_identity"]["agent_id"] == "travel-bot"
    assert env["context_metadata"]["applicable_mandate"]["policy_version"] == 1
    assert env["context_metadata"]["applicable_mandate"]["intent"]["expected_total"] == 150000
    assert "daily" in env["context_metadata"]["system_state"]["ledger_remaining"]
    assert e["time_elapsed"]["stages_ms"]["total_ms"] >= 0 and "evaluate_ms" in e["time_elapsed"]["stages_ms"]
    assert e["execution"][0]["status"] == "captured" and e["execution"][0]["rail_ref"] == "pnr-123"
    assert {"rail_ref": "pnr-123", "status": "captured"} in env["action_trace"]["external_references"]
    assert len(env["action_trace"]["receipts"]) == 2            # decision + settlement
    assert e["integrity"]["signature"] and e["integrity"]["hash"] and e["integrity"]["signing_key_id"]

    e = by[bad["decision_id"]]
    assert e["disposition"] == "Deny" and "counterparty" in e["basis"]
    assert e["rules_applied"][-1]["rule"] == "counterparty_denied"

    e = by[big["decision_id"]]
    assert e["disposition"] == "Escalate" and e["disposition_final"] == "Auto-Execute (after review)"
    assert e["human_oversight"]["required"] is True and e["human_oversight"]["approvals_required"] == 1
    ev = e["human_oversight"]["events"]
    assert ev[0]["approver_id"] == "amudhan@acme.com" and ev[0]["result"] == "approved" and ev[0]["passkey_signed"] is False
    assert e["time_elapsed"]["human_review_s"] == 180
    assert e["human_oversight"]["timeout_at"]


def test_observe_fail_closed_and_control_events(hp):
    hp.set_dry_run("travel-bot", True)
    it = hp.intent()
    d = hp.decide(amount=85000, intent_id=it["intent_id"], key="dry")       # would hold; observed
    assert d["outcome"] == "hold" and d["enforced"] is False
    hp.set_dry_run("travel-bot", False)
    hp.freeze("travel-bot", True)
    hp.freeze("travel-bot", False)
    hp.break_store()
    hp.decide(intent_id=it["intent_id"], key="outage")
    hp.fix_store()
    hp.workers()
    out = _safr(hp)
    disp = [e["disposition"] for e in out["entries"]]
    assert disp == ["Observe", "Deny"]
    assert out["entries"][0]["basis"].startswith("Agent in dry-run")
    assert out["entries"][1]["intentguard"]["kind"] == "fail_closed" and "fail-closed" in out["entries"][1]["basis"]
    assert [c["exception"] for c in out["control_events"]] == ["freeze", "unfreeze"]


def test_safr_export_verifies_offline_and_detects_tampering(hp, tmp_path):
    it = hp.intent()
    hp.decide(intent_id=it["intent_id"])
    hp.workers(heads=True)
    out = _safr(hp)
    assert out["complete"] is True and out["head"]
    res = verify_export(out)
    assert res.ok and res.safr_entries_checked == 1, res.summary()
    # the CLI reads it too
    f = tmp_path / "safr.json"
    f.write_text(json.dumps(out))
    p = subprocess.run([sys.executable, "-m", "intentguard.cli", "verify", str(f)], capture_output=True, text=True, cwd=ROOT)
    assert p.returncode == 0 and "SAFR audit entries matched to receipts: 1" in p.stdout, p.stdout + p.stderr
    # a tampered entry is caught even though the receipt itself is intact
    out["entries"][0]["integrity"]["hash"] = "0" * 64
    assert not verify_export(out).ok
    # a tampered receipt is caught as before
    out2 = _safr(hp)
    out2["receipts"][0]["action"]["amount"] = 1
    assert not verify_export(out2).ok


def test_filtered_export_is_marked(hp):
    it = hp.intent()
    hp.decide(intent_id=it["intent_id"])
    hp.decide(agent_id="load-test-bot", amount=100, counterparty="loadtest", action_type="payment")
    out = _safr(hp, agent_id="travel-bot")
    assert out["filtered"] is True and out["complete"] is False and out["counts"]["entries"] == 1


def test_mapping_page_and_doc_are_in_sync(h):
    r = h.c.get("/safr")
    assert r.status_code == 200 and "Disposition Engine" in r.text and "Auto-Execute" in r.text
    for m in safr.MAPPING:
        assert m["status"] in ("covered", "partial", "not_covered")
        assert m["component"] in r.text
    assert (ROOT / "docs" / "SAFR.md").read_text() == safr.mapping_markdown(), "run: python -m intentguard.cli safr-doc > docs/SAFR.md"
    assert any(m["status"] == "partial" for m in safr.MAPPING)      # the doc states its gaps
