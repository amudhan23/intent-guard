"""Stripe Issuing adapter, test mode (FR-37). Runs in the customer's environment with the
customer's own Stripe key; the IntentGuard service never sees it (FR-35, FR-38).

For each agent the adapter keeps one virtual card (created lazily, remembered in a small
mapping you can persist), sets the card's per-authorization spending limit to exactly the
approved amount, then creates and captures a test-mode authorization. In live mode the
authorization comes from the real merchant; the spending control is what makes the card
unable to spend more than IntentGuard approved.

    adapter = StripeIssuingAdapter(api_key="sk_test_...", cardholder_id="ich_...")
    ig.execute(decision, adapter, {"agent_id": "travel-bot", "amount": 41000, "currency": "usd",
                                   "merchant": {"name": "United", "category": "airlines_air_carriers"}})
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional

from .adapters import RailResult


class StripeIssuingAdapter:
    rail = "stripe_issuing"

    def __init__(self, api_key: Optional[str] = None, cardholder_id: Optional[str] = None, currency: str = "usd",
                 card_map_path: Optional[str] = None, stripe_module: Any = None, cardholder: Optional[dict] = None):
        if stripe_module is None:
            import stripe as stripe_module  # type: ignore[no-redef]
        self.stripe = stripe_module
        self.stripe.api_key = api_key or os.environ.get("STRIPE_SECRET_KEY")
        if not self.stripe.api_key:
            raise ValueError("a Stripe secret key is required (api_key or STRIPE_SECRET_KEY)")
        if not str(self.stripe.api_key).startswith("sk_test_"):
            raise ValueError("Phase 3 ships Stripe Issuing in test mode only; use an sk_test_ key")
        self.currency = currency
        self.cardholder_id = cardholder_id
        self._cardholder_spec = cardholder or {"name": "IntentGuard Agents", "email": "agents@example.com", "type": "company",
                                              "billing": {"address": {"line1": "1 Agent Way", "city": "San Francisco", "state": "CA",
                                                                      "postal_code": "94105", "country": "US"}}}
        self.card_map_path = card_map_path
        self._cards: dict[str, str] = {}
        if card_map_path and os.path.exists(card_map_path):
            with open(card_map_path, encoding="utf-8") as f:
                self._cards = json.load(f)

    # ------------------------------------------------------------------ cards

    def _save_map(self) -> None:
        if self.card_map_path:
            with open(self.card_map_path, "w", encoding="utf-8") as f:
                json.dump(self._cards, f)

    def _ensure_cardholder(self) -> str:
        if not self.cardholder_id:
            ch = self.stripe.issuing.Cardholder.create(**self._cardholder_spec)
            self.cardholder_id = ch["id"]
        return self.cardholder_id

    def card_for(self, agent_id: str) -> str:
        """One scoped virtual card per agent, reused across decisions (FR-37)."""
        if agent_id in self._cards:
            return self._cards[agent_id]
        card = self.stripe.issuing.Card.create(
            cardholder=self._ensure_cardholder(), currency=self.currency, type="virtual", status="active",
            metadata={"intentguard_agent": agent_id},
            spending_controls={"spending_limits": [{"amount": 1, "interval": "per_authorization"}]},
        )
        self._cards[agent_id] = card["id"]
        self._save_map()
        return card["id"]

    def set_limit(self, card_id: str, amount: int, decision_id: Optional[str] = None, intent_id: Optional[str] = None,
                  agent_id: Optional[str] = None) -> None:
        """The card may authorize at most the approved amount, once (per_authorization), until the next decision.

        The card's metadata names the decision the next authorization belongs to, so a tenant that also
        points Stripe's real-time authorization webhook at IntentGuard (v2.1) gets that authorization
        attached to this decision instead of evaluated a second time."""
        params: dict[str, Any] = {"spending_controls": {"spending_limits": [{"amount": max(amount, 1), "interval": "per_authorization"}]}}
        if decision_id is not None or intent_id is not None or agent_id is not None:
            params["metadata"] = {k: v for k, v in (("intentguard_agent", agent_id), ("intentguard_decision", decision_id or ""),
                                                   ("intentguard_intent", intent_id or "")) if v is not None}
        self.stripe.issuing.Card.modify(card_id, **params)

    # ------------------------------------------------------------------ RailAdapter

    def authorize(self, action: dict, decision: dict) -> RailResult:
        agent_id = action.get("agent_id") or (decision.get("action") or {}).get("agent_id") or "agent"
        amount = int(action.get("amount") or 0)
        approved = int((decision.get("rail") or {}).get("authorized_amount") or amount)
        if amount > approved:
            raise ValueError(f"action amount {amount} exceeds the approved amount {approved}")
        card_id = self.card_for(agent_id)
        self.set_limit(card_id, approved, decision_id=decision.get("decision_id"),
                       intent_id=action.get("intent_id") or (decision.get("action") or {}).get("intent_id"), agent_id=agent_id)
        merchant = action.get("merchant") or {}
        auth = self.stripe.issuing.Authorization.TestHelpers.create(
            amount=amount, currency=action.get("currency", self.currency).lower(), card=card_id,
            merchant_data={"name": merchant.get("name", action.get("counterparty", "merchant"))[:100],
                           "category": merchant.get("category", "miscellaneous_general_services"),
                           "city": merchant.get("city", "San Francisco"), "country": merchant.get("country", "US")},
        )
        if not auth.get("approved", False):
            return RailResult(rail_ref=auth["id"], amount=0, status="failed")
        captured = self.stripe.issuing.Authorization.TestHelpers.capture(auth["id"], capture_amount=amount)
        return RailResult(rail_ref=captured["id"], amount=amount, status="captured")

    def capture(self, rail_ref: str, amount: int) -> RailResult:
        captured = self.stripe.issuing.Authorization.TestHelpers.capture(rail_ref, capture_amount=amount)
        return RailResult(rail_ref=captured["id"], amount=amount, status="captured")

    def void(self, rail_ref: str) -> None:
        self.stripe.issuing.Authorization.TestHelpers.reverse(rail_ref)

    def status(self, rail_ref: str) -> str:
        auth = self.stripe.issuing.Authorization.retrieve(rail_ref)
        return str(auth.get("status", "unknown"))
