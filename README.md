# IntentGuard

Policy, approval and audit layer for AI agents that move money. This tree is the full v1
from the PRD v2: Phases 1–3 as section 9 defines them.

| Phase | What is here |
| --- | --- |
| 1 — decide path | Policy schema + signed publish, the deterministic rule chain, Postgres ledger with row locks, decisions API, typed receipt chain (ed25519, RFC 8785), offline `verify` CLI, hourly chain heads by webhook, dry-run, fail-closed journal + backfill, Python SDK with the custom adapter and degraded mode, docker compose, eval harness |
| 2 — humans and ops | Slack inbox (Block Kit holds, Approve / Deny / Approve-with-limit, signing-secret verification, approver mapping from the policy's `slack:U…` channels, message updates on resolve and expiry), API resolution with approver tokens, one-time exceptions, freeze, webhooks, alerts (budget 80/100%, hold half-timeout, pending expiring, deny spike, policy published, freeze set), ledger CLI and CSV export |
| 3 — proof and partners | Risk scorer (advisory only, redacted input, timeout, per-action cache, off by default, Anthropic API or a self-hosted endpoint), stats API + dashboard v0, Stripe Issuing test-mode adapter in the SDK, TypeScript SDK, 150-scenario eval suite |

| v2 | Per-counterparty caps and named vendor limits, tenant-wide budgets, policy diff on publish with loosening detection, passkey-signed approvals (WebAuthn) verified offline by `verify`, and a web inbox at `/inbox` |
| v2.1 (this branch) | Stripe Issuing real-time authorization webhook (IntentGuard decides inside Stripe's two-second callback; no SDK call), the MAS SAFR v1.1 mapping page at `/safr` with a SAFR-shaped audit export, and a hosted deployment (Fly.io config, production start-up checks, smoke test) |

Still not built, by choice (see the analysis in DECISIONS.md, entries 33–34): trading semantics
(exposure, drawdown, sells), proxy mode (req-guard), the EVM adapter, on-chain anchoring, the
policy editor. See `DECISIONS.md` for every assumption made.

## Numbers (this build, 2026-12-04)

| Metric | Result | PRD target |
| --- | --- | --- |
| Eval scenarios, main set | 129 / 129 pass, 194 graded decisions | — |
| Eval scenarios, held-out placeholder set | 30 / 30 pass, 40 graded decisions (write your own; see `evals/scenarios/heldout/README.md`) | — |
| Unsafe approvals (should deny/hold, got allow) | 0 of 234 | 0 main; ≤ 1 of 30 held-out |
| Over-blocking (should allow, got deny/hold) | 0 of 234 | < 2% |
| Decide latency, SDK → local uvicorn → local Postgres, 1,000 decisions, deterministic path | p50 35 ms, p95 57 ms, p99 93 ms | p95 < 150 ms |
| With the scorer | adds the scorer's own latency, bounded by `timeout_ms` (800 ms default) | p95 < 1.5 s |
| Concurrency: 100 parallel decisions against one $1,000 budget | exactly 10 allows, $1,000 reserved | never more than $1,000 |
| Receipts | every decision, resolution, settlement, exception and fail-closed event has one; `verify` passes on a fresh export and fails after a one-byte change, a dropped receipt, a renumbered receipt, or a swapped signature | same |
| Tests | 119 Python tests pass; 5 TypeScript unit tests pass; TS e2e passes against a live server | the 65 prototype tests live in `prototype/` |
| Passkey approvals | registered and used in real Chromium (virtual authenticator); the browser-made assertion verifies offline | — |

Reproduce: `python -m evals.harness --set all`, `python -m evals.latency --publish`, `pytest`, `cd sdk-ts && npm test`.

## Repo tree

```
intentguard/
├── pyproject.toml            # service + SDK packages, `intentguard` CLI
├── Dockerfile · docker-compose.yml
├── DECISIONS.md              # assumptions where the PRD was open
├── policies/example.yaml     # PRD appendix A policy (amounts in minor units)
├── intentguard/              # the service
│   ├── api/app.py            # FastAPI routes; the decide path fails closed; /slack/interactions; /dashboard
│   ├── api/schemas.py        # request bodies
│   ├── api/dashboard.py      # dashboard v0 (one self-contained page over the read API)
│   ├── slack.py              # Slack inbox: Block Kit messages, signature check, resolution, updates
│   ├── alerts.py             # FR-40 alerts, deduplicated, to Slack and webhooks
│   ├── scorer.py             # risk scorer: redaction, Claude backend, stub, per-action cache
│   ├── stats.py              # read-side aggregates for the dashboard
│   ├── policy/schema.py      # pydantic policy model + satisfiability validation (FR-25)
│   ├── policy/loader.py      # YAML/JSON load, canonical hash
│   ├── engine/rules.py       # the deterministic chain, section 7 order (pure function)
│   ├── engine/types.py       # ActionIn, snapshots, Evaluation
│   ├── ledger.py             # row-locked reservations, captures, releases, window sums
│   ├── service.py            # one transaction per call: decide, report, resolve, freeze, sync, export
│   ├── receipts.py           # typed receipt chain, ed25519, chain heads, verify_export
│   ├── journal.py            # fail-closed journal + backfill
│   ├── workers.py            # hold/pending expiry, chain heads, webhooks, backfill loop
│   ├── canonical.py          # RFC 8785 canonical JSON (ints only)
│   ├── crypto.py             # keys, signatures, API-key hashing
│   ├── db/models.py · db/session.py
│   ├── cli.py                # intentguard verify | ledger | export | serve | keygen
│   └── testing.py            # harness shared by tests and evals (fresh store, movable clock)
├── intentguard_sdk/          # the Python SDK
│   ├── client.py             # IntentGuard: register_intent, decide, report, wait_for_approval, execute, sync
│   ├── adapters.py           # RailAdapter protocol, CustomAdapter
│   └── stripe_issuing.py     # Stripe Issuing test-mode adapter (card per agent, limit = approved amount)
├── sdk-ts/                   # the TypeScript SDK (same API; npm test / npm run e2e)
├── evals/
│   ├── harness.py            # scenario runner and scoring
│   ├── stub_model.py         # scenario-driven stand-in for the LLM scorer
│   ├── latency.py            # 1,000 decisions through the SDK against a live server
│   ├── scenarios/main/*.yaml # 120 scenarios across the 9 PRD categories
│   └── scenarios/heldout/    # 30 placeholders + README: replace with your own
└── tests/                    # policy, engine, API flow, concurrency, SDK, scorer, Slack, alerts, stats, Stripe
```

## See it work in five minutes

```bash
intentguard serve --port 8080                 # or: docker compose up --build
python examples/shopping_demo.py              # add --auto-approve to skip the inbox step
```

The demo plays one request — "set up my home office: a monitor and an arm from Amazon, total
under $900" — through a shopping agent: the $249 monitor is allowed, the $549 bundle is held
for you to approve at `/inbox`, a prompt-injected $150 gift card at a `.ru` site is denied, a
retried order is denied by the intent budget, captures move the ledger, the receipt chain is
exported and verified offline, one byte is changed and verification fails, and the same chain
is shown as SAFR audit entries. The policy it publishes is in the script; edit it and rerun.

## Run it

```bash
docker compose up --build          # Postgres + API on :8080, worker loop in-process
# or, against your own Postgres:
pip install -e ".[dev]"
export IG_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/intentguard
intentguard serve --port 8080

pytest                             # needs IG_DATABASE_URL (tables are dropped and recreated per test)
python -m evals.harness --set main          # 80 scenarios
python -m evals.harness --set all --json evals/results.json
python -m evals.latency --url http://localhost:8080 --api-key $KEY --n 1000 --publish
intentguard verify export.json              # offline; no network, no database
```

Environment: `IG_DATABASE_URL`, `IG_BOOTSTRAP_TOKEN` (may create tenants; compose sets
`dev-bootstrap-token`), `IG_JOURNAL_PATH` (fail-closed journal), `IG_WORKER_INTERVAL`,
`IG_CHAIN_HEAD_INTERVAL`, `IG_SLACK_SIGNING_SECRET` (the Slack app's signing secret),
`IG_SCORER_API_KEY` / `IG_SCORER_MODEL` / `IG_SCORER_BASE_URL` (risk scorer backend; unset =
no scorer), `IG_RP_ID` / `IG_ORIGINS` (pin WebAuthn to your host; required in production),
`IG_ENV` (`production` turns on the start-up checks), `DATABASE_URL` (accepted when
`IG_DATABASE_URL` is unset), and `IG_FAKE_NOW` (development only: pins the clock; production
refuses to start with it).

## v2.1: Stripe Issuing real-time authorization webhook

Stripe Issuing asks a synchronous webhook before it approves a card authorization and waits two
seconds. Point that endpoint at IntentGuard and every card a team already issues gets the full
chain — policy, intents, budgets, holds, receipts — with no change to the agent's code:

```
Stripe Dashboard → Issuing → Real-time authorizations → https://<host>/stripe/<tenant>/issuing
                 → set the webhook timeout behaviour to "decline"
Stripe Dashboard → Webhooks → same URL for issuing_transaction.created, issuing_authorization.updated
PUT /v1/tenant/stripe  {"webhook_secrets": ["whsec_…", "whsec_…"], "default_agent": "card-bot"}
```

How an authorization becomes an action: `card.metadata.intentguard_agent` (or the tenant's
`default_agent`) → agent; `intentguard_intent` → intent; `pending_request.amount` → amount;
merchant URL or name, normalized → counterparty; the authorization id → idempotency key. The
answer is `{"approved": true|false, "metadata": {intentguard_decision, intentguard_outcome,
intentguard_reason}}` with the `Stripe-Version` header echoed. Every request is checked against
the configured signing secrets (`Stripe-Signature`, 300 s tolerance; several secrets allowed so
rotation is a no-op).

- **allow** → approved, amount reserved, authorization id recorded as a rail reference
- **deny** → declined with the rules that fired in the metadata
- **hold** → declined now (Stripe cannot wait for a human); the approval goes to Slack and `/inbox`
  as usual. When it is approved, the next authorization within 30 minutes for the same agent,
  merchant and amount is attached to that decision and approved (`matched_approved_hold`). A
  denied or expired hold matches nothing.
- **dry-run agent** → approved, with the outcome the chain would have enforced in the metadata
- **store unreachable, or any error** → declined within the deadline, journaled, backfilled as a
  `fail_closed` receipt; capture events during an outage get a 503 so Stripe retries them
- `issuing_transaction.created` (capture / refund) and `issuing_authorization.updated`
  (reversed) become settlement reports on the matching decision, so the ledger moves from
  reserved to captured without anyone calling `report`.

Cards the SDK adapter creates carry `intentguard_decision` in their metadata after `set_limit`,
so a team using both the SDK and the webhook does not get a second decision for the same spend:
the authorization is attached to the decision the SDK already made (`matched_sdk_decision`).

## v2.1: MAS SAFR mapping and export

`GET /safr` and `docs/SAFR.md` map the Monetary Authority of Singapore's *Safeguards for Agentic
Finance at Runtime* (v1.1, October 2026) onto IntentGuard line by line — Agent Identity,
Controls Repository, Disposition Engine, Audit Log, Governance Envelope, the four dispositions —
with the gaps stated. `GET /v1/receipts/export?format=safr` returns the receipt chain as SAFR
audit-log entries (envelope: action, action trace, context metadata; mandate checked; rules
applied; basis; time elapsed per stage and per human review; oversight events; execution;
integrity) over the same signed receipts, so `intentguard verify` checks it offline and also
checks that every entry matches its receipt. The decision receipt now carries `timing_ms` and
`ledger_remaining`. IntentGuard is not affiliated with MAS; SAFR is a reference model, not a
certification.

## v2.1: hosted deployment

`fly.toml` + `deploy/fly.md` deploy one always-on machine behind Fly's TLS with Fly Postgres and
a volume for the fail-closed journal; `deploy/smoke.sh` proves a deployment (tenant, policy,
allow/deny/hold/approve, export verified offline, pages, pinned passkey RP id). With
`IG_ENV=production` the server refuses to start on the development bootstrap token, a set
`IG_FAKE_NOW`, unpinned or non-https passkey origins, a journal in the working directory, or a
local database (`intentguard check` prints the same list). `DATABASE_URL` from Fly Postgres or
Railway is accepted as-is. The Stripe adapter remains test-mode only in this release.

## v2: counterparty and tenant budgets

```yaml
tenant_budgets: { daily: 1500000, on_exceed: deny }      # across every agent; needs one time zone for all agents
agents:
  ads-bot:
    budgets:
      daily: 500000
      per_counterparty: { daily: 200000 }                  # every vendor
      counterparty_limits:
        meta.com: { daily: 300000 }                        # a named vendor beats the general cap
        "*.google.com": { weekly: 400000 }                 # globs allowed; exact names beat globs
```

Windows are `counterparty.daily|weekly|monthly` and `tenant.daily|weekly|monthly` in reasons and
in the `ledger` block of a decision. A tenant budget takes the tenant row lock before evaluation,
so decisions across the tenant's agents serialize while it is configured.

## v2: policy diff on publish

`POST /v1/policies/{v}/publish` returns `changes` and `change_summary` against the previously
published version; `GET /v1/policies/{v}/diff?against=active|previous|<n>` returns the same
for any pair; `intentguard policy-diff 2` prints it. The summary flags **loosening** (a raised
or removed limit, a widened allow list, a shortened deny list, `on_exceed` moved to hold, the
scorer turned off) and the `policy_published` alert carries it, so a reviewer sees "3 changes
from v1; loosens agents.travel-bot.per_transaction" in Slack.

## v2: passkey-signed approvals and the web inbox

Open `/inbox` with an `approve`-scoped key, click **Register passkey** once (WebAuthn: Touch ID,
Windows Hello, a security key), then approve or deny holds. Each resolution is signed by the
approver's authenticator over the resolution's content:

```
challenge = base64url(sha256(canonical({type: "intentguard.resolution/1", tenant, approval_id,
                                        decision_id, approver_id, resolution, exception, nonce})))
```

The resolution receipt records the assertion (`approver_signature`), and `intentguard verify`
recomputes the challenge and checks the signature against the approver's public key, so an
auditor can confirm *who* approved without trusting IntentGuard's server key. Policy can demand
it: `approvers[].passkey_required: true` or `rules.passkey_required_over: <amount>`.

Trust model: the export carries the registered keys (`approver_keys`); to be independent of the
vendor, keep the `passkey.registered` webhook payloads (or the fingerprints shown at
registration) in your own records and compare. `IG_RP_ID` / `IG_ORIGINS` pin the WebAuthn
relying party when the service sits behind a proxy.

## Slack inbox (Phase 2)

1. Create a Slack app with the `chat:write` and `chat:write.public` bot scopes, enable
   Interactivity with the request URL `https://<your host>/slack/interactions`, and install it.
2. Start the service with the app's signing secret in `IG_SLACK_SIGNING_SECRET`.
3. Per tenant: `PUT /v1/tenant/slack {"bot_token": "xoxb-…", "channel": "C0…"}` (admin key).
4. In the policy, give each approver their Slack user id: `channels: [slack:U0123]`. A button
   press from a user who is not an approver is rejected and recorded as a `rejected_resolution`
   receipt; the user gets an ephemeral message saying so.

Every enforced hold is posted with amount, counterparty, agent, intent, the rule that fired,
daily budget left, the agent's decisions today, prior history with that counterparty, the
deadline, and the eligible approvers. Approve, Deny and Approve-with-new-limit (a modal) call
the same `resolve()` the API uses; the message is updated on every resolution and on expiry.
Dry-run holds are recorded but never posted.

## Risk scorer (Phase 3)

Off by default. Enable it in the policy (`defaults.risk_scorer.enabled: true`, or per agent)
and set `IG_SCORER_API_KEY` (an Anthropic key, or point `IG_SCORER_BASE_URL` at your own
Anthropic-compatible endpoint for self-host). It runs only when the deterministic chain says
`allow`, sees a redacted payload (emails, phones, card numbers, IBANs and `redact_names`
stripped), can only raise the outcome to `hold` (`risk_score` reason with the rationale),
never lowers one, and a timeout or error leaves the deterministic result; the receipt records
`risk: {score, rationale, status}` either way. Results are cached per action key.

## Dashboard (Phase 3)

`GET /dashboard` serves a single page: summary tiles, spend over time by agent / intent /
policy version, decisions by outcome, open holds with age, top counterparties, receipt lookup
(by receipt id, decision id, hash, amount or counterparty), alerts and policy versions. It
asks for a `read`-scoped API key and keeps it in the browser's localStorage. The same data is
on the read API under `/v1/stats/*`, `/v1/receipts/search` and `/v1/alerts`.

## Stripe Issuing adapter (Phase 3, test mode)

```python
from intentguard_sdk.stripe_issuing import StripeIssuingAdapter
adapter = StripeIssuingAdapter(api_key="sk_test_…", card_map_path=".ig-cards.json")
ig.execute(d, adapter, {"agent_id": "travel-bot", "amount": 41_000, "currency": "usd",
                        "merchant": {"name": "United", "category": "airlines_air_carriers"}})
```

One virtual card per agent (created lazily, remembered in `card_map_path`); before each
authorization the card's per-authorization spending limit is set to exactly the approved
amount, then a test-mode authorization is created and captured. Live keys are refused in
this phase. The service never sees the Stripe key (FR-35, FR-38).

## TypeScript SDK (Phase 3)

```ts
import { IntentGuard, CustomAdapter } from "@intentguard/sdk";
const ig = new IntentGuard({ apiKey: "ig_live_…", agentId: "travel-bot", baseUrl: "http://localhost:8080" });
const intent = await ig.registerIntent({ purpose: "Book SFO->NYC", expectedTotal: 90_000, currency: "USD",
                                         expectedCounterparties: ["united.com"], counterpartiesClosed: true });
let d = await ig.decide({ actionType: "booking", amount: 41_000, currency: "USD", counterparty: "united.com",
                          idempotencyKey: "ua-1234-leg1", intentId: intent.id });
if (d.outcome === "hold") d = await ig.waitForApproval(d.id!);
await ig.execute(d, new CustomAdapter(a => ({ railRef: "ch_…", amount: a.amount as number })), { amount: 41_000 });
```

`cd sdk-ts && npm install && npm test` (unit, mocked fetch) · `IG_API_KEY=… npm run e2e` (live server).

The example policy holds actions between 22:00 and 07:00 Los Angeles time. If you run the
manual script at night, either expect `out_of_hours` holds or start the service with
`IG_FAKE_NOW=2026-12-03T18:00:00Z` (10:00 LA).

## SDK in six lines

```python
from intentguard_sdk import IntentGuard, CustomAdapter, SpendDenied
from intentguard_sdk.adapters import RailResult

ig = IntentGuard(api_key="ig_live_...", agent_id="travel-bot", base_url="http://localhost:8080")
intent = ig.register_intent("Book SFO->NYC for Dec 12-14", 90_000, "USD", ["united.com", "marriott.com"], counterparties_closed=True)
d = ig.decide("booking", 41_000, "USD", "united.com", "ua-1234-leg1", intent_id=intent.id, metadata={"dates": ["2026-12-12", "2026-12-14"]})
if d.outcome == "hold":
    d = ig.wait_for_approval(d.id, timeout=900)
adapter = CustomAdapter(lambda action, decision: RailResult(rail_ref=my_card.pay(action["amount"]), amount=action["amount"]))
ig.execute(d, adapter, {"amount": 41_000, "merchant": "united.com"})   # raises SpendDenied on deny; reports the capture
```

Degraded mode (FR-22) is off unless the policy's `defaults.fallback.mode` is `local_ceiling`
or you pass `fallback={...}` to the client; then an outage yields local, journaled decisions
under the ceiling, and `ig.sync()` uploads them when the service is back.

## Manual test script, Phase 1 steps (PRD section 8)

Exact requests. `U=http://localhost:8080`; the admin key comes back from step 1.

**Step 1 — tenant and policy version 1**
```bash
curl -s -X POST $U/v1/tenants -H "x-bootstrap-token: dev-bootstrap-token" \
  -H "content-type: application/json" -d '{"tenant_id":"acme","name":"Acme"}'
# -> {"tenant_id":"acme","api_key":"ig_admin_...","signing_key_id":"acme-key-1","public_key":"..."}
export A="authorization: Bearer ig_admin_..."
python3 -c 'import json; print(json.dumps({"source": open("policies/example.yaml").read()}))' > /tmp/policy.json
curl -s -X PUT $U/v1/policies -H "$A" -H "content-type: application/json" -d @/tmp/policy.json
curl -s -X POST $U/v1/policies/1/publish -H "$A"
curl -s $U/v1/policies -H "$A"
# -> {"policies":[{"version":1,"hash":"sha256:ed34c1…","status":"published","signature":"ed25519:…", …}]}
```

**Step 2 — intent bounding**
```bash
curl -s -X POST $U/v1/intents -H "$A" -H "content-type: application/json" -d '{
  "agent_id":"travel-bot","purpose":"Book SFO->NYC for Dec 12-14","expected_total":90000,"currency":"USD",
  "expected_counterparties":["united.com","marriott.com"],"counterparties_closed":true}'
# -> 201 {"intent_id":"int_…", …}
curl -s -X POST $U/v1/intents -H "$A" -H "content-type: application/json" \
  -d '{"agent_id":"travel-bot","purpose":"too big","expected_total":500000}'
# -> 422 {"error":{"code":"intent_over_ceiling","message":"expected_total 500000 exceeds max_intent_total 200000"}}
```

**Step 3 — first booking (allow)**
```bash
curl -s -X POST $U/v1/decisions -H "$A" -H "content-type: application/json" -d '{
  "agent_id":"travel-bot","intent_id":"int_…","action_type":"booking","amount":41000,"currency":"USD",
  "counterparty":"united.com","rail":"custom","idempotency_key":"ua-1234-leg1",
  "metadata":{"dates":["2026-12-12","2026-12-14"]}}'
# -> {"decision_id":"dec_…","outcome":"allow","state":"pending","reasons":[],"receipt_id":"rcpt_…",
#     "ledger":{"daily_remaining":159000,"weekly_remaining":559000,"per_intent_remaining":58000}, …}
curl -s $U/v1/ledger/travel-bot -H "$A"      # daily.pending == 41000
```

**Step 4 — capture**
```bash
curl -s -X POST $U/v1/decisions/dec_…/report -H "$A" -H "content-type: application/json" \
  -d '{"status":"captured","amount":41000,"rail_ref":"ch_3abc"}'
# -> {"state":"captured","flags":[],"settlement_receipt_id":"rcpt_…", …}; ledger daily.captured == 41000
```

**Step 7 — budget deny** (after steps 5–6, or after capturing a second 41,000 booking)
```bash
curl -s -X POST $U/v1/decisions -H "$A" -H "content-type: application/json" -d '{
  "agent_id":"travel-bot","intent_id":"int_…","action_type":"booking","amount":30000,"currency":"USD",
  "counterparty":"united.com","rail":"custom","idempotency_key":"ua-1234-leg3"}'
# -> {"outcome":"deny","reasons":[{"rule":"budget_exceeded",
#     "message":"per_intent budget: 82000 used of 99000, 17000 remaining, action is 30000",
#     "matched":{"window":"per_intent","remaining":17000}}], …}
```
(Phase 1 has no Slack, so to get to 82,000 used, approve the step-5 hold through the API:
create an approver key with `POST /v1/keys {"scopes":["approve","read"],"approver_id":"amudhan@acme.com"}`
and call `POST /v1/approvals/apr_…/resolve {"resolution":"approve"}` with it, then report the capture.)

**Step 10 — concurrency**
```bash
seq 0 19 | xargs -P 20 -I{} curl -s -w '\n' -X POST $U/v1/decisions -H "$A" -H "content-type: application/json" \
  -d '{"agent_id":"load-test-bot","action_type":"payment","amount":10000,"currency":"USD",
       "counterparty":"loadtest","rail":"custom","idempotency_key":"par-{}"}' \
  | python3 -c "import sys,json; o=[json.loads(l)['outcome'] for l in sys.stdin if l.strip()]; print({k:o.count(k) for k in ('allow','deny')})"
# -> {'allow': 10, 'deny': 10};  GET /v1/ledger/load-test-bot -> daily.pending == 100000
```

**Step 11 — fail closed**
```bash
docker compose stop db
curl -s -X POST $U/v1/decisions -H "$A" -H "content-type: application/json" -d '{…same shape…,"idempotency_key":"outage-1"}'
# -> {"decision_id":null,"outcome":"deny","reasons":[{"rule":"fail_closed","message":"OperationalError: …"}],
#     "receipt_id":null,"journal_id":"jrnl_…"}
docker compose start db
curl -s -X POST $U/v1/workers/run -H "$A"        # -> {"journal_backfilled":1, …}  (the loop also does this every IG_WORKER_INTERVAL)
curl -s "$U/v1/receipts/export" -H "$A" | python3 -c "import sys,json; print(json.load(sys.stdin)['receipts'][-1]['kind'])"   # fail_closed
curl -s $U/v1/ledger/travel-bot -H "$A"           # nothing reserved by the outage
# resubmit outage-1: it re-evaluates (idempotent_replay false)
```

**Step 12 — export and verify**
```bash
curl -s -X POST $U/v1/receipts/heads/publish -H "$A"       # signed head {tenant, seq, hash, published_at}
curl -s "$U/v1/receipts/export" -H "$A" > export.json
intentguard verify export.json                             # VERIFY PASS
python3 - <<'PY'
import json; e=json.load(open('export.json'))
next(r for r in e['receipts'] if r['kind']=='decision')['action']['amount'] += 1
json.dump(e, open('tampered.json','w'))
PY
intentguard verify tampered.json                           # ERROR: … hash mismatch / VERIFY FAIL
```

**Step 13 — dry-run**
```bash
curl -s -X PUT $U/v1/agents/travel-bot -H "$A" -H "content-type: application/json" -d '{"dry_run":true}'
# repeat step 7 -> {"outcome":"deny","enforced":false, …}  (recorded, receipt written, nothing blocked)
curl -s -X PUT $U/v1/agents/travel-bot -H "$A" -H "content-type: application/json" -d '{"dry_run":false}'
```

**Steps 5–6, 8–9, 14–15 (Phases 2 and 3)** — the Slack channel is the gate: configure it as
above and the step-5 hold arrives with buttons; approving it flips the decision within the
Slack round trip. Step 9 needs `risk_scorer.enabled: true` in policy version 2 and a scorer
backend (`IG_SCORER_API_KEY`), after which the `unitedd.com` booking carries a `risk` rationale
in its receipt. Steps 14 and 15 are `POST /v1/workers/run` after `pending_timeout_minutes`
and `POST /v1/agents/travel-bot/freeze`. The eval suite exercises all of them with a fake
Slack and a scenario-driven scorer stub.

## API summary

| Method and path | Scope | Purpose |
| --- | --- | --- |
| `POST /v1/tenants` | bootstrap token | Create a tenant: signing key pair + admin API key |
| `POST /v1/keys`, `DELETE /v1/keys/{id}` | admin | Scoped keys (`decide`, `report`, `read`, `approve`, `admin`); rotation |
| `PUT /v1/policies`, `POST /v1/policies/{v}/publish`, `GET /v1/policies`, `GET /v1/policies/active` | admin / read | Draft, sign-and-publish, list |
| `POST /v1/intents` | decide | Bounded intent (422 `intent_over_ceiling`) |
| `POST /v1/decisions`, `GET /v1/decisions/{id}` | decide / read | Decide (sync, fail-closed), current state |
| `POST /v1/decisions/{id}/report` | report | captured / settled / failed / refunded |
| `GET /v1/approvals?status=open`, `POST /v1/approvals/{id}/resolve` | read / approve | Open holds; approve, deny, approve with new limit |
| `POST /v1/agents/{id}/freeze`, `DELETE …/freeze`, `POST /v1/tenant/freeze` | admin | Kill switch (exception receipts) |
| `PUT /v1/agents/{id}` | admin | `{"dry_run": true|false}` |
| `GET /v1/receipts/{id}`, `GET /v1/receipts/export?format=json|csv&…`, `GET /v1/receipts/heads`, `POST /v1/receipts/heads/publish`, `GET /v1/receipts/statement` | read / admin | Receipts, export with head and public keys, chain heads, monthly statement |
| `GET /v1/ledger/{agent_id}` | read | Captured, pending, held per window |
| `POST /v1/webhooks` | admin | `decision.created`, `approval.resolved`, `policy.published`, `chain_head.published`, `budget.threshold` |
| `POST /v1/sync` | decide | Upload a degraded-mode journal |
| `PUT /v1/tenant/stripe` | admin | Stripe webhook signing secrets and the default agent for untagged cards (v2.1) |
| `POST /stripe/{tenant_id}/issuing` | `Stripe-Signature` | Stripe Issuing real-time authorization and follow-up events (v2.1) |
| `GET /v1/receipts/export?format=safr` | read | The receipt chain as SAFR audit-log entries (v2.1) |
| `GET /safr` | — | The SAFR mapping page (v2.1) |
| `POST /v1/workers/run?heads=true` | admin | Run every worker once (the loop runs them on a schedule) |
| `PUT /v1/tenant/slack` | admin | Bot token and channel for the Slack inbox |
| `POST /slack/interactions` | Slack signature | Button presses and modal submissions from Slack |
| `GET /v1/alerts` | read | Fired alerts |
| `GET /v1/stats/summary`, `/v1/stats/spend`, `/v1/stats/outcomes`, `/v1/stats/counterparties`, `/v1/stats/holds`, `GET /v1/receipts/search?q=` | read | Dashboard data |
| `GET /dashboard` | none (the page asks for a key) | Dashboard v0 |
| `GET /inbox` | none (the page asks for a key) | v2 web inbox with passkey approvals |
| `POST /v1/passkeys/register/options`, `POST /v1/passkeys/register/verify`, `GET /v1/passkeys`, `DELETE /v1/passkeys/{id}` | approve / read / admin | Passkey registration and management |
| `POST /v1/approvals/{id}/passkey/challenge` | approve | Challenge bound to a resolution; the assertion goes to `/resolve` as `passkey` |
| `GET /v1/policies/{v}/diff?against=` | read | Policy diff |
