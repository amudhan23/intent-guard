"""IntentGuard Python SDK (Phase 1): register_intent, decide, report, wait_for_approval,
execute, and the opt-in degraded mode with a local journal (FR-22).

Amounts are integer minor units.
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

from .adapters import RailAdapter, RailResult


class SpendDenied(Exception):
    def __init__(self, decision: "Decision"):
        super().__init__(f"denied: {[r.get('rule') for r in decision.reasons]}")
        self.decision = decision


class SpendHeld(Exception):
    def __init__(self, decision: "Decision"):
        super().__init__(f"held: {[r.get('rule') for r in decision.reasons]}")
        self.decision = decision


class ServiceUnavailable(Exception):
    pass


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


@dataclass
class Intent:
    id: str
    raw: dict


@dataclass
class Decision:
    id: Optional[str]
    outcome: str
    state: str
    enforced: bool
    degraded: bool
    reasons: list = field(default_factory=list)
    approval: Optional[dict] = None
    receipt_id: Optional[str] = None
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_json(cls, j: dict) -> "Decision":
        return cls(id=j.get("decision_id"), outcome=j["outcome"], state=j.get("state", ""), enforced=bool(j.get("enforced", True)),
                   degraded=bool(j.get("degraded", False)), reasons=j.get("reasons") or [], approval=j.get("approval"),
                   receipt_id=j.get("receipt_id"), raw=j)

    @property
    def allowed(self) -> bool:
        return self.outcome == "allow"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class IntentGuard:
    def __init__(self, api_key: str, agent_id: str, base_url: str = "http://localhost:8080", timeout: float = 5.0,
                 retries: int = 3, fallback: Optional[dict] = None, journal_path: Optional[str] = None,
                 client: Optional[httpx.Client] = None):
        self.api_key, self.agent_id, self.base_url = api_key, agent_id, base_url.rstrip("/")
        self.retries = retries
        self._fallback = fallback  # None = read from the policy; {} = disabled
        self.journal_path = journal_path or os.environ.get("IG_SDK_JOURNAL", f".intentguard-{agent_id}.journal")
        self._client = client or httpx.Client(base_url=self.base_url, timeout=timeout)
        self._policy: Optional[dict] = None
        self._outage_used = 0
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ http

    def _headers(self) -> dict:
        return {"authorization": f"Bearer {self.api_key}"}

    def _request(self, method: str, path: str, json_body: Optional[dict] = None, params: Optional[dict] = None,
                 idempotent: bool = True) -> dict:
        last: Optional[Exception] = None
        attempts = self.retries if idempotent else 1
        for i in range(attempts):
            try:
                r = self._client.request(method, path, json=json_body, params=params, headers=self._headers())
            except (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError) as e:
                last = e
                time.sleep(min(2.0, 0.2 * 2 ** i))
                continue
            if r.status_code >= 500 or r.status_code == 503:
                last = ApiError(r.status_code, "server_error", r.text[:200])
                time.sleep(min(2.0, 0.2 * 2 ** i))
                continue
            if r.status_code >= 400:
                try:
                    err = r.json().get("error", {})
                except ValueError:
                    err = {}
                raise ApiError(r.status_code, err.get("code", "error"), err.get("message", r.text[:200]))
            return r.json() if r.content else {}
        raise ServiceUnavailable(str(last))

    # ------------------------------------------------------------------ api

    def register_intent(self, purpose: str, expected_total: int, currency: Optional[str] = None,
                        expected_counterparties: Optional[list[str]] = None, counterparties_closed: bool = False,
                        deadline: Optional[str] = None, requester: Optional[str] = None) -> Intent:
        body = {"agent_id": self.agent_id, "purpose": purpose, "expected_total": int(expected_total), "currency": currency,
                "expected_counterparties": expected_counterparties or [], "counterparties_closed": counterparties_closed,
                "deadline": deadline, "requester": requester}
        j = self._request("POST", "/v1/intents", body)
        return Intent(id=j["intent_id"], raw=j)

    def decide(self, action_type: str, amount: int, currency: str, counterparty: str, idempotency_key: str,
               rail: str = "custom", intent_id: Optional[str] = None, metadata: Optional[dict] = None,
               counterparty_category: Optional[str] = None) -> Decision:
        body = {"agent_id": self.agent_id, "action_type": action_type, "amount": int(amount), "currency": currency,
                "counterparty": counterparty, "rail": rail, "idempotency_key": idempotency_key, "intent_id": intent_id,
                "counterparty_category": counterparty_category, "metadata": metadata or {}}
        try:
            return Decision.from_json(self._request("POST", "/v1/decisions", body))
        except ServiceUnavailable:
            return self._degraded(body)

    def get_decision(self, decision_id: str) -> Decision:
        return Decision.from_json(self._request("GET", f"/v1/decisions/{decision_id}"))

    def report(self, decision_id: str, status: str, amount: Optional[int] = None, rail_ref: Optional[str] = None) -> Decision:
        body = {"status": status, "amount": amount, "rail_ref": rail_ref}
        return Decision.from_json(self._request("POST", f"/v1/decisions/{decision_id}/report", body))

    def wait_for_approval(self, decision_id: str, timeout: float = 900, poll: float = 2.0) -> Decision:
        """Poll until the hold resolves (allow or deny) or the timeout passes; returns the current decision."""
        deadline = time.monotonic() + timeout
        while True:
            d = self.get_decision(decision_id)
            if d.state != "held":
                return d
            if time.monotonic() >= deadline:
                return d
            time.sleep(poll)

    def execute(self, decision: Decision, adapter: RailAdapter, action: dict) -> Decision:
        """After an allow: run the adapter with the customer's keys, then report the outcome."""
        if not decision.allowed:
            raise SpendDenied(decision) if decision.outcome == "deny" else SpendHeld(decision)
        try:
            res: RailResult = adapter.authorize(action, decision.raw)
        except Exception as e:  # noqa: BLE001
            self.report(decision.id, "failed", rail_ref=None)
            raise
        return self.report(decision.id, res.status, amount=res.amount, rail_ref=res.rail_ref)

    def fetch_policy(self) -> dict:
        self._policy = self._request("GET", "/v1/policies/active")
        return self._policy

    # ------------------------------------------------------------------ degraded mode (FR-22)

    def _fallback_config(self) -> Optional[dict]:
        if self._fallback is not None:
            return self._fallback or None
        pol = (self._policy or {}).get("policy") or {}
        fb = (pol.get("defaults") or {}).get("fallback") or {}
        return fb if fb.get("mode") == "local_ceiling" else None

    def _degraded(self, body: dict) -> Decision:
        fb = self._fallback_config()
        if not fb:
            raise ServiceUnavailable("decision service unreachable and no fallback is configured (fail closed)")
        with self._lock:
            reasons: list[dict] = []
            outcome = "allow"
            if body["amount"] > int(fb.get("per_transaction", 0)):
                outcome, reasons = "deny", [{"rule": "degraded.per_transaction", "message": "above the local outage ceiling", "matched": fb.get("per_transaction")}]
            elif fb.get("outage_total") is not None and self._outage_used + body["amount"] > int(fb["outage_total"]):
                outcome, reasons = "deny", [{"rule": "degraded.outage_total", "message": "outage total exhausted", "matched": fb.get("outage_total")}]
            if outcome == "allow":
                self._outage_used += body["amount"]
            entry = {"agent_id": body["agent_id"], "action_type": body["action_type"], "amount": body["amount"],
                     "currency": body["currency"], "counterparty": body["counterparty"], "rail": body["rail"],
                     "idempotency_key": body["idempotency_key"], "outcome": outcome, "reasons": reasons,
                     "decided_at": _now_iso(), "policy_version": (self._policy or {}).get("version"),
                     "metadata": body.get("metadata") or {}}
            with open(self.journal_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        return Decision(id=None, outcome=outcome, state="pending" if outcome == "allow" else "denied", enforced=True,
                        degraded=True, reasons=reasons, raw={"degraded": True, **entry})

    def sync(self) -> dict:
        """Upload the degraded-mode journal; on success the journal is cleared."""
        if not os.path.exists(self.journal_path):
            return {"recorded": 0, "skipped": 0}
        with self._lock:
            with open(self.journal_path, encoding="utf-8") as f:
                entries = [json.loads(line) for line in f if line.strip()]
            if not entries:
                return {"recorded": 0, "skipped": 0}
            out = self._request("POST", "/v1/sync", {"entries": entries})
            os.remove(self.journal_path)
            self._outage_used = 0
            return out
