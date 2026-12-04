"""Request bodies (PRD v2 section 6 and appendix B). Amounts are integer minor units."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from ..policy.schema import ACTION_TYPES


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TenantCreate(Strict):
    tenant_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str = Field(min_length=1, max_length=200)


class ApiKeyCreate(Strict):
    scopes: list[str]
    approver_id: Optional[str] = None


class IntentCreate(Strict):
    agent_id: str
    purpose: str = ""
    expected_total: int = Field(ge=0)
    currency: Optional[str] = None
    expected_counterparties: list[str] = []
    counterparties_closed: bool = False
    deadline: Optional[str] = None
    requester: Optional[str] = None


class DecisionCreate(Strict):
    agent_id: str = Field(min_length=1, max_length=120)
    action_type: Literal[ACTION_TYPES]  # type: ignore[valid-type]
    amount: int = Field(ge=0)
    currency: str = Field(min_length=3, max_length=16)
    counterparty: str = Field(min_length=1, max_length=300)
    rail: str = Field(min_length=1, max_length=40)
    idempotency_key: str = Field(min_length=1, max_length=200)
    intent_id: Optional[str] = None
    counterparty_category: Optional[str] = None
    metadata: dict = {}


class ReportCreate(Strict):
    status: Literal["captured", "settled", "failed", "refunded"]
    amount: Optional[int] = Field(default=None, ge=0)
    rail_ref: Optional[str] = None


class ResolveCreate(Strict):
    resolution: Literal["approve", "deny"]
    new_limit: Optional[int] = Field(default=None, ge=0)
    channel: str = "api"
    passkey: Optional[dict] = None  # v2: a WebAuthn assertion from /passkey/challenge


class PasskeyChallengeCreate(Strict):
    resolution: Literal["approve", "deny"]
    new_limit: Optional[int] = Field(default=None, ge=0)


class PasskeyRegisterVerify(Strict):
    credential: dict
    label: Optional[str] = None


class PolicyUpload(Strict):
    source: str


class PublishBody(Strict):
    pass


class FreezeBody(Strict):
    frozen: bool = True


class DryRunBody(Strict):
    dry_run: bool


class SlackConfig(Strict):
    bot_token: Optional[str] = None
    channel: Optional[str] = None


class StripeConfig(Strict):
    webhook_secrets: Optional[list[str]] = None   # the signing secrets of your Stripe endpoints (sync + events)
    default_agent: Optional[str] = None


class WebhookCreate(Strict):
    url: str
    events: list[str] = ["decision.created", "approval.resolved", "budget.threshold", "policy.published", "chain_head.published"]


class SyncEntry(Strict):
    agent_id: str
    action_type: str
    amount: int
    currency: str
    counterparty: str
    rail: str = "custom"
    idempotency_key: str
    outcome: Literal["allow", "deny"]
    reasons: list[dict] = []
    decided_at: Optional[str] = None
    policy_version: Optional[int] = None
    metadata: dict = {}


class SyncBody(Strict):
    entries: list[SyncEntry]
