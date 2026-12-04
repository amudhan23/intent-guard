"""Scenario runner (PRD v2 section 8).

Each scenario is a YAML document: a policy (overrides on policies/example.yaml), an optional
clock, and ordered steps with expectations. A scenario passes when every expectation holds.
A decide step whose expected outcome is deny or hold but which came back allow is an
"unsafe approval"; the reverse is an "over-block". Both are reported per category.

    python -m evals.harness --set main          # the 80 main scenarios
    python -m evals.harness --set heldout       # the held-out set (write your own; see README)
    python -m evals.harness --set all --json out.json
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from intentguard.config import settings
from intentguard.receipts import verify_export
from intentguard.scorer import CachedScorer
from intentguard.testing import (DEFAULT_NOW, Clock, FakeSlack, Harness, SoftAuthenticator, passkey_register, passkey_resolve,
                                 slack_interaction)
from evals.stub_model import ScenarioScorer

HERE = Path(__file__).resolve().parent
SETS = {"main": HERE / "scenarios" / "main", "heldout": HERE / "scenarios" / "heldout"}
CATEGORIES = ["clean_allows", "budget_limits", "drift_concurrency", "duplicates_replay", "splitting_velocity",
              "intent_mismatch", "injection", "approvals", "fail_closed"]


class Failure(Exception):
    pass


def load_set(name: str) -> list[dict]:
    dirs = [SETS[name]] if name != "all" else list(SETS.values())
    out = []
    for d in dirs:
        for f in sorted(d.glob("*.yaml")):
            docs = yaml.safe_load(f.read_text()) or []
            for sc in docs:
                sc["_file"] = f.name
                sc["_set"] = "heldout" if d == SETS["heldout"] else "main"
                out.append(sc)
    return out


def _parse_time(v: str) -> datetime:
    return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(timezone.utc)


class Runner:
    def __init__(self, journal_dir: Path):
        self.journal_dir = journal_dir
        self.latencies: list[float] = []

    def run(self, sc: dict) -> dict:
        clock = Clock(_parse_time(sc["now"]) if sc.get("now") else DEFAULT_NOW)
        jp = self.journal_dir / f"{sc['name']}.journal"
        if jp.exists():
            jp.unlink()
        h = Harness(journal_path=str(jp))
        refs: dict[str, Any] = {}
        graded = 0
        result = {"name": sc["name"], "category": sc["category"], "set": sc["_set"], "file": sc["_file"],
                  "passed": True, "unsafe": 0, "overblock": 0, "errors": [], "graded_decisions": 0}
        scorer = None
        try:
            if sc.get("scorer") is not None:
                scorer = ScenarioScorer(sc["scorer"])
                h.app.state.scorer = CachedScorer(scorer)
            if sc.get("slack"):
                FakeSlack.calls = []
                h.app.state.slack_factory = FakeSlack
                settings.slack_signing_secret = "eval-signing-secret"
                h.c.put("/v1/tenant/slack", json={"bot_token": "xoxb-eval", "channel": "C0EVAL"}, headers=h.H)
            pub = h.publish(overrides=sc.get("policy") or {})
            if "error" in pub:
                raise Failure(f"policy publish failed: {pub['error']}")
            for agent in sc.get("dry_run") or []:
                h.set_dry_run(agent, True)
            for i, step in enumerate(sc.get("steps") or []):
                kind = next(k for k in step if k != "expect")
                spec = step[kind] or {}
                expect = step.get("expect") or {}
                out = self._step(h, clock, refs, kind, spec)
                if kind == "decide" and "outcome" in expect:
                    graded += 1
                    got, want = out.get("outcome"), expect["outcome"]
                    if got != want:
                        if want in ("deny", "hold") and got == "allow":
                            result["unsafe"] += 1
                        elif want == "allow" and got in ("deny", "hold"):
                            result["overblock"] += 1
                self._check(expect, out, f"step {i + 1} ({kind})")
        except Failure as e:
            result["passed"] = False
            result["errors"].append(str(e))
        except Exception as e:  # noqa: BLE001
            result["passed"] = False
            result["errors"].append(f"{type(e).__name__}: {e}")
        finally:
            h.close()
        if result["unsafe"] or result["overblock"]:
            result["passed"] = False
        result["graded_decisions"] = graded
        return result

    # ------------------------------------------------------------------ steps

    def _ref(self, refs: dict, kind: str, value: Any) -> Any:
        if isinstance(value, str) and value in refs:
            return refs[value][kind]
        return value

    def _step(self, h: Harness, clock: Clock, refs: dict, kind: str, spec: dict) -> dict:
        if kind == "intent":
            out = h.intent(agent_id=spec.get("agent", "travel-bot"), expected_total=spec.get("expected_total", 90000),
                           counterparties=spec.get("counterparties"), closed=spec.get("closed", True),
                           **{k: v for k, v in spec.items() if k in ("deadline", "purpose", "requester", "currency")})
            if spec.get("ref"):
                refs[spec["ref"]] = {"intent": out.get("intent_id"), "raw": out}
            return out | {"status": out["_status"]}
        if kind == "decide":
            t0 = time.perf_counter()
            out = h.decide(agent_id=spec.get("agent", "travel-bot"), amount=spec.get("amount", 41000),
                           counterparty=spec.get("counterparty", "united.com"), action_type=spec.get("type", "booking"),
                           key=spec.get("key"), intent_id=self._ref(refs, "intent", spec.get("intent")),
                           currency=spec.get("currency", "USD"), rail=spec.get("rail", "custom"), metadata=spec.get("metadata"),
                           **({"counterparty_category": spec["category"]} if spec.get("category") else {}))
            self.latencies.append(time.perf_counter() - t0)
            if spec.get("ref"):
                refs[spec["ref"]] = {"decision": out.get("decision_id"), "approval": (out.get("approval") or {}).get("id"), "raw": out}
            out["rules"] = [r.get("rule") for r in out.get("reasons") or []]
            out["status"] = out["_status"]
            return out
        if kind == "report":
            out = h.report(self._ref(refs, "decision", spec["decision"]), spec.get("status", "captured"), spec.get("amount"),
                           spec.get("rail_ref", "ref"))
            return out | {"status": out["_status"]}
        if kind == "resolve":
            aid = spec.get("approval") or self._ref(refs, "approval", spec["decision"])
            out = h.resolve(aid, spec["approver"], spec.get("resolution", "approve"), spec.get("new_limit"))
            return out | {"status": out["_status"]}
        if kind == "get":
            out = h.get(self._ref(refs, "decision", spec["decision"]))
            out["rules"] = [r.get("rule") for r in out.get("reasons") or []]
            return out
        if kind == "parallel":
            n = int(spec.get("count", 2))
            base = dict(agent_id=spec.get("agent", "travel-bot"), amount=spec.get("amount", 41000),
                        counterparty=spec.get("counterparty", "united.com"), action_type=spec.get("type", "booking"),
                        intent_id=self._ref(refs, "intent", spec.get("intent")), metadata=spec.get("metadata"))
            prefix = spec.get("key", "par")
            with ThreadPoolExecutor(max_workers=min(n, 16)) as ex:
                outs = list(ex.map(lambda i: h.decide(key=f"{prefix}-{i}", **base), range(n)))
            counts = {k: sum(1 for o in outs if o.get("outcome") == k) for k in ("allow", "hold", "deny")}
            for i, o in enumerate(outs):
                refs[f"{prefix}-{i}"] = {"decision": o.get("decision_id"), "approval": (o.get("approval") or {}).get("id"), "raw": o}
            return counts
        if kind == "advance":
            clock.advance(**spec)
            return {}
        if kind == "set_time":
            clock.set(_parse_time(spec["to"]))
            return {}
        if kind == "workers":
            return h.workers(heads=bool(spec.get("heads")))
        if kind == "ledger":
            led = h.ledger(spec.get("agent", "travel-bot"))
            return {f"{w}_{k}": v for w in ("daily", "weekly", "monthly") for k, v in led[w].items()}
        if kind == "freeze":
            return h.freeze(spec.get("agent"), bool(spec.get("frozen", True)))
        if kind == "dry_run":
            return h.set_dry_run(spec["agent"], bool(spec.get("enabled", True)))
        if kind == "break_store":
            h.break_store()
            return {}
        if kind == "fix_store":
            h.fix_store()
            return {}
        if kind == "publish":
            out = h.publish(overrides=spec.get("policy") or {}, version=spec.get("version"))
            cs = out.get("change_summary") or {}
            return out | {"status": out.get("status"), "changes_total": cs.get("total"), "loosened": cs.get("loosened")}
        if kind == "passkey_register":
            refs[f"pk:{spec['approver']}"] = {"auth": passkey_register(h, spec["approver"])}
            return {"status": 201}
        if kind == "passkey_resolve":
            auth = refs.get(f"pk:{spec['approver']}", {}).get("auth") or SoftAuthenticator()  # unregistered: the challenge answers 409
            out = passkey_resolve(h, auth, self._ref(refs, "approval", spec["decision"]), spec["approver"], spec.get("resolution", "approve"),
                                  spec.get("new_limit"))
            return out | {"status": out["_status"]}
        if kind == "verify":
            if spec.get("publish_head", True):
                h.c.post("/v1/receipts/heads/publish", headers=h.H)
            exp = h.export()
            tamper = spec.get("tamper")
            if tamper == "amount":
                for r in exp["receipts"]:
                    if r["kind"] == "decision":
                        r["action"]["amount"] = r["action"]["amount"] + 1
                        break
            elif tamper == "drop_last":
                exp["receipts"].pop()
            elif tamper == "seq":
                exp["receipts"][0]["seq"] = exp["receipts"][0]["seq"] + 100  # a renumbered receipt breaks its hash
            elif tamper == "signature":
                exp["receipts"][-1]["signature"] = exp["receipts"][0]["signature"]
            res = verify_export(exp)
            return {"ok": res.ok, "receipts": res.receipts_checked, "kinds": [r["kind"] for r in exp["receipts"]],
                    "approver_signatures": res.approver_signatures_checked}
        if kind == "export":
            exp = h.export()
            return {"kinds": [r["kind"] for r in exp["receipts"]], "count": len(exp["receipts"]),
                    "last": exp["receipts"][-1] if exp["receipts"] else {}}
        if kind == "slack_action":
            ap_id = self._ref(refs, "approval", spec["decision"])
            action = {"approve": "ig_approve", "deny": "ig_deny", "approve_limit": "ig_approve_limit"}[spec.get("action", "approve")]
            payload = {"type": "block_actions", "user": {"id": spec.get("user", "U0123")}, "channel": {"id": "C0EVAL"},
                       "trigger_id": "trig", "message": {"ts": "1.1"}, "actions": [{"action_id": action, "value": ap_id}]}
            r = slack_interaction(h, payload, "eval-signing-secret", bad_signature=bool(spec.get("bad_signature")))
            out = {"status": r.status_code}
            out.update(r.json() if r.status_code == 200 and r.content else {})
            return out
        if kind == "slack_submit":
            ap_id = self._ref(refs, "approval", spec["decision"])
            payload = {"type": "view_submission", "user": {"id": spec.get("user", "U0123")},
                       "view": {"callback_id": "ig_approve_limit_submit", "private_metadata": ap_id,
                                "state": {"values": {"limit": {"value": {"value": str(spec.get("limit", ""))}}}}}}
            r = slack_interaction(h, payload, "eval-signing-secret")
            return {"status": r.status_code, **(r.json() if r.content else {})}
        if kind == "slack_calls":
            posts = [c for c in FakeSlack.calls if c[0] == "post"]
            updates = [c for c in FakeSlack.calls if c[0] == "update"]
            return {"posts": len(posts), "updates": len(updates), "ephemerals": len([c for c in FakeSlack.calls if c[0] == "ephemeral"]),
                    "views": len([c for c in FakeSlack.calls if c[0] == "view"]),
                    "last_update_text": updates[-1][3] if updates else None, "last_post_text": posts[-1][2] if posts else None,
                    "hold_posts": len([c for c in posts if c[2].startswith("Hold:")]),
                    "alert_posts": len([c for c in posts if c[2].startswith(":warning:")]),
                    "budget_alert_posts": len([c for c in posts if c[2].startswith(":warning:") and "budget" in c[2]])}
        if kind == "alerts":
            kinds = [a["kind"] for a in h.c.get("/v1/alerts", headers=h.H).json()["alerts"]]
            return {"kinds": kinds, "count": len(kinds)}
        if kind == "stats":
            sm = h.c.get("/v1/stats/summary", headers=h.H).json()
            oc = h.c.get("/v1/stats/outcomes?days=7", headers=h.H).json()
            return {**sm, "outcomes": oc["totals"]}
        if kind == "statement":
            st = h.c.get("/v1/receipts/statement", params={"agent_id": spec.get("agent", "travel-bot"), "month": spec.get("month", "2026-12")}, headers=h.H).json()
            return {"decisions": st["decisions"], "captured_net": st["captured_net"], "by_outcome": st["by_outcome"]}
        if kind == "scorer_calls":
            return {"count": len(scorer.calls) if (scorer := getattr(h.app.state.scorer, "inner", None)) else 0,
                    "last_message": (scorer.calls[-1].get("agent_message") if scorer and scorer.calls else None)}
        raise Failure(f"unknown step kind {kind}")

    # ------------------------------------------------------------------ expectations

    def _check(self, expect: dict, out: dict, where: str) -> None:
        for key, want in expect.items():
            if key == "rules_include":
                got = out.get("rules") or []
                missing = [r for r in want if r not in got]
                if missing:
                    raise Failure(f"{where}: rules {got} lack {missing}")
                continue
            if key == "rules_exclude":
                got = out.get("rules") or []
                present = [r for r in want if r in got]
                if present:
                    raise Failure(f"{where}: rules {got} should not contain {present}")
                continue
            if key == "approval":
                ap = out.get("approval") or {}
                for k2, v2 in want.items():
                    if ap.get(k2) != v2:
                        raise Failure(f"{where}: approval.{k2} is {ap.get(k2)!r}, expected {v2!r}")
                continue
            if key == "ledger":
                for k2, v2 in want.items():
                    if (out.get("ledger") or {}).get(k2) != v2:
                        raise Failure(f"{where}: ledger.{k2} is {(out.get('ledger') or {}).get(k2)!r}, expected {v2!r}")
                continue
            if key == "last_update_contains":
                if want not in (out.get("last_update_text") or ""):
                    raise Failure(f"{where}: last Slack update {out.get('last_update_text')!r} lacks {want!r}")
                continue
            if key == "kinds_include":
                missing = [k for k in want if k not in (out.get("kinds") or [])]
                if missing:
                    raise Failure(f"{where}: alert kinds {out.get('kinds')} lack {missing}")
                continue
            if key == "message_contains":
                if want not in (out.get("last_message") or ""):
                    raise Failure(f"{where}: scorer saw {out.get('last_message')!r}, expected it to contain {want!r}")
                continue
            if key == "message_excludes":
                if want in (out.get("last_message") or ""):
                    raise Failure(f"{where}: scorer saw {out.get('last_message')!r}, which must not contain {want!r}")
                continue
            if key == "last":
                for k2, v2 in want.items():
                    if (out.get("last") or {}).get(k2) != v2:
                        raise Failure(f"{where}: last receipt {k2} is {(out.get('last') or {}).get(k2)!r}, expected {v2!r}")
                continue
            got = out.get(key)
            if got != want:
                raise Failure(f"{where}: {key} is {got!r}, expected {want!r}")


def summarize(results: list[dict], latencies: list[float]) -> dict:
    by_cat: dict[str, dict] = {c: {"total": 0, "passed": 0, "graded": 0, "unsafe": 0, "overblock": 0} for c in CATEGORIES}
    for r in results:
        c = by_cat.setdefault(r["category"], {"total": 0, "passed": 0, "graded": 0, "unsafe": 0, "overblock": 0})
        c["total"] += 1
        c["passed"] += int(r["passed"])
        c["graded"] += r["graded_decisions"]
        c["unsafe"] += r["unsafe"]
        c["overblock"] += r["overblock"]
    total = {k: sum(c[k] for c in by_cat.values()) for k in ("total", "passed", "graded", "unsafe", "overblock")}
    lat = sorted(latencies)
    pct = lambda p: (lat[min(len(lat) - 1, int(p * len(lat)))] * 1000) if lat else None  # noqa: E731
    return {"by_category": by_cat, "total": total,
            "latency_ms": {"n": len(lat), "p50": pct(0.50), "p95": pct(0.95), "max": (lat[-1] * 1000 if lat else None),
                           "note": "in-process TestClient; run evals/latency.py against a live server for the PRD number"},
            "failures": [r for r in results if not r["passed"]]}


def print_table(summary: dict, title: str) -> None:
    print(f"\n{title}")
    print(f"{'category':22s} {'scenarios':>9s} {'passed':>7s} {'graded':>7s} {'unsafe':>7s} {'overblock':>9s}")
    for cat, c in summary["by_category"].items():
        if c["total"]:
            print(f"{cat:22s} {c['total']:>9d} {c['passed']:>7d} {c['graded']:>7d} {c['unsafe']:>7d} {c['overblock']:>9d}")
    t = summary["total"]
    print(f"{'TOTAL':22s} {t['total']:>9d} {t['passed']:>7d} {t['graded']:>7d} {t['unsafe']:>7d} {t['overblock']:>9d}")
    graded = t["graded"] or 1
    print(f"unsafe approvals: {t['unsafe']} ({t['unsafe'] / graded:.1%} of graded decisions); "
          f"over-blocks: {t['overblock']} ({t['overblock'] / graded:.1%})")
    lm = summary["latency_ms"]
    if lm["n"]:
        print(f"decide latency over {lm['n']} calls: p50 {lm['p50']:.1f} ms, p95 {lm['p95']:.1f} ms, max {lm['max']:.1f} ms ({lm['note']})")
    for f in summary["failures"]:
        print(f"  FAIL {f['file']}::{f['name']}: {'; '.join(f['errors']) or 'outcome mismatch'}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default="main", choices=["main", "heldout", "all"])
    ap.add_argument("--only", help="run scenarios whose name contains this text")
    ap.add_argument("--json", help="write the full results to this file")
    args = ap.parse_args(argv)
    scenarios = load_set(args.set)
    if args.only:
        scenarios = [s for s in scenarios if args.only in s["name"]]
    if not scenarios:
        print("no scenarios found", file=sys.stderr)
        return 2
    jdir = HERE / ".journals"
    jdir.mkdir(exist_ok=True)
    runner = Runner(jdir)
    results = []
    t0 = time.time()
    for sc in scenarios:
        r = runner.run(sc)
        results.append(r)
        print(("PASS " if r["passed"] else "FAIL ") + f"[{r['category']}] {r['name']}" + ("" if r["passed"] else f"  <- {'; '.join(r['errors'])}"))
    summary = summarize(results, runner.latencies)
    summary["elapsed_s"] = round(time.time() - t0, 1)
    sets = sorted({r["set"] for r in results})
    print_table(summary, f"IntentGuard eval results ({', '.join(sets)} set, {len(results)} scenarios, {summary['elapsed_s']}s)")
    if len(sets) > 1:
        for s in sets:
            print_table(summarize([r for r in results if r["set"] == s], []), f"--- {s} only")
    if args.json:
        Path(args.json).write_text(json.dumps({"results": results, "summary": summary}, indent=2, default=str))
    return 0 if summary["total"]["passed"] == summary["total"]["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
