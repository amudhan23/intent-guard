"""Engine and session factory."""
from __future__ import annotations

from functools import lru_cache

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from ..config import settings
from .models import Base


@lru_cache(maxsize=4)
def get_engine(url: str | None = None) -> Engine:
    url = url or settings.database_url
    return create_engine(url, pool_pre_ping=True, future=True)


def get_sessionmaker(url: str | None = None) -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(url), expire_on_commit=False, future=True)


def init_db(url: str | None = None) -> None:
    Base.metadata.create_all(get_engine(url))


def reset_db(url: str | None = None) -> None:
    """Drop and recreate every table. Used by tests and the eval harness only."""
    eng = get_engine(url)
    Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)


def ping(url: str | None = None) -> bool:
    try:
        with get_engine(url).connect() as c:
            c.execute(text("select 1"))
        return True
    except Exception:
        return False
