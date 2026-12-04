# IntentGuard and MAS SAFR v1.1

[Safeguards for Agentic Finance at Runtime (SAFR)](https://www.mas.gov.sg/publications/monographs-or-information-paper/2026/safeguards-for-agentic-finance-at-runtime) is the reference model the Monetary Authority of Singapore published with industry participants (1.1, 2026-10-09) for a governance checkpoint between an AI agent's decision and its execution. It names four runtime components — Agent Identity, Controls Repository, Disposition Engine, Audit Log — one record that passes through them, the Governance Envelope, and four dispositions: Deny, Escalate, Auto-Execute, Observe.

IntentGuard was designed before SAFR 1.1 was published and maps onto it closely because both start from the same premise: the control has to sit at the point of action, be deterministic where it can be, and leave a record that a third party can check without trusting the agent or the operator. This page is that map, line by line, with the honest gaps.

IntentGuard is not affiliated with MAS. SAFR is an industry reference model, not a certification; nothing here is a compliance claim.

## Dispositions

| SAFR disposition | IntentGuard | How it is recorded |
|---|---|---|
| Deny | `outcome: deny` (and every fail-closed decision) | decision receipt with ordered `reasons[]`; `fail_closed` receipt |
| Escalate | `outcome: hold` | decision receipt + approval; resolution receipts as reviewers act; timeout → `expire_to` |
| Auto-Execute | `outcome: allow` | decision receipt with `reserved` and `ledger_remaining`; settlement receipts on report |
| Observe | any outcome with the agent in dry-run (`enforced: false`) | decision receipt records the outcome the chain would have enforced |

## Component map

| SAFR component | Requirement (SAFR's words) | IntentGuard | Where | Status |
|---|---|---|---|---|
| Agent Identity | Identify the agent before any other evaluation proceeds; a failed check is rejected at this stage. | Every call is authenticated by a tenant API key, and the action names an agent the published policy must know. Freeze and unknown-agent checks run first in the rule chain. *The key identifies the integrator, not the individual agent. Per-agent keys are on the v3 list.* | POST /v1/decisions: 401 without a key; an agent not in the policy is denied with reason fail_closed; rule order in intentguard/engine/rules.py | covered |
| Agent Identity | Confirm the agent is authorised to invoke the relevant capability, and which controls apply to it. | Per-agent policy block: permitted action types, limits, budgets, counterparties, velocity, review tiers. | policies/*.yaml → agents.<id>; deny reason action_type_forbidden | covered |
| Agent Identity | Identity is not a mechanism for trusting the agent's reasoning or output. | The scorer is advisory only; a deterministic rule chain makes every decision and the model cannot allow anything the rules deny. | DECISIONS.md (scorer advisory); intentguard/scorer.py | covered |
| Controls Repository | Controls drawn from organisational policies, regulatory requirements, product rules and user-provided mandates. | Versioned, signed policy (organisational rules) plus intents (user-provided mandates: purpose, expected total, counterparties, deadline). | PUT /v1/policies, POST /v1/policies/{v}/publish, POST /v1/intents | covered |
| Controls Repository | Mandates are discrete, bounded, machine-readable; an agent cannot extend a mandate's scope through its own reasoning. | An intent is a signed-off envelope with a hard total (plus tolerance), a closed counterparty list and a deadline; actions outside it are denied or held, and the agent cannot edit it. | deny reasons intent_required / intent_not_found / intent_closed / intent_expired; hold or deny on intent.amount and intent.counterparty | covered |
| Controls Repository | Table 1 control categories: Authorisation, Exposure Limits, Rate Limits, Evidence Quality. | Authorisation → action types, counterparty modes, review tiers, approver coverage. Exposure → per-transaction, daily/weekly/monthly, per-intent, per-counterparty and tenant budgets with reservations. Rate → velocity per minute/hour/day and new-counterparty rate. Evidence quality → intent consistency and semantic duplicate rules, advisory scorer. *Evidence-quality controls are deterministic text/shape checks plus an advisory score; there is no model-based evidence assessment in the decision path by design.* | policies/example.yaml; GET /v1/ledger/{agent} | covered |
| Controls Repository | Changes to controls are governed. | Policy versions are immutable, hashed, signed at publish and named in every receipt; the diff endpoint flags loosening changes before publish. | GET /v1/policies/{v}/diff (loosened[]); receipt policy_version / policy_hash | covered |
| Disposition Engine | Deny: violates a hard constraint or exceeds risk thresholds; rejected before execution with a specific reason recorded. | outcome `deny` with the ordered list of rules that fired and what they matched. | receipt.outcome = deny, receipt.reasons[] | covered |
| Disposition Engine | Escalate: within scope but above the threshold for autonomous execution; held pending human review. | outcome `hold` with an approval record (tier, approvals required, eligible approvers, expiry). | receipt.outcome = hold, receipt.approval_id; GET /v1/approvals | covered |
| Disposition Engine | Auto-Execute: within scope, below hard constraints and within risk thresholds; proceeds without human intervention. | outcome `allow` with the amount reserved against the budgets it consumes. | receipt.outcome = allow, receipt.reserved, receipt.ledger_remaining | covered |
| Disposition Engine | Observe: permitted to proceed but flagged for monitoring, with a structured observation logged for review. | Dry-run per agent: the full chain runs and records the outcome it would have enforced; the action proceeds. Holds in dry-run that get captured are flagged `captured_while_held_dry_run`. | PUT /v1/agents/{id} {dry_run}; receipt.enforced = false | covered |
| Disposition Engine | Prior authorisation should not carry forward between steps of a multi-step workflow. | Every action is its own decision even inside an intent; nothing is pre-approved by a previous allow. *One deliberate, bounded exception: the Stripe webhook attaches a retried card authorization to a hold a human approved in the last 30 minutes for the same agent, merchant and amount, once. It is recorded as `matched_approved_hold`.* | POST /v1/decisions is per action | covered |
| Disposition Engine | Deterministic generic controls; probabilistic controls where needed. | Rules are deterministic and ordered; the scorer is probabilistic, time-boxed, redacted and can only add holds. | intentguard/engine/rules.py; policy `risk_scorer.hold_at` | covered |
| Audit Log | Record the envelope as submitted, the mandate checked, the outcome, the specific rules applied, the basis and the time elapsed at each stage. | The decision receipt holds the action as submitted, intent and policy version/hash, outcome, ordered reasons with matched values, risk, reservation, ledger state and per-stage timing (snapshot, evaluate, scorer, total). | GET /v1/receipts/{id}; GET /v1/receipts/export?format=safr | covered |
| Audit Log | Tamper-evident, append-only; entries cannot be modified by the agent or any downstream system without detection. | Receipts are canonical JSON (RFC 8785), SHA-256 hash-chained per tenant and ed25519-signed; chain heads are published to webhooks so a truncated chain is detectable. | receipt.hash / prev_hash / signature / signing_key_id; GET /v1/receipts/heads | covered |
| Audit Log | The log is the authoritative record, independent of any party with an interest; the envelope should not be treated as self-verifying. | The export carries the tenant's public keys and verifies offline with no network and no IntentGuard account; rail references (Stripe authorization ids, settlement refs) tie entries to independent system records. | intentguard verify export.json; entries[].governance_envelope.action_trace.external_references | covered |
| Audit Log | Data minimisation, access controls and retention. | Receipts carry minor-unit amounts and counterparty ids, not card numbers or payloads; scorer inputs are redacted; read scope is separate from decide and admin; per-tenant retention setting. *Retention is a setting, not yet an enforced purge job.* | API key scopes; tenant.retention_days | partial |
| Audit Log | Decisions made while the governance system is degraded are still recorded. | If the store is unreachable the answer is deny, written to a local journal and backfilled as a `fail_closed` receipt; sync of degraded-mode decisions. | receipt.kind = fail_closed; POST /v1/sync | covered |
| Human Reviewer Escalation | Escalations include a timeout window; on no decision the action defaults to block or escalates to a senior reviewer. | `hold_timeout_minutes` with `expire_to: deny` (default) or allow-under-a-ceiling; expiry writes a resolution receipt. *Escalation to a senior reviewer on timeout is not automatic; two-approver tiers cover large amounts instead.* | policy defaults; worker `expire_holds` | covered |
| Human Reviewer Escalation | Reviewers have clear authority to approve, modify or decline; their decisions carry institutional weight. | Approver roster with per-approver limits and ownership exclusions; approve / approve-with-new-limit / deny; passkey-signed resolutions bind the approver's device to the exact decision. | policy.approvers; POST /v1/approvals/{id}/resolve; /inbox | covered |
| Human Reviewer Escalation | Do not generate more reviews than the institution can process. | Hold rate and open-hold alerts; dry-run to tune thresholds before enforcing; eval harness reports over-blocks. | GET /v1/alerts; evals/harness.py (overblock count) | covered |
| Integration | Native integration (checkpoint inside the agent runtime). | Python and TypeScript SDKs: decide → execute on the rail → report. | intentguard_sdk/, sdk-ts/ | covered |
| Integration | Gateway integration (checkpoint in front of the execution rail). | Stripe Issuing real-time authorization webhook: Stripe asks IntentGuard before every card authorization; captures and reversals feed back as settlements. *Other rails (bank transfers, crypto) are SDK-native only in this release.* | POST /stripe/{tenant}/issuing; PUT /v1/tenant/stripe | covered |

## The SAFR-shaped export

`GET /v1/receipts/export?format=safr` returns the receipt chain as SAFR audit-log entries. Each entry carries:

- `governance_envelope.action` — the action type, scope (intent) and parameters as submitted
- `governance_envelope.action_trace` — checks performed (the rules, in order), evidence relied on (risk), the receipt ids of every record about this action, and external references (rail ids)
- `governance_envelope.context_metadata` — agent identity, the applicable mandate (policy version and hash, intent), system state (ledger remaining, reservation) and the operative constraints
- `mandate_checked`, `rules_applied`, `basis` — the mandate, the specific rules and a one-line basis for the outcome
- `disposition` and `disposition_final` — the disposition at decision time and after human review or timeout
- `time_elapsed` — milliseconds per stage (snapshot, evaluate, scorer, total) and seconds of human review
- `human_oversight` — tier, approvals required, timeout, and every resolution event with its channel and whether it was passkey-signed
- `execution` — captures, settlements, refunds and corrections reported against the decision
- `integrity` — hash, previous hash, signature and signing key of the underlying receipt

The export also carries the tenant's public keys, the latest published chain head and the raw receipts, so `intentguard verify export.json` checks it offline. The envelope is not self-verifying, and neither is this export: verification uses keys the tenant published earlier and chain heads that left the system at the time, and the rail references tie entries to records Stripe or the bank hold independently.

## Known gaps

- **Audit Log** — Data minimisation, access controls and retention. Retention is a setting, not yet an enforced purge job.

_Generated from `intentguard/safr.py` by `intentguard safr-doc`; edit the mapping there._
