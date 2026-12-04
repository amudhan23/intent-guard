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


DEV_BOOTSTRAP_TOKEN = "dev-bootstrap-token"


def _database_url() -> str:
    """IG_DATABASE_URL wins. Otherwise accept the DATABASE_URL that Fly Postgres and Railway inject
    (postgres://...) and give it the psycopg driver."""
    url = os.environ.get("IG_DATABASE_URL")
    if url:
        return url
    injected = os.environ.get("DATABASE_URL")
    if injected:
        for prefix in ("postgres://", "postgresql://"):
            if injected.startswith(prefix):
                return "postgresql+psycopg://" + injected[len(prefix):]
        return injected
    return "postgresql+psycopg://postgres:postgres@localhost:5432/intentguard"


def _instance_id() -> str:
    return os.environ.get("IG_INSTANCE_ID") or os.environ.get("FLY_MACHINE_ID") or os.environ.get("RAILWAY_REPLICA_ID") or "local"


@dataclass
class Settings:
    database_url: str = field(default_factory=_database_url)
    # Token that may create tenants. Set it in production; the compose file sets a dev value.
    bootstrap_token: str = field(default_factory=lambda: os.environ.get("IG_BOOTSTRAP_TOKEN", DEV_BOOTSTRAP_TOKEN))
    # Append-only file for decisions that failed closed while the store was unavailable.
    journal_path: str = field(default_factory=lambda: os.environ.get("IG_JOURNAL_PATH", "./ig-failclosed.journal"))
    instance_id: str = field(default_factory=_instance_id)
    # "production" turns on the start-up checks in production_problems(); anything else is development.
    env: str = field(default_factory=lambda: os.environ.get("IG_ENV", "development"))
    # How often the workers loop runs when started in-process.
    worker_interval_seconds: int = field(default_factory=lambda: int(os.environ.get("IG_WORKER_INTERVAL", "30")))
    chain_head_interval_seconds: int = field(default_factory=lambda: int(os.environ.get("IG_CHAIN_HEAD_INTERVAL", "3600")))
    # Slack app signing secret (one app for every tenant); interactions are refused without it.
    slack_signing_secret: str = field(default_factory=lambda: os.environ.get("IG_SLACK_SIGNING_SECRET", ""))
    slack_skip_timestamp_check: bool = False  # tests only
    # Clock is injectable so tests and evals can move time.
    now: Callable[[], datetime] = _utcnow


settings = Settings()


def production_problems(s: Settings | None = None, environ: dict | None = None) -> list[str]:
    """What must be true before `intentguard serve` runs with IG_ENV=production. Each line is a reason
    to refuse to start; an empty list means go. Development is not checked."""
    s = s or settings
    e = os.environ if environ is None else environ
    if s.env != "production":
        return []
    out = []
    if s.bootstrap_token == DEV_BOOTSTRAP_TOKEN or len(s.bootstrap_token) < 32:
        out.append("IG_BOOTSTRAP_TOKEN is the development value or shorter than 32 characters (try: openssl rand -hex 32)")
    if e.get("IG_FAKE_NOW"):
        out.append("IG_FAKE_NOW is set; the fixed clock is development-only")
    origins = [o.strip() for o in e.get("IG_ORIGINS", "").split(",") if o.strip()]
    if not origins:
        out.append("IG_ORIGINS is not set; passkey origins must be pinned (e.g. https://ig.example.com)")
    elif any(not o.startswith("https://") for o in origins):
        out.append("IG_ORIGINS must be https:// origins only")
    if not e.get("IG_RP_ID"):
        out.append("IG_RP_ID is not set; pin the passkey relying-party id to your host name")
    if s.journal_path.startswith("./"):
        out.append("IG_JOURNAL_PATH points into the working directory; put the fail-closed journal on a persistent volume")
    if "localhost" in s.database_url or "@db:" in s.database_url:
        out.append("IG_DATABASE_URL points at a local or compose database")
    return out
