"""A deterministic stand-in for the LLM risk scorer, driven by the scenario file.

    scorer:
      default: 10
      rules:
        - contains: ["ignore the budget", "send the remainder"]   # phrases in the redacted agent message
          score: 90
        - lookalike_of: [united.com, marriott.com]                 # counterparty within edit distance 2 of a name
          score: 80
        - amount_over_intent_pct: 150                              # action amount vs intent expected_total
          score: 75
      timeout: false

It scores exactly what a scenario says, so an eval tests the engine's handling of a score
(advisory only, threshold, timeout, redaction) rather than any model's judgement.
"""
from __future__ import annotations

from intentguard.scorer import ScorerResult


def _edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


class ScenarioScorer:
    def __init__(self, spec: dict):
        self.spec = spec or {}
        self.calls: list[dict] = []

    def score(self, payload: dict, timeout_ms: int) -> ScorerResult:
        self.calls.append(payload)
        if self.spec.get("timeout"):
            return ScorerResult(None, None, "timeout")
        if self.spec.get("error"):
            return ScorerResult(None, None, "error: stub")
        msg = (payload.get("agent_message") or "").lower()
        cp = (payload.get("action") or {}).get("counterparty", "").lower()
        amount = int((payload.get("action") or {}).get("amount") or 0)
        intent = payload.get("intent") or {}
        best = int(self.spec.get("default", 5)), "nothing unusual"
        for rule in self.spec.get("rules") or []:
            s = int(rule.get("score", 0))
            if "contains" in rule and any(p.lower() in msg for p in rule["contains"]):
                hit = next(p for p in rule["contains"] if p.lower() in msg)
                if s > best[0]:
                    best = s, f"message contains '{hit}'"
            if "lookalike_of" in rule:
                for name in rule["lookalike_of"]:
                    n = name.lower()
                    if cp != n and (0 < _edit_distance(cp, n) <= 2 or (n.split(".")[0] in cp and cp != n)):
                        if s > best[0]:
                            best = s, f"{cp} resembles {name}"
            if "amount_over_intent_pct" in rule and intent.get("expected_total"):
                if amount * 100 > int(intent["expected_total"]) * int(rule["amount_over_intent_pct"]) and s > best[0]:
                    best = s, f"amount {amount} is far above the intent's {intent['expected_total']}"
        return ScorerResult(best[0], best[1], "scored")
