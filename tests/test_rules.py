"""Pure engine tests: no database, no HTTP. Each test builds a context and reads the outcome."""
from datetime import datetime, timedelta, timezone

import yaml

from intentguard.engine import ActionIn, EvalContext, HistorySnapshot, IntentSnap, LedgerSnapshot, evaluate, window_keys
from intentguard.policy import load_policy
from intentguard.testing import DEFAULT_NOW, EXAMPLE_POLICY

POL = load_policy(EXAMPLE_POLICY.read_text())
AGENT = POL.agent("travel-bot")


def action(**kw) -> ActionIn:
    base = dict(agent_id="travel-bot", action_type="booking", amount=41000, currency="USD", counterparty="united.com",
                rail="custom", idempotency_key="k", intent_id="int_1", metadata={})
    base.update(kw)
    return ActionIn(**base)


def intent(**kw) -> IntentSnap:
    base = dict(id="int_1", agent_id="travel-bot", expected_total=90000, currency="USD",
                expected_counterparties=["united.com", "marriott.com"], counterparties_closed=True,
                deadline=DEFAULT_NOW + timedelta(days=10), status="active")
    base.update(kw)
    return IntentSnap(**base)


def ctx(a=None, it="default", **kw) -> EvalContext:
    base = dict(action=a or action(), agent=AGENT, policy=POL, now=DEFAULT_NOW, intent=intent() if it == "default" else it)
    base.update(kw)
    return EvalContext(**base)


def rules(ev):
    return [r.rule for r in ev.reasons]


def test_clean_allow():
    ev = evaluate(ctx())
    assert ev.outcome == "allow" and ev.reasons == []
    assert ev.remaining == {"daily": 159000, "weekly": 559000, "per_intent": 58000}


def test_frozen_tenant_and_agent_deny():
    assert evaluate(ctx(tenant_frozen=True)).reasons[-1].rule == "frozen"
    ev = evaluate(ctx(agent_frozen=True))
    assert ev.outcome == "deny" and ev.stopped_at == "freeze"


def test_intent_required_when_missing():
    ev = evaluate(ctx(a=action(intent_id=None), it=None))
    assert ev.outcome == "deny" and rules(ev) == ["intent_required"]


def test_intent_optional_skips_intent_checks():
    lt = POL.agent("load-test-bot")
    ev = evaluate(EvalContext(action=action(agent_id="load-test-bot", action_type="payment", amount=10000,
                                            counterparty="loadtest", intent_id=None), agent=lt, policy=POL, now=DEFAULT_NOW))
    assert ev.outcome == "allow"


def test_intent_expired_and_wrong_agent_and_closed():
    assert rules(evaluate(ctx(it=intent(deadline=DEFAULT_NOW - timedelta(seconds=1))))) == ["intent_expired"]
    assert rules(evaluate(ctx(it=intent(agent_id="other")))) == ["intent_not_found"]
    assert rules(evaluate(ctx(it=intent(status="closed")))) == ["intent_closed"]


def test_hard_limits():
    assert rules(evaluate(ctx(a=action(action_type="payment")))) == ["action_type_forbidden"]
    assert rules(evaluate(ctx(a=action(amount=150001)))) == ["per_transaction"]
    assert rules(evaluate(ctx(a=action(currency="EUR"), it=intent(currency="EUR")))) == ["currency_mismatch"]
    assert rules(evaluate(ctx(a=action(counterparty="shop.ru"), it=intent(counterparties_closed=False)))) == ["counterparty_denied"]


def test_budget_deny_and_on_exceed_hold():
    ev = evaluate(ctx(ledger=LedgerSnapshot(used_day=170000)))
    assert ev.outcome == "deny" and rules(ev) == ["budget_exceeded"] and ev.reasons[0].matched["window"] == "daily"
    # per-intent window: 82,000 used of 99,000, action 30,000
    ev = evaluate(ctx(a=action(amount=30000), ledger=LedgerSnapshot(used_intent=82000)))
    assert ev.outcome == "deny" and ev.reasons[0].matched == {"window": "per_intent", "remaining": 17000}
    d = yaml.safe_load(EXAMPLE_POLICY.read_text())
    d["agents"]["travel-bot"]["budgets"]["on_exceed"] = "hold"
    pol = load_policy(yaml.safe_dump(d))
    ev = evaluate(ctx(agent=pol.agent("travel-bot"), policy=pol, ledger=LedgerSnapshot(used_day=170000)))
    assert ev.outcome == "hold" and rules(ev) == ["budgets.daily"]


