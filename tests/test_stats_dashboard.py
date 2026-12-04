"""Stats endpoints, receipt search and the dashboard page."""


def test_stats_and_search(hp, clock):
    it = hp.intent(expected_total=200000)
    d1 = hp.decide(intent_id=it["intent_id"], amount=41000)
    hp.report(d1["decision_id"], "captured", 41000)
    hp.decide(intent_id=it["intent_id"], amount=90000, counterparty="marriott.com")      # hold
    hp.decide(intent_id=it["intent_id"], amount=160000, counterparty="delta.com")        # deny
    hp.decide(agent_id="load-test-bot", action_type="payment", amount=5000, counterparty="loadtest")
    H = hp.H
    sm = hp.c.get("/v1/stats/summary", headers=H).json()
    assert sm["decisions_today"] == 4 and sm["open_holds"] == 1 and sm["captured_net_today"] == 41000
    sp = hp.c.get("/v1/stats/spend?days=7&by=agent", headers=H).json()
    assert sp["days"] == ["2026-12-03"] and sp["series"]["travel-bot"]["2026-12-03"]["captured_net"] == 41000
    assert sp["series"]["load-test-bot"]["2026-12-03"]["reserved"] == 5000
    oc = hp.c.get("/v1/stats/outcomes?days=7", headers=H).json()
    assert oc["totals"] == {"allow": 2, "hold": 1, "deny": 1}
    cps = hp.c.get("/v1/stats/counterparties?days=7", headers=H).json()["counterparties"]
    assert cps[0]["counterparty"] == "united.com" and cps[0]["captured_net"] == 41000
    assert next(c for c in cps if c["counterparty"] == "delta.com")["denies"] == 1
    holds = hp.c.get("/v1/stats/holds", headers=H).json()["holds"]
    assert len(holds) == 1 and holds[0]["rules"] == ["review_over"] and holds[0]["approvals"] == "0/1"
    r = hp.c.get("/v1/receipts/search", params={"q": "41000"}, headers=H).json()["receipts"]
    assert {x["kind"] for x in r} == {"decision", "settlement"}
    r = hp.c.get("/v1/receipts/search", params={"q": "marriott"}, headers=H).json()["receipts"]
    assert len(r) == 1 and r[0]["outcome"] == "hold"
    r = hp.c.get("/v1/receipts/search", params={"q": d1["receipt_id"]}, headers=H).json()["receipts"]
    assert len(r) == 1 and r[0]["receipt_id"] == d1["receipt_id"]
    page = hp.c.get("/dashboard")
    assert page.status_code == 200 and "IntentGuard" in page.text and "/v1/stats/summary" in page.text
    assert hp.c.get("/v1/stats/summary").status_code == 401
