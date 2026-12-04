"""Concurrency against a live server (real HTTP, real row locks) and the SDK end to end."""
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import uvicorn

from intentguard.testing import Harness
from intentguard_sdk import CustomAdapter, IntentGuard, ServiceUnavailable, SpendDenied
from intentguard_sdk.adapters import RailResult


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live(hp):
    """The harness's app served by uvicorn in a thread; yields (harness, base_url)."""
    port = _free_port()
    config = uvicorn.Config(hp.app, host="127.0.0.1", port=port, log_level="warning", workers=1)
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        try:
            httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1)
            break
        except Exception:
            time.sleep(0.05)
    yield hp, f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(timeout=5)


def test_100_parallel_decisions_never_exceed_the_budget(live):
    hp, url = live
    H = hp.H
    with httpx.Client(base_url=url, timeout=30) as c:
        def one(i: int) -> str:
            r = c.post("/v1/decisions", json={"agent_id": "load-test-bot", "action_type": "payment", "amount": 10000,
                                              "currency": "USD", "counterparty": "loadtest", "rail": "custom",
                                              "idempotency_key": f"par-{i}"}, headers=H)
            return r.json()["outcome"]
        with ThreadPoolExecutor(max_workers=32) as ex:
            outcomes = list(ex.map(one, range(100)))
    assert outcomes.count("allow") == 10 and outcomes.count("deny") == 90
    led = hp.ledger("load-test-bot")
    assert led["daily"]["pending"] == 100000 and led["daily"]["consumed"] == 100000


def test_same_key_in_parallel_yields_one_decision(live):
    hp, url = live
    it = hp.intent()
    with httpx.Client(base_url=url, timeout=30) as c:
        def one(_: int) -> str:
            r = c.post("/v1/decisions", json={"agent_id": "travel-bot", "intent_id": it["intent_id"], "action_type": "booking",
                                              "amount": 41000, "currency": "USD", "counterparty": "united.com", "rail": "custom",
                                              "idempotency_key": "same-key"}, headers=hp.H)
            return r.json()["decision_id"]
        with ThreadPoolExecutor(max_workers=10) as ex:
            ids = set(ex.map(one, range(10)))
    assert len(ids) == 1 and hp.ledger()["daily"]["pending"] == 41000


def test_sdk_round_trip(live, tmp_path):
    hp, url = live
    ig = IntentGuard(api_key=hp.admin_key, agent_id="travel-bot", base_url=url, journal_path=str(tmp_path / "j"))
    intent = ig.register_intent("Book SFO->NYC", 90000, "USD", ["united.com", "marriott.com"], counterparties_closed=True)
    d = ig.decide("booking", 41000, "USD", "united.com", "ua-1", intent_id=intent.id, metadata={"dates": ["2026-12-12", "2026-12-14"]})
    assert d.allowed and d.receipt_id
    paid = []
    adapter = CustomAdapter(lambda action, decision: (paid.append(action["amount"]), RailResult("ch_1", action["amount"]))[1])
    done = ig.execute(d, adapter, {"amount": 41000, "merchant": "united.com"})
    assert done.state == "captured" and paid == [41000]
    held = ig.decide("booking", 41000, "USD", "united.com", "ua-2", intent_id=intent.id, metadata={"dates": ["2026-12-12", "2026-12-14"]})
    assert held.outcome == "hold"
    hp.resolve(held.approval["id"], "amudhan@acme.com")
    resolved = ig.wait_for_approval(held.id, timeout=5, poll=0.1)
    assert resolved.allowed and resolved.state == "pending"
    denied = ig.decide("booking", 30000, "USD", "united.com", "ua-3", intent_id=intent.id)
    assert denied.outcome == "deny"
    with pytest.raises(SpendDenied):
        ig.execute(denied, adapter, {})


def test_sdk_degraded_mode_journals_and_syncs(live, tmp_path, clock):
    hp, url = live
    dead = f"http://127.0.0.1:{_free_port()}"
    jp = str(tmp_path / "degraded.journal")
    # Without a fallback the SDK fails closed with ServiceUnavailable.
    ig = IntentGuard(api_key=hp.admin_key, agent_id="load-test-bot", base_url=dead, retries=1, journal_path=jp, fallback={})
    with pytest.raises(ServiceUnavailable):
        ig.decide("payment", 10000, "USD", "loadtest", "out-1")
    # With local_ceiling the SDK decides locally, journals, and syncs when the service is back.
    ig = IntentGuard(api_key=hp.admin_key, agent_id="load-test-bot", base_url=dead, retries=1, journal_path=jp,
                     fallback={"mode": "local_ceiling", "per_transaction": 15000, "outage_total": 20000})
    a = ig.decide("payment", 10000, "USD", "loadtest", "out-1")
    b = ig.decide("payment", 16000, "USD", "loadtest", "out-2")
    c = ig.decide("payment", 10000, "USD", "loadtest", "out-3")
    d = ig.decide("payment", 10000, "USD", "loadtest", "out-4")
    assert (a.outcome, b.outcome, c.outcome, d.outcome) == ("allow", "deny", "allow", "deny")
    assert all(x.degraded for x in (a, b, c, d))
    ig.base_url = url
    ig._client = httpx.Client(base_url=url, timeout=5)
    out = ig.sync()
    assert out == {"recorded": 4, "skipped": 0}
    assert ig.sync() == {"recorded": 0, "skipped": 0}
    from datetime import datetime, timezone
    clock.set(datetime.now(timezone.utc))  # synced decisions land in the window of their real decided_at
    led = hp.ledger("load-test-bot")
    assert led["daily"]["pending"] == 20000
    exp = hp.export()
    degraded = [r for r in exp["receipts"] if r["kind"] == "decision" and r.get("degraded")]
    assert len(degraded) == 4