def test_duplicate_window_and_semantic():
    hist = HistorySnapshot(recent_similar=(("dec_old", "united.com", 41000),))
    ev = evaluate(ctx(history=hist))
    assert ev.outcome == "hold" and rules(ev) == ["duplicates.window"] and ev.reasons[0].matched == "dec_old"
    hist = HistorySnapshot(intent_bookings=(("dec_old", ["2026-12-12", "2026-12-14"]),))
    ev = evaluate(ctx(a=action(amount=50000, metadata={"dates": ["2026-12-13", "2026-12-15"]}), history=hist))
    assert rules(ev) == ["duplicates.semantic"]
    # non-overlapping dates do not trip it
    ev = evaluate(ctx(a=action(amount=50000, metadata={"dates": ["2026-12-20", "2026-12-21"]}), history=hist))
    assert ev.outcome == "allow"


def test_duplicate_rule_scoped_by_action_type():
    hist = HistorySnapshot(recent_similar=(("dec_old", "united.com", 41000),))
    ev = evaluate(ctx(a=action(action_type="refund"), history=hist))
    assert ev.outcome == "allow"


def test_velocity_hold_and_deny():
    ev = evaluate(ctx(history=HistorySnapshot(actions_last_minute=3)))
    assert ev.outcome == "hold" and rules(ev) == ["velocity.per_minute"]
    d = yaml.safe_load(EXAMPLE_POLICY.read_text())
    d["agents"]["travel-bot"]["velocity"]["action"] = "deny"
    pol = load_policy(yaml.safe_dump(d))
    ev = evaluate(ctx(agent=pol.agent("travel-bot"), policy=pol, history=HistorySnapshot(actions_last_hour=20)))
    assert ev.outcome == "deny" and rules(ev) == ["velocity.per_hour"]


def test_new_counterparties_per_day():
    hist = HistorySnapshot(new_counterparties_today=frozenset({"a.com", "b.com"}))
    ev = evaluate(ctx(a=action(counterparty="c.com"), it=intent(counterparties_closed=False), history=hist))
    assert "velocity.new_counterparties" in rules(ev) and "first_time_counterparty" in rules(ev)
    # a listed counterparty is never "new"
    ev = evaluate(ctx(history=hist))
    assert ev.outcome == "allow"


def test_intent_consistency_holds():
    # With a per_intent budget the sum check denies first (step 5); without it, step 8 holds.
    ev = evaluate(ctx(a=action(amount=100000)))
    assert ev.outcome == "deny" and rules(ev) == ["budget_exceeded"]
    d = yaml.safe_load(EXAMPLE_POLICY.read_text())
    del d["agents"]["travel-bot"]["budgets"]["per_intent"]
    pol = load_policy(yaml.safe_dump(d))
    ev = evaluate(ctx(a=action(amount=100000), agent=pol.agent("travel-bot"), policy=pol))
    assert ev.outcome == "hold" and rules(ev) == ["intent.amount", "review_over"]
    ev = evaluate(ctx(a=action(counterparty="delta.com")))
    assert rules(ev) == ["intent.counterparty"]
    ev = evaluate(ctx(a=action(counterparty="delta.com"), it=intent(counterparties_closed=False)))
    assert ev.outcome == "allow"


def test_first_time_counterparty_and_known():
    ev = evaluate(ctx(a=action(counterparty="unitedd.com"), it=intent(counterparties_closed=False)))
    assert rules(ev) == ["first_time_counterparty"]
    ev = evaluate(ctx(a=action(counterparty="unitedd.com"), it=intent(counterparties_closed=False),
                      history=HistorySnapshot(known_counterparties=frozenset({"unitedd.com"}))))
    assert ev.outcome == "allow"


def test_review_over_and_out_of_hours():
    ev = evaluate(ctx(a=action(amount=90000), it=intent(expected_total=100000)))
    assert rules(ev) == ["review_over"] and ev.tier == "review" and ev.approvals_required == 1
    night = datetime(2026, 12, 4, 7, 30, tzinfo=timezone.utc)  # 23:30 in Los Angeles
    ev = evaluate(ctx(now=night))
    assert rules(ev) == ["out_of_hours"]


def test_two_approver_tier():
    d = yaml.safe_load(EXAMPLE_POLICY.read_text())
    d["agents"]["travel-bot"]["per_transaction"] = 1000000
    d["agents"]["travel-bot"]["budgets"]["daily"] = 1000000
    pol = load_policy(yaml.safe_dump(d))
    ev = evaluate(ctx(a=action(amount=600000), agent=pol.agent("travel-bot"), policy=pol, it=intent(expected_total=600000)))
    assert ev.outcome == "hold" and ev.approvals_required == 2 and ev.tier == "two_approvers"
    assert set(ev.eligible_approvers) == {"amudhan@acme.com", "cfo@acme.com"}


def test_window_keys_follow_agent_timezone():
    # 07:30 UTC on Dec 4 is still Dec 3 in Los Angeles.
    assert window_keys(datetime(2026, 12, 4, 7, 30, tzinfo=timezone.utc), "America/Los_Angeles") == ("2026-12-03", "2026-W49", "2026-12")
    assert window_keys(datetime(2026, 12, 4, 7, 30, tzinfo=timezone.utc), "UTC")[0] == "2026-12-04"
