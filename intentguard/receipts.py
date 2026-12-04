"""Typed, signed, hash-chained receipts and chain heads (FR-29 to FR-34).

The hash input is the RFC 8785 canonical JSON of every field except `hash` and
`signature`; the signature (ed25519, per tenant) covers the hash string's bytes.
`verify_export` is the offline check the CLI runs; it needs only the export file.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from .canonical import sha256_hex
from .crypto import new_id, sign, verify
from .db.models import ChainHead, Receipt, Tenant

GENESIS = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
RECEIPT_KINDS = ("decision", "resolution", "settlement", "exception", "correction", "fail_closed")


def iso(dt: Optional[datetime]) -> Optional[str]:
    """UTC ISO 8601 with a Z suffix, second precision."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def lock_tenant(session: Session, tenant_id: str) -> Tenant:
    return session.execute(select(Tenant).where(Tenant.id == tenant_id).with_for_update().execution_options(populate_existing=True)).scalar_one()


def compute_hash(body: dict) -> str:
    unsigned = {k: v for k, v in body.items() if k not in ("hash", "signature")}
    return sha256_hex(unsigned)


def append_receipt(session: Session, tenant: Tenant, kind: str, now: datetime, decision_id: Optional[str],
                   fields: dict[str, Any], agent_id: Optional[str] = None, intent_id: Optional[str] = None,
                   counterparty: Optional[str] = None) -> Receipt:
    """Build, sign and append one receipt. The caller must hold the tenant row lock."""
    assert kind in RECEIPT_KINDS, kind
    tenant.receipt_seq = (tenant.receipt_seq or 0) + 1
    seq = tenant.receipt_seq
    prev_hash = tenant.last_receipt_hash or GENESIS
    rid = new_id("rcpt")
    body: dict[str, Any] = {
        "receipt_id": rid, "seq": seq, "kind": kind, "tenant": tenant.id, "decision_id": decision_id,
        **fields,
        "prev_hash": prev_hash,
        "signing_key_id": tenant.signing_key_id,
    }
    h = compute_hash(body)
    body["hash"] = h
    body["signature"] = sign(tenant.signing_private_b64, h.encode())
    r = Receipt(
        id=rid, tenant_id=tenant.id, seq=seq, kind=kind, decision_id=decision_id, agent_id=agent_id,
        intent_id=intent_id, counterparty=counterparty, body=body, hash=h, prev_hash=prev_hash,
        signature=body["signature"], signing_key_id=tenant.signing_key_id, created_at=now,
    )
    session.add(r)
    tenant.last_receipt_hash = h
    return r


