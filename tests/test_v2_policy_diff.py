"""v2: policy diff on publish."""
from intentguard.policydiff import diff_bodies, summarize


def test_diff_bodies_flags_loosening():
    old = {"version": 1, "agents": {"a": {"per_transaction": 100, "counterparties": {"allow": ["x.com"], "deny": ["*.ru"]}}},
           "approvers": [{"id": "cfo"}]}
    new = {"version": 2, "agents": {"a": {"per_transaction": 200, "counterparties": {"allow": ["x.com", "y.com"], "deny": []}, "review_over": 50}},
           "approvers": [{"id": "cfo"}]}
    ch = diff_bodies(old, new)
    paths = {c["path"]: c["op"] for c in ch}
    assert paths == {"agents.a.per_transaction": "changed", "agents.a.counterparties.allow": "changed",
                     "agents.a.counterparties.deny": "changed", "agents.a.review_over": "added"}
    sm = summarize(ch)
    assert sm["total"] == 4 and sm["agents_touched"] == ["a"]
    assert set(sm["loosened"]) == {"agents.a.per_transaction", "agents.a.counterparties.allow", "agents.a.counterparties.deny"}


def test_publish_returns_diff_and_endpoint(hp):
    out = hp.publish(overrides={"version": 2, "agents": {"travel-bot": {"per_transaction": 300000, "review_over": None}},
                                "defaults": {"risk_scorer": {"enabled": True}}})
    assert out["from_version"] == 1 and out["change_summary"]["total"] == 3
    assert "agents.travel-bot.per_transaction" in out["change_summary"]["loosened"]
    assert "agents.travel-bot.review_over" in out["change_summary"]["loosened"]
    d = hp.c.get("/v1/policies/2/diff", headers=hp.H).json()
    assert d["from_version"] == 1 and d["to_version"] == 2 and "~ agents.travel-bot.per_transaction: 150000 -> 300000" in d["text"]
    d = hp.c.get("/v1/policies/2/diff?against=2", headers=hp.H).json()
    assert d["changes"] == []
    d = hp.c.get("/v1/policies/1/diff", headers=hp.H).json()
    assert d["from_version"] is None and d["summary"]["total"] > 10   # everything is "added" from nothing
    alerts = hp.c.get("/v1/alerts", headers=hp.H).json()["alerts"]
    msg = next(a["message"] for a in alerts if a["kind"] == "policy_published" and a["key"] == "v2")
    assert "3 change(s) from v1; loosens" in msg
