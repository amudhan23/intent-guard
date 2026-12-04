"""Shared harness for the test suite and the eval runner: a fresh store, a controllable
clock, and an in-process client with helpers for the common calls."""
from __future__ import annotations

import copy
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import yaml
from fastapi.testclient import TestClient
import hashlib
import json
import os
import struct

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from .passkeys import b64u

from .api.app import create_app
from .config import settings
from .db import reset_db

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_POLICY = ROOT / "policies" / "example.yaml"
BOOTSTRAP = {"x-bootstrap-token": settings.bootstrap_token}
# 10:00 in Los Angeles on a Thursday: inside working hours for the example policy.
DEFAULT_NOW = datetime(2026, 12, 3, 18, 0, 0, tzinfo=timezone.utc)


def database_url() -> str:
    return os.environ.get("IG_TEST_DATABASE_URL") or settings.database_url


class Clock:
    def __init__(self, start: datetime = DEFAULT_NOW):
        self.t = start
        settings.now = lambda: self.t

    def set(self, t: datetime) -> None:
        self.t = t

    def advance(self, **kwargs: Any) -> datetime:
        self.t = self.t + timedelta(**kwargs)
        return self.t


class Harness:
    """One tenant on a fresh store. `h.c` is the TestClient; headers carry the admin key."""

    def __init__(self, tenant_id: str = "acme", journal_path: Optional[str] = None):
        self.url = database_url()
        if journal_path:
            settings.journal_path = journal_path
        reset_db(self.url)
        self.app = create_app(self.url)
        self.c = TestClient(self.app)
        self.c.__enter__()
        self.tenant_id = tenant_id
        r = self.c.post("/v1/tenants", json={"tenant_id": tenant_id, "name": tenant_id}, headers=BOOTSTRAP)
        r.raise_for_status()
        self.admin_key = r.json()["api_key"]
        self.public_key = r.json()["public_key"]
        self.H = {"authorization": f"Bearer {self.admin_key}"}
        self.approver_keys: dict[str, dict] = {}

    def close(self) -> None:
        self.c.__exit__(None, None, None)

    # ------------------------------------------------------------------ policy

    @staticmethod
    def example_policy() -> dict:
        return yaml.safe_load(EXAMPLE_POLICY.read_text())

    def publish(self, policy: Optional[dict] = None, overrides: Optional[dict] = None, version: Optional[int] = None) -> dict:
        pol = copy.deepcopy(policy or self.example_policy())
        pol["tenant"] = self.tenant_id
        if overrides:
            pol = deep_merge(pol, overrides)
        if version is not None:
            pol["version"] = version
        r = self.c.put("/v1/policies", json={"source": yaml.safe_dump(pol, sort_keys=False)}, headers=self.H)
        if r.status_code >= 400:
            return {"error": r.json().get("error"), "status": r.status_code}
        r2 = self.c.post(f"/v1/policies/{pol['version']}/publish", headers=self.H)
        r2.raise_for_status()
        return r2.json()

    # ------------------------------------------------------------------ helpers

    def approver_headers(self, approver_id: str) -> dict:
        if approver_id not in self.approver_keys:
            r = self.c.post("/v1/keys", json={"scopes": ["approve", "read"], "approver_id": approver_id}, headers=self.H)
            r.raise_for_status()
            self.approver_keys[approver_id] = {"authorization": f"Bearer {r.json()['api_key']}"}
        return self.approver_keys[approver_id]

    def intent(self, agent_id: str = "travel-bot", expected_total: int = 90000, counterparties: Optional[list[str]] = None,
               closed: bool = True, **kw: Any) -> dict:
        body = {"agent_id": agent_id, "purpose": kw.pop("purpose", "test"), "expected_total": expected_total,
                "expected_counterparties": counterparties if counterparties is not None else ["united.com", "marriott.com"],
                "counterparties_closed": closed, **kw}
        r = self.c.post("/v1/intents", json=body, headers=self.H)
        return r.json() | {"_status": r.status_code}

    def decide(self, agent_id: str = "travel-bot", amount: int = 41000, counterparty: str = "united.com",
               action_type: str = "booking", key: Optional[str] = None, intent_id: Optional[str] = None,
               currency: str = "USD", rail: str = "custom", metadata: Optional[dict] = None, **kw: Any) -> dict:
        self._n = getattr(self, "_n", 0) + 1
        body = {"agent_id": agent_id, "action_type": action_type, "amount": amount, "currency": currency,
                "counterparty": counterparty, "rail": rail, "idempotency_key": key or f"k{self._n}",
                "intent_id": intent_id, "metadata": metadata or {}, **kw}
        r = self.c.post("/v1/decisions", json=body, headers=self.H)
        return r.json() | {"_status": r.status_code}

    def report(self, decision_id: str, status: str = "captured", amount: Optional[int] = None, rail_ref: str = "ref") -> dict:
        r = self.c.post(f"/v1/decisions/{decision_id}/report", json={"status": status, "amount": amount, "rail_ref": rail_ref}, headers=self.H)
        return r.json() | {"_status": r.status_code}

    def resolve(self, approval_id: str, approver_id: str, resolution: str = "approve", new_limit: Optional[int] = None) -> dict:
        r = self.c.post(f"/v1/approvals/{approval_id}/resolve", json={"resolution": resolution, "new_limit": new_limit},
                        headers=self.approver_headers(approver_id))
        return r.json() | {"_status": r.status_code}

    def get(self, decision_id: str) -> dict:
        return self.c.get(f"/v1/decisions/{decision_id}", headers=self.H).json()

    def workers(self, heads: bool = False) -> dict:
        return self.c.post(f"/v1/workers/run?heads={'true' if heads else 'false'}", headers=self.H).json()

    def export(self, **params: Any) -> dict:
        return self.c.get("/v1/receipts/export", params=params, headers=self.H).json()

    def ledger(self, agent_id: str = "travel-bot") -> dict:
        return self.c.get(f"/v1/ledger/{agent_id}", headers=self.H).json()

    def set_dry_run(self, agent_id: str, dry_run: bool) -> dict:
        return self.c.put(f"/v1/agents/{agent_id}", json={"dry_run": dry_run}, headers=self.H).json()

    def freeze(self, agent_id: Optional[str], frozen: bool = True) -> dict:
        path = f"/v1/agents/{agent_id}/freeze" if agent_id else "/v1/tenant/freeze"
        r = self.c.post(path, headers=self.H) if frozen else self.c.delete(path, headers=self.H)
        return r.json()

    def break_store(self) -> None:
        """Point the running app at a dead database (simulates Postgres going away)."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        self._good = self.app.state.SessionLocal
        dead = create_engine("postgresql+psycopg://postgres:postgres@127.0.0.1:1/dead", pool_pre_ping=False,
                             connect_args={"connect_timeout": 1})
        self.app.state.SessionLocal = sessionmaker(bind=dead, expire_on_commit=False)

    def fix_store(self) -> None:
        self.app.state.SessionLocal = self._good


def deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class FakeSlack:
    """Records Slack Web API calls instead of making them. Shared by tests and evals."""

    calls: list = []

    def __init__(self, token: str):
        self.token = token

    def post_message(self, channel, text, blocks):
        FakeSlack.calls.append(("post", channel, text, blocks))
        return f"171.{len(FakeSlack.calls)}"

    def update_message(self, channel, ts, text, blocks):
        FakeSlack.calls.append(("update", channel, ts, text, blocks))

    def post_ephemeral(self, channel, user, text):
        FakeSlack.calls.append(("ephemeral", channel, user, text))

    def open_view(self, trigger_id, view):
        FakeSlack.calls.append(("view", trigger_id, view))


def slack_interaction(h: "Harness", payload: dict, secret: str, bad_signature: bool = False):
    """POST a signed Slack interaction payload to the running app."""
    import hashlib
    import hmac
    import json as _json
    import time as _time
    from urllib.parse import quote_plus
    body = "payload=" + quote_plus(_json.dumps(payload))
    ts = str(int(_time.time()))
    sig = "v0=" + hmac.new((secret if not bad_signature else "nope").encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
    return h.c.post("/slack/interactions", content=body,
                    headers={"x-slack-signature": sig, "x-slack-request-timestamp": ts, "content-type": "application/x-www-form-urlencoded"})


RP, ORIGIN = "testserver", "https://testserver"


class SoftAuthenticator:
    """A minimal P-256 WebAuthn authenticator: none attestation, UP+UV flags, monotonic counter."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(16)
        self.counter = 0

    def _cose(self) -> bytes:
        n = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})

    def register(self, options: dict) -> dict:
        cdj = json.dumps({"type": "webauthn.create", "challenge": options["challenge"], "origin": ORIGIN, "crossOrigin": False}).encode()
        auth = hashlib.sha256(RP.encode()).digest() + bytes([0x45]) + struct.pack(">I", self.counter) + bytes(16) \
            + struct.pack(">H", len(self.cred_id)) + self.cred_id + self._cose()
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {"id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64u(cdj), "attestationObject": b64u(att)}}

    def sign(self, options: dict, origin: str = ORIGIN) -> dict:
        self.counter += 1
        cdj = json.dumps({"type": "webauthn.get", "challenge": options["challenge"], "origin": origin, "crossOrigin": False}).encode()
        auth = hashlib.sha256(RP.encode()).digest() + bytes([0x05]) + struct.pack(">I", self.counter)
        sig = self.key.sign(auth + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64u(self.cred_id), "rawId": b64u(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64u(cdj), "authenticatorData": b64u(auth), "signature": b64u(sig), "userHandle": None}}



def passkey_register(h: "Harness", approver: str) -> "SoftAuthenticator":
    H = h.approver_headers(approver)
    auth = SoftAuthenticator()
    opts = h.c.post("/v1/passkeys/register/options", headers=H).json()
    r = h.c.post("/v1/passkeys/register/verify", json={"credential": auth.register(opts), "label": "eval"}, headers=H)
    r.raise_for_status()
    return auth


def passkey_resolve(h: "Harness", auth: "SoftAuthenticator", approval_id: str, approver: str, resolution: str = "approve",
                    new_limit=None) -> dict:
    H = h.approver_headers(approver)
    ch = h.c.post(f"/v1/approvals/{approval_id}/passkey/challenge", json={"resolution": resolution, "new_limit": new_limit}, headers=H)
    if ch.status_code != 200:
        return ch.json() | {"_status": ch.status_code}
    r = h.c.post(f"/v1/approvals/{approval_id}/resolve", json={"resolution": resolution, "new_limit": new_limit, "channel": "web",
                                                                "passkey": auth.sign(ch.json()["options"])}, headers=H)
    return r.json() | {"_status": r.status_code}
