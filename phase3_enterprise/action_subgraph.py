"""CQRS Write Plane and LangGraph HITL Action Subgraph (zero BigQuery mutations)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, TypedDict

import httpx

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel, Field


class ActionStatus(str, Enum):
    """Lifecycle states matching Spanner ActionProposals CHECK constraint."""

    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED_EXECUTING = "APPROVED_EXECUTING"
    APPROVED_EXECUTED = "APPROVED_EXECUTED"
    REJECTED = "REJECTED"


class ActionType(str, Enum):
    """Supported closed-loop operational write-back actions."""

    SETTLEMENT_HOLD = "SETTLEMENT_HOLD"
    VIP_COUPON = "VIP_COUPON"


SETTLEMENT_HOLD_MAX_KRW = 50_000_000
VIP_COUPON_MAX_KRW = 50_000
VIP_COUPON_MAX_TOTAL_BUDGET_KRW = 5_000_000
DEFAULT_EXECUTION_LEASE_SECONDS = 60

APPROVER_ROLES_BY_ACTION: dict[ActionType, frozenset[str]] = {
    ActionType.SETTLEMENT_HOLD: frozenset({"md-lead", "finance-controller"}),
    ActionType.VIP_COUPON: frozenset({"cs-lead"}),
}
CROSS_ENTITY_SETOFF_APPROVER_ROLES: frozenset[str] = frozenset(
    {"finance-controller", "legal-counsel"}
)


def get_allowed_approver_roles(
    action_type: ActionType,
    *,
    cross_entity_setoff: bool = False,
) -> frozenset[str]:
    """Return authorized approver roles, escalating sibling-entity holds to finance/legal."""
    if action_type == ActionType.SETTLEMENT_HOLD and cross_entity_setoff:
        return CROSS_ENTITY_SETOFF_APPROVER_ROLES
    return APPROVER_ROLES_BY_ACTION[action_type]


class ApproverAuthVerifier(Protocol):
    """Protocol for verifying human approver identity & RBAC authorization.

    In production, implement this with verified OIDC/IAP JWT claim extraction rather than
    trusting caller-supplied role strings.
    """

    def authorize(self, action_type: ActionType, approver: str) -> str: ...

    def is_authorized(self, action_type: ActionType, approver: str) -> bool: ...


class PrefixApproverVerifier:
    """Reference verifier matching 'role:identity' prefixes for local/CI verification."""

    def authorize(
        self,
        action_type: ActionType,
        approver: str,
        *,
        cross_entity_setoff: bool = False,
    ) -> str:
        if not _is_authorized_approver(
            action_type, approver, cross_entity_setoff=cross_entity_setoff
        ):
            allowed = sorted(
                get_allowed_approver_roles(action_type, cross_entity_setoff=cross_entity_setoff)
            )
            raise PermissionError(
                f"Approver {approver!r} is not authorized for {action_type.value}; "
                f"allowed roles: {allowed}."
            )
        return approver.strip()

    def is_authorized(
        self,
        action_type: ActionType,
        approver: str,
        *,
        cross_entity_setoff: bool = False,
    ) -> bool:
        return _is_authorized_approver(
            action_type, approver, cross_entity_setoff=cross_entity_setoff
        )


class JwtAuthenticationError(ValueError):
    """Raised when an approver JWT is missing, malformed, unsigned, or expired."""


class VerifiedApprover(BaseModel):
    """Cryptographically verified human approver identity extracted from a signed JWT."""

    subject: str
    roles: list[str]
    issuer: str = ""
    audience: str = ""
    email: str = ""


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(segment + padding)
    except Exception as exc:
        raise JwtAuthenticationError("Invalid base64url segment in JWT.") from exc


def mint_approver_jwt(
    *,
    subject: str,
    roles: list[str],
    secret: str,
    expires_in_seconds: int = 900,
    issuer: str = "guoglestore-iam",
    audience: str = "guoglestore-ops-a2a",
    issued_at: int | None = None,
    email: str = "",
) -> str:
    """Mint an HS256 signed approver JWT carrying subject and verified RBAC roles."""
    if not subject.strip():
        raise ValueError("subject must be non-empty.")
    if not secret.strip():
        raise ValueError("secret must be non-empty.")
    now = int(time.time()) if issued_at is None else int(issued_at)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": subject.strip(),
        "roles": [r.strip() for r in roles if r.strip()],
        "iss": issuer,
        "aud": audience,
        "iat": now,
        "exp": now + int(expires_in_seconds),
    }
    if email and email.strip():
        payload["email"] = email.strip()
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"


class SignedJwtApproverVerifier:
    """HS256 JWT verifier extracting cryptographically verified approver subject & roles."""

    def __init__(
        self,
        secret: str | None = None,
        *,
        expected_issuer: str | None = None,
        expected_audience: str | None = None,
        clock_skew_seconds: int = 30,
        require_email: bool = False,
    ) -> None:
        resolved_secret = (
            secret if secret is not None else os.environ.get("HITL_APPROVER_JWT_SECRET", "")
        ).strip()
        if not resolved_secret:
            raise ValueError(
                "HITL_APPROVER_JWT_SECRET or explicit secret is required for SignedJwtApproverVerifier."
            )
        self._secret = resolved_secret.encode("utf-8")
        self.expected_issuer = (
            expected_issuer
            if expected_issuer is not None
            else (os.environ.get("HITL_APPROVER_JWT_ISSUER", "").strip() or "guoglestore-iam")
        )
        self.expected_audience = (
            expected_audience
            if expected_audience is not None
            else (os.environ.get("HITL_APPROVER_JWT_AUDIENCE", "").strip() or "guoglestore-ops-a2a")
        )
        self.clock_skew_seconds = max(0, int(clock_skew_seconds))
        self.require_email = bool(require_email)

    def verify_token(self, token: str, *, require_roles: bool = True) -> VerifiedApprover:
        """Verify HS256 signature, expiration, issuer, and audience; return VerifiedApprover."""
        raw = token.strip()
        if raw.lower().startswith("bearer "):
            raw = raw[7:].strip()
        parts = raw.split(".")
        if len(parts) != 3 or any(not p for p in parts):
            raise JwtAuthenticationError("Malformed JWT; expected 3 dot-separated segments.")
        header_b64, payload_b64, sig_b64 = parts

        try:
            header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except JwtAuthenticationError:
            raise
        except Exception as exc:
            raise JwtAuthenticationError("JWT header/payload is not valid UTF-8 JSON.") from exc

        if not isinstance(header, dict) or header.get("alg") != "HS256":
            raise JwtAuthenticationError("Unsupported JWT algorithm; expected HS256.")
        if not isinstance(payload, dict):
            raise JwtAuthenticationError("JWT payload must be a JSON object.")

        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(self._secret, signing_input, hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            raise JwtAuthenticationError("Invalid JWT signature.")

        now = time.time()
        exp = payload.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            raise JwtAuthenticationError("JWT missing numeric exp claim.")
        if now > float(exp) + self.clock_skew_seconds:
            raise JwtAuthenticationError("JWT has expired.")

        nbf = payload.get("nbf")
        if nbf is not None:
            if isinstance(nbf, bool) or not isinstance(nbf, (int, float)):
                raise JwtAuthenticationError("JWT nbf claim must be numeric.")
            if now + self.clock_skew_seconds < float(nbf):
                raise JwtAuthenticationError("JWT is not yet valid (nbf).")

        iss = str(payload.get("iss") or "")
        if self.expected_issuer and iss != self.expected_issuer:
            raise JwtAuthenticationError(f"Unexpected JWT issuer: {iss!r}.")

        aud_raw = payload.get("aud")
        aud_values = aud_raw if isinstance(aud_raw, list) else ([aud_raw] if aud_raw else [])
        aud_strs = [str(v) for v in aud_values]
        if self.expected_audience and self.expected_audience not in aud_strs:
            raise JwtAuthenticationError(f"Unexpected JWT audience: {aud_raw!r}.")

        subject = str(payload.get("sub") or "").strip()
        if not subject:
            raise JwtAuthenticationError("JWT missing non-empty sub claim.")
        raw_roles = payload.get("roles")
        if raw_roles is None and not require_roles:
            roles: list[str] = []
        elif not isinstance(raw_roles, list):
            raise JwtAuthenticationError("JWT missing roles claim list.")
        else:
            roles = [str(r).strip() for r in raw_roles if str(r).strip()]
        email = str(payload.get("email") or "").strip()
        if self.require_email and not email:
            raise JwtAuthenticationError(
                "JWT missing required email claim for cross-provider Maker-Checker SoD."
            )
        return VerifiedApprover(
            subject=subject,
            roles=roles,
            issuer=iss,
            audience=aud_strs[0] if aud_strs else "",
            email=email,
        )

    def authorize_claims(
        self,
        action_type: ActionType,
        verified: VerifiedApprover,
        *,
        cross_entity_setoff: bool = False,
    ) -> str:
        """Authorize already-verified claims against RBAC roles; return 'role:subject'."""
        allowed = get_allowed_approver_roles(
            action_type, cross_entity_setoff=cross_entity_setoff
        )
        matched = sorted(set(verified.roles) & allowed)
        if not matched:
            raise PermissionError(
                f"Approver {verified.subject!r} with roles {verified.roles} is not authorized "
                f"for {action_type.value}; allowed roles: {sorted(allowed)}."
            )
        return f"{matched[0]}:{verified.subject}"

    def authorize_token(
        self,
        action_type: ActionType,
        token: str,
        *,
        cross_entity_setoff: bool = False,
    ) -> str:
        """Verify JWT and authorize against allowed roles; return 'role:subject'."""
        verified = self.verify_token(token)
        return self.authorize_claims(
            action_type, verified, cross_entity_setoff=cross_entity_setoff
        )

    def authorize(
        self,
        action_type: ActionType,
        approver: str,
        *,
        cross_entity_setoff: bool = False,
    ) -> str:
        return self.authorize_token(
            action_type, approver, cross_entity_setoff=cross_entity_setoff
        )

    def is_authorized(
        self,
        action_type: ActionType,
        approver: str,
        *,
        cross_entity_setoff: bool = False,
    ) -> bool:
        try:
            self.authorize_token(
                action_type, approver, cross_entity_setoff=cross_entity_setoff
            )
            return True
        except (JwtAuthenticationError, PermissionError):
            return False


def mint_rs256_approver_jwt(
    *,
    subject: str,
    roles: list[str],
    private_key_pem: str | bytes,
    expires_in_seconds: int = 900,
    issuer: str = "guoglestore-idp",
    audience: str = "guoglestore-ops-executor",
    issued_at: int | None = None,
    kid: str | None = None,
    email: str | None = None,
) -> str:
    """Mint an asymmetric RS256 approver JWT signed with an RSA private key (IdP / CI test helper)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    if not subject.strip():
        raise ValueError("subject must be non-empty.")
    pem_bytes = private_key_pem.encode("utf-8") if isinstance(private_key_pem, str) else private_key_pem
    private_key = serialization.load_pem_private_key(pem_bytes, password=None)
    now = int(time.time()) if issued_at is None else int(issued_at)
    header: dict[str, Any] = {"alg": "RS256", "typ": "JWT"}
    if kid and kid.strip():
        header["kid"] = kid.strip()
    payload: dict[str, Any] = {
        "sub": subject.strip(),
        "roles": [r.strip() for r in roles if r.strip()],
        "iss": issuer,
        "aud": audience,
        "iat": now,
        "exp": now + int(expires_in_seconds),
    }
    if email and email.strip():
        payload["email"] = email.strip()
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"


