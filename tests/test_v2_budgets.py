"""v2: per-counterparty caps, named counterparty limits, tenant-wide budgets."""
import pytest
import yaml

from intentguard.policy import PolicyValidationError, load_policy
from intentguard.testing import EXAMPLE_POLICY


def test_per_counterparty_cap_and_named_limit(h):
    h.publish(overrides={"agents": {"travel-bot": {"velocity": None, "duplicates": None, "review_over": None,
                                                   "budgets": {"per_counterparty": {"daily": 50000},
                                                               "counterparty_limits": {"marriott.com": {"daily": 30000}, "*.hilton.com": {"weekly": 10000}}}}}})
    it = h.intent(expected_total=200000, closed=False)
    assert h.decide(intent_id=it["intent_id"], amount=40000)["outcome"] == "allow"            # united 40,000 of 50,000
    d = h.decide(intent_id=it["intent_id"], amount=20000)
    assert d["outcome"] == "deny" and d["reasons"][0]["matched"] == {"window": "counterparty.daily", "remaining": 10000}
    assert h.decide(intent_id=it["intent_id"], amount=10000)["outcome"] == "allow"            # exactly at the cap
    d = h.decide(intent_id=it["intent_id"], amount=31000, counterparty="marriott.com")        # named cap 30,000 beats 50,000
    assert d["outcome"] == "deny" and d["reasons"][0]["matched"]["window"] == "counterparty.daily"
    assert h.decide(intent_id=it["intent_id"], amount=30000, counterparty="marriott.com")["outcome"] == "allow"
    d = h.decide(intent_id=it["intent_id"], amount=10001, counterparty="www.hilton.com")      # glob cap, weekly
    assert d["outcome"] == "deny" and d["reasons"][0]["matched"]["window"] == "counterparty.weekly"
    assert h.decide(intent_id=it["intent_id"], amount=45000, counterparty="delta.com")["outcome"] == "allow"  # other vendors untouched
    resp = h.decide(intent_id=it["intent_id"], amount=1000, counterparty="delta.com")
    assert resp["ledger"]["counterparty.daily_remaining"] == 4000


def test_counterparty_cap_counts_refunds_and_releases(h):
    h.publish(overrides={"agents": {"travel-bot": {"velocity": None, "duplicates": None,
                                                   "budgets": {"per_counterparty": {"daily": 50000}}}}})
    it = h.intent(expected_total=200000)
    d = h.decide(intent_id=it["intent_id"], amount=50000)
    assert h.decide(intent_id=it["intent_id"], amount=1)["outcome"] == "deny"
    h.report(d["decision_id"], "captured", 50000)
    h.report(d["decision_id"], "refunded", 20000)
    assert h.decide(intent_id=it["intent_id"], amount=20000)["outcome"] == "allow"


def test_tenant_budget_across_agents_and_on_exceed_hold(h):
    h.publish(overrides={"tenant_budgets": {"daily": 150000, "on_exceed": "deny"},
                         "agents": {"travel-bot": {"velocity": None, "review_over": None, "timezone": "America/Los_Angeles"},
                                    "load-test-bot": {"timezone": "America/Los_Angeles"}}})
    it = h.intent(expected_total=200000)
    assert h.decide(intent_id=it["intent_id"], amount=100000)["outcome"] == "allow"
    for i in range(5):
        assert h.decide(agent_id="load-test-bot", action_type="payment", amount=10000, counterparty="loadtest", key=f"lt{i}")["outcome"] == "allow"
    d = h.decide(agent_id="load-test-bot", action_type="payment", amount=10000, counterparty="loadtest", key="lt-over")
    assert d["outcome"] == "deny" and d["reasons"][0]["matched"] == {"window": "tenant.daily", "remaining": 0}
    d = h.decide(intent_id=it["intent_id"], amount=1000, counterparty="marriott.com")
    assert d["outcome"] == "deny" and d["reasons"][0]["matched"]["window"] == "tenant.daily"
    h.publish(overrides={"version": 2, "tenant_budgets": {"daily": 150000, "on_exceed": "hold"},
                         "agents": {"travel-bot": {"velocity": None, "review_over": None, "timezone": "America/Los_Angeles"},
                                    "load-test-bot": {"timezone": "America/Los_Angeles"}}})
    d = h.decide(intent_id=it["intent_id"], amount=1000, counterparty="marriott.com")
    assert d["outcome"] == "hold" and [r["rule"] for r in d["reasons"]] == ["budgets.tenant.daily"]


def test_tenant_budget_requires_one_timezone():
    d = yaml.safe_load(EXAMPLE_POLICY.read_text())
    d["tenant_budgets"] = {"daily": 1}
    d["agents"]["load-test-bot"]["timezone"] = "UTC"
    with pytest.raises(PolicyValidationError, match="one time zone"):
        load_policy(yaml.safe_dump(d))
    d["agents"]["load-test-bot"]["timezone"] = "America/Los_Angeles"
    load_policy(yaml.safe_dump(d))
