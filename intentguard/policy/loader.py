"""Load, validate and hash a policy from YAML or JSON."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from ..canonical import sha256_hex
from .schema import Policy, PolicyValidationError


def load_policy(text: str) -> Policy:
    """Parse YAML (a superset of JSON), validate, and return the Policy."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise PolicyValidationError(f"policy is not valid YAML/JSON: {e}") from e
    if not isinstance(data, dict):
        raise PolicyValidationError("policy must be a mapping")
    try:
        return Policy.model_validate(data)
    except ValidationError as e:
        # Keep the message compact: first error path and message.
        first = e.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ()))
        raise PolicyValidationError(f"{loc}: {first.get('msg')}") from e


def load_policy_file(path: str | Path) -> Policy:
    return load_policy(Path(path).read_text())


def policy_dict(policy: Policy) -> dict[str, Any]:
    return json.loads(policy.model_dump_json(exclude_none=True))


def policy_hash(policy: Policy) -> str:
    """sha256 of the canonical JSON of the validated policy (so YAML formatting never matters)."""
    return sha256_hex(policy_dict(policy))
