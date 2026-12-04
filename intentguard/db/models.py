"""Core tables (PRD v2 section 6, data model)."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

JSONT = JSON().with_variant(JSONB(), "postgresql")
TS = DateTime(timezone=True)


class Base(DeclarativeBase):
    pass


class Tenant(Base):
    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    signing_key_id: Mapped[str] = mapped_column(String(64))
    signing_private_b64: Mapped[str] = mapped_column(Text)
    signing_public_b64: Mapped[str] = mapped_column(Text)
    # Older keys kept for verification after rotation: {key_id: public_b64}
    key_history: Mapped[dict] = mapped_column(JSONT, default=dict)
    receipt_seq: Mapped[int] = mapped_column(BigInteger, default=0)
    last_receipt_hash: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    frozen: Mapped[bool] = mapped_column(Boolean, default=False)
    retention_days: Mapped[int] = mapped_column(Integer, default=365)
    slack_bot_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    slack_channel: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    alert_deny_rate_threshold: Mapped[int] = mapped_column(Integer, default=10)  # denies in 5 minutes per agent
    # v2.1: Stripe Issuing real-time authorization. Secrets of the endpoints Stripe signs with (one per endpoint).
    stripe_webhook_secrets: Mapped[list] = mapped_column(JSONT, default=list)
    stripe_default_agent: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(TS)


class ApiKey(Base):
    __tablename__ = "api_keys"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[list] = mapped_column(JSONT)  # decide, report, read, approve, admin
    approver_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)  # for approve scope
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(TS)


class PolicyVersion(Base):
    __tablename__ = "policies"
    __table_args__ = (UniqueConstraint("tenant_id", "version"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(Text)  # YAML/JSON as uploaded
    body: Mapped[dict] = mapped_column(JSONT)  # validated, normalized
    hash: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft | published
    signature: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    signing_key_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    published_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(TS, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TS)


class Agent(Base):
    """One row per (tenant, agent). The row lock on it serializes that agent's decisions."""

    __tablename__ = "agents"
    __table_args__ = (UniqueConstraint("tenant_id", "agent_id"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    agent_id: Mapped[str] = mapped_column(String(120))
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    frozen: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(TS)


class Intent(Base):
    __tablename__ = "intents"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    agent_id: Mapped[str] = mapped_column(String(120), index=True)
    purpose: Mapped[str] = mapped_column(Text)
    expected_total: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(16))
    expected_counterparties: Mapped[list] = mapped_column(JSONT, default=list)
    counterparties_closed: Mapped[bool] = mapped_column(Boolean, default=False)
    deadline: Mapped[Optional[datetime]] = mapped_column(TS, nullable=True)
    requester: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | closed
    created_at: Mapped[datetime] = mapped_column(TS)


class Action(Base):
    __tablename__ = "actions"
    __table_args__ = (UniqueConstraint("tenant_id", "agent_id", "idempotency_key"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    agent_id: Mapped[str] = mapped_column(String(120), index=True)
    intent_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    action_type: Mapped[str] = mapped_column(String(16))
    amount: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(16))
    counterparty: Mapped[str] = mapped_column(String(300), index=True)
    counterparty_category: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    rail: Mapped[str] = mapped_column(String(40))
    idempotency_key: Mapped[str] = mapped_column(String(200))
    metadata_: Mapped[dict] = mapped_column("metadata", JSONT, default=dict)
    created_at: Mapped[datetime] = mapped_column(TS, index=True)


class Decision(Base):
    __tablename__ = "decisions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    action_id: Mapped[str] = mapped_column(ForeignKey("actions.id"), unique=True)
    agent_id: Mapped[str] = mapped_column(String(120), index=True)
    intent_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    policy_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    policy_hash: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    outcome: Mapped[str] = mapped_column(String(8))  # allow | hold | deny
    reasons: Mapped[list] = mapped_column(JSONT, default=list)
    risk_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    tier: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    approvals_required: Mapped[int] = mapped_column(Integer, default=0)
    approval_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # pending | held | captured | settled | failed | refunded | released | expired | denied
    state: Mapped[str] = mapped_column(String(16), index=True)
    enforced: Mapped[bool] = mapped_column(Boolean, default=True)
    degraded: Mapped[bool] = mapped_column(Boolean, default=False)
    reserved_amount: Mapped[int] = mapped_column(BigInteger, default=0)
    captured_amount: Mapped[int] = mapped_column(BigInteger, default=0)
    refunded_amount: Mapped[int] = mapped_column(BigInteger, default=0)
    decided_at: Mapped[datetime] = mapped_column(TS, index=True)
    pending_expires_at: Mapped[Optional[datetime]] = mapped_column(TS, nullable=True, index=True)
    # Calendar window keys in the agent's timezone, fixed at decision time.
    window_day: Mapped[str] = mapped_column(String(10))
    window_week: Mapped[str] = mapped_column(String(10))
    window_month: Mapped[str] = mapped_column(String(7))
    # Denormalized for duplicate and velocity checks.
    counterparty: Mapped[str] = mapped_column(String(300))
    amount: Mapped[int] = mapped_column(BigInteger)
    action_type: Mapped[str] = mapped_column(String(16))
    booking_dates: Mapped[Optional[list]] = mapped_column(JSONT, nullable=True)
    timing: Mapped[Optional[dict]] = mapped_column(JSONT, nullable=True)  # v2.1: elapsed ms per stage (SAFR audit entry)


Index("ix_decisions_agent_day", Decision.tenant_id, Decision.agent_id, Decision.window_day)


class LedgerEntry(Base):
    """Append-only movements. The signed sum per window is the amount consumed."""

    __tablename__ = "ledger_entries"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    agent_id: Mapped[str] = mapped_column(String(120))
    intent_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    decision_id: Mapped[str] = mapped_column(String(64), index=True)
    counterparty: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(24))  # reserved | captured | released | refunded | correction | expired
    signed_amount: Mapped[int] = mapped_column(BigInteger)
    window_day: Mapped[str] = mapped_column(String(10))
    window_week: Mapped[str] = mapped_column(String(10))
    window_month: Mapped[str] = mapped_column(String(7))
    created_at: Mapped[datetime] = mapped_column(TS)


Index("ix_ledger_agent_day", LedgerEntry.tenant_id, LedgerEntry.agent_id, LedgerEntry.window_day)
Index("ix_ledger_intent", LedgerEntry.tenant_id, LedgerEntry.intent_id)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    decision_id: Mapped[str] = mapped_column(String(64), index=True)
    agent_id: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(24), default="open")  # open | approved | denied | expired | expired_to_allow | captured_in_dry_run
    tier: Mapped[str] = mapped_column(String(16))
    approvals_required: Mapped[int] = mapped_column(Integer)
    eligible: Mapped[list] = mapped_column(JSONT, default=list)
    resolutions: Mapped[list] = mapped_column(JSONT, default=list)
    rejected: Mapped[list] = mapped_column(JSONT, default=list)
    enforced: Mapped[bool] = mapped_column(Boolean, default=True)
    expires_at: Mapped[datetime] = mapped_column(TS, index=True)
    created_at: Mapped[datetime] = mapped_column(TS)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(TS, nullable=True)
    slack_channel: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    slack_ts: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    slack_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    half_alerted: Mapped[bool] = mapped_column(Boolean, default=False)


