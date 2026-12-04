"""HTTP API (PRD v2 section 6). The decide path fails closed: any exception becomes a
`deny` with reason `fail_closed`, journaled for later backfill (FR-17)."""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import sessionmaker

from .. import alerts, journal, passkeys, safr, service, slack, stats, stripe_webhook
from ..config import settings
from .dashboard import DASHBOARD_HTML
from .inbox import INBOX_HTML
from ..db import get_sessionmaker, init_db
from ..engine import ActionIn
from ..ledger import totals
from ..receipts import iso
from ..scorer import CachedScorer, default_scorer
from ..service import ServiceError
from ..workers import WorkerLoop, run_once
from . import schemas as S

log = logging.getLogger("intentguard.api")


class Principal:
    def __init__(self, tenant_id: str, key_id: str, scopes: list[str], approver_id: Optional[str]):
        self.tenant_id, self.key_id, self.scopes, self.approver_id = tenant_id, key_id, scopes, approver_id

    def require(self, scope: str) -> None:
        if scope not in self.scopes and "admin" not in self.scopes:
            raise HTTPException(403, {"code": "forbidden", "message": f"key lacks the {scope} scope"})


class _SessionFactory:
    """Reads the sessionmaker off app.state so tests can swap the store under a running app."""

    def __init__(self, app: FastAPI):
        self.app = app

    def __call__(self):
        return self.app.state.SessionLocal()


class _AuthCache:
    """API key -> principal, kept for a few minutes so a known key still authenticates while
    the store is down and its decision can fail closed under the right tenant (FR-17)."""

    def __init__(self, ttl: float = 300.0):
        self.ttl, self._d = ttl, {}

    def get(self, raw: str):
        v = self._d.get(raw)
        if v and v[0] > time.time():
            return v[1]
        return None

    def put(self, raw: str, principal) -> None:
        self._d[raw] = (time.time() + self.ttl, principal)

    def drop(self, raw: str) -> None:
        self._d.pop(raw, None)


