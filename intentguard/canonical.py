"""Canonical JSON (RFC 8785, JSON Canonicalization Scheme) for hashing and signing.

Only the subset IntentGuard needs: objects, arrays, strings, integers, booleans and null.
Floats are refused on purpose: amounts are integer minor units, and a float in a receipt
would make two correct verifiers disagree.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any


class NonCanonicalValue(TypeError):
    pass


def _key_order(k: str) -> bytes:
    # RFC 8785 sorts object keys by UTF-16 code units.
    return k.encode("utf-16-be")


def _encode(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        raise NonCanonicalValue("floats are not allowed in canonical JSON; use integer minor units")
    if isinstance(value, str):
        # json.dumps with ensure_ascii=False escapes exactly the characters JCS requires
        # (control characters, quote, backslash) and leaves the rest as UTF-8.
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_encode(v) for v in value) + "]"
    if isinstance(value, dict):
        items = []
        for k in sorted(value.keys(), key=_key_order):
            if not isinstance(k, str):
                raise NonCanonicalValue("object keys must be strings")
            items.append(json.dumps(k, ensure_ascii=False) + ":" + _encode(value[k]))
        return "{" + ",".join(items) + "}"
    raise NonCanonicalValue(f"unsupported type {type(value).__name__}")


def canonicalize(value: Any) -> bytes:
    """Return the canonical UTF-8 encoding of a JSON-compatible value."""
    return _encode(value).encode("utf-8")


def sha256_hex(value: Any) -> str:
    """'sha256:<hex>' of the canonical encoding."""
    return "sha256:" + hashlib.sha256(canonicalize(value)).hexdigest()
