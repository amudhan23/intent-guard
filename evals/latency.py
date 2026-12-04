"""Latency over N decisions through the SDK against a live server (PRD section 8).

    python -m evals.latency --url http://localhost:8080 --api-key ig_admin_... [--n 1000]

Uses load-test-bot from the example policy (intents optional) with a raised daily budget
so every decision takes the full deterministic path and most come back allow.
"""
from __future__ import annotations

import argparse
import os
import statistics
import time

import yaml

from intentguard.testing import EXAMPLE_POLICY
from intentguard_sdk import IntentGuard


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=os.environ.get("IG_URL", "http://localhost:8080"))
    ap.add_argument("--api-key", default=os.environ.get("IG_API_KEY"))
    ap.add_argument("--n", type=int, default=1000)
    ap.add_argument("--publish", action="store_true", help="publish a latency policy version first (needs an admin key)")
    args = ap.parse_args()
    if not args.api_key:
        raise SystemExit("--api-key or IG_API_KEY is required")
    ig = IntentGuard(api_key=args.api_key, agent_id="load-test-bot", base_url=args.url, fallback={})
    if args.publish:
        import httpx
        c = httpx.Client(base_url=args.url, headers={"authorization": f"Bearer {args.api_key}"}, timeout=10)
        pol = yaml.safe_load(EXAMPLE_POLICY.read_text())
        pol["tenant"] = c.get("/v1/tenant").json()["tenant_id"]
        latest = max([p["version"] for p in c.get("/v1/policies").json()["policies"]] or [0])
        pol["version"] = latest + 1
        pol["agents"]["load-test-bot"]["budgets"]["daily"] = 10 ** 12
        pol["agents"]["load-test-bot"]["per_transaction"] = 10 ** 9
        pol["agents"]["load-test-bot"]["duplicates"] = None
        pol["rules"]["out_of_hours"] = None  # measure the allow path whatever the wall clock says
        c.put("/v1/policies", json={"source": yaml.safe_dump(pol, sort_keys=False)}).raise_for_status()
        c.post(f"/v1/policies/{pol['version']}/publish").raise_for_status()
    run = str(int(time.time()))
    lat = []
    outcomes: dict[str, int] = {}
    for i in range(args.n):
        t0 = time.perf_counter()
        d = ig.decide("payment", 1000 + i, "USD", "loadtest", f"lat-{run}-{i}")
        lat.append(time.perf_counter() - t0)
        outcomes[d.outcome] = outcomes.get(d.outcome, 0) + 1
    lat.sort()
    p = lambda q: lat[min(len(lat) - 1, int(q * len(lat)))] * 1000  # noqa: E731
    print(f"n={len(lat)} outcomes={outcomes}")
    print(f"p50 {p(0.5):.1f} ms  p95 {p(0.95):.1f} ms  p99 {p(0.99):.1f} ms  max {lat[-1] * 1000:.1f} ms  mean {statistics.mean(lat) * 1000:.1f} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