def create_app(database_url: Optional[str] = None, start_workers: bool = False, create_tables: bool = True) -> FastAPI:
    real_sessionmaker: sessionmaker = get_sessionmaker(database_url)
    auth_cache = _AuthCache()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if create_tables:
            try:
                init_db(database_url)
            except Exception:  # noqa: BLE001
                log.exception("could not initialize the database; the service will fail closed until it is back")
        loop = None
        if start_workers:
            loop = WorkerLoop(SessionLocal, settings.worker_interval_seconds, settings.chain_head_interval_seconds, settings.now,
                              slack_factory=app.state.slack_factory)
            loop.start()
        yield
        if loop:
            loop.stop()

    app = FastAPI(title="IntentGuard", version="0.2.0", lifespan=lifespan)
    app.state.SessionLocal = real_sessionmaker
    app.state.scorer = CachedScorer(default_scorer())  # swap app.state.scorer to inject a stub
    app.state.slack_factory = slack.SlackClient         # swap for a fake in tests
    SessionLocal = _SessionFactory(app)

    def after_hold(tenant_id: str, resp: dict, t: datetime) -> None:
        """Post new holds to Slack and fire budget alerts once the decision transaction committed."""
        ap = resp.get("approval")
        if ap and ap.get("status") == "open" and resp.get("enforced"):
            try:
                slack.notify_hold(SessionLocal, app.state.slack_factory, tenant_id, ap["id"], t)
            except Exception:  # noqa: BLE001
                log.exception("slack notify failed")
        try:
            alerts.after_decision(SessionLocal, app.state.slack_factory, tenant_id, resp, t)
        except Exception:  # noqa: BLE001
            log.exception("alert evaluation failed")

    def now() -> datetime:
        return settings.now()

    # ------------------------------------------------------------------ errors

    @app.exception_handler(ServiceError)
    async def _svc_err(_: Request, e: ServiceError):
        return JSONResponse(status_code=e.status, content={"error": {"code": e.code, "message": e.message}})

    @app.exception_handler(HTTPException)
    async def _http_err(_: Request, e: HTTPException):
        detail = e.detail if isinstance(e.detail, dict) else {"code": "error", "message": str(e.detail)}
        return JSONResponse(status_code=e.status_code, content={"error": detail})

    # ------------------------------------------------------------------ auth

    def principal(authorization: Optional[str] = Header(default=None)) -> Principal:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(401, {"code": "unauthorized", "message": "missing bearer API key"})
        raw = authorization.split(" ", 1)[1].strip()
        try:
            with SessionLocal() as s:
                row = service.authenticate(s, raw)
        except Exception as e:  # noqa: BLE001
            cached = auth_cache.get(raw)
            if cached is not None:
                return cached
            raise HTTPException(503, {"code": "unavailable", "message": f"store unavailable: {type(e).__name__}"})
        if row is None:
            auth_cache.drop(raw)
            raise HTTPException(401, {"code": "unauthorized", "message": "unknown or revoked API key"})
        p = Principal(row.tenant_id, row.id, list(row.scopes or []), row.approver_id)
        auth_cache.put(raw, p)
        return p

    def bootstrap(x_bootstrap_token: Optional[str] = Header(default=None)) -> None:
        if x_bootstrap_token != settings.bootstrap_token:
            raise HTTPException(401, {"code": "unauthorized", "message": "bad bootstrap token"})

    # ------------------------------------------------------------------ tenants, keys, agents

    @app.get("/healthz")
    def healthz():
        from ..db.session import ping
        return {"ok": True, "store": ping()}

    @app.post("/v1/tenants", status_code=201, dependencies=[Depends(bootstrap)])
    def create_tenant(body: S.TenantCreate):
        with SessionLocal() as s, s.begin():
            return service.create_tenant(s, body.tenant_id, body.name, now())

    @app.get("/v1/tenant")
    def get_tenant(p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            from ..db.models import Tenant
            from ..receipts import public_keys
            t = s.get(Tenant, p.tenant_id)
            return {"tenant_id": t.id, "name": t.name, "frozen": t.frozen, "signing_key_id": t.signing_key_id,
                    "public_keys": public_keys(t), "receipt_seq": t.receipt_seq}

    @app.put("/v1/tenant/slack")
    def set_slack(body: S.SlackConfig, p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            from ..db.models import Tenant
            t = s.get(Tenant, p.tenant_id)
            if body.bot_token is not None:
                t.slack_bot_token = body.bot_token or None
            if body.channel is not None:
                t.slack_channel = body.channel or None
            return {"channel": t.slack_channel, "bot_token_set": bool(t.slack_bot_token)}

    @app.put("/v1/tenant/stripe")
    def set_stripe(body: S.StripeConfig, p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            from ..db.models import Tenant
            t = s.get(Tenant, p.tenant_id)
            if body.webhook_secrets is not None:
                t.stripe_webhook_secrets = list(body.webhook_secrets)
            if body.default_agent is not None:
                t.stripe_default_agent = body.default_agent or None
            return {"webhook_secrets_set": len(t.stripe_webhook_secrets or []), "default_agent": t.stripe_default_agent,
                    "endpoint": f"/stripe/{p.tenant_id}/issuing"}

    @app.post("/stripe/{tenant_id}/issuing")
    async def stripe_issuing(tenant_id: str, request: Request, stripe_signature: Optional[str] = Header(default=None)):
        """One URL for both Stripe endpoints: the synchronous authorization request and the ordinary events."""
        raw = await request.body()
        t_now = now()
        declined = {"approved": False, "metadata": {"intentguard_outcome": "deny", "intentguard_reason": "fail_closed"}}

        def fail_closed(err: str, event: Optional[dict]) -> JSONResponse:
            """If the endpoint does not answer within two seconds, Stripe falls back to the account's
            webhook-timeout setting (set it to decline), so an outage answers quickly with a decline
            of our own; the journal line becomes a fail_closed receipt on backfill."""
            log.error("stripe authorization failed closed: %s", err)
            auth = ((event or {}).get("data") or {}).get("object") or {}
            try:
                journal.append({"tenant_id": tenant_id, "decided_at": iso(t_now), "error": err,
                                "action": {"agent_id": ((auth.get("card") or {}).get("metadata") or {}).get("intentguard_agent"),
                                           "type": "payment", "amount": (auth.get("pending_request") or {}).get("amount"),
                                           "currency": (auth.get("pending_request") or {}).get("currency"),
                                           "counterparty": (auth.get("merchant_data") or {}).get("name"), "rail": "stripe_issuing",
                                           "idempotency_key": auth.get("id")}})
            except Exception:  # noqa: BLE001
                pass
            return JSONResponse(declined, headers={"Stripe-Version": (event or {}).get("api_version") or "2025-03-31.basil"})

        try:
            with SessionLocal() as s:
                from ..db.models import Tenant
                t = s.get(Tenant, tenant_id)
                secrets = list(t.stripe_webhook_secrets or []) if t else []
        except Exception as e:  # noqa: BLE001  -> the store is down: a decline is the only safe answer
            try:
                ev = stripe_webhook.parse_event(raw)
            except ValueError:
                ev = None
            if ev is not None and ev.get("type") == "issuing_authorization.request":
                return fail_closed(f"store unavailable before signature check: {type(e).__name__}: {str(e)[:200]}", ev)
            raise HTTPException(503, {"code": "store_unavailable", "message": "retry later"})
        if not stripe_webhook.verify_signature(secrets, stripe_signature, raw):
            raise HTTPException(401, {"code": "bad_stripe_signature", "message": "signature check failed"})
        try:
            event = stripe_webhook.parse_event(raw)
        except ValueError as e:
            raise HTTPException(400, {"code": "bad_event", "message": str(e)})
        headers = {"Stripe-Version": event.get("api_version") or "2025-03-31.basil"}
        if event["type"] == "issuing_authorization.request":
            try:
                out = stripe_webhook.handle_authorization_request(SessionLocal, app.state.scorer, tenant_id, event, t_now, after_decision=after_hold)
            except Exception as e:  # noqa: BLE001
                return fail_closed(f"{type(e).__name__}: {str(e)[:200]}", event)
            return JSONResponse(out["stripe"], headers=headers)
        return JSONResponse(stripe_webhook.handle_event(SessionLocal, tenant_id, event, t_now), headers=headers)

    @app.post("/slack/interactions")
    async def slack_interactions(request: Request, x_slack_signature: Optional[str] = Header(default=None),
                                 x_slack_request_timestamp: Optional[str] = Header(default=None)):
        raw = await request.body()
        secret = settings.slack_signing_secret
        if not secret or not slack.verify_signature(secret, x_slack_request_timestamp or "", raw, x_slack_signature or "",
                                                    now=time.time() if not settings.slack_skip_timestamp_check else int(x_slack_request_timestamp or 0)):
            raise HTTPException(401, {"code": "bad_slack_signature", "message": "signature check failed"})
        form = dict(x.split("=", 1) for x in raw.decode().split("&") if "=" in x)
        from urllib.parse import unquote_plus
        payload = slack.parse_payload(unquote_plus(form.get("payload", "")))
        out = slack.handle_interaction(SessionLocal, app.state.slack_factory, payload, now())
        return JSONResponse(out)

    @app.post("/v1/keys", status_code=201)
    def create_key(body: S.ApiKeyCreate, p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            return service.create_api_key(s, p.tenant_id, body.scopes, body.approver_id, now())

    @app.delete("/v1/keys/{key_id}")
    def revoke_key(key_id: str, p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            service.revoke_api_key(s, p.tenant_id, key_id)
        return {"revoked": key_id}

    @app.put("/v1/agents/{agent_id}")
    def set_agent(agent_id: str, body: S.DryRunBody, p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            return service.set_dry_run(s, p.tenant_id, agent_id, body.dry_run)

    @app.post("/v1/agents/{agent_id}/freeze")
    def freeze_agent(agent_id: str, p: Principal = Depends(principal)):
        p.require("admin")
        t = now()
        with SessionLocal() as s, s.begin():
            out = service.set_freeze(s, p.tenant_id, agent_id, True, p.key_id, t)
        alerts.fire(SessionLocal, app.state.slack_factory, p.tenant_id, "freeze_set", f"{agent_id}:{t.isoformat()}",
                    f"Agent {agent_id} was frozen by {p.key_id}", {"agent_id": agent_id}, t)
        return out

    @app.delete("/v1/agents/{agent_id}/freeze")
    def unfreeze_agent(agent_id: str, p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            return service.set_freeze(s, p.tenant_id, agent_id, False, p.key_id, now())

    @app.post("/v1/tenant/freeze")
    def freeze_tenant(p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            return service.set_freeze(s, p.tenant_id, None, True, p.key_id, now())

    @app.delete("/v1/tenant/freeze")
    def unfreeze_tenant(p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            return service.set_freeze(s, p.tenant_id, None, False, p.key_id, now())

    # ------------------------------------------------------------------ policies

    @app.put("/v1/policies", status_code=201)
    def upload_policy(body: S.PolicyUpload, p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            return service.upload_policy(s, p.tenant_id, body.source, now())

    @app.post("/v1/policies/{version}/publish")
    def publish_policy(version: int, p: Principal = Depends(principal)):
        p.require("admin")
        t = now()
        with SessionLocal() as s, s.begin():
            out = service.publish_policy(s, p.tenant_id, version, p.key_id, t)
        cs = out.get("change_summary") or {}
        loosened = f"; loosens {', '.join(cs['loosened'])}" if cs.get("loosened") else ""
        alerts.fire(SessionLocal, app.state.slack_factory, p.tenant_id, "policy_published", f"v{version}",
                    f"Policy version {version} published ({out.get('hash', '')[:19]}…) by {p.key_id}: "
                    f"{cs.get('total', 0)} change(s) from v{out.get('from_version')}{loosened}", {"version": version, "changes": cs}, t)
        return out

    @app.get("/v1/policies/{version}/diff")
    def policy_diff(version: int, against: Optional[str] = None, p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return service.policy_diff(s, p.tenant_id, version, against)

    @app.get("/v1/policies")
    def list_policies(p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return {"policies": service.list_policies(s, p.tenant_id)}

    @app.get("/v1/policies/active")
    def active_policy(p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            pol, row = service.active_policy(s, p.tenant_id)
            return {"version": row.version, "hash": row.hash, "signature": row.signature, "policy": row.body}

    # ------------------------------------------------------------------ intents and decisions

    @app.post("/v1/intents", status_code=201)
    def create_intent(body: S.IntentCreate, p: Principal = Depends(principal)):
        p.require("decide")
        with SessionLocal() as s, s.begin():
            return service.create_intent(s, p.tenant_id, body.model_dump(), now())

    @app.post("/v1/decisions")
    def create_decision(body: S.DecisionCreate, p: Principal = Depends(principal)):
        p.require("decide")
        t = now()
        action = ActionIn(agent_id=body.agent_id, action_type=body.action_type, amount=body.amount, currency=body.currency,
                          counterparty=body.counterparty, rail=body.rail, idempotency_key=body.idempotency_key,
                          intent_id=body.intent_id, counterparty_category=body.counterparty_category, metadata=body.metadata)
        try:
            with SessionLocal() as s, s.begin():
                resp = service.decide(s, p.tenant_id, action, t, scorer=app.state.scorer)
            if not resp.get("idempotent_replay"):
                after_hold(p.tenant_id, resp, t)
            return resp
        except ServiceError:
            raise
        except Exception as e:  # noqa: BLE001  -> FR-17 fail closed
            err = f"{type(e).__name__}: {str(e)[:200]}"
            log.error("decide failed closed: %s", err)
            try:
                jid = journal.append({"tenant_id": p.tenant_id, "decided_at": iso(t), "error": err,
                                      "action": {"agent_id": body.agent_id, "type": body.action_type, "amount": body.amount,
                                                 "currency": body.currency, "counterparty": body.counterparty, "rail": body.rail,
                                                 "idempotency_key": body.idempotency_key}})
            except Exception:  # noqa: BLE001
                jid = None
            return {"decision_id": None, "outcome": "deny", "state": "denied", "enforced": True, "degraded": False,
                    "policy_version": None, "reasons": [{"rule": "fail_closed", "message": err, "matched": None}],
                    "risk_score": None, "ledger": {}, "pending_expires_at": None, "receipt_id": None,
                    "journal_id": jid, "approval": None, "idempotent_replay": False}

    @app.get("/v1/decisions/{decision_id}")
    def get_decision(decision_id: str, p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return service.get_decision(s, p.tenant_id, decision_id)

    @app.post("/v1/decisions/{decision_id}/report")
    def report_decision(decision_id: str, body: S.ReportCreate, p: Principal = Depends(principal)):
        p.require("report")
        with SessionLocal() as s, s.begin():
            return service.report(s, p.tenant_id, decision_id, body.status, body.amount, body.rail_ref, p.key_id, now())

    # ------------------------------------------------------------------ approvals

    @app.get("/v1/approvals")
    def list_approvals(status: str = Query(default="open"), p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return {"approvals": service.list_open_approvals(s, p.tenant_id)}

    def _host(request: Request) -> str:
        return request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost"

    @app.post("/v1/approvals/{approval_id}/resolve")
    def resolve_approval(approval_id: str, body: S.ResolveCreate, request: Request, p: Principal = Depends(principal)):
        p.require("approve")
        if not p.approver_id:
            raise HTTPException(403, {"code": "forbidden", "message": "this key carries no approver identity"})
        t = now()
        approver_signature = None
        if body.passkey is not None:
            try:
                with SessionLocal() as s, s.begin():
                    approver_signature = passkeys.verify_resolution_assertion(s, p.tenant_id, p.approver_id, body.passkey, _host(request),
                                                                              request.headers.get("origin"), t)
            except passkeys.PasskeyError as e:
                raise ServiceError(403, "bad_passkey_assertion", str(e))
        with SessionLocal() as s, s.begin():
            resp = service.resolve(s, p.tenant_id, approval_id, p.approver_id, body.resolution, body.new_limit, body.channel, t,
                                   approver_signature=approver_signature)
        slack.refresh_message(SessionLocal, app.state.slack_factory, approval_id, t)
        if resp.get("result") == "rejected_resolution":
            raise ServiceError(403, "rejected_resolution", resp.get("error", "rejected"))
        return resp

    # ------------------------------------------------------------------ passkeys (v2) and the web inbox

    @app.get("/inbox", response_class=HTMLResponse)
    def inbox():
        return HTMLResponse(INBOX_HTML)

    @app.post("/v1/passkeys/register/options")
    def passkey_register_options(request: Request, p: Principal = Depends(principal)):
        p.require("approve")
        if not p.approver_id:
            raise HTTPException(403, {"code": "forbidden", "message": "this key carries no approver identity"})
        with SessionLocal() as s, s.begin():
            return passkeys.registration_options(s, p.tenant_id, p.approver_id, _host(request), now())

    @app.post("/v1/passkeys/register/verify", status_code=201)
    def passkey_register_verify(body: S.PasskeyRegisterVerify, request: Request, p: Principal = Depends(principal)):
        p.require("approve")
        t = now()
        try:
            with SessionLocal() as s, s.begin():
                out = passkeys.register(s, p.tenant_id, p.approver_id, body.credential, _host(request), request.headers.get("origin"), body.label, t)
                service.enqueue_event(s, p.tenant_id, "passkey.registered", out, t)
        except passkeys.PasskeyError as e:
            raise ServiceError(400, "bad_passkey_registration", str(e))
        return out

    @app.get("/v1/passkeys")
    def passkey_list(approver_id: Optional[str] = None, p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return {"keys": passkeys.list_keys(s, p.tenant_id, approver_id)}

    @app.delete("/v1/passkeys/{key_id}")
    def passkey_revoke(key_id: str, p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            from ..db.models import ApproverKey
            k = s.get(ApproverKey, key_id)
            if k is None or k.tenant_id != p.tenant_id:
                raise ServiceError(404, "not_found", "key not found")
            k.revoked = True
        return {"revoked": key_id}

    @app.post("/v1/approvals/{approval_id}/passkey/challenge")
    def passkey_challenge(approval_id: str, body: S.PasskeyChallengeCreate, request: Request, p: Principal = Depends(principal)):
        p.require("approve")
        if not p.approver_id:
            raise HTTPException(403, {"code": "forbidden", "message": "this key carries no approver identity"})
        with SessionLocal() as s, s.begin():
            from ..db.models import Approval
            ap = s.get(Approval, approval_id)
            if ap is None or ap.tenant_id != p.tenant_id:
                raise ServiceError(404, "not_found", "approval not found")
            exception = {"per_transaction": body.new_limit} if body.new_limit is not None else None
            try:
                return passkeys.resolution_challenge(s, p.tenant_id, ap.id, ap.decision_id, p.approver_id, body.resolution, exception,
                                                     _host(request), now())
            except passkeys.PasskeyError as e:
                raise ServiceError(409, "no_passkey", str(e))

    # ------------------------------------------------------------------ receipts, ledger, heads

    @app.get("/v1/receipts/export")
    def export_receipts(format: str = "json", since: Optional[str] = None, until: Optional[str] = None,
                        agent_id: Optional[str] = None, intent_id: Optional[str] = None, counterparty: Optional[str] = None,
                        p: Principal = Depends(principal)):
        p.require("read")
        parse = lambda v: datetime.fromisoformat(v.replace("Z", "+00:00")) if v else None  # noqa: E731
        with SessionLocal() as s:
            if format == "safr":
                return safr.export_safr(s, p.tenant_id, now(), parse(since), parse(until), agent_id, intent_id, counterparty)
            out = service.export_receipts(s, p.tenant_id, now(), parse(since), parse(until), agent_id, intent_id, counterparty, format)
        if format == "csv":
            return Response(content=out, media_type="text/csv")
        return out

    @app.get("/v1/receipts/heads")
    def heads(p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return {"heads": service.list_heads(s, p.tenant_id)}

    @app.post("/v1/receipts/heads/publish")
    def publish_head_now(p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            head = service.publish_chain_head(s, p.tenant_id, now())
        return {"head": head}

    @app.get("/v1/receipts/statement")
    def statement(agent_id: str, month: str, p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return service.monthly_statement(s, p.tenant_id, agent_id, month)

    @app.get("/v1/ledger/{agent_id}")
    def ledger(agent_id: str, p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            pol, _ = service.active_policy(s, p.tenant_id)
            eff = pol.agent(agent_id)
            tz = eff.timezone if eff else pol.defaults.timezone
            return {"agent_id": agent_id, **totals(s, p.tenant_id, agent_id, now(), tz)}

    # ------------------------------------------------------------------ webhooks, sync, workers

    # ------------------------------------------------------------------ stats and dashboard

    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard():
        return HTMLResponse(DASHBOARD_HTML)

    @app.get("/safr", response_class=HTMLResponse)
    def safr_page():
        return HTMLResponse(safr.mapping_html())

    @app.get("/v1/stats/summary")
    def stats_summary(p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return stats.summary(s, p.tenant_id, now())

    @app.get("/v1/stats/spend")
    def stats_spend(days: int = 30, by: str = "agent", p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return stats.spend(s, p.tenant_id, now(), min(days, 365), by)

    @app.get("/v1/stats/outcomes")
    def stats_outcomes(days: int = 30, p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return stats.outcomes(s, p.tenant_id, now(), min(days, 365))

    @app.get("/v1/stats/counterparties")
    def stats_counterparties(days: int = 30, limit: int = 10, p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return {"counterparties": stats.counterparties(s, p.tenant_id, now(), min(days, 365), min(limit, 100))}

    @app.get("/v1/stats/holds")
    def stats_holds(p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return {"holds": stats.open_holds(s, p.tenant_id, now())}

    @app.get("/v1/receipts/search")
    def receipts_search(q: str = "", p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return {"receipts": stats.search_receipts(s, p.tenant_id, q)}

    @app.get("/v1/receipts/{receipt_id}")
    def get_receipt(receipt_id: str, p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return service.get_receipt(s, p.tenant_id, receipt_id)

    @app.get("/v1/alerts")
    def list_alerts(p: Principal = Depends(principal)):
        p.require("read")
        with SessionLocal() as s:
            return {"alerts": alerts.list_alerts(s, p.tenant_id)}

    @app.post("/v1/webhooks", status_code=201)
    def register_webhook(body: S.WebhookCreate, p: Principal = Depends(principal)):
        p.require("admin")
        with SessionLocal() as s, s.begin():
            return service.register_webhook(s, p.tenant_id, body.url, body.events, now())

    @app.post("/v1/sync")
    def sync(body: S.SyncBody, p: Principal = Depends(principal)):
        p.require("decide")
        with SessionLocal() as s, s.begin():
            return service.sync_degraded(s, p.tenant_id, [e.model_dump() for e in body.entries], now())

    @app.post("/v1/workers/run")
    def workers_run(heads: bool = False, p: Principal = Depends(principal)):
        """Run every worker once (dev and test convenience; the loop does this on a schedule)."""
        p.require("admin")
        return run_once(SessionLocal, now(), deliver=True, heads=heads, slack_factory=app.state.slack_factory)

    return app


app = None


def get_app() -> FastAPI:
    """uvicorn entry point: `uvicorn intentguard.api.app:get_app --factory`."""
    from ..config import production_problems
    problems = production_problems()
    if problems:
        raise SystemExit("refusing to start with IG_ENV=production:\n" + "".join(f"  - {p}\n" for p in problems))
    return create_app(start_workers=True)