def publish_head(session: Session, tenant: Tenant, now: datetime) -> Optional[ChainHead]:
    """Sign the current chain head {tenant, seq, hash, published_at}. Caller holds the tenant lock."""
    if not tenant.receipt_seq:
        return None
    existing = session.execute(
        select(ChainHead).where(ChainHead.tenant_id == tenant.id, ChainHead.seq == tenant.receipt_seq)
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    body = {"tenant": tenant.id, "seq": tenant.receipt_seq, "hash": tenant.last_receipt_hash, "published_at": iso(now)}
    body["signature"] = sign(tenant.signing_private_b64, sha256_hex(body).encode())
    body["signing_key_id"] = tenant.signing_key_id
    head = ChainHead(
        id=new_id("head"), tenant_id=tenant.id, seq=tenant.receipt_seq, hash=tenant.last_receipt_hash,
        published_at=now, signature=body["signature"], signing_key_id=tenant.signing_key_id, body=body,
    )
    session.add(head)
    return head


def public_keys(tenant: Tenant) -> dict[str, str]:
    keys = dict(tenant.key_history or {})
    keys[tenant.signing_key_id] = tenant.signing_public_b64
    return keys


@dataclass
class VerifyResult:
    ok: bool
    receipts_checked: int = 0
    contiguous: bool = True
    head_checked: bool = False
    approver_signatures_checked: int = 0
    unsigned_resolutions: int = 0
    safr_entries_checked: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        lines = [f"receipts checked: {self.receipts_checked}", f"chain contiguous: {'yes' if self.contiguous else 'no'}",
                 f"head checked: {'yes' if self.head_checked else 'no'}",
                 f"approver passkey signatures checked: {self.approver_signatures_checked}"
                 + (f" (plus {self.unsigned_resolutions} resolution(s) signed only by the server)" if self.unsigned_resolutions else "")]
        if self.safr_entries_checked:
            lines.append(f"SAFR audit entries matched to receipts: {self.safr_entries_checked}")
        lines += [f"WARNING: {w}" for w in self.warnings]
        lines += [f"ERROR: {e}" for e in self.errors]
        lines.append("VERIFY PASS" if self.ok else "VERIFY FAIL")
        return "\n".join(lines)


def verify_receipt(body: dict, keys: dict[str, str]) -> list[str]:
    errs = []
    expected = compute_hash(body)
    if body.get("hash") != expected:
        errs.append(f"receipt {body.get('receipt_id')} (seq {body.get('seq')}): hash mismatch")
    key = keys.get(body.get("signing_key_id", ""))
    if key is None:
        errs.append(f"receipt {body.get('receipt_id')}: unknown signing key {body.get('signing_key_id')}")
    elif not verify(key, str(body.get("hash", "")).encode(), body.get("signature", "")):
        errs.append(f"receipt {body.get('receipt_id')} (seq {body.get('seq')}): bad signature")
    return errs


def verify_head(head: dict, keys: dict[str, str]) -> list[str]:
    body = {k: head[k] for k in ("tenant", "seq", "hash", "published_at") if k in head}
    key = keys.get(head.get("signing_key_id", ""))
    if key is None:
        return [f"head: unknown signing key {head.get('signing_key_id')}"]
    if not verify(key, sha256_hex(body).encode(), head.get("signature", "")):
        return ["head: bad signature"]
    return []


def verify_export(export: dict) -> VerifyResult:
    """Offline verification of an export file (FR-32). No network, no database."""
    res = VerifyResult(ok=True)
    keys = export.get("public_keys") or {}
    receipts = sorted(export.get("receipts") or [], key=lambda r: r.get("seq", 0))
    prev: Optional[dict] = None
    by_seq: dict[int, dict] = {}
    for r in receipts:
        res.errors += verify_receipt(r, keys)
        if prev is not None:
            if r.get("seq") == prev.get("seq", -2) + 1:
                if r.get("prev_hash") != prev.get("hash"):
                    res.errors.append(f"receipt seq {r.get('seq')}: prev_hash does not match seq {prev.get('seq')}")
            else:
                res.contiguous = False
        elif r.get("seq") == 1 and r.get("prev_hash") != GENESIS:
            res.errors.append("receipt seq 1: prev_hash is not the genesis hash")
        by_seq[int(r.get("seq", 0))] = r
        prev = r
        res.receipts_checked += 1
    if not res.contiguous:
        res.warnings.append("export is filtered: links were checked only between consecutive sequence numbers")
    # v2: approver-held signatures on resolutions. Trusted keys come from the export, or from a record the
    # customer kept (passkey.registered webhooks); the latter is what makes this independent of the vendor.
    trusted: dict[str, set] = {}
    for k in (export.get("approver_keys") or []):
        trusted.setdefault(k.get("approver_id"), set()).add(k.get("credential_id"))
    from .passkeys import verify_approver_signature
    for r in receipts:
        if r.get("kind") == "resolution" and r.get("approver_signature"):
            errs = verify_approver_signature(r["approver_signature"], r, trusted if trusted else None)
            res.errors += [f"receipt seq {r.get('seq')}: {e}" for e in errs]
            res.approver_signatures_checked += 1
        elif r.get("kind") == "resolution" and r.get("passkey_signed") is False and r.get("result") in ("approved", "denied", "recorded"):
            res.unsigned_resolutions += 1
    head = export.get("head")
    if head:
        res.errors += verify_head(head, keys)
        res.head_checked = True
        hs = int(head.get("seq", -1))
        if hs in by_seq:
            if by_seq[hs].get("hash") != head.get("hash"):
                res.errors.append(f"head seq {hs} hash does not match the receipt with that seq")
        elif export.get("complete"):
            res.errors.append(f"export claims to be complete but has no receipt with the head's seq {hs}")
        if export.get("complete") and receipts and receipts[-1].get("seq") != hs:
            res.errors.append(f"last receipt seq {receipts[-1].get('seq')} differs from head seq {hs}")
    elif export.get("complete"):
        res.warnings.append("no chain head in the export; the chain tail could not be anchored")
    # v2.1: a SAFR-shaped export is a view over the same receipts; every entry must point at a receipt it matches
    if export.get("format") == "intentguard-safr-export/1":
        by_id = {r.get("receipt_id"): r for r in receipts}
        for e in export.get("entries") or []:
            integ = e.get("integrity") or {}
            r = by_id.get(integ.get("receipt_id"))
            if r is None:
                res.errors.append(f"safr entry {e.get('entry_id')}: no receipt {integ.get('receipt_id')} in the export")
            elif r.get("hash") != integ.get("hash") or r.get("signature") != integ.get("signature"):
                res.errors.append(f"safr entry {e.get('entry_id')}: integrity fields differ from receipt {r.get('receipt_id')}")
            else:
                res.safr_entries_checked += 1
    res.ok = not res.errors
    return res
