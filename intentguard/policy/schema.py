"""Policy schema (PRD v2 section 5.2 and appendix A).

Amounts are integer minor units. The schema is validated at load time; a policy that
could leave some hold unresolvable is rejected (FR-25).
"""
from __future__ import annotations

from typing import Literal, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ACTION_TYPES = ("payment", "transfer", "trade", "booking", "payout", "refund")
MINOR = Field(ge=0)


class PolicyValidationError(ValueError):
    pass


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RiskScorer(Strict):
    enabled: bool = False
    hold_at: int = Field(default=70, ge=0, le=100)
    timeout_ms: int = Field(default=800, ge=1)
    redact_names: list[str] = []  # names stripped from the agent message before it leaves the service


class Fallback(Strict):
    """SDK degraded mode (FR-22). Off unless mode is local_ceiling."""

    mode: Literal["unavailable", "local_ceiling"] = "unavailable"
    per_transaction: Optional[int] = Field(default=None, ge=0)
    outage_total: Optional[int] = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _ceiling_required(self):
        if self.mode == "local_ceiling" and self.per_transaction is None:
            raise PolicyValidationError("fallback.per_transaction is required when mode is local_ceiling")
        return self


class Defaults(Strict):
    currency: str = "USD"
    timezone: str = "UTC"
    intents: Literal["required", "optional"] = "required"
    hold_timeout_minutes: int = Field(default=15, ge=1)
    pending_timeout_minutes: int = Field(default=60, ge=1)
    expire_to: Literal["deny", "allow"] = "deny"
    expire_to_allow_under: Optional[int] = Field(default=None, ge=0)
    risk_scorer: RiskScorer = RiskScorer()
    fallback: Fallback = Fallback()

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise PolicyValidationError(f"unknown timezone {v!r}") from e
        return v

    @model_validator(mode="after")
    def _expire_to_allow_needs_ceiling(self):
        if self.expire_to == "allow" and self.expire_to_allow_under is None:
            raise PolicyValidationError("expire_to: allow requires expire_to_allow_under (FR-12)")
        return self


class Approver(Strict):
    id: str
    channels: list[str] = []
    max_amount: Optional[int] = Field(default=None, ge=0)  # None = unlimited
    owner_of: list[str] = []  # agents whose holds this approver may not resolve (FR-28)
    passkey_required: bool = False  # v2: this approver's resolutions must carry a passkey signature


class OutOfHours(Strict):
    start: str  # "HH:MM" local to the agent's timezone
    end: str
    action: Literal["hold", "deny"] = "hold"

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        h, m = v.split(":")
        if not (0 <= int(h) < 24 and 0 <= int(m) < 60):
            raise PolicyValidationError(f"bad time {v!r}")
        return v


class Rules(Strict):
    two_approvers_over: Optional[int] = Field(default=None, ge=0)
    out_of_hours: Optional[OutOfHours] = None
    passkey_required_over: Optional[int] = Field(default=None, ge=0)  # v2: amounts above this need a passkey-signed resolution


class PerIntent(Strict):
    tolerance_pct: int = Field(default=0, ge=0)


class Windows(Strict):
    """Calendar-window limits (minor units) used for counterparty caps and tenant budgets."""

    daily: Optional[int] = Field(default=None, ge=0)
    weekly: Optional[int] = Field(default=None, ge=0)
    monthly: Optional[int] = Field(default=None, ge=0)


class Budgets(Strict):
    daily: Optional[int] = Field(default=None, ge=0)
    weekly: Optional[int] = Field(default=None, ge=0)
    monthly: Optional[int] = Field(default=None, ge=0)
    per_intent: Optional[PerIntent] = None
    on_exceed: Literal["deny", "hold"] = "deny"
    # v2: caps per counterparty. `per_counterparty` applies to every counterparty of the agent;
    # `counterparty_limits` names specific ones (glob patterns allowed; the most specific match wins).
    per_counterparty: Optional[Windows] = None
    counterparty_limits: dict[str, Windows] = {}


class TenantBudgets(Strict):
    """v2: a ceiling across every agent of the tenant. Needs one time zone for all agents."""

    daily: Optional[int] = Field(default=None, ge=0)
    weekly: Optional[int] = Field(default=None, ge=0)
    monthly: Optional[int] = Field(default=None, ge=0)
    on_exceed: Literal["deny", "hold"] = "deny"


class Counterparties(Strict):
    mode: Literal["allow", "deny", "known_only"] = "allow"
    allow: list[str] = []
    deny: list[str] = []  # glob patterns such as "*.ru"
    deny_categories: list[str] = []  # rail-supplied categories (MCC, contract, venue)


class Velocity(Strict):
    per_minute: Optional[int] = Field(default=None, ge=0)
    per_hour: Optional[int] = Field(default=None, ge=0)
    per_day: Optional[int] = Field(default=None, ge=0)
    distinct_counterparties_per_day: Optional[int] = Field(default=None, ge=0)
    new_counterparties_per_day: Optional[int] = Field(default=None, ge=0)
    action: Literal["hold", "deny"] = "hold"


class Duplicates(Strict):
    window_minutes: int = Field(default=120, ge=0)
    match: list[Literal["counterparty", "amount"]] = ["counterparty", "amount"]
    semantic: bool = True
    action_types: Optional[list[str]] = None  # scope the rule; None = every action type


