# DECISIONS.md — assumptions made while building

Where the PRD (v2) left something open, this is the call that was made and why. Each one
is cheap to reverse; none changes the API shape.

## Scope

1. **Approvals resolve through the API in Phase 1.** The PRD puts the Slack inbox in Phase 2,
   but the approvals eval category and the self-approval, tier and expiry rules need a
   resolution path now. `POST /v1/approvals/{id}/resolve` with an `approve`-scoped key
   (which carries the approver's identity) is that path; the Slack Bolt app in Phase 2 will
   call the same service function after verifying the Slack signing secret.
2. **Freeze is in Phase 1.** It is one flag and one receipt kind, and the rule chain's step 1
   reads it; building it later would have meant touching the engine twice.
3. **Webhooks ship now** (registration, HMAC-signed delivery, backoff) because chain-head
   delivery (FR-31, a Phase 1 Must) is a webhook.
4. Phases 2 and 3 were built on top of the Phase 1 tree in the same session (see the
   "Phases 2 and 3" section at the end); the Phase 1 decisions above still hold.

## Engine and ledger

5. **Where the PRD's step 4 and step 5 overlap, step 5 wins by construction.** A single action
   above `expected_total` + tolerance is caught by the `per_intent` budget window (step 5,
   deny) before intent consistency (step 8, hold) ever runs. Step 8's `intent.amount` hold
   therefore only fires for agents with no `per_intent` budget. This matches the PRD's
   ordering; it just means the appendix policy never produces `intent.amount`.
6. **Budget windows sum ledger entries by the decision's window keys**, fixed at decision time
   in the agent's time zone. A refund or late report moves money in the window of the
   original decision, which is what FR-19/FR-20 ask for.
7. **Known counterparties are per agent** (open question in section 9). `known_counterparties`
   is keyed by (tenant, agent, counterparty); switching to per tenant is one column.
8. **Listed counterparties count as known from the start and never as "new"** for the
   `new_counterparties_per_day` velocity rule. A counterparty becomes known when a human
   approves an action to it, whatever the hold reason was.
9. **Velocity counts submitted actions, not allowed ones.** A looping agent that is being
   denied still trips the rate rules, which is the point of them.
10. **`expire_to: allow` uses `expire_to_allow_under` as a strict upper bound** and the
    resulting allow gets a fresh pending timeout; an unclaimed one expires like any other.
11. **Dry-run holds stay open until they expire** and a capture reported on one is accepted
    and flagged `captured_while_held_dry_run`; the approval row is closed with that status
    so the inbox does not keep showing it.
12. **Over-capture is accepted and counted in full** (flag `capture_over_reserved`); the
    policy option to deny over-captures beyond a tolerance is left for Phase 2.
13. **Degraded-mode decisions synced later carry no intent and no policy hash** and are
    recorded under the window of their real `decided_at`.

## Receipts and verification

14. **`signing_key_id` is inside the hashed body** (every field but `hash` and `signature`).
    Appendix C says the same; the first draft of the code appended it after hashing, which
    the verifier caught.
15. **Chain heads sign `{tenant, seq, hash, published_at}`** and are delivered through the
    `chain_head.published` webhook. `POST /v1/receipts/heads/publish` exists so a customer
    (or the manual script) can force one without waiting an hour.
16. **A filtered export verifies what it holds** and warns that links were only checked
    between consecutive sequence numbers; only an unfiltered export can be `complete`.
17. **Fail-closed receipts are backfilled from a per-instance append-only file** by the worker
    loop (and by `POST /v1/workers/run`). They have no `decision_id`; the action and the
    error are in the body. The idempotency key of a fail-closed decision is not stored, so
    a retry re-evaluates (FR-17).
18. **API keys are cached in memory for five minutes** so a known key still authenticates
    while the store is down and the deny can be journaled under the right tenant. A key
    never seen by this instance gets 503 `unavailable` instead; the SDK treats both as
    outage.

## Operational

19. **`IG_FAKE_NOW` pins the service clock** (development only) so the manual script can run
    outside working hours and expiry can be walked through. With a pinned clock every
    action is "in the same minute", so velocity rules will fire after three actions.
20. **`docker compose up` is a development setup**, as the PRD says; it runs one API process
    with the worker loop in-process and a single Postgres.
21. **The held-out scenarios in `evals/scenarios/heldout/` are placeholders written by the same
    assistant that wrote the engine.** They make the harness runnable; they are not the
    founder-written held-out set the PRD asks for. See the README there.

## Phases 2 and 3

22. **Slack posts happen after the decision transaction commits**, from the API layer, not
    inside `service.decide()`. A Slack outage therefore never fails a decision closed; the
    hold stays resolvable through the API and the Slack error is kept on the approval row.
23. **Rejected resolutions are recorded before the 403 is returned.** The first version wrote
    the `rejected_resolution` receipt and then raised inside the transaction, which rolled the
    receipt back; `resolve()` now returns the rejection and the API layer answers 403 after
    committing (FR-26).
24. **Slack identity comes from the policy.** A Slack user is an approver only if some
    approver's `channels` lists `slack:<user id>` in the decision's own policy version. An
    unknown user is recorded as `slack:<id>` with a rejected resolution and gets an ephemeral
    message; nothing is looked up in Slack's directory.
25. **One Slack app per IntentGuard deployment**, with one signing secret
    (`IG_SLACK_SIGNING_SECRET`); each tenant stores its own bot token and channel. Approver
    DMs are not used in v1; the hold goes to the tenant's channel and mentions the eligible
    approvers.
26. **Alerts are deduplicated on (tenant, kind, key)** where the key includes the window
    (budget), the 5-minute bucket (deny spike), the approval id (hold age) or the decision id
    (pending expiry), so each fires once. Budget alerts are evaluated synchronously after each
    decision (about 15 ms on the measured path); moving them to the worker loop is a one-line
    change if that cost matters.
27. **The scorer runs inside the decision transaction**, after the deterministic chain and
    before the reservation is written, so the agent row lock is held for up to `timeout_ms`.
    The PRD accepts this (the scorer is the only external call on the path); a two-phase
    design would let the scorer run without the lock at the cost of a second ledger check.
28. **Scorer input is the redacted agent message, the intent's purpose (also redacted), the
    action, the last ten decisions for the agent and a short policy summary.** No metadata
    other than `agent_message` leaves the service.
29. **The eval scorer is a stub driven by the scenario file** (`evals/stub_model.py`), so the
    injection scenarios test the engine's handling of a score, not any model. Measuring a real
    model's catch rate on the injection category is the Phase 3 gate the PRD leaves to the
    founder.
30. **Stripe Issuing refuses live keys in this phase** and sets a `per_authorization` spending
    limit equal to the approved amount immediately before authorizing; the card map (agent to
    card id) is a JSON file the customer keeps.
31. **The dashboard holds the API key in localStorage** and is served without authentication
    (it is a static page); every data call carries the key. It is a v0: no auth of its own,
    no multi-tenant switcher.
32. **The TypeScript SDK has no runtime dependencies** (global `fetch`, `node:fs` for the
    journal) and targets Node 18+; the browser build is left for a partner that needs it.

## v2

33. **Which v2 items were built, and why.** Passkey-signed approvals and counterparty/tenant
    budgets pay off whichever partner signs: the first makes the audit claim true for *who
    approved* (the differentiator against GrayPass), the second is the first thing an ad-spend
    or multi-brand team asks for. Trading semantics were held because net exposure, drawdown
    and sell handling should be defined with AnyAlpha or Volaren at the table rather than
    guessed; the rails work (EVM adapter, anchoring, proxy) was held for the same reason.
34. **Trust model of passkey approvals.** The export carries registered keys, which still come
    from IntentGuard's database. Independence from the vendor comes from the customer keeping
    the `passkey.registered` webhook payloads (or the fingerprint shown at registration); the
    verifier accepts a trusted-keys map and flags a credential that is not in it. Putting the
    keys into the signed policy was considered and rejected for v2: registration would then
    need a policy publish, which is the wrong ceremony for "add my laptop".
35. **The passkey challenge is derived from the resolution content** (type, tenant, approval,
    decision, approver, resolution, exception, nonce), not random. That is what lets an offline
    verifier recompute it; the server-issued nonce, recorded in the receipt, keeps each ceremony
    fresh, and a challenge is single-use and expires after five minutes. An assertion whose
    content differs from the submitted resolution (sign "deny", submit "approve") is rejected.
36. **WebAuthn verification uses py_webauthn on the server and `cryptography` in the offline
    verifier.** Two implementations of the same check were accepted so the CLI stays free of
    the server's dependencies; the test suite runs both against the same assertions, including
    ones a real Chromium virtual authenticator produced.
37. **A tenant budget serializes the tenant.** The tenant row lock moves to before evaluation
    only when `tenant_budgets` is configured; without it the lock order and throughput are as
    in v1. Tenant budgets require one time zone across agents, enforced at policy load.
38. **Named counterparty limits win over the general cap; exact names win over globs.** A
    counterparty window consumes from the same ledger entries as the agent windows, so refunds,
    releases and late reports move it the same way.
39. **Policy "loosening" is a heuristic** (raised or removed limits, wider allow lists, shorter
    deny lists, on_exceed to hold, scorer off). It is there to make a reviewer look, not to
    block a publish; a publish that loosens still succeeds.
40. **A held card authorization is declined, not stalled.** Stripe gives the endpoint two seconds
    and a human cannot answer in two seconds, so a hold answers `approved: false` and the approval
    proceeds through the normal channels. The approved hold is then honoured for one retry within
    30 minutes for the same agent, merchant and amount. This is the one place a prior
    authorization carries forward (SAFR says it should not); it is bounded, single-use, recorded
    as `matched_approved_hold`, and the alternative — asking the agent to retry with an SDK call
    — is exactly the integration the webhook exists to remove.
41. **The webhook fails closed before the signature check.** If Postgres is down the signing
    secrets cannot be read, and a 5xx or a timeout would hand the decision to Stripe's timeout
    setting. An unverified request therefore still gets `{"approved": false}` for an
    authorization request (a decline is harmless to a forger and safe for the cardholder) and a
    503 for everything else, so Stripe retries captures later. The deploy guide tells operators
    to set Stripe's timeout behaviour to decline as well; belt and braces.
42. **The merchant is the counterparty.** Stripe's `merchant_data.url` when present, else a
    slug of the name. Network ids vary per terminal and names vary per acquirer, so counterparty
    policies for cards should prefer globs (`*.amazon.com`) and categories over exact names.
43. **The SDK tags the card with the decision it is about to spend.** Without that, a team running
    both the SDK path and the webhook would reserve twice. The tag is single-use (consumed when an
    `authorized` rail reference exists), checked against agent, state and amount, and ignored when
    stale, so it can only attach an authorization to a decision that already allowed that spend.
44. **The SAFR export is a view, not a second log.** Entries are derived from the same receipts and
    carry the receipt hash, signature and key id; the export also ships the raw receipts, keys
    and head so `verify` runs unchanged and additionally checks that every entry points at a
    receipt it matches. There is no separate SAFR signature to trust.
45. **Dispositions map 1:1 except Observe.** deny → Deny, hold → Escalate, allow → Auto-Execute,
    and *any* outcome from an agent in dry-run → Observe (with the outcome the chain would have
    enforced). A fail-closed decision is a Deny with `fail_closed` as the specific reason. Timing
    per stage and per human review was added to the decision receipt and the export because the
    paper asks for "the time elapsed at each stage" and we had been measuring it without recording it.
46. **The mapping names its gaps.** Agent Identity is the integrator's API key plus a policy agent
    id, not a per-agent credential; retention is a setting without a purge job; escalation to a
    senior reviewer on timeout is not automatic. The page says so because a buyer reading SAFR will
    check, and a mapping that claims everything is a mapping nobody trusts.
47. **Production is an explicit mode.** `IG_ENV=production` refuses to start on the development
    bootstrap token, on `IG_FAKE_NOW`, on unpinned or http passkey origins, on a journal in the
    working directory, or on a local database. Without pinned origins the WebAuthn verifier
    accepts the request's own `Origin` header, which is fine on a laptop and wrong on the internet;
    the check exists so the wrong configuration cannot be deployed quietly.
48. **One always-on machine, Fly.io.** Chosen over Railway for the explicit `auto_stop_machines`
    control (Stripe's two-second window does not survive a cold start), attached Postgres with
    daily snapshots, and per-machine volumes for the journal. Railway works the same way and the
    guide says how. The health check reports 200 while the store is down on purpose: a
    fail-closed instance has to stay reachable to decline.