def _load_rsa_public_key_from_pem(raw_pem: str | bytes) -> Any:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

    pem_bytes = raw_pem.encode("utf-8") if isinstance(raw_pem, str) else bytes(raw_pem)
    loaded_key = serialization.load_pem_public_key(pem_bytes)
    if not isinstance(loaded_key, RSAPublicKey):
        raise ValueError(
            f"Expected RSA public key for RS256, got {type(loaded_key).__name__}."
        )
    return loaded_key


def _parse_rsa_jwks_keys(jwks_payload: dict[str, Any]) -> dict[str, Any]:
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers

    keys: dict[str, Any] = {}
    for jwk in jwks_payload.get("keys", []):
        if not isinstance(jwk, dict) or jwk.get("kty") != "RSA":
            continue
        use = jwk.get("use")
        if use is not None and str(use).strip().lower() != "sig":
            continue
        alg = jwk.get("alg")
        if alg is not None and str(alg).strip() != "RS256":
            continue
        kid = str(jwk.get("kid") or "").strip()
        n_b64 = str(jwk.get("n") or "").strip()
        e_b64 = str(jwk.get("e") or "").strip()
        if not (kid and n_b64 and e_b64):
            continue
        try:
            n_int = int.from_bytes(_b64url_decode(n_b64), "big")
            e_int = int.from_bytes(_b64url_decode(e_b64), "big")
            keys[kid] = RSAPublicNumbers(e_int, n_int).public_key()
        except (ValueError, JwtAuthenticationError) as exc:
            logging.getLogger("guoglestore.hitl").warning(
                "Skipping malformed RSA JWK kid=%r: %s", kid, type(exc).__name__
            )
    return keys


