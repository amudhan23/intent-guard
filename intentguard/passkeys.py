"""v2: approver-held keys (WebAuthn passkeys) for approvals.

With a passkey, a resolution carries a signature the approver's own authenticator made over
the resolution's content, so an auditor can check *who approved* without trusting
IntentGuard's database or its server key. The content signed is

    challenge = base64url( sha256( canonical({
        "type": "intentguard.resolution/1", "tenant", "approval_id", "decision_id",
        "approver_id", "resolution", "exception", "nonce" }) ) )

and that challenge is what the WebAuthn ceremony signs (inside clientDataJSON). The receipt
records every input, so `verify_export` recomputes the challenge and checks the signature
against the approver's registered public key.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta
from typing import Any, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from sqlalchemy import select
from sqlalchemy.orm import Session
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from .canonical import canonicalize
from .crypto import new_id
from .db.models import ApproverKey, PasskeyChallenge

RESOLUTION_TYPE = "intentguard.resolution/1"


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def rp_id_for(host: str) -> str:
    return os.environ.get("IG_RP_ID") or host.split(":")[0]


def expected_origins(origin_header: Optional[str], host: str) -> list[str]:
    env = os.environ.get("IG_ORIGINS")
    if env:
        return [o.strip() for o in env.split(",") if o.strip()]
    out = [f"https://{host}", f"http://{host}"]
    if origin_header:
        out.insert(0, origin_header)
    return out


def resolution_content(tenant: str, approval_id: str, decision_id: str, approver_id: str, resolution: str,
                       exception: Optional[dict], nonce: str) -> dict:
    return {"type": RESOLUTION_TYPE, "tenant": tenant, "approval_id": approval_id, "decision_id": decision_id,
            "approver_id": approver_id, "resolution": resolution, "exception": exception, "nonce": nonce}


def challenge_for(content: dict) -> bytes:
    return hashlib.sha256(canonicalize(content)).digest()


# ----------------------------------------------------------------------------- registration

def registration_options(s: Session, tenant_id: str, approver_id: str, host: str, now: datetime) -> dict:
    user_handle = hashlib.sha256(f"{tenant_id}:{approver_id}".encode()).digest()
    existing = s.execute(select(ApproverKey).where(ApproverKey.tenant_id == tenant_id, ApproverKey.approver_id == approver_id,
                                                   ApproverKey.revoked.is_(False))).scalars().all()
    opts = generate_registration_options(
        rp_id=rp_id_for(host), rp_name="IntentGuard", user_id=user_handle, user_name=approver_id, user_display_name=approver_id,
        exclude_credentials=[PublicKeyCredentialDescriptor(id=unb64u(k.credential_id)) for k in existing],
        authenticator_selection=AuthenticatorSelectionCriteria(resident_key=ResidentKeyRequirement.PREFERRED,
                                                               user_verification=UserVerificationRequirement.PREFERRED),
    )
    s.add(PasskeyChallenge(id=new_id("chal"), tenant_id=tenant_id, approver_id=approver_id, purpose="register",
                           challenge=b64u(opts.challenge), content=None, expires_at=now + timedelta(minutes=5), created_at=now))
    return json.loads(options_to_json(opts))


def _take_challenge(s: Session, tenant_id: str, approver_id: str, purpose: str, challenge_b64u: str, now: datetime) -> PasskeyChallenge:
    row = s.execute(select(PasskeyChallenge).where(PasskeyChallenge.tenant_id == tenant_id, PasskeyChallenge.approver_id == approver_id,
                                                   PasskeyChallenge.purpose == purpose, PasskeyChallenge.challenge == challenge_b64u,
                                                   PasskeyChallenge.used.is_(False)).with_for_update()).scalar_one_or_none()
    if row is None or row.expires_at < now:
        raise PasskeyError("challenge unknown, used or expired")
    row.used = True
    return row


class PasskeyError(ValueError):
    pass


def register(s: Session, tenant_id: str, approver_id: str, credential: dict, host: str, origin: Optional[str],
             label: Optional[str], now: datetime) -> dict:
    client_data = json.loads(unb64u(credential["response"]["clientDataJSON"]))
    chal = _take_challenge(s, tenant_id, approver_id, "register", client_data.get("challenge", ""), now)
    try:
        v = verify_registration_response(credential=credential, expected_challenge=unb64u(chal.challenge),
                                         expected_rp_id=rp_id_for(host), expected_origin=expected_origins(origin, host))
    except Exception as e:  # noqa: BLE001
        raise PasskeyError(f"registration failed: {e}") from e
    row = ApproverKey(id=new_id("pk"), tenant_id=tenant_id, approver_id=approver_id, credential_id=b64u(v.credential_id),
                      public_key_cose=b64u(v.credential_public_key), alg=_cose_alg(v.credential_public_key),
                      sign_count=v.sign_count, label=label, created_at=now)
    s.add(row)
    return {"key_id": row.id, "approver_id": approver_id, "credential_id": row.credential_id, "public_key_cose": row.public_key_cose,
            "fingerprint": fingerprint(row.public_key_cose), "label": label}


def _cose_alg(cose: bytes) -> int:
    import cbor2
    try:
        return int(cbor2.loads(cose).get(3, 0))
    except Exception:  # noqa: BLE001
        return 0


def fingerprint(public_key_cose_b64u: str) -> str:
    return "sha256:" + hashlib.sha256(unb64u(public_key_cose_b64u)).hexdigest()[:32]


def list_keys(s: Session, tenant_id: str, approver_id: Optional[str] = None) -> list[dict]:
    q = select(ApproverKey).where(ApproverKey.tenant_id == tenant_id, ApproverKey.revoked.is_(False))
    if approver_id:
        q = q.where(ApproverKey.approver_id == approver_id)
    return [{"key_id": k.id, "approver_id": k.approver_id, "credential_id": k.credential_id, "public_key_cose": k.public_key_cose,
             "fingerprint": fingerprint(k.public_key_cose), "label": k.label, "created_at": k.created_at.isoformat()} for k in s.execute(q).scalars().all()]


# ----------------------------------------------------------------------------- resolution signing

def resolution_challenge(s: Session, tenant_id: str, approval_id: str, decision_id: str, approver_id: str, resolution: str,
                         exception: Optional[dict], host: str, now: datetime) -> dict:
    nonce = secrets.token_hex(16)
    content = resolution_content(tenant_id, approval_id, decision_id, approver_id, resolution, exception, nonce)
    chal = challenge_for(content)
    keys = s.execute(select(ApproverKey).where(ApproverKey.tenant_id == tenant_id, ApproverKey.approver_id == approver_id,
                                               ApproverKey.revoked.is_(False))).scalars().all()
    if not keys:
        raise PasskeyError(f"{approver_id} has no registered passkey")
    opts = generate_authentication_options(rp_id=rp_id_for(host), challenge=chal,
                                           allow_credentials=[PublicKeyCredentialDescriptor(id=unb64u(k.credential_id)) for k in keys],
                                           user_verification=UserVerificationRequirement.PREFERRED)
    s.add(PasskeyChallenge(id=new_id("chal"), tenant_id=tenant_id, approver_id=approver_id, purpose="resolve", challenge=b64u(chal),
                           content=content, expires_at=now + timedelta(minutes=5), created_at=now))
    return {"options": json.loads(options_to_json(opts)), "nonce": nonce, "content": content}


def verify_resolution_assertion(s: Session, tenant_id: str, approver_id: str, assertion: dict, host: str, origin: Optional[str],
                                now: datetime) -> dict:
    """Check a WebAuthn assertion against a pending resolution challenge; returns the approver_signature record."""
    client_data = json.loads(unb64u(assertion["response"]["clientDataJSON"]))
    chal = _take_challenge(s, tenant_id, approver_id, "resolve", client_data.get("challenge", ""), now)
    cred_id = assertion.get("id") or assertion.get("rawId")
    key = s.execute(select(ApproverKey).where(ApproverKey.tenant_id == tenant_id, ApproverKey.approver_id == approver_id,
                                              ApproverKey.credential_id == cred_id, ApproverKey.revoked.is_(False))).scalar_one_or_none()
    if key is None:
        raise PasskeyError("assertion uses a credential that is not registered to this approver")
    try:
        v = verify_authentication_response(credential=assertion, expected_challenge=unb64u(chal.challenge),
                                           expected_rp_id=rp_id_for(host), expected_origin=expected_origins(origin, host),
                                           credential_public_key=unb64u(key.public_key_cose), credential_current_sign_count=key.sign_count)
    except Exception as e:  # noqa: BLE001
        raise PasskeyError(f"assertion failed: {e}") from e
    key.sign_count = v.new_sign_count
    content = dict(chal.content or {})
    return {"scheme": "webauthn", "approver_id": approver_id, "credential_id": key.credential_id, "public_key_cose": key.public_key_cose,
            "key_fingerprint": fingerprint(key.public_key_cose), "nonce": content.get("nonce"), "content": content,
            "authenticator_data": assertion["response"]["authenticatorData"], "client_data_json": assertion["response"]["clientDataJSON"],
            "signature": assertion["response"]["signature"]}


# ----------------------------------------------------------------------------- offline verification

def cose_to_public_key(cose_b64u: str):
    import cbor2
    k = cbor2.loads(unb64u(cose_b64u))
    kty, alg = k.get(1), k.get(3)
    if kty == 2 and k.get(-1) == 1:  # EC2 P-256
        return ec.EllipticCurvePublicNumbers(int.from_bytes(k[-2], "big"), int.from_bytes(k[-3], "big"), ec.SECP256R1()).public_key(), alg
    if kty == 1 and k.get(-1) == 6:  # OKP Ed25519
        return ed25519.Ed25519PublicKey.from_public_bytes(k[-2]), alg
    if kty == 3:  # RSA
        return rsa.RSAPublicNumbers(int.from_bytes(k[-2], "big"), int.from_bytes(k[-1], "big")).public_key(), alg
    raise PasskeyError(f"unsupported COSE key type {kty}")


def verify_approver_signature(sig: dict, receipt: dict, trusted_keys: Optional[dict[str, set]] = None) -> list[str]:
    """Offline check of a resolution receipt's approver signature. `trusted_keys` maps approver_id ->
    set of credential ids the verifier trusts (from the export, or from the customer's own record)."""
    errs: list[str] = []
    try:
        content = sig.get("content") or {}
        expected = resolution_content(receipt.get("tenant"), receipt.get("approval_id"), receipt.get("decision_id"),
                                      sig.get("approver_id"), receipt.get("resolution"), receipt.get("exception"), sig.get("nonce"))
        if content != expected:
            errs.append("approver signature content does not match the receipt")
        cd_raw = unb64u(sig["client_data_json"])
        cd = json.loads(cd_raw)
        if cd.get("type") != "webauthn.get":
            errs.append("client data is not a webauthn.get assertion")
        if cd.get("challenge") != b64u(challenge_for(expected)):
            errs.append("assertion challenge does not match the resolution content")
        if trusted_keys is not None and sig.get("credential_id") not in trusted_keys.get(sig.get("approver_id"), set()):
            errs.append(f"credential {sig.get('credential_id')} is not a trusted key for {sig.get('approver_id')}")
        pub, alg = cose_to_public_key(sig["public_key_cose"])
        auth_data = unb64u(sig["authenticator_data"])
        message = auth_data + hashlib.sha256(cd_raw).digest()
        signature = unb64u(sig["signature"])
        if isinstance(pub, ec.EllipticCurvePublicKey):
            pub.verify(signature, message, ec.ECDSA(hashes.SHA256()))
        elif isinstance(pub, ed25519.Ed25519PublicKey):
            pub.verify(signature, message)
        else:
            pub.verify(signature, message, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        errs.append("approver signature is invalid")
    except Exception as e:  # noqa: BLE001
        errs.append(f"approver signature could not be checked: {e}")
    return errs
