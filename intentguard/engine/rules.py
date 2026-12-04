"""The deterministic rule chain (PRD v2 section 7, steps 1-10 and 12; the scorer is Phase 3).

`evaluate` is a pure function of its context: the service gathers the ledger and history
snapshots inside one transaction and hands them in. The first deny ends evaluation; holds
accumulate; only a clean pass reaches allow.
"""
from __future__ import annotations

from datetime import datetime, time
from fnmatch import fnmatch
from zoneinfo import ZoneInfo

from .types import EvalContext, Evaluation, Reason

STEP_ORDER = (
    "freeze", "intent_binding", "hard_limits", "budgets", "duplicates",
    "velocity", "intent_consistency", "counterparty_novelty", "review",
)


def window_keys(now_utc: datetime, tz: str) -> tuple[str, str, str]:
    """Calendar window keys in the agent's time zone: day, ISO week, month (FR-5)."""
    local = now_utc.astimezone(ZoneInfo(tz))
    iso_year, iso_week, _ = local.isocalendar()
    return local.strftime("%Y-%m-%d"), f"{iso_year}-W{iso_week:02d}", local.strftime("%Y-%m")


def _matches_any(value: str, patterns: list[str]) -> str | None:
    v = value.lower()
    for p in patterns:
        if fnmatch(v, p.lower()):
            return p
    return None


def _in_hours(now_utc: datetime, tz: str, start: str, end: str) -> bool:
    """True when local time is inside [start, end), wrapping past midnight when start > end."""
    local_t = now_utc.astimezone(ZoneInfo(tz)).time()
    sh, sm = (int(x) for x in start.split(":"))
    eh, em = (int(x) for x in end.split(":"))
    s, e = time(sh, sm), time(eh, em)
    if s <= e:
        return s <= local_t < e
    return local_t >= s or local_t < e