class PublicKeyJwtApproverVerifier:
    """Asymmetric RS256 JWT verifier supporting single PEM, multi-kid JSON keyset, or JWKS URI rotation."""

    def __init__(
        self,
        public_key_pem: str | bytes | None = None,
        *,
        public_keys_by_kid: dict[str, str | bytes] | None = None,
        jwks_uri: str | None = None,
        expected_issuer: str | None = None,
        expected_audience: str | None = None,
        clock_skew_seconds: int = 30,
        require_email: bool = False,
        jwks_ttl_seconds: float = 300.0,
        jwks_refresh_cooldown_seconds: float = 30.0,
        jwks_fetcher: Any | None = None,
    ) -> None:
        self._static_single_key: Any | None = None
        self._static_keys_by_kid: dict[str, Any] = {}
        self._jwks_cache_lock = threading.Lock()
        self._jwks_fetch_lock = threading.Lock()
        self._jwks_keys: dict[str, Any] = {}
        self._jwks_fetched_at: float = 0.0
        self._jwks_last_attempt_at: float = 0.0
        self._jwks_ttl_seconds = max(10.0, float(jwks_ttl_seconds))
        self._jwks_refresh_cooldown_seconds = max(1.0, float(jwks_refresh_cooldown_seconds))
        self._jwks_fetcher = jwks_fetcher

        resolved_jwks_uri = (
            jwks_uri
            if jwks_uri is not None
            else os.environ.get("HITL_APPROVER_JWT_JWKS_URI", "")
        ).strip()
        if resolved_jwks_uri and not resolved_jwks_uri.lower().startswith("https://") and jwks_fetcher is None:
            raise ValueError("HITL_APPROVER_JWT_JWKS_URI must use https://.")
        self._jwks_uri = resolved_jwks_uri

        raw_keyset = public_keys_by_kid
        if raw_keyset is None:
            env_keyset = os.environ.get("HITL_APPROVER_JWT_PUBLIC_KEYS_JSON", "").strip()
            if env_keyset:
                parsed_map = json.loads(env_keyset)
                if not isinstance(parsed_map, dict) or not parsed_map:
                    raise ValueError("HITL_APPROVER_JWT_PUBLIC_KEYS_JSON must be a non-empty JSON object.")
                raw_keyset = {str(k).strip(): str(v) for k, v in parsed_map.items() if str(k).strip()}

        if raw_keyset:
            for kid, pem_val in raw_keyset.items():
                self._static_keys_by_kid[str(kid).strip()] = _load_rsa_public_key_from_pem(pem_val)

        raw_pem = (
            public_key_pem
            if public_key_pem is not None
            else os.environ.get("HITL_APPROVER_JWT_PUBLIC_KEY_PEM", "")
        )
        pem_bytes = raw_pem.encode("utf-8") if isinstance(raw_pem, str) else bytes(raw_pem)
        if pem_bytes.strip():
            self._static_single_key = _load_rsa_public_key_from_pem(pem_bytes)

        if self._static_single_key is None and not self._static_keys_by_kid and not self._jwks_uri:
            raise ValueError(
                "One of HITL_APPROVER_JWT_PUBLIC_KEY_PEM, HITL_APPROVER_JWT_PUBLIC_KEYS_JSON, "
                "or HITL_APPROVER_JWT_JWKS_URI is required."
            )
        self.expected_issuer = (
            expected_issuer
            if expected_issuer is not None
            else (os.environ.get("HITL_APPROVER_JWT_ISSUER", "").strip() or "guoglestore-idp")
        )
        self.expected_audience = (
            expected_audience
            if expected_audience is not None
            else (
                os.environ.get("HITL_APPROVER_JWT_AUDIENCE", "").strip()
                or "guoglestore-ops-executor"
            )
        )
        self.clock_skew_seconds = max(0, int(clock_skew_seconds))
        self.require_email = bool(require_email)

    def _get_jwks_keys(self, *, force_refresh: bool = False) -> dict[str, Any]:
        if not self._jwks_uri:
            return {}
        now = time.monotonic()
        with self._jwks_cache_lock:
            if (
                not force_refresh
                and self._jwks_keys
                and (now - self._jwks_fetched_at) < self._jwks_ttl_seconds
            ):
                return dict(self._jwks_keys)

        with self._jwks_fetch_lock:
            now = time.monotonic()
            with self._jwks_cache_lock:
                if (
                    not force_refresh
                    and self._jwks_keys
                    and (now - self._jwks_fetched_at) < self._jwks_ttl_seconds
                ):
                    return dict(self._jwks_keys)
                if (
                    self._jwks_last_attempt_at > 0.0
                    and (now - self._jwks_last_attempt_at) < self._jwks_refresh_cooldown_seconds
                ):
                    if self._jwks_keys:
                        return dict(self._jwks_keys)
                    raise JwtAuthenticationError(
                        "RS256 JWKS endpoint unavailable (refresh cooldown active)."
                    )
                self._jwks_last_attempt_at = now
                cached_fallback = dict(self._jwks_keys)

            try:
                if self._jwks_fetcher is not None:
                    payload = self._jwks_fetcher(self._jwks_uri)
                else:
                    with httpx.Client(timeout=5.0) as client:
                        resp = client.get(self._jwks_uri)
                        resp.raise_for_status()
                        payload = resp.json()
                parsed = _parse_rsa_jwks_keys(payload if isinstance(payload, dict) else {})
            except (httpx.HTTPError, ValueError, OSError, JwtAuthenticationError) as exc:
                if cached_fallback:
                    return cached_fallback
                raise JwtAuthenticationError("Unable to retrieve RS256 JWKS keys.") from exc

            with self._jwks_cache_lock:
                if parsed:
                    self._jwks_keys = parsed
                    self._jwks_fetched_at = time.monotonic()
                return dict(self._jwks_keys)

    def _resolve_verification_key(self, kid: str) -> Any:
        if kid and kid in self._static_keys_by_kid:
            return self._static_keys_by_kid[kid]
        if self._jwks_uri:
            if not kid:
                raise JwtAuthenticationError("JWT header missing kid required for JWKS lookup.")
            keys = self._get_jwks_keys(force_refresh=False)
            if kid in keys:
                return keys[kid]
            keys = self._get_jwks_keys(force_refresh=True)
            if kid in keys:
                return keys[kid]
        if self._static_single_key is not None and not self._static_keys_by_kid:
            return self._static_single_key
        if not kid and self._static_single_key is not None:
            return self._static_single_key
        raise JwtAuthenticationError(f"Unknown or unconfigured RS256 signing key kid={kid!r}.")

    def verify_token(self, token: str, *, require_roles: bool = True) -> VerifiedApprover:
        """Verify RS256 signature, expiration, nbf, issuer, and audience; return VerifiedApprover."""
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        raw = token.strip()
        if raw.lower().startswith("bearer "):
            raw = raw[7:].strip()
        parts = raw.split(".")
        if len(parts) != 3 or any(not p for p in parts):
            raise JwtAuthenticationError("Malformed JWT; expected 3 dot-separated segments.")
        header_b64, payload_b64, sig_b64 = parts

        try:
            header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except JwtAuthenticationError:
            raise
        except Exception as exc:
            raise JwtAuthenticationError("JWT header/payload is not valid UTF-8 JSON.") from exc

        if not isinstance(header, dict) or header.get("alg") != "RS256":
            raise JwtAuthenticationError("Unsupported JWT algorithm; expected RS256.")
        if not isinstance(payload, dict):
            raise JwtAuthenticationError("JWT payload must be a JSON object.")

        kid = str(header.get("kid") or "").strip()
        verify_key = self._resolve_verification_key(kid)
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        actual_sig = _b64url_decode(sig_b64)
        try:
            verify_key.verify(actual_sig, signing_input, padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature as exc:
            raise JwtAuthenticationError("Invalid RS256 JWT signature.") from exc

        now = time.time()
        exp = payload.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            raise JwtAuthenticationError("JWT missing numeric exp claim.")
        if now > float(exp) + self.clock_skew_seconds:
            raise JwtAuthenticationError("JWT has expired.")

        nbf = payload.get("nbf")
        if nbf is not None:
            if isinstance(nbf, bool) or not isinstance(nbf, (int, float)):
                raise JwtAuthenticationError("JWT nbf claim must be numeric.")
            if now + self.clock_skew_seconds < float(nbf):
                raise JwtAuthenticationError("JWT is not yet valid (nbf).")

        iss = str(payload.get("iss") or "")
        if self.expected_issuer and iss != self.expected_issuer:
            raise JwtAuthenticationError(f"Unexpected JWT issuer: {iss!r}.")

        aud_raw = payload.get("aud")
        aud_values = aud_raw if isinstance(aud_raw, list) else ([aud_raw] if aud_raw else [])
        aud_strs = [str(v) for v in aud_values]
        if self.expected_audience and self.expected_audience not in aud_strs:
            raise JwtAuthenticationError(f"Unexpected JWT audience: {aud_raw!r}.")

        subject = str(payload.get("sub") or "").strip()
        if not subject:
            raise JwtAuthenticationError("JWT missing non-empty sub claim.")
        email = str(payload.get("email") or "").strip()
        if self.require_email and not email:
            raise JwtAuthenticationError(
                "JWT missing required canonical email claim for cross-provider Maker-Checker SoD."
            )
        raw_roles = payload.get("roles")
        if raw_roles is None and not require_roles:
            roles: list[str] = []
        elif not isinstance(raw_roles, list):
            raise JwtAuthenticationError("JWT missing roles claim list.")
        else:
            roles = [str(r).strip() for r in raw_roles if str(r).strip()]
        return VerifiedApprover(
            subject=subject,
            roles=roles,
            issuer=iss,
            audience=aud_strs[0] if aud_strs else "",
            email=email,
        )

    def authorize_claims(
        self,
        action_type: ActionType,
        verified: VerifiedApprover,
        *,
        cross_entity_setoff: bool = False,
    ) -> str:
        """Authorize already-verified RS256 claims against allowed roles; return 'role:subject'."""
        allowed = get_allowed_approver_roles(
            action_type, cross_entity_setoff=cross_entity_setoff
        )
        matched = sorted(set(verified.roles) & allowed)
        if not matched:
            raise PermissionError(
                f"Approver {verified.subject!r} with roles {verified.roles} is not authorized "
                f"for {action_type.value}; allowed roles: {sorted(allowed)}."
            )
        return f"{matched[0]}:{verified.subject}"

    def authorize_token(
        self,
        action_type: ActionType,
        token: str,
        *,
        cross_entity_setoff: bool = False,
    ) -> str:
        """Verify RS256 JWT and authorize against allowed roles; return 'role:subject'."""
        verified = self.verify_token(token)
        return self.authorize_claims(
            action_type, verified, cross_entity_setoff=cross_entity_setoff
        )

    def authorize(
        self,
        action_type: ActionType,
        approver: str,
        *,
        cross_entity_setoff: bool = False,
    ) -> str:
        return self.authorize_token(
            action_type, approver, cross_entity_setoff=cross_entity_setoff
        )

    def is_authorized(
        self,
        action_type: ActionType,
        approver: str,
        *,
        cross_entity_setoff: bool = False,
    ) -> bool:
        try:
            self.authorize_token(
                action_type, approver, cross_entity_setoff=cross_entity_setoff
            )
            return True
        except (JwtAuthenticationError, PermissionError):
            return False


def create_hitl_checkpointer(
    *,
    sqlite_path: str | Path | None = None,
    postgres_uri: str | None = None,
    allow_ephemeral_memory: bool | None = None,
) -> Any:
    """Create a durable LangGraph checkpointer (PostgreSQL or SQLite) with live-mode fail-fast."""
    resolved_pg = (
        postgres_uri if postgres_uri is not None else os.environ.get("HITL_CHECKPOINT_POSTGRES_URI", "")
    ).strip()
    if resolved_pg:
        try:
            from langgraph.checkpoint.postgres import PostgresSaver
            from psycopg_pool import ConnectionPool
        except ImportError as exc:
            raise RuntimeError(
                "HITL_CHECKPOINT_POSTGRES_URI requires langgraph-checkpoint-postgres and psycopg[binary,pool]."
            ) from exc
        pool = ConnectionPool(
            conninfo=resolved_pg,
            max_size=10,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        saver = PostgresSaver(pool)
        saver.setup()
        return saver

    resolved_sqlite = (
        str(sqlite_path).strip()
        if sqlite_path is not None
        else os.environ.get("HITL_CHECKPOINT_DB_PATH", "").strip()
    )
    if resolved_sqlite:
        from langgraph.checkpoint.sqlite import SqliteSaver

        if resolved_sqlite != ":memory:":
            Path(resolved_sqlite).expanduser().parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(resolved_sqlite, check_same_thread=False)
        saver = SqliteSaver(conn)
        saver.setup()
        return saver

    live_mode = os.environ.get("GUOGLESTORE_LIVE_MODE", "").strip().lower() in {"1", "true", "yes"}
    allow_memory = (
        allow_ephemeral_memory
        if allow_ephemeral_memory is not None
        else os.environ.get("ALLOW_EPHEMERAL_MEMORY_CHECKPOINTER", "").strip().lower()
        in {"1", "true", "yes"}
    )
    if live_mode and not allow_memory:
        raise RuntimeError(
            "Persistent HITL checkpointer required when GUOGLESTORE_LIVE_MODE=1: "
            "configure HITL_CHECKPOINT_DB_PATH (SQLite) or HITL_CHECKPOINT_POSTGRES_URI "
            "(Cloud SQL PostgreSQL), or set ALLOW_EPHEMERAL_MEMORY_CHECKPOINTER=1 explicitly."
        )
    return MemorySaver()


class ExternalActionExecutor(Protocol):
    """Protocol for executing approved CQRS proposals against an ERP/OMS/coupon backend."""

    def execute(self, proposal: ActionDraft, *, approver: str) -> str: ...


class StubActionExecutor:
    """Zero-billing deterministic executor for local verification and CI."""

    def execute(self, proposal: ActionDraft, *, approver: str) -> str:
        return f"EXEC-{proposal.proposal_id}"


def is_definite_pre_dispatch_error(exc: BaseException) -> bool:
    """Return True ONLY for transport failures guaranteed not to have dispatched an ERP request.

    Ambiguous failures (ReadTimeout, HTTPStatusError, generic RuntimeError/5xx) must retain
    the execution lease so operators/replicas cannot concurrently cancel an in-flight ERP call.
    """
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionRefusedError))


