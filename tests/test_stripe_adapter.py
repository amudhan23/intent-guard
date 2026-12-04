"""Stripe Issuing adapter against a fake stripe module (no network)."""
import types

import pytest

from intentguard_sdk.stripe_issuing import StripeIssuingAdapter


class FakeStripe:
    """Records every call and enforces the per-authorization spending limit like Issuing would."""

    def __init__(self):
        self.api_key = None
        self.calls = []
        self.cards = {}
        self.limits = {}
        self.auths = {}
        self.n = 0
        fs = self

        class Cardholder:
            @staticmethod
            def create(**p):
                fs.calls.append(("cardholder.create", p))
                return {"id": "ich_1"}

        class Card:
            @staticmethod
            def create(**p):
                fs.n += 1
                cid = f"ic_{fs.n}"
                fs.cards[cid] = p
                fs.limits[cid] = p["spending_controls"]["spending_limits"][0]["amount"]
                fs.calls.append(("card.create", cid, p["metadata"]))
                return {"id": cid}

            @staticmethod
            def modify(cid, **p):
                fs.limits[cid] = p["spending_controls"]["spending_limits"][0]["amount"]
                if "metadata" in p:
                    fs.cards[cid]["metadata"] = {**fs.cards[cid].get("metadata", {}), **p["metadata"]}
                fs.calls.append(("card.modify", cid, fs.limits[cid]))
                return {"id": cid}

        class TestHelpers:
            @staticmethod
            def create(**p):
                fs.n += 1
                aid = f"iauth_{fs.n}"
                approved = p["amount"] <= fs.limits[p["card"]]
                fs.auths[aid] = {"id": aid, "approved": approved, "status": "pending" if approved else "closed", **p}
                fs.calls.append(("auth.create", aid, p["amount"], approved))
                return fs.auths[aid]

            @staticmethod
            def capture(aid, **p):
                fs.auths[aid]["status"] = "closed"
                fs.calls.append(("auth.capture", aid, p["capture_amount"]))
                return fs.auths[aid]

            @staticmethod
            def reverse(aid):
                fs.calls.append(("auth.reverse", aid))

        class Authorization:
            @staticmethod
            def retrieve(aid):
                return fs.auths[aid]

        Authorization.TestHelpers = TestHelpers

        self.issuing = types.SimpleNamespace(Cardholder=Cardholder, Card=Card, Authorization=Authorization)


def test_requires_test_key():
    with pytest.raises(ValueError):
        StripeIssuingAdapter(api_key="sk_live_x", stripe_module=FakeStripe())


def test_card_per_agent_limit_equals_approved_amount_and_capture(tmp_path):
    fs = FakeStripe()
    ad = StripeIssuingAdapter(api_key="sk_test_x", stripe_module=fs, card_map_path=str(tmp_path / "cards.json"))
    decision = {"decision_id": "dec_1", "outcome": "allow", "rail": {"authorized_amount": 41000}}
    res = ad.authorize({"agent_id": "travel-bot", "amount": 41000, "currency": "USD", "counterparty": "united.com",
                        "merchant": {"name": "United", "category": "airlines_air_carriers"}}, decision)
    assert res.status == "captured" and res.amount == 41000 and res.rail_ref.startswith("iauth_")
    assert fs.limits[ad.card_for("travel-bot")] == 41000
    assert fs.cards[ad.card_for("travel-bot")]["metadata"]["intentguard_decision"] == "dec_1"   # v2.1: the webhook attaches to it
    kinds = [c[0] for c in fs.calls]
    assert kinds == ["cardholder.create", "card.create", "card.modify", "auth.create", "auth.capture"]
    # second decision for the same agent reuses the card and resets the limit
    decision2 = {"decision_id": "dec_2", "outcome": "allow", "rail": {"authorized_amount": 5000}}
    res2 = ad.authorize({"agent_id": "travel-bot", "amount": 5000, "currency": "USD", "counterparty": "lyft.com"}, decision2)
    assert res2.status == "captured" and [c[0] for c in fs.calls].count("card.create") == 1
    # a different agent gets its own card
    ad.authorize({"agent_id": "ops-bot", "amount": 100, "currency": "USD", "counterparty": "x"}, {"rail": {"authorized_amount": 100}})
    assert [c[0] for c in fs.calls].count("card.create") == 2
    # the card map persisted
    ad2 = StripeIssuingAdapter(api_key="sk_test_x", stripe_module=FakeStripe(), card_map_path=str(tmp_path / "cards.json"))
    assert ad2.card_for("travel-bot") == ad.card_for("travel-bot")


def test_amount_above_approved_is_refused_before_touching_stripe():
    fs = FakeStripe()
    ad = StripeIssuingAdapter(api_key="sk_test_x", stripe_module=fs)
    with pytest.raises(ValueError):
        ad.authorize({"agent_id": "a", "amount": 50000, "currency": "USD"}, {"rail": {"authorized_amount": 41000}})
    assert fs.calls == []


def test_declined_authorization_reports_failed():
    fs = FakeStripe()
    ad = StripeIssuingAdapter(api_key="sk_test_x", stripe_module=fs)
    card = ad.card_for("a")
    fs.issuing.Card.modify = lambda cid, **p: fs.calls.append(("card.modify-noop", cid)) or {"id": cid}  # limit stays at 1
    res = ad.authorize({"agent_id": "a", "amount": 41000, "currency": "USD"}, {"rail": {"authorized_amount": 41000}})
    assert res.status == "failed" and res.amount == 0 and fs.limits[card] == 1
