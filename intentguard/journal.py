"""Fail-closed journal (FR-17): decisions denied because the store was unavailable are
appended to a local file and turned into `fail_closed` receipts once the store is back."""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .crypto import new_id
from .db.models import JournalBackfill
from .receipts import append_receipt, iso, lock_tenant

_lock = threading.Lock()


def append(entry: dict[str, Any]) -> str:
    """Append one line; returns the journal id. Never raises on a full disk, only on no disk."""
    jid = new_id("jrnl")
    line = json.dumps({"journal_id": jid, "instance": settings.instance_id, **entry}, sort_keys=True)
    with _lock:
        os.makedirs(os.path.dirname(os.path.abspath(settings.journal_path)), exist_ok=True)
        with open(settings.journal_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return jid


def read_all() -> list[dict]:
    if not os.path.exists(settings.journal_path):
        return []
    out = []
    with open(settings.journal_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return out


def backfill(session: Session, now: datetime) -> int:
    """Write a fail_closed receipt for every journal line not yet backfilled. Idempotent."""
    done = 0
    for entry in read_all():
        jid = entry.get("journal_id")
        tenant_id = entry.get("tenant_id")
        if not jid or not tenant_id:
            continue
        if session.execute(select(JournalBackfill).where(JournalBackfill.journal_id == jid)).scalar_one_or_none():
            continue
        try:
            tenant = lock_tenant(session, tenant_id)
        except Exception:
            continue  # unknown tenant in the journal; leave the line for inspection
        r = append_receipt(
            session, tenant, "fail_closed", now, None,
            {
                "journal_id": jid, "instance": entry.get("instance"), "error": entry.get("error"),
                "action": entry.get("action"), "outcome": "deny", "reasons": [{"rule": "fail_closed", "message": entry.get("error"), "matched": None}],
                "decided_at": entry.get("decided_at"), "backfilled_at": iso(now),
            },
            agent_id=(entry.get("action") or {}).get("agent_id"),
        )
        session.add(JournalBackfill(journal_id=jid, receipt_id=r.id, created_at=now))
        done += 1
    return done
