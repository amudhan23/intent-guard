"""v2: structured diff between two policy bodies, so a signed publish is reviewable."""
from __future__ import annotations

from typing import Any


def _flatten(d: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten nested mappings to dotted paths; lists and scalars are leaves."""
    if isinstance(d, dict) and d:
        out: dict[str, Any] = {}
        for k, v in d.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict) and v:
                out.update(_flatten(v, path))
            else:
                out[path] = v
        return out
    return {prefix: d} if prefix else {}


def diff_bodies(old: dict | None, new: dict) -> list[dict]:
    """Changes from `old` to `new`: [{path, op: added|removed|changed, old, new}] sorted by path."""
    a, b = _flatten(old or {}), _flatten(new)
    changes = []
    for path in sorted(set(a) | set(b)):
        if path in ("version",):
            continue
        if path not in a:
            changes.append({"path": path, "op": "added", "old": None, "new": b[path]})
        elif path not in b:
            changes.append({"path": path, "op": "removed", "old": a[path], "new": None})
        elif a[path] != b[path]:
            changes.append({"path": path, "op": "changed", "old": a[path], "new": b[path]})
    return changes


def summarize(changes: list[dict]) -> dict:
    counts = {"added": 0, "removed": 0, "changed": 0}
    for c in changes:
        counts[c["op"]] += 1
    touched_agents = sorted({c["path"].split(".")[1] for c in changes if c["path"].startswith("agents.") and c["path"].count(".") >= 1})
    loosened = [c for c in changes if _loosens(c)]
    return {**counts, "total": len(changes), "agents_touched": touched_agents, "loosened": [c["path"] for c in loosened]}


_LIMIT_KEYS = ("per_transaction", "daily", "weekly", "monthly", "max_intent_total", "review_over", "two_approvers_over",
               "per_minute", "per_hour", "per_day", "new_counterparties_per_day", "distinct_counterparties_per_day", "max_amount")


def _loosens(c: dict) -> bool:
    """A raised or removed numeric limit, a widened allow list, a shortened deny list, or an approver gone."""
    leaf = c["path"].split(".")[-1]
    old, new = c.get("old"), c.get("new")
    if leaf in _LIMIT_KEYS:
        if c["op"] == "removed":
            return True
        if isinstance(old, int) and isinstance(new, int) and new > old:
            return True
        if old is not None and new is None:
            return True
    if leaf == "allow" and isinstance(old, list) and isinstance(new, list) and set(new) - set(old):
        return True
    if leaf == "deny" and isinstance(old, list) and isinstance(new, list) and set(old) - set(new):
        return True
    if leaf == "on_exceed" and old == "deny" and new == "hold":
        return True
    if leaf == "enabled" and "risk_scorer" in c["path"] and old is True and new is False:
        return True
    return False


def render(changes: list[dict]) -> str:
    sym = {"added": "+", "removed": "-", "changed": "~"}
    lines = []
    for c in changes:
        if c["op"] == "changed":
            lines.append(f"{sym[c['op']]} {c['path']}: {c['old']!r} -> {c['new']!r}")
        elif c["op"] == "added":
            lines.append(f"{sym[c['op']]} {c['path']}: {c['new']!r}")
        else:
            lines.append(f"{sym[c['op']]} {c['path']}: {c['old']!r}")
    return "\n".join(lines) if lines else "(no changes)"
