"""Runtime settings, read from the environment once."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable


def _utcnow() -> datetime:
    # Development only: pin the service clock (ISO 8601) to run the manual script at any hour
    # or to walk through expiry. Never set this in production.
    fake = os.environ.get("IG_FAKE_NOW")
    if fake:
        return datetime.fromisoformat(fake.replace("Z", "+00:00")).astimezone(timezone.utc)
    return datetime.now(timezone.utc)


@dataclass
class Settings:
    database_url: str = field(
        default_factory=lambda: os.environ.get(
            "IG_DATABASE_URL", "postgresql+psycopg://postgres:postgres@localhost:5432/intentguard"
        )
    )
    # Token that may create tenants. Set it in production; the compose file sets a dev value.
    bootstrap_token: str = field(default_factory=lambda: os.environ.get("IG_BOOTSTRAP_TOKEN", "dev-bootstrap-token"))
    # Append-only file for decisions that failed closed while the store was unavailable.
    journal_path: str = field(default_factory=lambda: os.environ.get("IG_JOURNAL_PATH", "./ig-failclosed.journal"))
    instance_id: str = field(default_factory=lambda: os.environ.get("IG_INSTANCE_ID", "local"))
    # How often the workers loop runs when started in-process.
    worker_interval_seconds: int = field(default_factory=lambda: int(os.environ.get("IG_WORKER_INTERVAL", "30")))
    chain_head_interval_seconds: int = field(default_factory=lambda: int(os.environ.get("IG_CHAIN_HEAD_INTERVAL", "3600")))
    # Slack app signing secret (one app for every tenant); interactions are refused without it.
    slack_signing_secret: str = field(default_factory=lambda: os.environ.get("IG_SLACK_SIGNING_SECRET", ""))
    slack_skip_timestamp_check: bool = False  # tests only
    # Clock is injectable so tests and evals can move time.
    now: Callable[[], datetime] = _utcnow


settings = Settings()
