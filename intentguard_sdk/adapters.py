"""Rail adapters run in the customer's environment (FR-35 to FR-38). The service never
sees rail credentials; an adapter executes with the customer's own keys and the SDK
reports the outcome."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol


@dataclass
class RailResult:
    rail_ref: Optional[str]
    amount: int
    status: str = "captured"  # captured | settled | failed


class RailAdapter(Protocol):
    rail: str

    def authorize(self, action: dict, decision: dict) -> RailResult: ...
    def capture(self, rail_ref: str, amount: int) -> RailResult: ...
    def void(self, rail_ref: str) -> None: ...
    def status(self, rail_ref: str) -> str: ...


class CustomAdapter:
    """The v1 production path (FR-36): the customer supplies the function that moves money.

    `execute(action, decision) -> RailResult` is called only after an `allow`. Raise to
    report `failed`; the SDK reports whatever RailResult you return.
    """

    rail = "custom"

    def __init__(self, execute: Callable[[dict, dict], RailResult], status: Optional[Callable[[str], str]] = None,
                 void: Optional[Callable[[str], None]] = None):
        self._execute, self._status, self._void = execute, status, void

    def authorize(self, action: dict, decision: dict) -> RailResult:
        return self._execute(action, decision)

    def capture(self, rail_ref: str, amount: int) -> RailResult:
        return RailResult(rail_ref=rail_ref, amount=amount, status="captured")

    def void(self, rail_ref: str) -> None:
        if self._void:
            self._void(rail_ref)

    def status(self, rail_ref: str) -> str:
        return self._status(rail_ref) if self._status else "unknown"


def _unused(*_: Any) -> None:  # keeps the Protocol import honest for type checkers
    return None