class AgentPolicy(Strict):
    action_types: list[str]
    intents: Optional[Literal["required", "optional"]] = None
    currency: Optional[str] = None
    timezone: Optional[str] = None
    per_transaction: Optional[int] = Field(default=None, ge=0)
    max_intent_total: Optional[int] = Field(default=None, ge=0)
    max_intent_days: Optional[int] = Field(default=None, ge=1)
    budgets: Budgets = Budgets()
    counterparties: Counterparties = Counterparties()
    velocity: Optional[Velocity] = None
    duplicates: Optional[Duplicates] = None
    review_over: Optional[int] = Field(default=None, ge=0)
    always_review: list[str] = []
    hold_timeout_minutes: Optional[int] = Field(default=None, ge=1)
    pending_timeout_minutes: Optional[int] = Field(default=None, ge=1)
    risk_scorer: Optional[RiskScorer] = None  # overrides defaults.risk_scorer for this agent

    @field_validator("action_types", "always_review")
    @classmethod
    def _types(cls, v: list[str]) -> list[str]:
        bad = [t for t in v if t not in ACTION_TYPES]
        if bad:
            raise PolicyValidationError(f"unknown action types {bad}; allowed: {list(ACTION_TYPES)}")
        return v

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            try:
                ZoneInfo(v)
            except (ZoneInfoNotFoundError, ValueError) as e:
                raise PolicyValidationError(f"unknown timezone {v!r}") from e
        return v


class EffectiveAgent(BaseModel):
    """An agent's policy with tenant defaults applied; what the engine reads."""

    model_config = ConfigDict(frozen=True)
    agent_id: str
    policy: AgentPolicy
    currency: str
    timezone: str
    intents: Literal["required", "optional"]
    hold_timeout_minutes: int
    pending_timeout_minutes: int
    risk_scorer: RiskScorer


class Policy(Strict):
    version: int = Field(ge=1)
    tenant: str
    defaults: Defaults = Defaults()
    approvers: list[Approver] = []
    rules: Rules = Rules()
    tenant_budgets: Optional[TenantBudgets] = None
    agents: dict[str, AgentPolicy]

    @model_validator(mode="after")
    def _validate(self):
        if not self.agents:
            raise PolicyValidationError("policy defines no agents")
        if self.tenant_budgets is not None:
            zones = {ap.timezone or self.defaults.timezone for ap in self.agents.values()}
            if len(zones) > 1:
                raise PolicyValidationError(f"tenant_budgets need one time zone for every agent; found {sorted(zones)}")
        ids = [a.id for a in self.approvers]
        if len(ids) != len(set(ids)):
            raise PolicyValidationError("duplicate approver ids")
        for a in self.approvers:
            for agent in a.owner_of:
                if agent not in self.agents:
                    raise PolicyValidationError(f"approver {a.id} owns unknown agent {agent!r}")
        self._check_satisfiable()
        return self

    def _check_satisfiable(self) -> None:
        """FR-25: reject a policy under which some amount could never be approved.

        The largest amount that can reach a hold is the largest per_transaction ceiling
        among agents (unbounded if any agent has none). For each agent, the approvers who
        are not its owners must be able to approve up to that ceiling, alone or as a pair.
        """
        if not self.approvers:
            raise PolicyValidationError("policy has no approvers, so no hold could ever be resolved")
        tao = self.rules.two_approvers_over
        for agent_id, ap in self.agents.items():
            ceiling = ap.per_transaction  # None = unbounded
            eligible = [a for a in self.approvers if agent_id not in a.owner_of]
            if not eligible:
                raise PolicyValidationError(f"every approver owns agent {agent_id!r}; its holds could never be resolved")

            def can_cover(a: Approver) -> bool:
                return a.max_amount is None or (ceiling is not None and a.max_amount >= ceiling)

            if not any(can_cover(a) for a in eligible):
                raise PolicyValidationError(
                    f"no approver not owning {agent_id!r} can approve its per_transaction ceiling ({ceiling}); "
                    "give one approver max_amount: null or raise their max_amount"
                )
            needs_pair = tao is not None and (ceiling is None or ceiling > tao)
            if needs_pair and len(eligible) < 2:
                raise PolicyValidationError(
                    f"two_approvers_over={tao} but agent {agent_id!r} has fewer than two eligible approvers"
                )

    def agent(self, agent_id: str) -> Optional[EffectiveAgent]:
        return effective_agent(self, agent_id)

    def eligible_approvers(self, agent_id: str, amount: int) -> tuple[list[Approver], int]:
        """Approvers who may take part in resolving a hold on (agent, amount), and how many are needed."""
        tao = self.rules.two_approvers_over
        required = 2 if (tao is not None and amount > tao) else 1
        not_owner = [a for a in self.approvers if agent_id not in a.owner_of]
        if required == 1:
            return [a for a in not_owner if a.max_amount is None or a.max_amount >= amount], 1
        return not_owner, 2


def effective_agent(policy: Policy, agent_id: str) -> Optional[EffectiveAgent]:
    ap = policy.agents.get(agent_id)
    if ap is None:
        return None
    d = policy.defaults
    return EffectiveAgent(
        agent_id=agent_id,
        policy=ap,
        currency=ap.currency or d.currency,
        timezone=ap.timezone or d.timezone,
        intents=ap.intents or d.intents,
        hold_timeout_minutes=ap.hold_timeout_minutes or d.hold_timeout_minutes,
        pending_timeout_minutes=ap.pending_timeout_minutes or d.pending_timeout_minutes,
        risk_scorer=ap.risk_scorer or d.risk_scorer,
    )