class HttpErpActionExecutor:
    """Production hybrid adapter dispatching approved proposals to an on-prem/cloud ERP API.

    Sends Idempotency-Key and X-Trace-Id headers over Direct VPC Egress / Private Endpoint.
    """

    def __init__(
        self,
        base_url: str | None = None,
        *,
        bearer_token: str | None = None,
        timeout_seconds: float = 15.0,
        client: httpx.Client | None = None,
        allow_insecure_http: bool | None = None,
    ) -> None:
        resolved = (
            base_url if base_url is not None else os.environ.get("ONPREM_ERP_BASE_URL", "")
        ).strip()
        if not resolved:
            raise ValueError("ONPREM_ERP_BASE_URL or base_url is required for HttpErpActionExecutor.")
        insecure_allowed = (
            allow_insecure_http
            if allow_insecure_http is not None
            else (
                client is not None
                or os.environ.get("ALLOW_INSECURE_ERP_HTTP", "").strip().lower()
                in {"1", "true", "yes"}
            )
        )
        if not resolved.lower().startswith("https://") and not insecure_allowed:
            raise ValueError(
                "ONPREM_ERP_BASE_URL must use https:// (set ALLOW_INSECURE_ERP_HTTP=1 only for local tests)."
            )
        self.base_url = resolved.rstrip("/")
        self.bearer_token = (
            bearer_token
            if bearer_token is not None
            else os.environ.get("ONPREM_ERP_BEARER_TOKEN", "")
        ).strip()
        live_mode = os.environ.get("GUOGLESTORE_LIVE_MODE", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        allow_unauth_erp = os.environ.get("ALLOW_UNAUTHENTICATED_ERP_CALLS", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        if live_mode and client is None and not self.bearer_token and not allow_unauth_erp:
            raise ValueError(
                "ONPREM_ERP_BEARER_TOKEN is required in live mode "
                "(set ALLOW_UNAUTHENTICATED_ERP_CALLS=1 only when mTLS/PSC authenticates ERP calls)."
            )
        self.timeout_seconds = float(timeout_seconds)
        max_phase_timeout = DEFAULT_EXECUTION_LEASE_SECONDS - 20
        if self.timeout_seconds <= 0 or self.timeout_seconds > max_phase_timeout:
            raise ValueError(
                f"timeout_seconds ({self.timeout_seconds}) must be in "
                f"(0, {max_phase_timeout}] so connect+write+pool+read phases stay within the "
                f"{DEFAULT_EXECUTION_LEASE_SECONDS}s execution lease."
            )
        self._timeout = httpx.Timeout(
            connect=min(5.0, self.timeout_seconds),
            read=self.timeout_seconds,
            write=min(5.0, self.timeout_seconds),
            pool=min(5.0, self.timeout_seconds),
        )
        self._client = client
        self._pooled_client: httpx.Client | None = None
        self._client_lock = threading.Lock()

    def _get_pooled_client(self) -> httpx.Client:
        with self._client_lock:
            if self._pooled_client is None or self._pooled_client.is_closed:
                self._pooled_client = httpx.Client(timeout=self._timeout)
            return self._pooled_client

    def execute(self, proposal: ActionDraft, *, approver: str) -> str:
        endpoint = f"{self.base_url}/api/v1/actions/{proposal.action_type.value.lower()}"
        headers = {
            "Idempotency-Key": proposal.idempotency_key,
            "X-Trace-Id": proposal.trace_id or proposal.proposal_id,
            "Content-Type": "application/json",
        }
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        body = {
            "proposal_id": proposal.proposal_id,
            "action_type": proposal.action_type.value,
            "target_entity_id": proposal.target_entity_id,
            "payload": proposal.payload,
            "evidence_query_id": proposal.evidence_query_id,
            "policy_ref": proposal.policy_ref,
            "approver": approver,
        }
        if self._client is not None:
            resp = self._client.post(endpoint, json=body, headers=headers, timeout=self.timeout_seconds)
        else:
            resp = self._get_pooled_client().post(endpoint, json=body, headers=headers)
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        return str(data.get("receipt_id") or f"ERP-{proposal.proposal_id}")


def _is_authorized_approver(
    action_type: ActionType,
    approver: str,
    *,
    cross_entity_setoff: bool = False,
) -> bool:
    allowed_roles = get_allowed_approver_roles(
        action_type, cross_entity_setoff=cross_entity_setoff
    )
    normalized = approver.strip()
    if normalized in allowed_roles:
        return True
    prefix = normalized.split(":", 1)[0].strip()
    return prefix in allowed_roles


def _extract_approver_subject(approver: str) -> str:
    normalized = approver.strip()
    if ":" in normalized:
        return normalized.split(":", 1)[1].strip()
    return normalized


def _enforce_maker_checker(
    proposal: ActionDraft,
    approver: str,
    *,
    extra_checker_identities: tuple[str, ...] | list[str] | None = None,
) -> None:
    """Block self-approval when approver subject or verified email matches proposal.proposed_by."""
    maker_full = proposal.proposed_by.strip().lower()
    maker_sub = _extract_approver_subject(proposal.proposed_by).lower()
    checker_full = approver.strip().lower()
    checker_sub = _extract_approver_subject(approver).lower()
    maker_ids = {m for m in (maker_full, maker_sub) if m}
    checker_ids = {c for c in (checker_full, checker_sub) if c}
    for extra in extra_checker_identities or ():
        norm = str(extra).strip().lower()
        if norm:
            checker_ids.add(norm)
            checker_ids.add(_extract_approver_subject(norm).lower())
    if maker_ids & checker_ids:
        raise PermissionError(
            f"Maker-checker violation: proposer {proposal.proposed_by!r} cannot approve/reject "
            f"their own proposal {proposal.proposal_id}."
        )


def _is_lease_active(lease_until: str | None, *, now_utc: datetime | None = None) -> bool:
    if not lease_until:
        return False
    try:
        parsed = datetime.fromisoformat(lease_until.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    now = now_utc or datetime.now(timezone.utc)
    return parsed > now


class ActionDraft(BaseModel):
    """Structured operational action proposal persisted in the CQRS write store."""

    proposal_id: str
    idempotency_key: str
    action_type: ActionType
    target_entity_id: str
    payload: dict[str, Any]
    evidence_query_id: str
    policy_ref: str = ""
    trace_id: str = ""
    status: ActionStatus = ActionStatus.PENDING_APPROVAL
    proposed_by: str = "guoglestore-agent"
    approver: str | None = None
    execution_receipt: str | None = None
    created_at: str
    decided_at: str | None = None
    executed_at: str | None = None
    execution_lease_until: str | None = None
    attempt_token: str | None = None


class ApprovalDecision(BaseModel):
    """Human approver payload supplied via LangGraph Command(resume=...)."""

    approved: bool
    approver: str = Field(min_length=1)
    comment: str = ""


class ActionGraphState(TypedDict, total=False):
    """LangGraph HITL state for proposing and executing an operational action."""

    action_type: str
    idempotency_key: str
    evidence_query_id: str
    policy_ref: str
    trace_id: str
    proposed_by: str
    params: dict[str, Any]
    proposal_id: str
    deduplicated: bool
    status: str
    approver: str | None
    extra_checker_identities: list[str]
    execution_receipt: str | None
    decision_approved: bool | None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ActionProposalStore:
    """Transactional SQLite store mirroring Spanner ActionProposals for local runs."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS action_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    action_type TEXT NOT NULL,
                    target_entity_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    evidence_query_id TEXT NOT NULL,
                    policy_ref TEXT NOT NULL DEFAULT '',
                    trace_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'PENDING_APPROVAL' CHECK (
                        status IN (
                            'PENDING_APPROVAL',
                            'APPROVED_EXECUTING',
                            'APPROVED_EXECUTED',
                            'REJECTED'
                        )
                    ),
                    proposed_by TEXT NOT NULL,
                    approver TEXT,
                    execution_receipt TEXT,
                    created_at TEXT NOT NULL,
                    decided_at TEXT,
                    executed_at TEXT,
                    execution_lease_until TEXT,
                    attempt_token TEXT,
                    CHECK (status = 'PENDING_APPROVAL' OR approver IS NOT NULL),
                    CHECK (status != 'APPROVED_EXECUTED' OR execution_receipt IS NOT NULL)
                )
                """
            )
            existing_cols = {
                r["name"] for r in self._conn.execute("PRAGMA table_info(action_proposals)").fetchall()
            }
            if "execution_lease_until" not in existing_cols:
                self._conn.execute("ALTER TABLE action_proposals ADD COLUMN execution_lease_until TEXT")
            if "attempt_token" not in existing_cols:
                self._conn.execute("ALTER TABLE action_proposals ADD COLUMN attempt_token TEXT")

    def _row_to_draft(self, row: sqlite3.Row) -> ActionDraft:
        return ActionDraft(
            proposal_id=row["proposal_id"],
            idempotency_key=row["idempotency_key"],
            action_type=ActionType(row["action_type"]),
            target_entity_id=row["target_entity_id"],
            payload=json.loads(row["payload_json"]),
            evidence_query_id=row["evidence_query_id"],
            policy_ref=row["policy_ref"],
            trace_id=row["trace_id"],
            status=ActionStatus(row["status"]),
            proposed_by=row["proposed_by"],
            approver=row["approver"],
            execution_receipt=row["execution_receipt"],
            created_at=row["created_at"],
            decided_at=row["decided_at"],
            executed_at=row["executed_at"],
            execution_lease_until=row["execution_lease_until"],
            attempt_token=row["attempt_token"],
        )

    def _get_by_idempotency_key_unlocked(self, idempotency_key: str) -> ActionDraft | None:
        cur = self._conn.execute(
            "SELECT * FROM action_proposals WHERE idempotency_key = ?",
            (idempotency_key,),
        )
        row = cur.fetchone()
        return self._row_to_draft(row) if row is not None else None

    def _get_by_proposal_id_unlocked(self, proposal_id: str) -> ActionDraft | None:
        cur = self._conn.execute(
            "SELECT * FROM action_proposals WHERE proposal_id = ?",
            (proposal_id,),
        )
        row = cur.fetchone()
        return self._row_to_draft(row) if row is not None else None

    def get_by_idempotency_key(self, idempotency_key: str) -> ActionDraft | None:
        """Fetch an existing proposal by idempotency key, or None if absent."""
        with self._lock:
            return self._get_by_idempotency_key_unlocked(idempotency_key)

    def get_by_proposal_id(self, proposal_id: str) -> ActionDraft | None:
        """Fetch an existing proposal by proposal_id, or None if absent."""
        with self._lock:
            return self._get_by_proposal_id_unlocked(proposal_id)

    def list_proposals(self, status: ActionStatus | None = None) -> list[ActionDraft]:
        """List stored proposals, optionally filtered by status."""
        with self._lock:
            if status is None:
                cur = self._conn.execute("SELECT * FROM action_proposals ORDER BY created_at ASC")
            else:
                cur = self._conn.execute(
                    "SELECT * FROM action_proposals WHERE status = ? ORDER BY created_at ASC",
                    (status.value,),
                )
            return [self._row_to_draft(row) for row in cur.fetchall()]

    def create_pending(self, draft: ActionDraft) -> tuple[ActionDraft, bool]:
        """Insert a PENDING_APPROVAL draft idempotently.

        Returns (stored_draft, created_flag). Duplicate idempotency_key returns
        the existing record with created_flag=False.
        """
        if draft.status != ActionStatus.PENDING_APPROVAL:
            raise ValueError("New proposals must start in PENDING_APPROVAL status.")
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute(
                        """
                        INSERT INTO action_proposals (
                            proposal_id, idempotency_key, action_type, target_entity_id,
                            payload_json, evidence_query_id, policy_ref, trace_id,
                            status, proposed_by, approver, execution_receipt,
                            created_at, decided_at, executed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, NULL, NULL)
                        """,
                        (
                            draft.proposal_id,
                            draft.idempotency_key,
                            draft.action_type.value,
                            draft.target_entity_id,
                            json.dumps(draft.payload, ensure_ascii=False, sort_keys=True),
                            draft.evidence_query_id,
                            draft.policy_ref,
                            draft.trace_id,
                            draft.status.value,
                            draft.proposed_by,
                            draft.created_at,
                        ),
                    )
                return draft, True
            except sqlite3.IntegrityError:
                existing = self._get_by_idempotency_key_unlocked(draft.idempotency_key)
                if existing is None:
                    raise
                return existing, False

    def claim_for_execution(
        self,
        proposal_id: str,
        *,
        approver: str,
        lease_seconds: int = DEFAULT_EXECUTION_LEASE_SECONDS,
        extra_checker_identities: tuple[str, ...] | list[str] | None = None,
    ) -> ActionDraft:
        """Atomically claim PENDING_APPROVAL -> APPROVED_EXECUTING with lease + attempt token."""
        if not approver.strip():
            raise ValueError("approver must be a non-empty string.")
        with self._lock:
            existing = self._get_by_proposal_id_unlocked(proposal_id)
            if existing is None:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            is_cross_entity = bool(existing.payload.get("cross_entity_setoff_review_required", False))
            if not _is_authorized_approver(
                existing.action_type, approver, cross_entity_setoff=is_cross_entity
            ):
                allowed = sorted(
                    get_allowed_approver_roles(
                        existing.action_type, cross_entity_setoff=is_cross_entity
                    )
                )
                raise PermissionError(
                    f"Approver {approver!r} is not authorized to approve "
                    f"{existing.action_type.value}; allowed roles: {allowed}."
                )
            _enforce_maker_checker(
                existing, approver, extra_checker_identities=extra_checker_identities
            )
            if existing.status != ActionStatus.PENDING_APPROVAL:
                raise ValueError(
                    f"Proposal {proposal_id} is already finalized with status {existing.status.value}."
                )
            now_dt = datetime.now(timezone.utc)
            now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            lease_until = (now_dt + timedelta(seconds=max(1, int(lease_seconds)))).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            attempt_token = uuid.uuid4().hex
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE action_proposals
                    SET status = ?, approver = ?, decided_at = ?,
                        execution_lease_until = ?, attempt_token = ?
                    WHERE proposal_id = ? AND status = 'PENDING_APPROVAL'
                    """,
                    (
                        ActionStatus.APPROVED_EXECUTING.value,
                        approver,
                        now,
                        lease_until,
                        attempt_token,
                        proposal_id,
                    ),
                )
            if cur.rowcount != 1:
                raise ValueError(f"Proposal {proposal_id} could not be claimed (concurrent transition).")
            updated = self._get_by_proposal_id_unlocked(proposal_id)
            if updated is None:
                raise RuntimeError(f"Failed to reload proposal {proposal_id} after claim.")
            return updated

    def release_execution_lease(
        self,
        proposal_id: str,
        *,
        attempt_token: str | None = None,
    ) -> None:
        """Clear an active execution lease after a synchronous ERP error so reconciliation can proceed."""
        with self._lock:
            with self._conn:
                if attempt_token is not None:
                    self._conn.execute(
                        """
                        UPDATE action_proposals
                        SET execution_lease_until = NULL
                        WHERE proposal_id = ? AND status = 'APPROVED_EXECUTING' AND attempt_token = ?
                        """,
                        (proposal_id, attempt_token),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE action_proposals
                        SET execution_lease_until = NULL
                        WHERE proposal_id = ? AND status = 'APPROVED_EXECUTING'
                        """,
                        (proposal_id,),
                    )

    def reclaim_for_retry(
        self,
        proposal_id: str,
        *,
        approver: str,
        lease_seconds: int = DEFAULT_EXECUTION_LEASE_SECONDS,
        extra_checker_identities: tuple[str, ...] | list[str] | None = None,
    ) -> ActionDraft:
        """Mint a fresh fencing attempt_token & lease for an expired APPROVED_EXECUTING proposal."""
        if not approver.strip():
            raise ValueError("approver must be a non-empty string.")
        with self._lock:
            existing = self._get_by_proposal_id_unlocked(proposal_id)
            if existing is None:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            is_cross_entity = bool(existing.payload.get("cross_entity_setoff_review_required", False))
            if not _is_authorized_approver(
                existing.action_type, approver, cross_entity_setoff=is_cross_entity
            ):
                allowed = sorted(
                    get_allowed_approver_roles(
                        existing.action_type, cross_entity_setoff=is_cross_entity
                    )
                )
                raise PermissionError(
                    f"Approver {approver!r} is not authorized to retry "
                    f"{existing.action_type.value}; allowed roles: {allowed}."
                )
            _enforce_maker_checker(
                existing, approver, extra_checker_identities=extra_checker_identities
            )
            if existing.status != ActionStatus.APPROVED_EXECUTING:
                raise ValueError(
                    f"Proposal {proposal_id} is not in APPROVED_EXECUTING state "
                    f"(current: {existing.status.value})."
                )
            now_dt = datetime.now(timezone.utc)
            if _is_lease_active(existing.execution_lease_until, now_utc=now_dt):
                raise ValueError(
                    f"Proposal {proposal_id} has an active execution lease until "
                    f"{existing.execution_lease_until}; retry blocked while execution is in flight."
                )
            lease_until = (now_dt + timedelta(seconds=max(1, int(lease_seconds)))).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            new_token = uuid.uuid4().hex
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE action_proposals
                    SET execution_lease_until = ?, attempt_token = ?
                    WHERE proposal_id = ? AND status = 'APPROVED_EXECUTING'
                    """,
                    (lease_until, new_token, proposal_id),
                )
            if cur.rowcount != 1:
                raise ValueError(f"Proposal {proposal_id} could not be reclaimed for retry.")
            updated = self._get_by_proposal_id_unlocked(proposal_id)
            if updated is None:
                raise RuntimeError(f"Failed to reload proposal {proposal_id} after reclaim.")
            return updated

    def complete_execution(
        self,
        proposal_id: str,
        *,
        approver: str,
        execution_receipt: str,
        expected_attempt_token: str | None = None,
        extra_checker_identities: tuple[str, ...] | list[str] | None = None,
    ) -> ActionDraft:
        """Finalize APPROVED_EXECUTING -> APPROVED_EXECUTED with optional attempt_token CAS."""
        if not approver.strip():
            raise ValueError("approver must be a non-empty string.")
        if not execution_receipt.strip():
            raise ValueError("execution_receipt must be non-empty.")
        with self._lock:
            existing = self._get_by_proposal_id_unlocked(proposal_id)
            if existing is None:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            is_cross_entity = bool(existing.payload.get("cross_entity_setoff_review_required", False))
            if not _is_authorized_approver(
                existing.action_type, approver, cross_entity_setoff=is_cross_entity
            ):
                allowed = sorted(
                    get_allowed_approver_roles(
                        existing.action_type, cross_entity_setoff=is_cross_entity
                    )
                )
                raise PermissionError(
                    f"Approver {approver!r} is not authorized to complete "
                    f"{existing.action_type.value}; allowed roles: {allowed}."
                )
            _enforce_maker_checker(
                existing, approver, extra_checker_identities=extra_checker_identities
            )
            if existing.status != ActionStatus.APPROVED_EXECUTING:
                raise ValueError(
                    f"Proposal {proposal_id} is not in APPROVED_EXECUTING state "
                    f"(current: {existing.status.value})."
                )
            if expected_attempt_token is not None and existing.attempt_token != expected_attempt_token:
                raise ValueError(
                    f"Stale attempt_token for proposal {proposal_id}; ownership was reclaimed or canceled."
                )
            if expected_attempt_token is None and _is_lease_active(existing.execution_lease_until):
                raise ValueError(
                    f"Proposal {proposal_id} has an active execution lease until "
                    f"{existing.execution_lease_until}; cannot manually complete while in flight."
                )
            preserved_approver = existing.approver or approver
            now = _utc_now_iso()
            with self._conn:
                if expected_attempt_token is not None:
                    cur = self._conn.execute(
                        """
                        UPDATE action_proposals
                        SET status = ?, approver = ?, execution_receipt = ?,
                            executed_at = ?, execution_lease_until = NULL
                        WHERE proposal_id = ? AND status = 'APPROVED_EXECUTING' AND attempt_token = ?
                        """,
                        (
                            ActionStatus.APPROVED_EXECUTED.value,
                            preserved_approver,
                            execution_receipt,
                            now,
                            proposal_id,
                            expected_attempt_token,
                        ),
                    )
                else:
                    cur = self._conn.execute(
                        """
                        UPDATE action_proposals
                        SET status = ?, approver = ?, execution_receipt = ?,
                            executed_at = ?, execution_lease_until = NULL
                        WHERE proposal_id = ? AND status = 'APPROVED_EXECUTING'
                        """,
                        (
                            ActionStatus.APPROVED_EXECUTED.value,
                            preserved_approver,
                            execution_receipt,
                            now,
                            proposal_id,
                        ),
                    )
            if cur.rowcount != 1:
                raise ValueError(f"Proposal {proposal_id} completion rejected due to concurrent state/token change.")
            updated = self._get_by_proposal_id_unlocked(proposal_id)
            if updated is None:
                raise RuntimeError(f"Failed to reload proposal {proposal_id} after completion.")
            return updated

    def cancel_execution(
        self,
        proposal_id: str,
        *,
        approver: str,
        extra_checker_identities: tuple[str, ...] | list[str] | None = None,
    ) -> ActionDraft:
        """Cancel a stuck APPROVED_EXECUTING proposal to REJECTED after execution lease expiry."""
        if not approver.strip():
            raise ValueError("approver must be a non-empty string.")
        with self._lock:
            existing = self._get_by_proposal_id_unlocked(proposal_id)
            if existing is None:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            is_cross_entity = bool(existing.payload.get("cross_entity_setoff_review_required", False))
            if not _is_authorized_approver(
                existing.action_type, approver, cross_entity_setoff=is_cross_entity
            ):
                allowed = sorted(
                    get_allowed_approver_roles(
                        existing.action_type, cross_entity_setoff=is_cross_entity
                    )
                )
                raise PermissionError(
                    f"Approver {approver!r} is not authorized to cancel "
                    f"{existing.action_type.value}; allowed roles: {allowed}."
                )
            _enforce_maker_checker(
                existing, approver, extra_checker_identities=extra_checker_identities
            )
            if existing.status != ActionStatus.APPROVED_EXECUTING:
                raise ValueError(
                    f"Proposal {proposal_id} is not in APPROVED_EXECUTING state "
                    f"(current: {existing.status.value})."
                )
            if _is_lease_active(existing.execution_lease_until):
                raise ValueError(
                    f"Proposal {proposal_id} has an active execution lease until "
                    f"{existing.execution_lease_until}; cancel blocked while execution is in flight."
                )
            preserved_approver = existing.approver or approver
            now = _utc_now_iso()
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE action_proposals
                    SET status = ?, approver = ?, execution_receipt = NULL,
                        decided_at = COALESCE(decided_at, ?), executed_at = NULL,
                        execution_lease_until = NULL, attempt_token = NULL
                    WHERE proposal_id = ? AND status = 'APPROVED_EXECUTING'
                    """,
                    (
                        ActionStatus.REJECTED.value,
                        preserved_approver,
                        now,
                        proposal_id,
                    ),
                )
            if cur.rowcount != 1:
                raise RuntimeError(f"Expected 1 updated row canceling {proposal_id}, got {cur.rowcount}.")
            updated = self._get_by_proposal_id_unlocked(proposal_id)
            if updated is None:
                raise RuntimeError(f"Failed to reload proposal {proposal_id} after cancellation.")
            return updated

    def transition_status(
        self,
        proposal_id: str,
        new_status: ActionStatus,
        *,
        approver: str,
        execution_receipt: str | None = None,
        extra_checker_identities: tuple[str, ...] | list[str] | None = None,
    ) -> ActionDraft:
        """Transition a PENDING_APPROVAL proposal to APPROVED_EXECUTED or REJECTED."""
        if not approver.strip():
            raise ValueError("approver must be a non-empty string.")
        if new_status == ActionStatus.PENDING_APPROVAL:
            raise ValueError("Cannot transition back to PENDING_APPROVAL.")
        if new_status == ActionStatus.APPROVED_EXECUTED and not (execution_receipt or "").strip():
            raise ValueError("execution_receipt must be non-empty when transitioning to APPROVED_EXECUTED.")

        with self._lock:
            existing = self._get_by_proposal_id_unlocked(proposal_id)
            if existing is None:
                raise KeyError(f"Unknown proposal_id: {proposal_id}")
            is_cross_entity = bool(existing.payload.get("cross_entity_setoff_review_required", False))
            if not _is_authorized_approver(
                existing.action_type, approver, cross_entity_setoff=is_cross_entity
            ):
                allowed = sorted(
                    get_allowed_approver_roles(
                        existing.action_type, cross_entity_setoff=is_cross_entity
                    )
                )
                raise PermissionError(
                    f"Approver {approver!r} is not authorized to decide "
                    f"{existing.action_type.value}; allowed roles: {allowed}."
                )
            _enforce_maker_checker(
                existing, approver, extra_checker_identities=extra_checker_identities
            )
            if existing.status != ActionStatus.PENDING_APPROVAL:
                raise ValueError(
                    f"Proposal {proposal_id} is already finalized with status {existing.status.value}."
                )

            now = _utc_now_iso()
            executed_at = now if new_status == ActionStatus.APPROVED_EXECUTED else None
            receipt = execution_receipt if new_status == ActionStatus.APPROVED_EXECUTED else None

            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE action_proposals
                    SET status = ?, approver = ?, execution_receipt = ?,
                        decided_at = ?, executed_at = ?
                    WHERE proposal_id = ? AND status = 'PENDING_APPROVAL'
                    """,
                    (new_status.value, approver, receipt, now, executed_at, proposal_id),
                )
            if cur.rowcount != 1:
                raise ValueError(f"Proposal {proposal_id} was concurrently modified.")
            updated = self._get_by_proposal_id_unlocked(proposal_id)
            if updated is None:
                raise RuntimeError(f"Failed to reload proposal {proposal_id} after transition.")
            return updated

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()


def propose_settlement_hold(
    store: ActionProposalStore,
    *,
    supplier_id: str,
    hold_amount_krw: int,
    reason: str,
    evidence_query_id: str,
    idempotency_key: str,
    proposed_by: str = "guoglestore-agent",
    policy_ref: str = "",
    trace_id: str = "",
    cross_entity_setoff_review_required: bool = False,
) -> tuple[ActionDraft, bool]:
    """Create a PENDING_APPROVAL supplier settlement hold draft without executing it."""
    if hold_amount_krw <= 0:
        raise ValueError("hold_amount_krw must be positive.")
    if hold_amount_krw > SETTLEMENT_HOLD_MAX_KRW:
        raise ValueError(
            f"hold_amount_krw ({hold_amount_krw}) exceeds OKF policy cap "
            f"({SETTLEMENT_HOLD_MAX_KRW} KRW)."
        )
    if not supplier_id.strip() or not idempotency_key.strip() or not evidence_query_id.strip():
        raise ValueError("supplier_id, idempotency_key, and evidence_query_id are required.")

    payload: dict[str, Any] = {
        "supplier_id": supplier_id,
        "hold_amount_krw": hold_amount_krw,
        "reason": reason,
    }
    if cross_entity_setoff_review_required:
        payload["cross_entity_setoff_review_required"] = True

    draft = ActionDraft(
        proposal_id=f"PROP-HOLD-{uuid.uuid4().hex[:10].upper()}",
        idempotency_key=idempotency_key,
        action_type=ActionType.SETTLEMENT_HOLD,
        target_entity_id=supplier_id,
        payload=payload,
        evidence_query_id=evidence_query_id,
        policy_ref=policy_ref,
        trace_id=trace_id,
        status=ActionStatus.PENDING_APPROVAL,
        proposed_by=proposed_by,
        created_at=_utc_now_iso(),
    )
    return store.create_pending(draft)


def propose_vip_coupon(
    store: ActionProposalStore,
    *,
    customer_ids: list[str],
    coupon_amount_krw: int,
    reason: str,
    evidence_query_id: str,
    idempotency_key: str,
    proposed_by: str = "guoglestore-agent",
    policy_ref: str = "",
    trace_id: str = "",
) -> tuple[ActionDraft, bool]:
    """Create a PENDING_APPROVAL VIP apology coupon draft without issuing coupons."""
    if not customer_ids:
        raise ValueError("customer_ids must be non-empty.")
    if coupon_amount_krw <= 0:
        raise ValueError("coupon_amount_krw must be positive.")
    if coupon_amount_krw > VIP_COUPON_MAX_KRW:
        raise ValueError(
            f"coupon_amount_krw ({coupon_amount_krw}) exceeds OKF policy cap "
            f"({VIP_COUPON_MAX_KRW} KRW)."
        )
    if not idempotency_key.strip() or not evidence_query_id.strip():
        raise ValueError("idempotency_key and evidence_query_id are required.")

    sorted_customers = sorted(set(customer_ids))
    total_budget = coupon_amount_krw * len(sorted_customers)
    if total_budget > VIP_COUPON_MAX_TOTAL_BUDGET_KRW:
        raise ValueError(
            f"total_budget_krw ({total_budget}) exceeds VIP_COUPON batch budget cap "
            f"({VIP_COUPON_MAX_TOTAL_BUDGET_KRW} KRW)."
        )
    draft = ActionDraft(
        proposal_id=f"PROP-COUPON-{uuid.uuid4().hex[:10].upper()}",
        idempotency_key=idempotency_key,
        action_type=ActionType.VIP_COUPON,
        target_entity_id=f"VIP-COHORT-{len(sorted_customers)}",
        payload={
            "customer_ids": sorted_customers,
            "customer_count": len(sorted_customers),
            "coupon_amount_krw": coupon_amount_krw,
            "total_budget_krw": coupon_amount_krw * len(sorted_customers),
            "reason": reason,
        },
        evidence_query_id=evidence_query_id,
        policy_ref=policy_ref,
        trace_id=trace_id,
        status=ActionStatus.PENDING_APPROVAL,
        proposed_by=proposed_by,
        created_at=_utc_now_iso(),
    )
    return store.create_pending(draft)


def _resolve_hitl_graph_verifier(
    approver_verifier: ApproverAuthVerifier | None,
) -> ApproverAuthVerifier:
    if approver_verifier is not None:
        return approver_verifier
    live_mode = os.environ.get("GUOGLESTORE_LIVE_MODE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if not live_mode:
        return PrefixApproverVerifier()
    pubkey_pem = os.environ.get("HITL_APPROVER_JWT_PUBLIC_KEY_PEM", "").strip()
    pubkeys_json = os.environ.get("HITL_APPROVER_JWT_PUBLIC_KEYS_JSON", "").strip()
    jwks_uri = os.environ.get("HITL_APPROVER_JWT_JWKS_URI", "").strip()
    issuer = os.environ.get("HITL_APPROVER_JWT_ISSUER", "").strip() or None
    audience = os.environ.get("HITL_APPROVER_JWT_AUDIENCE", "").strip() or None
    raw_require_email = os.environ.get("HITL_APPROVER_REQUIRE_EMAIL", "").strip().lower()
    if raw_require_email in {"1", "true", "yes"}:
        require_email = True
    elif raw_require_email in {"0", "false", "no"}:
        require_email = False
    else:
        require_email = bool(os.environ.get("CLOUD_IAP_AUDIENCE", "").strip())
    if pubkey_pem or pubkeys_json or jwks_uri:
        return PublicKeyJwtApproverVerifier(
            pubkey_pem or None,
            jwks_uri=jwks_uri or None,
            expected_issuer=issuer,
            expected_audience=audience,
            require_email=require_email,
        )
    secret = os.environ.get("HITL_APPROVER_JWT_SECRET", "").strip()
    if secret:
        return SignedJwtApproverVerifier(
            secret,
            expected_issuer=issuer,
            expected_audience=audience,
            require_email=require_email,
        )
    raise RuntimeError(
        "GUOGLESTORE_LIVE_MODE=1 requires an explicit ApproverAuthVerifier or "
        "HITL_APPROVER_JWT_PUBLIC_KEY_PEM / HITL_APPROVER_JWT_PUBLIC_KEYS_JSON / "
        "HITL_APPROVER_JWT_JWKS_URI / HITL_APPROVER_JWT_SECRET; "
        "unsigned PrefixApproverVerifier fallback is disabled in live mode."
    )


def _resolve_hitl_graph_executor(
    action_executor: ExternalActionExecutor | None,
) -> ExternalActionExecutor:
    if action_executor is not None:
        return action_executor
    live_mode = os.environ.get("GUOGLESTORE_LIVE_MODE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if not live_mode:
        return StubActionExecutor()
    erp_base_url = os.environ.get("ONPREM_ERP_BASE_URL", "").strip()
    if erp_base_url:
        return HttpErpActionExecutor(
            base_url=erp_base_url,
            bearer_token=os.environ.get("ONPREM_ERP_BEARER_TOKEN", "").strip(),
        )
    allow_stub = os.environ.get("ALLOW_STUB_ACTION_EXECUTOR", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if allow_stub:
        return StubActionExecutor()
    raise RuntimeError(
        "GUOGLESTORE_LIVE_MODE=1 requires an explicit ExternalActionExecutor or "
        "ONPREM_ERP_BASE_URL (set ALLOW_STUB_ACTION_EXECUTOR=1 only for dry-run environments)."
    )


def build_hitl_action_graph(
    store: ActionProposalStore,
    checkpointer: Any | None = None,
    *,
    approver_verifier: ApproverAuthVerifier | None = None,
    action_executor: ExternalActionExecutor | None = None,
) -> Any:
    """Compile the LangGraph HITL Action Subgraph with interrupt() and deterministic executor."""
    verifier = _resolve_hitl_graph_verifier(approver_verifier)
    executor = _resolve_hitl_graph_executor(action_executor)
    resolved_checkpointer = checkpointer if checkpointer is not None else create_hitl_checkpointer()

    def draft_proposal_node(state: ActionGraphState) -> dict[str, Any]:
        action_type = ActionType(state["action_type"])
        params = state["params"]
        proposed_by = state.get("proposed_by", "guoglestore-agent")
        policy_ref = state.get("policy_ref", "")
        trace_id = state.get("trace_id", "")

        if action_type == ActionType.SETTLEMENT_HOLD:
            draft, created = propose_settlement_hold(
                store,
                supplier_id=str(params["supplier_id"]),
                hold_amount_krw=int(params["hold_amount_krw"]),
                reason=str(params["reason"]),
                evidence_query_id=state["evidence_query_id"],
                idempotency_key=state["idempotency_key"],
                proposed_by=proposed_by,
                policy_ref=policy_ref,
                trace_id=trace_id,
                cross_entity_setoff_review_required=bool(
                    params.get("cross_entity_setoff_review_required", False)
                ),
            )
        else:
            draft, created = propose_vip_coupon(
                store,
                customer_ids=list(params["customer_ids"]),
                coupon_amount_krw=int(params["coupon_amount_krw"]),
                reason=str(params["reason"]),
                evidence_query_id=state["evidence_query_id"],
                idempotency_key=state["idempotency_key"],
                proposed_by=proposed_by,
                policy_ref=policy_ref,
                trace_id=trace_id,
            )

        return {
            "proposal_id": draft.proposal_id,
            "deduplicated": not created,
            "status": draft.status.value,
            "approver": draft.approver,
            "execution_receipt": draft.execution_receipt,
        }

    def route_after_draft(state: ActionGraphState) -> str:
        if state["status"] != ActionStatus.PENDING_APPROVAL.value:
            return END
        return "human_approval_gate"

    def human_approval_gate_node(state: ActionGraphState) -> dict[str, Any]:
        proposal = store.get_by_proposal_id(state["proposal_id"])
        if proposal is None:
            raise KeyError(f"Proposal not found before interrupt: {state['proposal_id']}")

        resume_payload = interrupt(
            {
                "proposal_id": proposal.proposal_id,
                "idempotency_key": proposal.idempotency_key,
                "action_type": proposal.action_type.value,
                "target_entity_id": proposal.target_entity_id,
                "payload": proposal.payload,
                "evidence_query_id": proposal.evidence_query_id,
                "policy_ref": proposal.policy_ref,
                "trace_id": proposal.trace_id,
                "status": proposal.status.value,
            }
        )
        decision = ApprovalDecision.model_validate(resume_payload)
        is_cross_entity = bool(proposal.payload.get("cross_entity_setoff_review_required", False))
        extra_ids: tuple[str, ...] = ()
        if hasattr(verifier, "verify_token") and hasattr(verifier, "authorize_claims"):
            verified_claims = verifier.verify_token(decision.approver)
            verified_approver = verifier.authorize_claims(
                proposal.action_type,
                verified_claims,
                cross_entity_setoff=is_cross_entity,
            )
            if verified_claims.email:
                extra_ids = (verified_claims.email,)
        else:
            try:
                verified_approver = verifier.authorize(
                    proposal.action_type,
                    decision.approver,
                    cross_entity_setoff=is_cross_entity,
                )
            except TypeError:
                verified_approver = verifier.authorize(proposal.action_type, decision.approver)
        _enforce_maker_checker(proposal, verified_approver, extra_checker_identities=extra_ids)
        return {
            "decision_approved": decision.approved,
            "approver": verified_approver,
            "extra_checker_identities": list(extra_ids),
        }

    def deterministic_executor_node(state: ActionGraphState) -> dict[str, Any]:
        proposal_id = state["proposal_id"]
        approver = state.get("approver")
        if not approver:
            raise ValueError("Missing approver in deterministic executor.")
        extra_ids = tuple(state.get("extra_checker_identities") or ())

        proposal = store.get_by_proposal_id(proposal_id)
        if proposal is None:
            raise KeyError(f"Unknown proposal_id: {proposal_id}")

        is_cross_entity = bool(proposal.payload.get("cross_entity_setoff_review_required", False))
        if not _is_authorized_approver(
            proposal.action_type, approver, cross_entity_setoff=is_cross_entity
        ):
            allowed = sorted(
                get_allowed_approver_roles(
                    proposal.action_type, cross_entity_setoff=is_cross_entity
                )
            )
            raise PermissionError(
                f"Approver {approver!r} is not authorized for {proposal.action_type.value}; "
                f"allowed roles: {allowed}."
            )

        if state.get("decision_approved"):
            claimed = store.claim_for_execution(
                proposal_id,
                approver=approver,
                extra_checker_identities=extra_ids,
            )
            try:
                receipt = executor.execute(claimed, approver=approver)
            except Exception as exc:
                if is_definite_pre_dispatch_error(exc) and hasattr(
                    store, "release_execution_lease"
                ):
                    try:
                        store.release_execution_lease(
                            proposal_id,
                            attempt_token=claimed.attempt_token,
                        )
                    except Exception as lease_exc:
                        logging.getLogger("guoglestore.hitl").warning(
                            "Failed to release execution lease for %s: %s",
                            proposal_id,
                            type(lease_exc).__name__,
                        )
                raise
            logging.getLogger("guoglestore.hitl").info(
                json.dumps(
                    {
                        "event": "hitl_action_external_receipt",
                        "proposal_id": proposal_id,
                        "trace_id": claimed.trace_id or proposal_id,
                        "approver": approver,
                        "execution_receipt": receipt,
                    },
                    ensure_ascii=False,
                )
            )
            last_complete_err: Exception | None = None
            updated = None
            for delay in (0.0, 0.2, 0.5):
                if delay > 0.0:
                    time.sleep(delay)
                try:
                    updated = store.complete_execution(
                        proposal_id,
                        approver=approver,
                        execution_receipt=receipt,
                        expected_attempt_token=claimed.attempt_token,
                        extra_checker_identities=extra_ids,
                    )
                    break
                except (ValueError, KeyError, PermissionError):
                    raise
                except Exception as exc:
                    last_complete_err = exc
            if updated is None:
                assert last_complete_err is not None
                raise last_complete_err
        else:
            updated = store.transition_status(
                proposal_id,
                ActionStatus.REJECTED,
                approver=approver,
                extra_checker_identities=extra_ids,
            )

        return {
            "status": updated.status.value,
            "approver": updated.approver,
            "execution_receipt": updated.execution_receipt,
        }

    builder = StateGraph(ActionGraphState)
    builder.add_node("draft_proposal", draft_proposal_node)
    builder.add_node("human_approval_gate", human_approval_gate_node)
    builder.add_node("deterministic_executor", deterministic_executor_node)

    builder.add_edge(START, "draft_proposal")
    builder.add_conditional_edges(
        "draft_proposal",
        route_after_draft,
        {"human_approval_gate": "human_approval_gate", END: END},
    )
    builder.add_edge("human_approval_gate", "deterministic_executor")
    builder.add_edge("deterministic_executor", END)

    return builder.compile(checkpointer=resolved_checkpointer)