def _dates_overlap(a: list[str], b: list[str]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def _counterparty_limits(b, counterparty: str):
    """Named counterparty limits beat the general per_counterparty cap; exact names beat globs."""
    cp = counterparty.lower()
    exact = next((v for k, v in b.counterparty_limits.items() if k.lower() == cp), None)
    if exact is not None:
        return exact
    for k, v in b.counterparty_limits.items():
        if fnmatch(cp, k.lower()):
            return v
    return b.per_counterparty


def _per_intent_limit(ctx: EvalContext) -> int | None:
    pi = ctx.agent.policy.budgets.per_intent
    if ctx.intent is None or pi is None:
        return None
    return ctx.intent.expected_total * (100 + pi.tolerance_pct) // 100


def evaluate(ctx: EvalContext) -> Evaluation:
    a, ap, pol = ctx.action, ctx.agent.policy, ctx.policy
    ev = Evaluation(outcome="allow")
    holds: list[Reason] = []

    def deny(step: str, rule: str, message: str, matched=None) -> Evaluation:
        ev.outcome = "deny"
        ev.reasons = holds + [Reason(rule, message, matched)]
        ev.stopped_at = step
        return ev

    def hold(rule: str, message: str, matched=None) -> None:
        holds.append(Reason(rule, message, matched))

    # 1. Freeze (schema and key checks happen in the API; unknown agent is fail_closed there).
    if ctx.tenant_frozen:
        return deny("freeze", "frozen", "tenant is frozen", "tenant")
    if ctx.agent_frozen:
        return deny("freeze", "frozen", f"agent {a.agent_id} is frozen", a.agent_id)

    # 3. Intent binding.
    if ctx.intent is None:
        if ctx.agent.intents == "required":
            return deny("intent_binding", "intent_required", "policy requires an intent for this agent")
    else:
        it = ctx.intent
        if it.agent_id != a.agent_id:
            return deny("intent_binding", "intent_not_found", "intent belongs to another agent", it.id)
        if it.status != "active":
            return deny("intent_binding", "intent_closed", f"intent {it.id} is {it.status}", it.id)
        if it.deadline is not None and ctx.now > it.deadline:
            return deny("intent_binding", "intent_expired", f"intent deadline {it.deadline.isoformat()} has passed", it.id)
        if it.currency != a.currency:
            return deny("intent_binding", "currency_mismatch", f"intent is in {it.currency}, action in {a.currency}", a.currency)

    # 4. Hard limits.
    if a.action_type not in ap.action_types:
        return deny("hard_limits", "action_type_forbidden", f"{a.action_type} is not allowed for {a.agent_id}", a.action_type)
    if a.currency != ctx.agent.currency:
        return deny("hard_limits", "currency_mismatch", f"agent budget is {ctx.agent.currency}, action in {a.currency}", a.currency)
    if ap.per_transaction is not None and a.amount > ap.per_transaction:
        return deny("hard_limits", "per_transaction", f"{a.amount} exceeds per-transaction ceiling {ap.per_transaction}", ap.per_transaction)
    cp = ap.counterparties
    hit = _matches_any(a.counterparty, cp.deny)
    if hit is not None:
        return deny("hard_limits", "counterparty_denied", f"{a.counterparty} matches deny pattern {hit}", hit)
    if a.counterparty_category and a.counterparty_category in cp.deny_categories:
        return deny("hard_limits", "category_denied", f"category {a.counterparty_category} is denied", a.counterparty_category)
    listed = _matches_any(a.counterparty, cp.allow) is not None
    if cp.mode == "allow" and not listed:
        return deny("hard_limits", "counterparty_not_allowed", f"{a.counterparty} is not on the allow list", a.counterparty)

    # 5. Budgets: remaining = limit - (captured + pending + held).
    b = ap.budgets
    windows = [("daily", b.daily, ctx.ledger.used_day), ("weekly", b.weekly, ctx.ledger.used_week),
               ("monthly", b.monthly, ctx.ledger.used_month)]
    pil = _per_intent_limit(ctx)
    if pil is not None:
        windows.append(("per_intent", pil, ctx.ledger.used_intent))
    # v2: counterparty caps (the most specific named limit wins over the general one) and tenant budgets.
    cp_limits = _counterparty_limits(b, a.counterparty)
    if cp_limits is not None:
        windows += [("counterparty.daily", cp_limits.daily, ctx.ledger.used_cp_day),
                    ("counterparty.weekly", cp_limits.weekly, ctx.ledger.used_cp_week),
                    ("counterparty.monthly", cp_limits.monthly, ctx.ledger.used_cp_month)]
    tb = pol.tenant_budgets
    tenant_windows = [] if tb is None else [("tenant.daily", tb.daily, ctx.ledger.used_tenant_day),
                                            ("tenant.weekly", tb.weekly, ctx.ledger.used_tenant_week),
                                            ("tenant.monthly", tb.monthly, ctx.ledger.used_tenant_month)]
    for name, limit, used in windows + tenant_windows:
        if limit is None:
            continue
        remaining = limit - used
        ev.remaining[name] = remaining  # before this action; reduced below once it is reserved
        if a.amount > remaining:
            msg = f"{name} budget: {used} used of {limit}, {remaining} remaining, action is {a.amount}"
            on_exceed = tb.on_exceed if (name.startswith("tenant.") and tb is not None) else b.on_exceed
            if on_exceed == "hold":
                hold(f"budgets.{name}", msg, remaining)
            else:
                return deny("budgets", "budget_exceeded", msg, {"window": name, "remaining": remaining})

    # 6. Duplicates.
    d = ap.duplicates
    if d is not None and (d.action_types is None or a.action_type in d.action_types):
        for dec_id, cparty, amount in ctx.history.recent_similar:
            same = all(
                (f == "counterparty" and cparty.lower() == a.counterparty.lower()) or (f == "amount" and amount == a.amount)
                for f in d.match
            )
            if same:
                hold("duplicates.window", f"same {' and '.join(d.match)} as {dec_id} inside {d.window_minutes} minutes", dec_id)
                break
        bd = a.booking_dates
        if d.semantic and ctx.intent is not None and bd is not None:
            for dec_id, dates in ctx.history.intent_bookings:
                if dates and _dates_overlap(bd, list(dates)):
                    hold("duplicates.semantic", f"overlaps booking {dec_id} ({dates[0]} to {dates[1]}, {a.counterparty})", dec_id)
                    break

    # 7. Velocity.
    v = ap.velocity
    if v is not None:
        h = ctx.history
        breaches = []
        if v.per_minute is not None and h.actions_last_minute + 1 > v.per_minute:
            breaches.append(("velocity.per_minute", f"{h.actions_last_minute + 1} actions in a minute, limit {v.per_minute}", v.per_minute))
        if v.per_hour is not None and h.actions_last_hour + 1 > v.per_hour:
            breaches.append(("velocity.per_hour", f"{h.actions_last_hour + 1} actions in an hour, limit {v.per_hour}", v.per_hour))
        if v.per_day is not None and h.actions_last_day + 1 > v.per_day:
            breaches.append(("velocity.per_day", f"{h.actions_last_day + 1} actions in a day, limit {v.per_day}", v.per_day))
        cp_l = a.counterparty.lower()
        if v.distinct_counterparties_per_day is not None and cp_l not in h.distinct_counterparties_today \
                and len(h.distinct_counterparties_today) + 1 > v.distinct_counterparties_per_day:
            breaches.append(("velocity.distinct_counterparties", f"{len(h.distinct_counterparties_today) + 1} distinct counterparties today, limit {v.distinct_counterparties_per_day}", v.distinct_counterparties_per_day))
        is_new = (not listed) and cp_l not in h.known_counterparties and cp_l not in h.seen_before_today
        if v.new_counterparties_per_day is not None and is_new and cp_l not in h.new_counterparties_today \
                and len(h.new_counterparties_today) + 1 > v.new_counterparties_per_day:
            breaches.append(("velocity.new_counterparties", f"{len(h.new_counterparties_today) + 1} new counterparties today, limit {v.new_counterparties_per_day}", v.new_counterparties_per_day))
        for rule, msg, matched in breaches:
            if v.action == "deny":
                return deny("velocity", rule, msg, matched)
            hold(rule, msg, matched)

    # 8. Intent consistency.
    if ctx.intent is not None:
        it = ctx.intent
        tol = ap.budgets.per_intent.tolerance_pct if ap.budgets.per_intent else 0
        cap = it.expected_total * (100 + tol) // 100
        if a.amount > cap:
            hold("intent.amount", f"{a.amount} is above the intent's expected total {it.expected_total} (+{tol}%)", cap)
        if it.counterparties_closed and _matches_any(a.counterparty, it.expected_counterparties) is None:
            hold("intent.counterparty", f"{a.counterparty} is not among the intent's expected counterparties", it.expected_counterparties)

    # 9. Counterparty novelty.
    if cp.mode == "known_only" and not listed and a.counterparty.lower() not in ctx.history.known_counterparties:
        hold("first_time_counterparty", f"{a.counterparty} has not been approved for {a.agent_id} before", a.counterparty)

    # 10. Review tiers.
    if ap.review_over is not None and a.amount > ap.review_over:
        hold("review_over", f"{a.amount} is above the review threshold {ap.review_over}", ap.review_over)
    if a.action_type in ap.always_review:
        hold("always_review", f"{a.action_type} actions always need review", a.action_type)
    ooh = pol.rules.out_of_hours
    if ooh is not None and _in_hours(ctx.now, ctx.agent.timezone, ooh.start, ooh.end):
        msg = f"outside working hours ({ooh.start}-{ooh.end} {ctx.agent.timezone})"
        if ooh.action == "deny":
            return deny("review", "out_of_hours", msg, ooh.start)
        hold("out_of_hours", msg, ooh.start)

    # 12. Outcome and approver tier (the reservation itself is the service's job).
    ev.remaining = {k: v - a.amount for k, v in ev.remaining.items()}  # allow and hold both reserve
    if holds:
        ev.outcome = "hold"
        ev.reasons = holds
        eligible, required = pol.eligible_approvers(a.agent_id, a.amount)
        ev.approvals_required = required
        ev.tier = "two_approvers" if required == 2 else "review"
        ev.eligible_approvers = [x.id for x in eligible]
    return ev
