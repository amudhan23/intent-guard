"""v2.1: production start-up checks and platform database URLs."""
import os

from intentguard.config import DEV_BOOTSTRAP_TOKEN, Settings, _database_url, production_problems


def _settings(**env):
    old = dict(os.environ)
    for k in list(os.environ):
        if k.startswith("IG_") or k in ("DATABASE_URL", "FLY_MACHINE_ID", "RAILWAY_REPLICA_ID"):
            del os.environ[k]
    os.environ.update(env)
    try:
        return Settings(), dict(os.environ)
    finally:
        os.environ.clear()
        os.environ.update(old)


def test_development_is_not_checked():
    s, env = _settings()
    assert s.env == "development" and production_problems(s, env) == []


def test_production_refuses_the_development_defaults():
    s, env = _settings(IG_ENV="production", IG_FAKE_NOW="2026-01-01T00:00:00Z")
    problems = production_problems(s, env)
    joined = "\n".join(problems)
    for needle in ("IG_BOOTSTRAP_TOKEN", "IG_FAKE_NOW", "IG_ORIGINS", "IG_RP_ID", "IG_JOURNAL_PATH", "IG_DATABASE_URL"):
        assert needle in joined, needle


def test_production_passes_with_a_real_configuration():
    s, env = _settings(IG_ENV="production", IG_BOOTSTRAP_TOKEN="a" * 48, IG_ORIGINS="https://ig.example.com", IG_RP_ID="ig.example.com",
                       IG_JOURNAL_PATH="/data/j.journal", DATABASE_URL="postgres://u:p@ig-db.flycast:5432/intentguard?sslmode=disable",
                       FLY_MACHINE_ID="d891")
    assert production_problems(s, env) == []
    assert s.database_url.startswith("postgresql+psycopg://u:p@ig-db.flycast")
    assert s.instance_id == "d891"
    s2, env2 = _settings(IG_ENV="production", IG_BOOTSTRAP_TOKEN="a" * 48, IG_ORIGINS="http://ig.example.com", IG_RP_ID="ig.example.com",
                         IG_JOURNAL_PATH="/data/j.journal", DATABASE_URL="postgres://u:p@h/db")
    assert any("https" in p for p in production_problems(s2, env2))


def test_ig_database_url_wins_over_platform_url(monkeypatch):
    monkeypatch.setenv("IG_DATABASE_URL", "postgresql+psycopg://x@/y?host=/tmp")
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@h/db")
    assert _database_url() == "postgresql+psycopg://x@/y?host=/tmp"
    assert DEV_BOOTSTRAP_TOKEN == "dev-bootstrap-token"