class Alert(Base):
    """Fired alerts (FR-40), deduplicated on (tenant, kind, key)."""

    __tablename__ = "alerts"
    __table_args__ = (UniqueConstraint("tenant_id", "kind", "key"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    key: Mapped[str] = mapped_column(String(200))
    message: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSONT, default=dict)
    created_at: Mapped[datetime] = mapped_column(TS)
    delivered_slack: Mapped[bool] = mapped_column(Boolean, default=False)


class ApproverKey(Base):
    """v2: an approver's registered passkey (WebAuthn credential public key)."""

    __tablename__ = "approver_keys"
    __table_args__ = (UniqueConstraint("tenant_id", "credential_id"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    approver_id: Mapped[str] = mapped_column(String(200), index=True)
    credential_id: Mapped[str] = mapped_column(String(400))
    public_key_cose: Mapped[str] = mapped_column(Text)
    alg: Mapped[int] = mapped_column(Integer, default=0)
    sign_count: Mapped[int] = mapped_column(Integer, default=0)
    label: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(TS)


class PasskeyChallenge(Base):
    __tablename__ = "passkey_challenges"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    approver_id: Mapped[str] = mapped_column(String(200))
    purpose: Mapped[str] = mapped_column(String(16))  # register | resolve
    challenge: Mapped[str] = mapped_column(String(128), index=True)
    content: Mapped[Optional[dict]] = mapped_column(JSONT, nullable=True)
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    expires_at: Mapped[datetime] = mapped_column(TS)
    created_at: Mapped[datetime] = mapped_column(TS)


class KnownCounterparty(Base):
    __tablename__ = "known_counterparties"
    __table_args__ = (UniqueConstraint("tenant_id", "agent_id", "counterparty"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    agent_id: Mapped[str] = mapped_column(String(120))
    counterparty: Mapped[str] = mapped_column(String(300))
    first_approved_decision_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(TS)


class Receipt(Base):
    __tablename__ = "receipts"
    __table_args__ = (UniqueConstraint("tenant_id", "seq"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    seq: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(16))  # decision | resolution | settlement | exception | correction | fail_closed
    decision_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    agent_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    intent_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    counterparty: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    body: Mapped[dict] = mapped_column(JSONT)  # the full receipt including hash and signature
    hash: Mapped[str] = mapped_column(String(80), index=True)
    prev_hash: Mapped[str] = mapped_column(String(80))
    signature: Mapped[str] = mapped_column(Text)
    signing_key_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(TS, index=True)


class ChainHead(Base):
    __tablename__ = "chain_heads"
    __table_args__ = (UniqueConstraint("tenant_id", "seq"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    seq: Mapped[int] = mapped_column(BigInteger)
    hash: Mapped[str] = mapped_column(String(80))
    published_at: Mapped[datetime] = mapped_column(TS)
    signature: Mapped[str] = mapped_column(Text)
    signing_key_id: Mapped[str] = mapped_column(String(64))
    body: Mapped[dict] = mapped_column(JSONT)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(TS, nullable=True)


class RailRef(Base):
    __tablename__ = "rail_refs"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    decision_id: Mapped[str] = mapped_column(String(64), index=True)
    rail: Mapped[str] = mapped_column(String(40))
    ref: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    status: Mapped[str] = mapped_column(String(16))
    amount: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(TS)


class Webhook(Base):
    __tablename__ = "webhooks"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    url: Mapped[str] = mapped_column(Text)
    secret: Mapped[str] = mapped_column(String(128))
    events: Mapped[list] = mapped_column(JSONT)
    created_at: Mapped[datetime] = mapped_column(TS)


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    webhook_id: Mapped[str] = mapped_column(String(64), index=True)
    event: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSONT)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | delivered | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(TS, index=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TS)


class JournalBackfill(Base):
    """Which fail-closed journal lines have been turned into receipts (idempotent backfill)."""

    __tablename__ = "journal_backfill"
    journal_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    receipt_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(TS)


def as_dict(row: Any, *fields: str) -> dict:
    return {f: getattr(row, f) for f in fields}
