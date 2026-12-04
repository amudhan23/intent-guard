"""v2.1: MAS SAFR (Safeguards for Agentic Finance at Runtime, v1.1, October 2026) mapping.

Two things live here:

* `MAPPING` — every SAFR component and requirement, the IntentGuard feature that meets it, where
  to see it, and an honest status (covered / partial / not covered). `GET /safr` renders it and
  `intentguard safr-doc` writes docs/SAFR.md from it, so the page, the doc and the code agree.
* `export_safr` — the receipt chain re-shaped as SAFR audit-log entries: one entry per governance
  decision with its Governance Envelope (action, action trace, context metadata), the mandate
  checked, the disposition (Deny / Escalate / Auto-Execute / Observe), the specific rules applied,
  the basis, the time elapsed at each stage, the human-oversight record and the integrity fields.

The export is a view over the same signed, hash-chained receipts the ordinary export returns, and
each entry carries them, so `intentguard verify` can check an export produced by this module too.
IntentGuard is not affiliated with MAS; SAFR is an industry reference model, not a certification.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db.models import ChainHead, Intent, PolicyVersion, Receipt, Tenant
from .receipts import iso, public_keys

SAFR = {
    "name": "Safeguards for Agentic Finance at Runtime (SAFR)",
    "version": "1.1", "published": "2026-10-09",
    "publisher": "Monetary Authority of Singapore with industry participants (BuildFin.ai)",
    "url": "https://www.mas.gov.sg/publications/monographs-or-information-paper/2026/safeguards-for-agentic-finance-at-runtime",
}

DISPOSITIONS = {"deny": "Deny", "hold": "Escalate", "allow": "Auto-Execute"}

# (component, requirement in SAFR's words, IntentGuard feature, where to see it, status, note)
MAPPING: list[dict[str, str]] = [
    # --- Agent Identity
    {"component": "Agent Identity", "requirement": "Identify the agent before any other evaluation proceeds; a failed check is rejected at this stage.",
     "feature": "Every call is authenticated by a tenant API key, and the action names an agent the published policy must know. Freeze and unknown-agent checks run first in the rule chain.",
     "where": "POST /v1/decisions: 401 without a key; an agent not in the policy is denied with reason fail_closed; rule order in intentguard/engine/rules.py", "status": "covered",
     "note": "The key identifies the integrator, not the individual agent. Per-agent keys are on the v3 list."},
    {"component": "Agent Identity", "requirement": "Confirm the agent is authorised to invoke the relevant capability, and which controls apply to it.",
     "feature": "Per-agent policy block: permitted action types, limits, budgets, counterparties, velocity, review tiers.",
     "where": "policies/*.yaml → agents.<id>; deny reason action_type_forbidden", "status": "covered", "note": ""},
    {"component": "Agent Identity", "requirement": "Identity is not a mechanism for trusting the agent's reasoning or output.",
     "feature": "The scorer is advisory only; a deterministic rule chain makes every decision and the model cannot allow anything the rules deny.",
     "where": "DECISIONS.md (scorer advisory); intentguard/scorer.py", "status": "covered", "note": ""},
    # --- Controls Repository
    {"component": "Controls Repository", "requirement": "Controls drawn from organisational policies, regulatory requirements, product rules and user-provided mandates.",
     "feature": "Versioned, signed policy (organisational rules) plus intents (user-provided mandates: purpose, expected total, counterparties, deadline).",
     "where": "PUT /v1/policies, POST /v1/policies/{v}/publish, POST /v1/intents", "status": "covered", "note": ""},
    {"component": "Controls Repository", "requirement": "Mandates are discrete, bounded, machine-readable; an agent cannot extend a mandate's scope through its own reasoning.",
     "feature": "An intent is a signed-off envelope with a hard total (plus tolerance), a closed counterparty list and a deadline; actions outside it are denied or held, and the agent cannot edit it.",
     "where": "deny reasons intent_required / intent_not_found / intent_closed / intent_expired; hold or deny on intent.amount and intent.counterparty", "status": "covered", "note": ""},
    {"component": "Controls Repository", "requirement": "Table 1 control categories: Authorisation, Exposure Limits, Rate Limits, Evidence Quality.",
     "feature": "Authorisation → action types, counterparty modes, review tiers, approver coverage. Exposure → per-transaction, daily/weekly/monthly, per-intent, per-counterparty and tenant budgets with reservations. Rate → velocity per minute/hour/day and new-counterparty rate. Evidence quality → intent consistency and semantic duplicate rules, advisory scorer.",
     "where": "policies/example.yaml; GET /v1/ledger/{agent}", "status": "covered",
     "note": "Evidence-quality controls are deterministic text/shape checks plus an advisory score; there is no model-based evidence assessment in the decision path by design."},
    {"component": "Controls Repository", "requirement": "Changes to controls are governed.",
     "feature": "Policy versions are immutable, hashed, signed at publish and named in every receipt; the diff endpoint flags loosening changes before publish.",
     "where": "GET /v1/policies/{v}/diff (loosened[]); receipt policy_version / policy_hash", "status": "covered", "note": ""},
    # --- Disposition Engine
    {"component": "Disposition Engine", "requirement": "Deny: violates a hard constraint or exceeds risk thresholds; rejected before execution with a specific reason recorded.",
     "feature": "outcome `deny` with the ordered list of rules that fired and what they matched.",
     "where": "receipt.outcome = deny, receipt.reasons[]", "status": "covered", "note": ""},
    {"component": "Disposition Engine", "requirement": "Escalate: within scope but above the threshold for autonomous execution; held pending human review.",
     "feature": "outcome `hold` with an approval record (tier, approvals required, eligible approvers, expiry).",
     "where": "receipt.outcome = hold, receipt.approval_id; GET /v1/approvals", "status": "covered", "note": ""},
    {"component": "Disposition Engine", "requirement": "Auto-Execute: within scope, below hard constraints and within risk thresholds; proceeds without human intervention.",
     "feature": "outcome `allow` with the amount reserved against the budgets it consumes.",
     "where": "receipt.outcome = allow, receipt.reserved, receipt.ledger_remaining", "status": "covered", "note": ""},
    {"component": "Disposition Engine", "requirement": "Observe: permitted to proceed but flagged for monitoring, with a structured observation logged for review.",
     "feature": "Dry-run per agent: the full chain runs and records the outcome it would have enforced; the action proceeds. Holds in dry-run that get captured are flagged `captured_while_held_dry_run`.",
     "where": "PUT /v1/agents/{id} {dry_run}; receipt.enforced = false", "status": "covered", "note": ""},
    {"component": "Disposition Engine", "requirement": "Prior authorisation should not carry forward between steps of a multi-step workflow.",
     "feature": "Every action is its own decision even inside an intent; nothing is pre-approved by a previous allow.",
     "where": "POST /v1/decisions is per action", "status": "covered",
     "note": "One deliberate, bounded exception: the Stripe webhook attaches a retried card authorization to a hold a human approved in the last 30 minutes for the same agent, merchant and amount, once. It is recorded as `matched_approved_hold`."},
    {"component": "Disposition Engine", "requirement": "Deterministic generic controls; probabilistic controls where needed.",
     "feature": "Rules are deterministic and ordered; the scorer is probabilistic, time-boxed, redacted and can only add holds.",
     "where": "intentguard/engine/rules.py; policy `risk_scorer.hold_at`", "status": "covered", "note": ""},
    # --- Audit Log
    {"component": "Audit Log", "requirement": "Record the envelope as submitted, the mandate checked, the outcome, the specific rules applied, the basis and the time elapsed at each stage.",
     "feature": "The decision receipt holds the action as submitted, intent and policy version/hash, outcome, ordered reasons with matched values, risk, reservation, ledger state and per-stage timing (snapshot, evaluate, scorer, total).",
     "where": "GET /v1/receipts/{id}; GET /v1/receipts/export?format=safr", "status": "covered", "note": ""},
    {"component": "Audit Log", "requirement": "Tamper-evident, append-only; entries cannot be modified by the agent or any downstream system without detection.",
     "feature": "Receipts are canonical JSON (RFC 8785), SHA-256 hash-chained per tenant and ed25519-signed; chain heads are published to webhooks so a truncated chain is detectable.",
     "where": "receipt.hash / prev_hash / signature / signing_key_id; GET /v1/receipts/heads", "status": "covered", "note": ""},
    {"component": "Audit Log", "requirement": "The log is the authoritative record, independent of any party with an interest; the envelope should not be treated as self-verifying.",
     "feature": "The export carries the tenant's public keys and verifies offline with no network and no IntentGuard account; rail references (Stripe authorization ids, settlement refs) tie entries to independent system records.",
     "where": "intentguard verify export.json; entries[].governance_envelope.action_trace.external_references", "status": "covered", "note": ""},
    {"component": "Audit Log", "requirement": "Data minimisation, access controls and retention.",
     "feature": "Receipts carry minor-unit amounts and counterparty ids, not card numbers or payloads; scorer inputs are redacted; read scope is separate from decide and admin; per-tenant retention setting.",
     "where": "API key scopes; tenant.retention_days", "status": "partial", "note": "Retention is a setting, not yet an enforced purge job."},
    {"component": "Audit Log", "requirement": "Decisions made while the governance system is degraded are still recorded.",
     "feature": "If the store is unreachable the answer is deny, written to a local journal and backfilled as a `fail_closed` receipt; sync of degraded-mode decisions.",
     "where": "receipt.kind = fail_closed; POST /v1/sync", "status": "covered", "note": ""},
    # --- Human oversight
    {"component": "Human Reviewer Escalation", "requirement": "Escalations include a timeout window; on no decision the action defaults to block or escalates to a senior reviewer.",
     "feature": "`hold_timeout_minutes` with `expire_to: deny` (default) or allow-under-a-ceiling; expiry writes a resolution receipt.",
     "where": "policy defaults; worker `expire_holds`", "status": "covered", "note": "Escalation to a senior reviewer on timeout is not automatic; two-approver tiers cover large amounts instead."},
    {"component": "Human Reviewer Escalation", "requirement": "Reviewers have clear authority to approve, modify or decline; their decisions carry institutional weight.",
     "feature": "Approver roster with per-approver limits and ownership exclusions; approve / approve-with-new-limit / deny; passkey-signed resolutions bind the approver's device to the exact decision.",
     "where": "policy.approvers; POST /v1/approvals/{id}/resolve; /inbox", "status": "covered", "note": ""},
    {"component": "Human Reviewer Escalation", "requirement": "Do not generate more reviews than the institution can process.",
     "feature": "Hold rate and open-hold alerts; dry-run to tune thresholds before enforcing; eval harness reports over-blocks.",
     "where": "GET /v1/alerts; evals/harness.py (overblock count)", "status": "covered", "note": ""},
    # --- Integration patterns
    {"component": "Integration", "requirement": "Native integration (checkpoint inside the agent runtime).",
     "feature": "Python and TypeScript SDKs: decide → execute on the rail → report.",
     "where": "intentguard_sdk/, sdk-ts/", "status": "covered", "note": ""},
    {"component": "Integration", "requirement": "Gateway integration (checkpoint in front of the execution rail).",
     "feature": "Stripe Issuing real-time authorization webhook: Stripe asks IntentGuard before every card authorization; captures and reversals feed back as settlements.",
     "where": "POST /stripe/{tenant}/issuing; PUT /v1/tenant/stripe", "status": "covered", "note": "Other rails (bank transfers, crypto) are SDK-native only in this release."},
]


def _entries_from_receipts(rows: list[Receipt], intents: dict[str, Intent]) -> tuple[list[dict], list[dict]]:
    by_decision: dict[str, dict] = {}
    entries: list[dict] = []
    control_events: list[dict] = []
    for r in rows:
        b = r.body
        if r.kind in ("decision", "fail_closed"):
            e = _entry(r, b, intents)
            entries.append(e)
            if r.decision_id:
                by_decision[r.decision_id] = e
        elif r.kind == "resolution":
            e = by_decision.get(r.decision_id or "")
            if e is not None:
                e["human_oversight"]["events"].append({
                    "receipt_id": r.id, "seq": r.seq, "at": iso(r.created_at), "approver_id": b.get("approver_id"), "channel": b.get("channel"),
                    "resolution": b.get("resolution"), "new_limit": b.get("new_limit"), "exception": b.get("exception"), "result": b.get("result"),
                    "passkey_signed": bool(b.get("passkey_signed")), "approvals_so_far": b.get("approvals_so_far"), "approvals_required": b.get("approvals_required"),
                })
                e["governance_envelope"]["action_trace"]["receipts"].append(r.id)
                if b.get("result") in ("approved", "expired_to_allow"):
                    e["disposition_final"] = "Auto-Execute" + (" (after review)" if b.get("result") == "approved" else " (timeout policy)")
                elif b.get("result") in ("denied", "expired"):
                    e["disposition_final"] = "Deny" + (" (after review)" if b.get("result") == "denied" else " (timeout)")
                if b.get("resolved_at") and e.get("recorded_at"):
                    try:
                        dt = datetime.fromisoformat(b["resolved_at"].replace("Z", "+00:00")) - datetime.fromisoformat(e["recorded_at"].replace("Z", "+00:00"))
                        e["time_elapsed"]["human_review_s"] = int(dt.total_seconds())
                    except ValueError:
                        pass
        elif r.kind in ("settlement", "correction"):
            e = by_decision.get(r.decision_id or "")
            if e is not None:
                e["execution"].append({"receipt_id": r.id, "seq": r.seq, "kind": r.kind, "status": b.get("status"), "amount": b.get("amount"),
                                       "rail_ref": b.get("rail_ref"), "flags": b.get("flags"), "reported_by": b.get("reported_by"), "at": b.get("reported_at")})
                e["governance_envelope"]["action_trace"]["receipts"].append(r.id)
                if b.get("rail_ref"):
                    e["governance_envelope"]["action_trace"]["external_references"].append({"rail_ref": b["rail_ref"], "status": b.get("status")})
        elif r.kind == "exception":
            control_events.append({"receipt_id": r.id, "seq": r.seq, "at": b.get("at") or iso(r.created_at), "exception": b.get("exception"),
                                   "target": b.get("target"), "by": b.get("by"), "integrity": _integrity(r, b)})
    return entries, control_events


def _integrity(r: Receipt, b: dict) -> dict:
    return {"receipt_id": r.id, "seq": r.seq, "hash": r.hash, "prev_hash": r.prev_hash, "signature": r.signature, "signing_key_id": r.signing_key_id,
            "canonicalization": "RFC 8785", "hash_alg": "sha256", "signature_alg": "ed25519"}


def _basis(b: dict, disposition: str) -> str:
    reasons = b.get("reasons") or []
    names = [x.get("rule") for x in reasons if x.get("rule")]
    if b.get("kind") == "fail_closed":
        return f"Governance store unreachable at decision time; denied by fail-closed policy ({b.get('error')})."
    if disposition == "Observe":
        would = DISPOSITIONS.get(b.get("outcome"), b.get("outcome"))
        return f"Agent in dry-run: action proceeded; the chain would have returned {would}" + (f" on {', '.join(names)}" if names else "") + "."
    if disposition == "Auto-Execute":
        return "Within the published policy and the bound intent; no rule required review." if not names else f"Allowed; advisory rules: {', '.join(names)}."
    if disposition == "Escalate":
        return f"Held for human review on {', '.join(names) or 'review tier'}; tier {b.get('tier')}, {b.get('approvals_required')} approval(s) required."
    return f"Denied on {', '.join(names) or 'policy'}."


def _entry(r: Receipt, b: dict, intents: dict[str, Intent]) -> dict:
    action = b.get("action") or {}
    enforced = b.get("enforced", True)
    if r.kind == "fail_closed":
        disposition = "Deny"
    elif not enforced:
        disposition = "Observe"
    else:
        disposition = DISPOSITIONS.get(b.get("outcome"), "Deny")
    intent = intents.get(action.get("intent_id") or "")
    mandate: dict[str, Any] = {"policy_version": b.get("policy_version"), "policy_hash": b.get("policy_hash"), "intent_id": action.get("intent_id")}
    if intent is not None:
        mandate["intent"] = {"purpose": intent.purpose, "expected_total": intent.expected_total, "currency": intent.currency,
                             "expected_counterparties": intent.expected_counterparties, "counterparties_closed": intent.counterparties_closed,
                             "deadline": iso(intent.deadline), "requester": intent.requester, "status": intent.status}
    reasons = b.get("reasons") or []
    stripe = ((action.get("metadata") or {}).get("stripe") if isinstance(action.get("metadata"), dict) else None) or {}
    ext = [{"rail_ref": stripe["authorization"], "status": "authorization_request"}] if stripe.get("authorization") else []
    return {
        "entry_id": r.id, "seq": r.seq, "recorded_at": b.get("decided_at") or iso(r.created_at),
        "disposition": disposition, "disposition_final": disposition,
        "intentguard": {"outcome": b.get("outcome"), "enforced": enforced, "degraded": bool(b.get("degraded")), "kind": r.kind, "decision_id": r.decision_id},
        "governance_envelope": {
            "action": {"type": action.get("type"), "amount": action.get("amount"), "currency": action.get("currency"),
                       "counterparty": action.get("counterparty"), "rail": action.get("rail"), "idempotency_key": action.get("idempotency_key"),
                       "scope": {"intent_id": action.get("intent_id")}},
            "action_trace": {"checks_performed": [x.get("rule") for x in reasons if x.get("rule")], "evidence_relied_on": {"risk": b.get("risk")},
                             "receipts": [r.id], "external_references": ext},
            "context_metadata": {"agent_identity": {"agent_id": action.get("agent_id"), "tenant": r.tenant_id},
                                 "applicable_mandate": mandate,
                                 "system_state": {"ledger_remaining": b.get("ledger_remaining"), "reserved": b.get("reserved")},
                                 "operative_policy_constraints": reasons},
        },
        "mandate_checked": mandate,
        "rules_applied": reasons,
        "basis": _basis({**b, "kind": r.kind}, disposition),
        "time_elapsed": {"stages_ms": b.get("timing_ms")},
        "human_oversight": {"required": disposition == "Escalate", "tier": b.get("tier"), "approvals_required": b.get("approvals_required"),
                            "approval_id": b.get("approval_id"), "timeout_at": b.get("approval_expires_at"), "events": []},
        "execution": [],
        "integrity": _integrity(r, b),
    }


def export_safr(s: Session, tenant_id: str, now: datetime, since: Optional[datetime] = None, until: Optional[datetime] = None,
                agent_id: Optional[str] = None, intent_id: Optional[str] = None, counterparty: Optional[str] = None) -> dict:
    tenant = s.get(Tenant, tenant_id)
    q = select(Receipt).where(Receipt.tenant_id == tenant_id)
    filtered = False
    for cond in ((Receipt.created_at >= since) if since else None, (Receipt.created_at < until) if until else None,
                 (Receipt.agent_id == agent_id) if agent_id else None, (Receipt.intent_id == intent_id) if intent_id else None,
                 (Receipt.counterparty == counterparty) if counterparty else None):
        if cond is not None:
            q = q.where(cond)
            filtered = True
    rows = s.execute(q.order_by(Receipt.seq)).scalars().all()
    head = s.execute(select(ChainHead).where(ChainHead.tenant_id == tenant_id).order_by(ChainHead.seq.desc())).scalars().first()
    intent_ids = {(r.body.get("action") or {}).get("intent_id") for r in rows if r.kind == "decision"} - {None}
    intents = {i.id: i for i in s.execute(select(Intent).where(Intent.id.in_(intent_ids))).scalars().all()} if intent_ids else {}
    entries, control_events = _entries_from_receipts(rows, intents)
    policies = s.execute(select(PolicyVersion).where(PolicyVersion.tenant_id == tenant_id, PolicyVersion.status == "published")
                         .order_by(PolicyVersion.version)).scalars().all()
    from .passkeys import list_keys
    complete = (not filtered) and head is not None and bool(rows) and rows[-1].seq == head.seq
    return {
        "format": "intentguard-safr-export/1", "framework": SAFR, "tenant": tenant_id, "exported_at": iso(now),
        "complete": bool(complete), "filtered": filtered,
        "components": {
            "agent_identity": "tenant API key + agent id known to the published policy",
            "controls_repository": {"policy_versions": [{"version": p.version, "hash": p.hash, "published_by": p.published_by, "published_at": iso(p.published_at),
                                                          "signature": p.signature, "signing_key_id": p.signing_key_id} for p in policies],
                                    "mandates": "intents (see entries[].mandate_checked.intent)"},
            "disposition_engine": {"mapping": {"deny": "Deny", "hold": "Escalate", "allow": "Auto-Execute", "dry_run": "Observe", "fail_closed": "Deny"}},
            "audit_log": {"integrity": "RFC 8785 canonical JSON, sha256 hash chain per tenant, ed25519 signatures, published chain heads",
                          "verify": "intentguard verify <this file>  (offline; also accepts the plain export)"},
        },
        # the same four keys the plain export carries, in the same places, so `intentguard verify` reads both
        "public_keys": public_keys(tenant), "head": head.body if head else None, "approver_keys": list_keys(s, tenant_id),
        "counts": {"entries": len(entries), **{d: sum(1 for e in entries if e["disposition"] == d) for d in ("Deny", "Escalate", "Auto-Execute", "Observe")}},
        "entries": entries,
        "control_events": control_events,
        "receipts": [r.body for r in rows],
    }


# ----------------------------------------------------------------------------- docs and page

def mapping_markdown() -> str:
    lines = [
        "# IntentGuard and MAS SAFR v1.1",
        "",
        f"[{SAFR['name']}]({SAFR['url']}) is the reference model the Monetary Authority of Singapore published with industry "
        f"participants ({SAFR['version']}, {SAFR['published']}) for a governance checkpoint between an AI agent's decision and its execution. "
        "It names four runtime components — Agent Identity, Controls Repository, Disposition Engine, Audit Log — one record that passes "
        "through them, the Governance Envelope, and four dispositions: Deny, Escalate, Auto-Execute, Observe.",
        "",
        "IntentGuard was designed before SAFR 1.1 was published and maps onto it closely because both start from the same premise: "
        "the control has to sit at the point of action, be deterministic where it can be, and leave a record that a third party can check "
        "without trusting the agent or the operator. This page is that map, line by line, with the honest gaps.",
        "",
        "IntentGuard is not affiliated with MAS. SAFR is an industry reference model, not a certification; nothing here is a compliance claim.",
        "",
        "## Dispositions",
        "",
        "| SAFR disposition | IntentGuard | How it is recorded |",
        "|---|---|---|",
        "| Deny | `outcome: deny` (and every fail-closed decision) | decision receipt with ordered `reasons[]`; `fail_closed` receipt |",
        "| Escalate | `outcome: hold` | decision receipt + approval; resolution receipts as reviewers act; timeout → `expire_to` |",
        "| Auto-Execute | `outcome: allow` | decision receipt with `reserved` and `ledger_remaining`; settlement receipts on report |",
        "| Observe | any outcome with the agent in dry-run (`enforced: false`) | decision receipt records the outcome the chain would have enforced |",
        "",
        "## Component map",
        "",
        "| SAFR component | Requirement (SAFR's words) | IntentGuard | Where | Status |",
        "|---|---|---|---|---|",
    ]
    for m in MAPPING:
        note = f" *{m['note']}*" if m["note"] else ""
        lines.append(f"| {m['component']} | {m['requirement']} | {m['feature']}{note} | {m['where']} | {m['status']} |")
    lines += [
        "",
        "## The SAFR-shaped export",
        "",
        "`GET /v1/receipts/export?format=safr` returns the receipt chain as SAFR audit-log entries. Each entry carries:",
        "",
        "- `governance_envelope.action` — the action type, scope (intent) and parameters as submitted",
        "- `governance_envelope.action_trace` — checks performed (the rules, in order), evidence relied on (risk), the receipt ids of every record about this action, and external references (rail ids)",
        "- `governance_envelope.context_metadata` — agent identity, the applicable mandate (policy version and hash, intent), system state (ledger remaining, reservation) and the operative constraints",
        "- `mandate_checked`, `rules_applied`, `basis` — the mandate, the specific rules and a one-line basis for the outcome",
        "- `disposition` and `disposition_final` — the disposition at decision time and after human review or timeout",
        "- `time_elapsed` — milliseconds per stage (snapshot, evaluate, scorer, total) and seconds of human review",
        "- `human_oversight` — tier, approvals required, timeout, and every resolution event with its channel and whether it was passkey-signed",
        "- `execution` — captures, settlements, refunds and corrections reported against the decision",
        "- `integrity` — hash, previous hash, signature and signing key of the underlying receipt",
        "",
        "The export also carries the tenant's public keys, the latest published chain head and the raw receipts, so "
        "`intentguard verify export.json` checks it offline. The envelope is not self-verifying, and neither is this export: "
        "verification uses keys the tenant published earlier and chain heads that left the system at the time, and the rail "
        "references tie entries to records Stripe or the bank hold independently.",
        "",
        "## Known gaps",
        "",
    ]
    for m in MAPPING:
        if m["status"] != "covered":
            lines.append(f"- **{m['component']}** — {m['requirement']} {m['note']}")
    lines += ["", "_Generated from `intentguard/safr.py` by `intentguard safr-doc`; edit the mapping there._", ""]
    return "\n".join(lines)


def mapping_html() -> str:
    import html as H
    rows = "\n".join(
        f"<tr class='{m['status']}'><td>{H.escape(m['component'])}</td><td>{H.escape(m['requirement'])}</td>"
        f"<td>{H.escape(m['feature'])}{('<div class=note>' + H.escape(m['note']) + '</div>') if m['note'] else ''}</td>"
        f"<td><code>{H.escape(m['where'])}</code></td><td><span class='pill {m['status']}'>{m['status']}</span></td></tr>"
        for m in MAPPING)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>IntentGuard · SAFR mapping</title>
<style>
  :root {{ --ink:#1b1f24; --muted:#5f6b7a; --line:#e3e7ec; --bg:#f7f8fa; --card:#fff; --ok:#2f7d5b; --warn:#c98a1b; --bad:#b23a3a; --accent:#2b5fd9; }}
  @media (prefers-color-scheme: dark) {{ :root {{ --ink:#e8ebef; --muted:#9aa5b1; --line:#2a3139; --bg:#0f1317; --card:#171c22; }} }}
  * {{ box-sizing:border-box }} body {{ margin:0; font:14px/1.5 -apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; color:var(--ink); background:var(--bg) }}
  header {{ padding:14px 24px; border-bottom:1px solid var(--line); background:var(--card); display:flex; gap:16px; align-items:center }}
  header h1 {{ font-size:16px; margin:0 }} header a {{ color:var(--accent); text-decoration:none }} .spacer {{ flex:1 }}
  main {{ max-width:1200px; margin:0 auto; padding:24px }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:18px 20px; margin-bottom:18px }}
  h2 {{ font-size:13px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); margin:0 0 10px }}
  table {{ width:100%; border-collapse:collapse; table-layout:fixed }} th,td {{ text-align:left; vertical-align:top; padding:8px; border-bottom:1px solid var(--line); overflow-wrap:anywhere }}
  col.c1 {{ width:11% }} col.c2 {{ width:24% }} col.c3 {{ width:33% }} col.c4 {{ width:24% }} col.c5 {{ width:8% }}
  th {{ color:var(--muted); font-weight:500; font-size:12px }} code {{ font-size:12px }}
  .note {{ color:var(--muted); font-size:12px; margin-top:4px }}
  .pill {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:12px; color:#fff }}
  .pill.covered {{ background:var(--ok) }} .pill.partial {{ background:var(--warn) }} .pill.not_covered {{ background:var(--bad) }}
  .disp {{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px }} .disp div {{ border:1px solid var(--line); border-radius:8px; padding:12px }}
  .disp b {{ display:block; margin-bottom:4px }} p.small {{ color:var(--muted); font-size:12px }}
  @media (max-width:900px) {{ .disp {{ grid-template-columns:1fr 1fr }} }}
</style></head><body>
<header><h1>IntentGuard · MAS SAFR v1.1 mapping</h1><span class="spacer"></span><a href="/dashboard">dashboard</a>&nbsp;·&nbsp;<a href="/inbox">inbox</a>&nbsp;·&nbsp;<a href="{SAFR['url']}" target="_blank" rel="noopener">the white paper</a></header>
<main>
<div class="card"><h2>What SAFR is</h2>
<p>{H.escape(SAFR['name'])} ({SAFR['version']}, {SAFR['published']}) is the reference model MAS published with industry participants for a governance checkpoint between an AI agent's decision and its execution: four runtime components, one Governance Envelope, four dispositions. IntentGuard maps onto it line by line below. IntentGuard is not affiliated with MAS; SAFR is a reference model, not a certification.</p>
<p>The SAFR-shaped audit export is <code>GET /v1/receipts/export?format=safr</code> (read scope). It verifies offline with <code>intentguard verify</code>.</p></div>
<div class="card"><h2>Dispositions</h2><div class="disp">
<div><b>Deny</b><code>outcome: deny</code> and every fail-closed decision. Specific reasons recorded in order.</div>
<div><b>Escalate</b><code>outcome: hold</code>. Approval with tier, approvers, timeout; resolution receipts as reviewers act.</div>
<div><b>Auto-Execute</b><code>outcome: allow</code>. Amount reserved against the budgets; settlement receipts on report.</div>
<div><b>Observe</b>agent in dry-run (<code>enforced: false</code>). Full chain runs and records what it would have enforced.</div>
</div></div>
<div class="card"><h2>Component map</h2>
<table><colgroup><col class="c1"><col class="c2"><col class="c3"><col class="c4"><col class="c5"></colgroup><thead><tr><th>Component</th><th>Requirement (SAFR's words)</th><th>IntentGuard</th><th>Where</th><th>Status</th></tr></thead>
<tbody>{rows}</tbody></table>
<p class="small">Generated from <code>intentguard/safr.py</code>. The same table is in <code>docs/SAFR.md</code>.</p></div>
</main></body></html>"""
