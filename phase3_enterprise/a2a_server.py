"""A2A Protocol (v1.0 + v0.3.0) server wrapping GuogleStore analytics, Blast Radius, and CQRS HITL."""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextvars
import hashlib
import inspect
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict, defaultdict, deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
from a2a.helpers.proto_helpers import new_text_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    SendMessageRequest,
)
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH, PROTOCOL_VERSION_1_0
from google.protobuf.json_format import MessageToDict, ParseDict, ParseError

from phase3_enterprise.action_subgraph import (
    ActionProposalStore,
    ActionStatus,
    ExternalActionExecutor,
    HttpErpActionExecutor,
    JwtAuthenticationError,
    PublicKeyJwtApproverVerifier,
    SignedJwtApproverVerifier,
    StubActionExecutor,
    _enforce_maker_checker,
    is_definite_pre_dispatch_error,
    propose_settlement_hold,
    propose_vip_coupon,
)
from phase3_enterprise.local_graph_engine import DEFAULT_CSV_DIR, LocalSupplyGraphEngine
from phase3_enterprise.ops_agent import OpsAgentResponse, run_ops_agent

PHASE3_DIR = Path(__file__).resolve().parent
DEFAULT_TRUTH_PATH = PHASE3_DIR.parent / "generated" / "expected_ground_truth.json"
FINANCE_CARD_PATH = PHASE3_DIR / "finance_agent_card.json"
OPS_CARD_PATH = PHASE3_DIR / "ops_agent_card.json"
AGENT_CARD_V03_WELL_KNOWN_PATH = "/.well-known/agent.json"
JSONRPC_SEND_METHODS = frozenset({"SendMessage", "message/send"})
VALID_LOB_PROFILES = frozenset({"finance", "ops", "ops-executor", "all"})
DEFAULT_OPS_MODEL_ID = "gemini-4-neon"
DEFAULT_SPANNER_DATABASE_ID = "guoglestore"
_V03_TO_V10_ROLE = {"user": "ROLE_USER", "agent": "ROLE_AGENT"}
_V10_TO_V03_ROLE = {"ROLE_USER": "user", "ROLE_AGENT": "agent"}
_REQUEST_TRACE_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "guoglestore_request_trace_id", default=""
)
_REQUEST_CALLER_SUBJECT: contextvars.ContextVar[str] = contextvars.ContextVar(
    "guoglestore_request_caller_subject", default=""
)

LiveAgentHook = Callable[[str], str]
LiveOpsHook = Callable[[str], OpsAgentResponse]


def _extract_trace_id(scope: dict[str, Any]) -> str:
    headers = {
        k.decode("latin-1").lower(): v.decode("latin-1").strip()
        for k, v in scope.get("headers", [])
    }
    cloud_trace = headers.get("x-cloud-trace-context", "")
    if cloud_trace:
        trace_part = cloud_trace.split("/", 1)[0].strip()
        if trace_part:
            return trace_part
    traceparent = headers.get("traceparent", "")
    if traceparent:
        parts = traceparent.split("-")
        if len(parts) >= 2 and parts[1].strip():
            return parts[1].strip()
    return uuid.uuid4().hex


def _current_trace_id() -> str:
    return _REQUEST_TRACE_ID.get() or uuid.uuid4().hex


def _current_caller_subject(default: str) -> str:
    return _REQUEST_CALLER_SUBJECT.get().strip() or default


_IAP_JWKS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
_IAP_JWKS_TTL_SECONDS = 300.0
_IAP_JWKS_MIN_REFRESH_INTERVAL_SECONDS = 30.0
_IAP_JWKS_LOCK = threading.Lock()
_IAP_JWKS_FETCH_LOCK = threading.Lock()
_IAP_JWKS_CACHE: tuple[float, dict[str, dict[str, Any]]] | None = None
_IAP_JWKS_LAST_ATTEMPT_AT: float = 0.0


def _b64url_decode_bytes(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _fetch_iap_jwks(*, force_refresh: bool = False) -> dict[str, dict[str, Any]]:
    global _IAP_JWKS_CACHE, _IAP_JWKS_LAST_ATTEMPT_AT
    now = time.monotonic()
    with _IAP_JWKS_LOCK:
        if _IAP_JWKS_CACHE is not None:
            age = now - _IAP_JWKS_CACHE[0]
            if not force_refresh and age < _IAP_JWKS_TTL_SECONDS:
                return _IAP_JWKS_CACHE[1]
            if force_refresh and age < _IAP_JWKS_MIN_REFRESH_INTERVAL_SECONDS:
                return _IAP_JWKS_CACHE[1]
        if (
            _IAP_JWKS_LAST_ATTEMPT_AT > 0.0
            and (now - _IAP_JWKS_LAST_ATTEMPT_AT) < _IAP_JWKS_MIN_REFRESH_INTERVAL_SECONDS
        ):
            if _IAP_JWKS_CACHE is not None:
                return _IAP_JWKS_CACHE[1]
            raise JwtAuthenticationError("Cloud IAP JWKS endpoint unavailable (refresh cooldown active).")
    with _IAP_JWKS_FETCH_LOCK:
        now = time.monotonic()
        with _IAP_JWKS_LOCK:
            if _IAP_JWKS_CACHE is not None:
                age = now - _IAP_JWKS_CACHE[0]
                if not force_refresh and age < _IAP_JWKS_TTL_SECONDS:
                    return _IAP_JWKS_CACHE[1]
                if force_refresh and age < _IAP_JWKS_MIN_REFRESH_INTERVAL_SECONDS:
                    return _IAP_JWKS_CACHE[1]
            if (
                _IAP_JWKS_LAST_ATTEMPT_AT > 0.0
                and (now - _IAP_JWKS_LAST_ATTEMPT_AT) < _IAP_JWKS_MIN_REFRESH_INTERVAL_SECONDS
            ):
                if _IAP_JWKS_CACHE is not None:
                    return _IAP_JWKS_CACHE[1]
                raise JwtAuthenticationError("Cloud IAP JWKS endpoint unavailable (refresh cooldown active).")
            _IAP_JWKS_LAST_ATTEMPT_AT = now
        try:
            resp = httpx.get(_IAP_JWKS_URL, timeout=5.0)
            resp.raise_for_status()
            payload = resp.json()
        except (httpx.HTTPError, ValueError, OSError) as exc:
            with _IAP_JWKS_LOCK:
                if _IAP_JWKS_CACHE is not None:
                    return _IAP_JWKS_CACHE[1]
            raise JwtAuthenticationError("Unable to retrieve Cloud IAP JWKS keys.") from exc
        keys_by_kid: dict[str, dict[str, Any]] = {}
        for key in (payload.get("keys", []) if isinstance(payload, dict) else []):
            if isinstance(key, dict) and key.get("kid"):
                keys_by_kid[str(key["kid"])] = key
        with _IAP_JWKS_LOCK:
            if keys_by_kid:
                _IAP_JWKS_CACHE = (time.monotonic(), keys_by_kid)
        return keys_by_kid


def _verify_cloud_iap_assertion(
    assertion_jwt: str,
    audience: str,
    *,
    jwks_by_kid: dict[str, dict[str, Any]] | None = None,
    now_epoch: float | None = None,
    require_email: bool = False,
) -> str:
    """Cryptographically verify a Cloud IAP ES256 X-Goog-IAP-JWT-Assertion using cryptography.

    Zero PyJWT dependency: validates ES256 signature against Google's cached IAP JWKS
    (with key-rotation refresh), issuer, audience, exp, and nbf claims.
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    parts = assertion_jwt.strip().split(".")
    if len(parts) != 3:
        raise JwtAuthenticationError("Malformed Cloud IAP JWT assertion.")
    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode_bytes(header_b64).decode("utf-8"))
        claims = json.loads(_b64url_decode_bytes(payload_b64).decode("utf-8"))
        raw_sig = _b64url_decode_bytes(sig_b64)
    except Exception as exc:
        raise JwtAuthenticationError(f"Invalid Cloud IAP JWT encoding: {exc}") from exc

    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise JwtAuthenticationError("Cloud IAP JWT header and payload must be JSON objects.")
    if header.get("alg") != "ES256":
        raise JwtAuthenticationError(f"Unsupported Cloud IAP JWT alg: {header.get('alg')!r}")
    kid = str(header.get("kid") or "").strip()
    if not kid:
        raise JwtAuthenticationError("Cloud IAP JWT missing 'kid' header.")

    keys = jwks_by_kid if jwks_by_kid is not None else _fetch_iap_jwks()
    jwk = keys.get(kid)
    if jwk is None and jwks_by_kid is None:
        keys = _fetch_iap_jwks(force_refresh=True)
        jwk = keys.get(kid)
    if not isinstance(jwk, dict) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise JwtAuthenticationError(f"Unknown or incompatible Cloud IAP JWK for kid={kid!r}.")
    if len(raw_sig) != 64:
        raise JwtAuthenticationError("Invalid ES256 signature length in Cloud IAP JWT.")

    raw_x = jwk.get("x")
    raw_y = jwk.get("y")
    if not raw_x or not raw_y:
        raise JwtAuthenticationError(f"Malformed Cloud IAP EC JWK missing x/y for kid={kid!r}.")
    try:
        x_int = int.from_bytes(_b64url_decode_bytes(str(raw_x)), "big")
        y_int = int.from_bytes(_b64url_decode_bytes(str(raw_y)), "big")
    except Exception as exc:
        raise JwtAuthenticationError("Invalid Cloud IAP EC JWK coordinate encoding.") from exc
    pub_key = ec.EllipticCurvePublicNumbers(x_int, y_int, ec.SECP256R1()).public_key()
    r_int = int.from_bytes(raw_sig[:32], "big")
    s_int = int.from_bytes(raw_sig[32:], "big")
    der_sig = encode_dss_signature(r_int, s_int)
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    try:
        pub_key.verify(der_sig, signing_input, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise JwtAuthenticationError("Cloud IAP JWT signature verification failed.") from exc

    if claims.get("iss") != "https://cloud.google.com/iap":
        raise JwtAuthenticationError(f"Invalid Cloud IAP issuer: {claims.get('iss')!r}")
    aud_claim = claims.get("aud")
    aud_ok = (aud_claim == audience) or (isinstance(aud_claim, list) and audience in aud_claim)
    if not aud_ok:
        raise JwtAuthenticationError("Cloud IAP JWT audience mismatch.")

    now = time.time() if now_epoch is None else now_epoch
    exp = claims.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or now >= float(exp):
        raise JwtAuthenticationError("Cloud IAP JWT is expired or missing valid exp.")
    nbf = claims.get("nbf")
    if nbf is not None:
        if isinstance(nbf, bool) or not isinstance(nbf, (int, float)) or now < float(nbf):
            raise JwtAuthenticationError("Cloud IAP JWT is not yet valid (nbf).")

    email_claim = str(claims.get("email") or "").strip()
    if require_email and not email_claim:
        raise JwtAuthenticationError("Cloud IAP JWT missing required email claim for SoD.")
    return email_claim or str(claims.get("sub") or "").strip()


def _extract_header_jwt(scope: dict[str, Any], header_name: str) -> str | None:
    target = header_name.lower()
    for raw_key, raw_val in scope.get("headers", []):
        if raw_key.decode("latin-1").lower() == target:
            value = raw_val.decode("latin-1").strip()
            if not value:
                return None
            if value.lower().startswith("bearer "):
                token = value[7:].strip()
                return token or None
            return value
    return None


def _extract_requester_subject(
    scope: dict[str, Any],
    verifier: SignedJwtApproverVerifier | PublicKeyJwtApproverVerifier | None = None,
    *,
    iap_audience: str = "",
    iap_verifier: Callable[[str, str], str] | None = None,
    require_email: bool = False,
) -> str:
    """Extract cryptographically verified requester principal for Maker-Checker SoD.

    Checks dedicated X-End-User-Authorization (avoids Cloud Run IAM Authorization: Bearer
    OIDC collisions), then Authorization: Bearer, falling through to cryptographically
    verified X-Goog-IAP-JWT-Assertion when Bearer holds a non-IdP Cloud Run IAM token.
    Raw X-Goog-Authenticated-User-Email headers are NEVER trusted.
    """
    if verifier is not None:
        for candidate in (
            _extract_header_jwt(scope, "x-end-user-authorization"),
            _extract_bearer_token(scope),
        ):
            if not candidate:
                continue
            try:
                # Standard OIDC requester ID tokens on ops_a2a may omit custom approver `roles`.
                verified = verifier.verify_token(candidate, require_roles=False)
                if require_email and not verified.email:
                    continue
                return verified.email if verified.email else verified.subject
            except TypeError:
                try:
                    verified = verifier.verify_token(candidate)
                    if require_email and not verified.email:
                        continue
                    return verified.email if verified.email else verified.subject
                except JwtAuthenticationError:
                    continue
            except JwtAuthenticationError:
                continue
    resolved_iap_aud = iap_audience.strip()
    if resolved_iap_aud:
        iap_jwt = _extract_header_jwt(scope, "x-goog-iap-jwt-assertion")
        if iap_jwt:
            try:
                if iap_verifier is not None:
                    return iap_verifier(iap_jwt, resolved_iap_aud).strip()
                return _verify_cloud_iap_assertion(
                    iap_jwt, resolved_iap_aud, require_email=require_email
                ).strip()
            except Exception as exc:
                _A2A_LOGGER.warning(
                    "Cloud IAP JWT verification rejected: %s", type(exc).__name__
                )
                return ""
    return ""


def _resolve_lob_profile(lob_profile: str | None = None) -> str:
    resolved = (lob_profile if lob_profile is not None else os.environ.get("LOB_PROFILE", "all")).strip().lower()
    if resolved not in VALID_LOB_PROFILES:
        raise ValueError(
            f"Unsupported LOB_PROFILE {resolved!r}; expected one of {sorted(VALID_LOB_PROFILES)}."
        )
    return resolved


def _is_live_mode_enabled() -> bool:
    return os.environ.get("GUOGLESTORE_LIVE_MODE", "").strip().lower() in {"1", "true", "yes"}


_VALID_HOST_HEADER_RE = re.compile(r"^[A-Za-z0-9.-]+(?::\d{1,5})?$")


def _require_verified_requester_identity(
    lob_profile: str,
    *,
    has_requester_auth: bool,
) -> bool:
    """Fail closed when Ops requester auth is enabled so unauthenticated calls cannot bypass Maker-Checker SoD."""
    if lob_profile not in {"ops", "all"}:
        return False
    raw = os.environ.get("REQUIRE_VERIFIED_REQUESTER_IDENTITY", "").strip().lower()
    if raw in {"0", "false", "no"}:
        return False
    if raw in {"1", "true", "yes"}:
        return True
    return lob_profile == "ops" and has_requester_auth and _is_live_mode_enabled()


def _run_live_retail_agent(question: str) -> str:
    """Invoke the live Phase 2 v3 LangGraph agent (BigQuery AGENTS + OKF v0.3)."""
    from phase2_agent.agent import DEFAULT_LOCATION, DEFAULT_MODEL_ID, run_agent

    model_id = os.environ.get("GEMINI_MODEL_ID", DEFAULT_MODEL_ID).strip() or DEFAULT_MODEL_ID
    location = os.environ.get("VERTEX_LOCATION", DEFAULT_LOCATION).strip() or DEFAULT_LOCATION
    result = run_agent(
        question,
        version="v3",
        enable_agents=True,
        enable_okf=True,
        model_id=model_id,
        location=location,
        trace_id=_current_trace_id(),
    )
    if result.response is not None and result.response.answer_md:
        return result.response.answer_md
    if result.error:
        raise RuntimeError(f"Live retail agent error: {result.error}")
    raise RuntimeError("Live retail agent returned an empty response.")


def _resolve_public_url(base_url: str | None = None) -> str:
    env_url = os.environ.get("A2A_PUBLIC_URL", "").strip() or os.environ.get("A2A_BASE_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    if base_url:
        return base_url.rstrip("/")
    return "http://127.0.0.1:8080"


def _resolve_request_base_url(scope: dict[str, Any], explicit_base_url: str | None) -> str:
    env_url = os.environ.get("A2A_PUBLIC_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    if explicit_base_url:
        return explicit_base_url.rstrip("/")
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
    if _is_live_mode_enabled():
        _A2A_LOGGER.warning("A2A_PUBLIC_URL is unset in live mode; ignoring untrusted X-Forwarded-Host.")
        host = (headers.get("host") or "").strip()
        if host and _VALID_HOST_HEADER_RE.fullmatch(host) and ".." not in host:
            return f"https://{host}".rstrip("/")
        return _resolve_public_url()
    host = (headers.get("x-forwarded-host") or headers.get("host") or "").strip()
    if host and _VALID_HOST_HEADER_RE.fullmatch(host) and ".." not in host:
        raw_scheme = (headers.get("x-forwarded-proto") or scope.get("scheme", "http")).strip().lower()
        scheme = raw_scheme if raw_scheme in {"http", "https"} else "http"
        return f"{scheme}://{host}".rstrip("/")
    return _resolve_public_url()


def _load_card_metadata(path: Path) -> dict[str, Any]:
    raw_text = path.read_text(encoding="utf-8")
    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    if project_id:
        raw_text = raw_text.replace("<PROJECT_ID>", project_id)
    return json.loads(raw_text)


def _build_skill_from_dict(skill: dict[str, Any]) -> AgentSkill:
    return AgentSkill(
        id=skill["id"],
        name=skill["name"],
        description=skill["description"],
        tags=list(skill.get("tags", [])),
        examples=list(skill.get("examples", [])),
    )


def build_agent_card(
    base_url: str | None = None,
    lob_profile: str = "all",
) -> AgentCard:
    """Build the A2A v1.0 AgentCard for GuogleStore (all, finance, or ops LoB profile)."""
    profile = _resolve_lob_profile(lob_profile)
    root_url = _resolve_public_url(base_url)

    card_meta: dict[str, Any] | None = None
    if profile == "finance":
        card_meta = _load_card_metadata(FINANCE_CARD_PATH)
        name = "GuogleStore Finance Agent"
        description = card_meta["description"]
        skills = [
            _build_skill_from_dict(s)
            for s in card_meta.get("skills", [])
            if s.get("id") == "retail_analytics"
        ]
    elif profile == "ops":
        card_meta = _load_card_metadata(OPS_CARD_PATH)
        name = "GuogleStore Ops Agent"
        description = card_meta["description"]
        skills = [
            _build_skill_from_dict(s)
            for s in card_meta.get("skills", [])
            if s.get("id") in {"supply_blast_radius", "hitl_action_proposal"}
        ]
    elif profile == "ops-executor":
        name = "GuogleStore Ops Executor"
        description = (
            "Deterministic HITL action decision and reconciliation service "
            "(zero LLM execution; dedicated guoglestore_ops_executor Spanner FGAC role)."
        )
        skills = [
            AgentSkill(
                id="hitl_action_execution",
                name="Deterministic HITL Action Decision & Reconciliation",
                description=(
                    "Authenticated HTTP-only endpoint (POST /actions/{proposal_id}/decision "
                    "and /reconcile) enforcing RS256 JWT RBAC, maker-checker SoD, execution "
                    "leases, and atomic Spanner-to-ERP state transitions. Chat RPC disabled."
                ),
                tags=["hitl", "cqrs", "spanner-fgac", "ops-executor"],
                examples=["POST /actions/{proposal_id}/decision"],
            )
        ]
    else:
        name = "GuogleStore Enterprise Retail Agent"
        description = (
            "Korean retail analytics (BigQuery AGENTS + OKF v0.3), supply-chain "
            "Blast Radius graph traversal, and CQRS HITL action proposal drafting."
        )
        skills = [
            AgentSkill(
                id="retail_analytics",
                name="Korean Retail Analytics",
                description=(
                    "Answer GMV and Net Recognized Revenue questions following Korean "
                    "VAT Act Art. 29(3)/29(5)/29(7)/30, KST monthly boundaries, and PG webhook deduplication."
                ),
                tags=["bigquery", "agents-schema", "okf", "korean-retail", "analytics"],
                examples=[
                    "2026년 8월 채널별 GMV와 순매출을 알려줘",
                    "8월 15일 PG 웹훅 중복 장애 영향 규모를 요약해줘",
                ],
            ),
            AgentSkill(
                id="supply_blast_radius",
                name="Supply-Chain Blast Radius Graph",
                description=(
                    "Traverse variable-depth supplier hierarchies (1..3 hops up, 1..3 hops down) "
                    "from defective returns to sibling-subsidiary open paid VIP orders."
                ),
                tags=["spanner-graph", "networkx", "blast-radius", "supply-chain"],
                examples=[
                    "SKU-ELEC-001 8월 불량 반품의 공급망 Blast Radius와 노출 VIP 고객을 분석해줘",
                ],
            ),
            AgentSkill(
                id="hitl_action_proposal",
                name="CQRS HITL Action Proposal",
                description=(
                    "Create PENDING_APPROVAL operational drafts (supplier settlement hold or "
                    "VIP apology coupon) without executing side effects before human approval."
                ),
                tags=["cqrs", "hitl", "langgraph", "settlement-hold", "vip-coupon"],
                examples=[
                    "SUP-OEM-01 정산 보류 15000000원 승인 초안을 생성해줘",
                    "영향 VIP 고객 대상 20000원 사과 쿠폰 승인 초안을 생성해줘",
                ],
            ),
        ]

    card_dict: dict[str, Any] = {
        "name": name,
        "description": description,
        "version": "1.0.0",
        "supportedInterfaces": [
            {
                "url": f"{root_url}/",
                "protocolBinding": "JSONRPC",
                "protocolVersion": PROTOCOL_VERSION_1_0,
            },
            {
                "url": root_url,
                "protocolBinding": "HTTP+JSON",
                "protocolVersion": PROTOCOL_VERSION_1_0,
            },
        ],
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extendedAgentCard": False,
        },
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "skills": [MessageToDict(s) for s in skills],
    }
    if card_meta and card_meta.get("securitySchemes"):
        card_dict["securitySchemes"] = card_meta["securitySchemes"]
    if card_meta and card_meta.get("securityRequirements"):
        card_dict["securityRequirements"] = card_meta["securityRequirements"]
    return ParseDict(card_dict, AgentCard(), ignore_unknown_fields=True)


def _extract_idempotency_key(text: str, prefix: str) -> str:
    match = re.search(r"idempotency_key[=:\s]+([A-Za-z0-9._-]+)", text)
    if match:
        return match.group(1)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}-{digest}"


class GuogleStoreA2AExecutor(AgentExecutor):
    """A2A AgentExecutor with zero-billing local routing and pluggable live hook."""

    def __init__(
        self,
        *,
        graph_engine: Any = None,
        action_store: Any = None,
        ground_truth: dict[str, Any] | None = None,
        live_agent_hook: LiveAgentHook | None = None,
        live_ops_hook: LiveOpsHook | None = None,
        lob_profile: str = "all",
    ) -> None:
        self.graph_engine = graph_engine
        self.action_store = action_store if action_store is not None else ActionProposalStore()
        self.ground_truth = ground_truth
        self.live_agent_hook = live_agent_hook
        self.live_ops_hook = live_ops_hook
        self.lob_profile = _resolve_lob_profile(lob_profile)

    @classmethod
    def from_local_artifacts(
        cls,
        *,
        csv_dir: Path | None = None,
        truth_path: Path | None = None,
        action_store: ActionProposalStore | None = None,
        live_agent_hook: LiveAgentHook | None = None,
        live_ops_hook: LiveOpsHook | None = None,
        lob_profile: str = "all",
    ) -> GuogleStoreA2AExecutor:
        """Initialize executor synchronously from local Phase 1 CSVs and ground truth."""
        engine = LocalSupplyGraphEngine.from_csv_dir(csv_dir or DEFAULT_CSV_DIR)
        resolved_truth_path = truth_path or DEFAULT_TRUTH_PATH
        truth: dict[str, Any] | None = None
        if resolved_truth_path.is_file():
            truth = json.loads(resolved_truth_path.read_text(encoding="utf-8"))
        return cls(
            graph_engine=engine,
            action_store=action_store,
            ground_truth=truth,
            live_agent_hook=live_agent_hook,
            live_ops_hook=live_ops_hook,
            lob_profile=lob_profile,
        )

    def _route_finance_request(self, user_text: str) -> dict[str, Any]:
        if self.live_agent_hook is not None:
            return {
                "skill": "retail_analytics",
                "mode": "live_agent_hook",
                "answer": self.live_agent_hook(user_text),
            }
        aug_totals = (
            self.ground_truth.get("monthly_totals", {}).get("2026-08-01")
            if self.ground_truth
            else None
        )
        return {
            "skill": "retail_analytics",
            "mode": "local_deterministic",
            "aug_2026_totals": aug_totals,
            "query": user_text,
        }

    def _route_ops_local_request(self, user_text: str) -> dict[str, Any] | None:
        lower = user_text.lower()
        trace_id = _current_trace_id()

        if any(token in lower for token in ("settlement", "hold", "정산 보류", "정산보류")):
            supplier_match = re.search(r"(SUP-[A-Z]+-\d+)", user_text)
            supplier_id = supplier_match.group(1) if supplier_match else "SUP-OEM-01"
            amount_match = re.search(r"(\d{5,})", user_text.replace(",", ""))
            hold_amount = int(amount_match.group(1)) if amount_match else 15_000_000
            draft, created = propose_settlement_hold(
                self.action_store,
                supplier_id=supplier_id,
                hold_amount_krw=hold_amount,
                reason="Aug 2026 SKU-ELEC-001 defective high-severity return spike",
                evidence_query_id="local-blast-radius-2026-08",
                idempotency_key=_extract_idempotency_key(user_text, "a2a-hold"),
                proposed_by=_current_caller_subject("a2a-server"),
                trace_id=trace_id,
            )
            return {
                "skill": "hitl_action_proposal",
                "created": created,
                "proposal": draft.model_dump(),
            }

        if any(token in lower for token in ("coupon", "쿠폰")):
            if self.graph_engine is None:
                raise RuntimeError("Supply graph engine is not configured.")
            report = self.graph_engine.run_blast_radius()
            draft, created = propose_vip_coupon(
                self.action_store,
                customer_ids=report.affected_vip_customer_ids,
                coupon_amount_krw=20_000,
                reason="Proactive VIP care for sibling-subsidiary open paid orders",
                evidence_query_id="local-blast-radius-2026-08",
                idempotency_key=_extract_idempotency_key(user_text, "a2a-coupon"),
                proposed_by=_current_caller_subject("a2a-server"),
                trace_id=trace_id,
            )
            return {
                "skill": "hitl_action_proposal",
                "created": created,
                "proposal": draft.model_dump(),
            }

        if any(
            token in lower
            for token in ("blast", "radius", "supply", "sibling", "공급망", "연쇄", "sku-elec-001")
        ):
            if self.graph_engine is None:
                raise RuntimeError("Supply graph engine is not configured.")
            report = self.graph_engine.run_blast_radius()
            return {
                "skill": "supply_blast_radius",
                "report": report.model_dump(),
            }

        return None

    def _route_local_request(self, user_text: str) -> dict[str, Any]:
        if self.lob_profile == "finance":
            return self._route_finance_request(user_text)

        if self.lob_profile == "ops-executor":
            return {
                "skill": "ops_executor",
                "status": "refused_out_of_scope",
                "answer": "GuogleStore Ops Executor는 A2A 채팅 요청을 처리하지 않으며 /actions/{proposal_id}/decision 및 /reconcile만 제공합니다.",
            }

        if self.lob_profile == "ops":
            if self.live_ops_hook is not None:
                resp = self.live_ops_hook(user_text)
                return {
                    "mode": "live_agent_hook",
                    "answer": resp.answer_md,
                    "structured": resp.model_dump(),
                }
            ops_result = self._route_ops_local_request(user_text)
            if ops_result is not None:
                return ops_result
            return {
                "skill": "ops_lob",
                "mode": "local_deterministic",
                "status": "refused_out_of_scope",
                "redirect_agent": "finance_agent",
                "answer": "월별 GMV·순매출 집계는 GuogleStore Finance Agent 소관입니다.",
            }

        if self.live_ops_hook is not None and any(
            token in user_text.lower()
            for token in (
                "settlement",
                "hold",
                "정산 보류",
                "정산보류",
                "coupon",
                "쿠폰",
                "blast",
                "radius",
                "supply",
                "sibling",
                "공급망",
                "연쇄",
                "sku-elec-001",
            )
        ):
            resp = self.live_ops_hook(user_text)
            return {
                "mode": "live_agent_hook",
                "answer": resp.answer_md,
                "structured": resp.model_dump(),
            }

        ops_result = self._route_ops_local_request(user_text)
        if ops_result is not None:
            return ops_result
        return self._route_finance_request(user_text)

    async def execute(
        self,
        context: RequestContext,
        event_queue: EventQueue,
    ) -> None:
        """Process an incoming A2A SendMessage request and enqueue the agent reply."""
        user_text = context.get_user_input()
        result_payload = await asyncio.to_thread(self._route_local_request, user_text)
        reply = new_text_message(
            text=json.dumps(result_payload, ensure_ascii=False),
            media_type="application/json",
            context_id=context.context_id,
            task_id=context.task_id,
        )
        await event_queue.enqueue_event(reply)

    async def cancel(
        self,
        context: RequestContext,
        event_queue: EventQueue,
    ) -> None:
        """Cancel is unsupported for synchronous local request execution."""
        raise NotImplementedError("Task cancellation is not enabled on this local A2A server.")


MAX_REQUEST_BODY_BYTES = 1_048_576
DEFAULT_RATE_LIMIT_PER_MIN = int(os.environ.get("A2A_RATE_LIMIT_PER_MIN", "60"))
_A2A_LOGGER = logging.getLogger("guoglestore.a2a")


class _SlidingWindowRateLimiter:
    """In-process per-caller sliding-window rate limiter with O(1) OrderedDict LRU eviction.

    For multi-replica production deployments, enforce global quotas at Cloud Armor or Redis.
    """

    def __init__(
        self,
        max_requests: int = DEFAULT_RATE_LIMIT_PER_MIN,
        window_seconds: float = 60.0,
        max_keys: int = 10_000,
    ) -> None:
        self.max_requests = max(1, max_requests)
        self.window_seconds = window_seconds
        self.max_keys = max(16, int(max_keys))
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def _evict_if_needed(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._hits:
            oldest_key, oldest_dq = next(iter(self._hits.items()))
            if not oldest_dq or oldest_dq[-1] < cutoff or len(self._hits) >= self.max_keys:
                self._hits.pop(oldest_key, None)
            else:
                break

    def allow(self, caller_key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bucket = self._hits.get(caller_key)
        if bucket is None:
            if len(self._hits) >= self.max_keys:
                self._evict_if_needed(now)
            bucket = deque()
            self._hits[caller_key] = bucket
        else:
            self._hits.move_to_end(caller_key)
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            return False
        bucket.append(now)
        return True


def _caller_key_from_scope(scope: dict[str, Any]) -> str:
    """Extract caller IP using the rightmost trusted-proxy XFF hop (resistant to XFF spoofing)."""
    headers = {k.lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
    raw_xff = headers.get(b"x-forwarded-for", "").strip()
    if raw_xff:
        hops = [part.strip() for part in raw_xff.split(",") if part.strip()]
        if hops:
            trusted_hops = max(1, int(os.environ.get("A2A_TRUSTED_PROXY_HOPS", "1")))
            idx = max(0, len(hops) - trusted_hops)
            return hops[idx]
    client = scope.get("client")
    return str(client[0]) if client else "unknown"


class PayloadTooLargeError(ValueError):
    """Raised when an incoming ASGI request body exceeds MAX_REQUEST_BODY_BYTES."""


async def _read_asgi_body(
    receive: Callable[[], Awaitable[dict[str, Any]]],
    *,
    max_bytes: int = MAX_REQUEST_BODY_BYTES,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        event = await receive()
        body = event.get("body", b"")
        if body:
            total += len(body)
            if total > max_bytes:
                raise PayloadTooLargeError(
                    f"Request body exceeds limit of {max_bytes} bytes."
                )
            chunks.append(body)
        if not event.get("more_body", False):
            break
    return b"".join(chunks)


async def _send_json_response(
    send: Callable[[dict[str, Any]], Awaitable[None]],
    status: int,
    payload: dict[str, Any],
) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(raw)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": raw})


def build_v03_agent_card(
    base_url: str | None = None,
    lob_profile: str = "all",
) -> dict[str, Any]:
    """Build an A2A v0.3.0 AgentCard dict compatible with Gemini Enterprise a2aAgentDefinition."""
    root_url = _resolve_public_url(base_url)
    v1_card = MessageToDict(build_agent_card(base_url=root_url, lob_profile=lob_profile))
    card_out: dict[str, Any] = {
        "name": v1_card["name"],
        "description": v1_card["description"],
        "version": v1_card["version"],
        "protocolVersion": "0.3.0",
        "preferredTransport": "JSONRPC",
        "url": f"{root_url}/",
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
        },
        "defaultInputModes": v1_card.get("defaultInputModes", ["text/plain", "application/json"]),
        "defaultOutputModes": v1_card.get("defaultOutputModes", ["text/plain", "application/json"]),
        "supportsAuthenticatedExtendedCard": False,
        "skills": v1_card.get("skills", []),
    }
    if v1_card.get("securitySchemes"):
        card_out["securitySchemes"] = v1_card["securitySchemes"]
    return card_out


def _is_v03_params(params_dict: dict[str, Any]) -> bool:
    msg = params_dict.get("message")
    if not isinstance(msg, dict):
        return False
    if msg.get("role") in _V03_TO_V10_ROLE or "kind" in msg:
        return True
    parts = msg.get("parts")
    if isinstance(parts, list):
        return any(isinstance(p, dict) and ("kind" in p or "type" in p) for p in parts)
    return False


def _normalize_v03_to_v10(params_dict: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, val in params_dict.items():
        if key != "message":
            normalized[key] = val
    msg = params_dict.get("message")
    if isinstance(msg, dict):
        clean_msg: dict[str, Any] = {}
        for key, val in msg.items():
            if key == "kind":
                continue
            if key == "role" and isinstance(val, str):
                clean_msg[key] = _V03_TO_V10_ROLE.get(val, val)
            elif key == "parts" and isinstance(val, list):
                clean_parts: list[dict[str, Any]] = []
                for part in val:
                    if isinstance(part, dict):
                        clean_part = {
                            pk: pv for pk, pv in part.items() if pk not in {"kind", "type"}
                        }
                        clean_parts.append(clean_part)
                clean_msg[key] = clean_parts
            else:
                clean_msg[key] = val
        normalized["message"] = clean_msg
    return normalized


def _format_v10_to_v03(result_dict: dict[str, Any]) -> dict[str, Any]:
    formatted: dict[str, Any] = {"kind": "message"}
    for key, val in result_dict.items():
        if key == "role" and isinstance(val, str):
            formatted[key] = _V10_TO_V03_ROLE.get(val, val)
        elif key == "parts" and isinstance(val, list):
            v03_parts: list[dict[str, Any]] = []
            for part in val:
                if not isinstance(part, dict):
                    continue
                if "text" in part:
                    text_val = part["text"]
                    try:
                        parsed = json.loads(text_val)
                        if (
                            isinstance(parsed, dict)
                            and parsed.get("mode") == "live_agent_hook"
                            and isinstance(parsed.get("answer"), str)
                        ):
                            text_val = parsed["answer"]
                    except (json.JSONDecodeError, TypeError):
                        pass
                    v03_parts.append({"kind": "text", "text": text_val})
                else:
                    v03_parts.append(part)
            formatted[key] = v03_parts
        else:
            formatted[key] = val
    return formatted


def _build_live_ops_hook(
    graph_engine: Any,
    action_store: Any,
    *,
    require_verified_requester: bool = False,
) -> LiveOpsHook:
    from phase2_agent.agent import DEFAULT_LOCATION

    model_id = (
        os.environ.get("OPS_GEMINI_MODEL_ID", "").strip()
        or os.environ.get("GEMINI_MODEL_ID", "").strip()
        or DEFAULT_OPS_MODEL_ID
    )
    location = os.environ.get("VERTEX_LOCATION", DEFAULT_LOCATION).strip() or DEFAULT_LOCATION
    ops_params = inspect.signature(run_ops_agent).parameters
    accepts_trace_id = "trace_id" in ops_params
    accepts_proposed_by = "proposed_by" in ops_params
    accepts_require_verified = "require_verified_requester" in ops_params

    def _invoke(question: str) -> OpsAgentResponse:
        extra_kwargs: dict[str, Any] = {}
        if accepts_trace_id:
            extra_kwargs["trace_id"] = _current_trace_id()
        if accepts_proposed_by:
            extra_kwargs["proposed_by"] = _current_caller_subject("ops-lob-agent")
        if accepts_require_verified:
            extra_kwargs["require_verified_requester"] = require_verified_requester
        return run_ops_agent(
            question,
            graph_engine=graph_engine,
            action_store=action_store,
            model_id=model_id,
            location=location,
            **extra_kwargs,
        )

    return _invoke


def _build_live_spanner_backends(
    database_role: str | None = None,
    *,
    include_graph_engine: bool = True,
) -> tuple[Any, Any]:
    from phase3_enterprise.spanner_live import (
        SpannerActionProposalStore,
        SpannerGraphEngine,
    )

    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
    instance_id = os.environ.get("SPANNER_INSTANCE_ID", "").strip()
    database_id = (
        os.environ.get("SPANNER_DATABASE_ID", DEFAULT_SPANNER_DATABASE_ID).strip()
        or DEFAULT_SPANNER_DATABASE_ID
    )
    if not project_id:
        raise ValueError("GOOGLE_CLOUD_PROJECT is required when SPANNER_INSTANCE_ID is set.")
    graph_engine = (
        SpannerGraphEngine(
            project_id=project_id,
            instance_id=instance_id,
            database_id=database_id,
            database_role=database_role,
        )
        if include_graph_engine
        else None
    )
    action_store = SpannerActionProposalStore(
        project_id=project_id,
        instance_id=instance_id,
        database_id=database_id,
        database_role=database_role,
    )
    return graph_engine, action_store


def _resolve_executor_action_store(default_store: Any) -> Any:
    executor_role = os.environ.get("SPANNER_EXECUTOR_DATABASE_ROLE", "").strip()
    spanner_instance_id = os.environ.get("SPANNER_INSTANCE_ID", "").strip()
    if _is_live_mode_enabled() and spanner_instance_id and executor_role:
        from phase3_enterprise.spanner_live import SpannerActionProposalStore

        project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
        database_id = (
            os.environ.get("SPANNER_DATABASE_ID", DEFAULT_SPANNER_DATABASE_ID).strip()
            or DEFAULT_SPANNER_DATABASE_ID
        )
        return SpannerActionProposalStore(
            project_id=project_id,
            instance_id=spanner_instance_id,
            database_id=database_id,
            database_role=executor_role,
        )
    return default_store


def _resolve_action_executor(
    explicit: ExternalActionExecutor | None,
    *,
    lob_profile: str = "all",
) -> ExternalActionExecutor:
    if explicit is not None:
        return explicit
    if os.environ.get("ONPREM_ERP_BASE_URL", "").strip():
        return HttpErpActionExecutor()
    allow_stub = os.environ.get("ALLOW_STUB_ACTION_EXECUTOR", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if _is_live_mode_enabled() and lob_profile == "ops-executor" and not allow_stub:
        raise RuntimeError(
            "ONPREM_ERP_BASE_URL is required for live LOB_PROFILE='ops-executor' "
            "(set ALLOW_STUB_ACTION_EXECUTOR=1 only for non-production dry-run environments)."
        )
    return StubActionExecutor()


def _extract_approver_token(scope: dict[str, Any]) -> str | None:
    """Extract approver JWT from X-Approver-Authorization (non-colliding with Cloud Run IAM) or Authorization: Bearer."""
    dedicated = _extract_header_jwt(scope, "x-approver-authorization")
    if dedicated:
        return dedicated
    return _extract_bearer_token(scope)


def _extract_bearer_token(scope: dict[str, Any]) -> str | None:
    for raw_key, raw_val in scope.get("headers", []):
        if raw_key.decode("latin-1").lower() == "authorization":
            value = raw_val.decode("latin-1").strip()
            if value.lower().startswith("bearer "):
                token = value[7:].strip()
                return token or None
            return None
    return None


_ACTION_DECISION_PATH_RE = re.compile(r"^/actions/([A-Za-z0-9_-]+)/decision$")
_ACTION_RECONCILE_PATH_RE = re.compile(r"^/actions/([A-Za-z0-9_-]+)/reconcile$")


def create_a2a_asgi_app(
    *,
    base_url: str | None = None,
    executor: GuogleStoreA2AExecutor | None = None,
    lob_profile: str | None = None,
    approver_verifier: SignedJwtApproverVerifier | PublicKeyJwtApproverVerifier | None = None,
    action_executor: ExternalActionExecutor | None = None,
    executor_action_store: Any = None,
    iap_jwt_verifier: Callable[[str, str], str] | None = None,
) -> Callable[[dict[str, Any], Any, Any], Awaitable[None]]:
    """Create a lightweight ASGI 3.0 A2A v1.0 + v0.3.0 server powered by a2a-sdk."""
    resolved_profile = (
        _resolve_lob_profile(lob_profile)
        if lob_profile is not None
        else (executor.lob_profile if executor is not None else _resolve_lob_profile())
    )
    agent_card = build_agent_card(base_url=base_url, lob_profile=resolved_profile)
    if executor is not None:
        resolved_executor = executor
    else:
        live_enabled = _is_live_mode_enabled()
        spanner_instance_id = os.environ.get("SPANNER_INSTANCE_ID", "").strip()
        live_hook = (
            _run_live_retail_agent
            if (live_enabled and resolved_profile in {"finance", "all"})
            else None
        )
        if live_enabled and resolved_profile == "finance":
            resolved_executor = GuogleStoreA2AExecutor(
                graph_engine=None,
                action_store=None,
                ground_truth=None,
                live_agent_hook=live_hook,
                lob_profile="finance",
            )
        elif live_enabled and spanner_instance_id and resolved_profile in {"ops", "ops-executor", "all"}:
            graph_engine, action_store = _build_live_spanner_backends(
                include_graph_engine=(resolved_profile != "ops-executor"),
            )
            truth = (
                json.loads(DEFAULT_TRUTH_PATH.read_text(encoding="utf-8"))
                if DEFAULT_TRUTH_PATH.is_file()
                else None
            )
            resolved_executor = GuogleStoreA2AExecutor(
                graph_engine=graph_engine,
                action_store=action_store,
                ground_truth=truth,
                live_agent_hook=live_hook,
                lob_profile=resolved_profile,
            )
        else:
            allow_local_spanner = os.environ.get(
                "ALLOW_LOCAL_SPANNER_FALLBACK", ""
            ).strip().lower() in {"1", "true", "yes"}
            if live_enabled and resolved_profile == "ops-executor":
                raise RuntimeError(
                    "SPANNER_INSTANCE_ID is required for live LOB_PROFILE='ops-executor'; "
                    "ephemeral in-memory SQLite is disabled in live execution mode."
                )
            if live_enabled and resolved_profile == "ops" and not allow_local_spanner:
                raise RuntimeError(
                    "SPANNER_INSTANCE_ID is required for live LOB_PROFILE='ops' "
                    "(set ALLOW_LOCAL_SPANNER_FALLBACK=1 only for zero-billing post-teardown demos)."
                )
            resolved_executor = GuogleStoreA2AExecutor.from_local_artifacts(
                live_agent_hook=live_hook,
                lob_profile=resolved_profile,
            )
        if live_enabled and resolved_profile in {"ops", "all"}:
            has_req_auth = bool(
                approver_verifier is not None
                or os.environ.get("HITL_APPROVER_JWT_PUBLIC_KEY_PEM", "").strip()
                or os.environ.get("HITL_APPROVER_JWT_PUBLIC_KEYS_JSON", "").strip()
                or os.environ.get("HITL_APPROVER_JWT_JWKS_URI", "").strip()
                or os.environ.get("HITL_APPROVER_JWT_SECRET", "").strip()
                or os.environ.get("CLOUD_IAP_AUDIENCE", "").strip()
            )
            resolved_executor.live_ops_hook = _build_live_ops_hook(
                resolved_executor.graph_engine,
                resolved_executor.action_store,
                require_verified_requester=_require_verified_requester_identity(
                    resolved_profile,
                    has_requester_auth=has_req_auth,
                ),
            )
    request_handler = DefaultRequestHandler(
        agent_executor=resolved_executor,
        task_store=InMemoryTaskStore(),
        agent_card=agent_card,
    )

    async def _dispatch_send_message(
        params_dict: dict[str, Any],
        *,
        trace_id: str = "",
        caller_subject: str = "",
    ) -> dict[str, Any]:
        is_v03 = _is_v03_params(params_dict)
        v10_params = _normalize_v03_to_v10(params_dict) if is_v03 else params_dict
        send_req = ParseDict(v10_params, SendMessageRequest(), ignore_unknown_fields=is_v03)
        token = _REQUEST_TRACE_ID.set(trace_id or uuid.uuid4().hex)
        caller_token = _REQUEST_CALLER_SUBJECT.set(caller_subject)
        try:
            result = await request_handler.on_message_send(send_req, ServerCallContext())
        finally:
            _REQUEST_CALLER_SUBJECT.reset(caller_token)
            _REQUEST_TRACE_ID.reset(token)
        result_dict = MessageToDict(result)
        return _format_v10_to_v03(result_dict) if is_v03 else result_dict

    rate_limiter = _SlidingWindowRateLimiter(
        max_requests=int(os.environ.get("A2A_RATE_LIMIT_PER_MIN", str(DEFAULT_RATE_LIMIT_PER_MIN)))
    )
    resolved_action_executor = _resolve_action_executor(
        action_executor,
        lob_profile=resolved_profile,
    )
    decision_store = (
        executor_action_store
        if executor_action_store is not None
        else _resolve_executor_action_store(resolved_executor.action_store)
    )
    reconcile_locks: dict[str, asyncio.Lock] = {}

    def _reconcile_lock_for(proposal_id: str) -> asyncio.Lock:
        lock = reconcile_locks.get(proposal_id)
        if lock is None:
            if len(reconcile_locks) >= 4096:
                idle_keys = [k for k, lk in reconcile_locks.items() if not lk.locked()]
                for k in idle_keys[:2048]:
                    reconcile_locks.pop(k, None)
            lock = asyncio.Lock()
            reconcile_locks[proposal_id] = lock
        return lock

    configured_iap_audience = os.environ.get("CLOUD_IAP_AUDIENCE", "").strip()
    raw_require_email = os.environ.get("HITL_APPROVER_REQUIRE_EMAIL", "").strip().lower()
    if raw_require_email in {"1", "true", "yes"}:
        require_approver_email = True
    elif raw_require_email in {"0", "false", "no"}:
        require_approver_email = False
    else:
        require_approver_email = bool(configured_iap_audience)

    # Initialize & cache JWT verifier once at startup (supports single PEM, multi-kid JSON, or JWKS URI).
    cached_jwt_verifier: SignedJwtApproverVerifier | PublicKeyJwtApproverVerifier | None
    if approver_verifier is not None:
        cached_jwt_verifier = approver_verifier
    elif (
        os.environ.get("HITL_APPROVER_JWT_PUBLIC_KEY_PEM", "").strip()
        or os.environ.get("HITL_APPROVER_JWT_PUBLIC_KEYS_JSON", "").strip()
        or os.environ.get("HITL_APPROVER_JWT_JWKS_URI", "").strip()
    ):
        cached_jwt_verifier = PublicKeyJwtApproverVerifier(
            require_email=require_approver_email,
        )
    elif os.environ.get("HITL_APPROVER_JWT_SECRET", "").strip():
        cached_jwt_verifier = SignedJwtApproverVerifier(
            require_email=require_approver_email,
        )
    else:
        cached_jwt_verifier = None

    def _resolve_jwt_verifier() -> SignedJwtApproverVerifier | PublicKeyJwtApproverVerifier | None:
        return cached_jwt_verifier

    async def _resolve_requester_subject(scope: dict[str, Any]) -> str | None:
        verifier = _resolve_jwt_verifier()
        req_require_email = (
            require_approver_email
            or bool(getattr(verifier, "require_email", False))
            or bool(configured_iap_audience)
        )
        return await asyncio.to_thread(
            _extract_requester_subject,
            scope,
            verifier,
            iap_audience=configured_iap_audience,
            iap_verifier=iap_jwt_verifier,
            require_email=req_require_email,
        )

    async def _load_proposal_or_error(
        proposal_id: str,
        *,
        trace_id: str,
        send: Any,
    ) -> tuple[Any, bool]:
        try:
            proposal = await asyncio.to_thread(decision_store.get_by_proposal_id, proposal_id)
        except Exception as exc:
            _A2A_LOGGER.exception(
                json.dumps(
                    {
                        "event": "hitl_action_store_read_error",
                        "proposal_id": proposal_id,
                        "trace_id": trace_id,
                        "error_type": type(exc).__name__,
                        "detail": str(exc),
                    },
                    ensure_ascii=False,
                )
            )
            await _send_json_response(
                send,
                503,
                {"error": "Action store unavailable.", "trace_id": trace_id},
            )
            return None, False
        if proposal is None:
            await _send_json_response(send, 404, {"error": f"Unknown proposal_id: {proposal_id}"})
            return None, False
        return proposal, True

    async def _complete_with_retry(
        proposal_id: str,
        *,
        approver_identity: str,
        receipt: str,
        trace_id: str,
        expected_attempt_token: str | None = None,
        extra_checker_identities: tuple[str, ...] = (),
    ) -> Any:
        _A2A_LOGGER.info(
            json.dumps(
                {
                    "event": "hitl_action_external_receipt",
                    "proposal_id": proposal_id,
                    "approver": approver_identity,
                    "execution_receipt": receipt,
                    "trace_id": trace_id,
                },
                ensure_ascii=False,
            )
        )
        last_err: Exception | None = None
        backoff_schedule = (0.2, 0.5, 1.0, 2.0)
        for attempt in range(len(backoff_schedule)):
            try:
                return await asyncio.to_thread(
                    decision_store.complete_execution,
                    proposal_id,
                    approver=approver_identity,
                    execution_receipt=receipt,
                    expected_attempt_token=expected_attempt_token,
                    extra_checker_identities=extra_checker_identities,
                )
            except (ValueError, PermissionError, KeyError):
                raise
            except Exception as exc:
                last_err = exc
                if attempt < len(backoff_schedule) - 1:
                    await asyncio.sleep(backoff_schedule[attempt])
        assert last_err is not None
        raise last_err

    async def _handle_action_decision(
        proposal_id: str,
        scope: dict[str, Any],
        receive: Any,
        send: Any,
    ) -> None:
        if resolved_profile in {"finance", "ops"}:
            await _send_json_response(
                send,
                403,
                {
                    "error": (
                        f"LOB_PROFILE={resolved_profile!r} does not execute action decisions; "
                        "submit approvals exclusively to the dedicated ops-executor service."
                    )
                },
            )
            return

        if not rate_limiter.allow(_caller_key_from_scope(scope)):
            await _send_json_response(send, 429, {"error": "Rate limit exceeded."})
            return

        verifier = _resolve_jwt_verifier()
        if verifier is None:
            await _send_json_response(
                send,
                503,
                {
                    "error": (
                        "HITL_APPROVER_JWT_PUBLIC_KEY_PEM / HITL_APPROVER_JWT_SECRET is not "
                        "configured; decisions are disabled on this service."
                    )
                },
            )
            return

        bearer_token = _extract_approver_token(scope)
        if not bearer_token:
            await _send_json_response(
                send,
                401,
                {"error": "Missing X-Approver-Authorization or Authorization: Bearer <jwt> header."},
            )
            return

        try:
            verified_claims = await asyncio.to_thread(verifier.verify_token, bearer_token)
        except JwtAuthenticationError as exc:
            await _send_json_response(send, 401, {"error": str(exc)})
            return

        try:
            raw_body = await _read_asgi_body(receive)
        except PayloadTooLargeError as exc:
            await _send_json_response(send, 413, {"error": str(exc)})
            return

        trace_id = _extract_trace_id(scope)
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            await _send_json_response(send, 400, {"error": f"Invalid JSON body: {exc}"})
            return

        if not isinstance(body, dict) or not isinstance(body.get("approved"), bool):
            await _send_json_response(
                send,
                400,
                {"error": "Request body must be a JSON object with boolean field 'approved'."},
            )
            return

        proposal, ok = await _load_proposal_or_error(proposal_id, trace_id=trace_id, send=send)
        if not ok:
            return

        # Enforce RBAC & maker-checker BEFORE leaking proposal lifecycle state (403 before 409).
        is_cross_entity = bool(proposal.payload.get("cross_entity_setoff_review_required", False))
        try:
            approver_identity = verifier.authorize_claims(
                proposal.action_type,
                verified_claims,
                cross_entity_setoff=is_cross_entity,
            )
            _enforce_maker_checker(
                proposal,
                approver_identity,
                extra_checker_identities=(verified_claims.email,) if verified_claims.email else (),
            )
        except JwtAuthenticationError as exc:
            await _send_json_response(send, 401, {"error": str(exc)})
            return
        except PermissionError as exc:
            await _send_json_response(send, 403, {"error": str(exc)})
            return

        async with _reconcile_lock_for(proposal_id):
            current_pre, ok = await _load_proposal_or_error(
                proposal_id, trace_id=trace_id, send=send
            )
            if not ok:
                return
            if current_pre.status != ActionStatus.PENDING_APPROVAL:
                await _send_json_response(
                    send,
                    409,
                    {
                        "error": (
                            f"Proposal {proposal_id} is already finalized with status "
                            f"{current_pre.status.value}."
                        )
                    },
                )
                return

            checker_extras = (verified_claims.email,) if verified_claims.email else ()
            try:
                if body["approved"]:
                    claimed = await asyncio.to_thread(
                        decision_store.claim_for_execution,
                        proposal_id,
                        approver=approver_identity,
                        extra_checker_identities=checker_extras,
                    )
                    try:
                        receipt = await asyncio.to_thread(
                            resolved_action_executor.execute,
                            claimed,
                            approver=approver_identity,
                        )
                    except Exception as exc:
                        # Only release the 60s execution lease on definite pre-dispatch failures
                        # (e.g. ConnectError/ConnectTimeout). Ambiguous failures (ReadTimeout/5xx)
                        # MUST retain the lease so concurrent cancel/retry cannot cause split-brain.
                        if is_definite_pre_dispatch_error(exc) and hasattr(
                            decision_store, "release_execution_lease"
                        ):
                            try:
                                await asyncio.to_thread(
                                    decision_store.release_execution_lease,
                                    proposal_id,
                                    attempt_token=claimed.attempt_token,
                                )
                            except Exception as lease_exc:
                                _A2A_LOGGER.warning(
                                    "Failed to release execution lease for %s: %s",
                                    proposal_id,
                                    type(lease_exc).__name__,
                                )
                        _A2A_LOGGER.exception(
                            json.dumps(
                                {
                                    "event": "hitl_action_execution_failed",
                                    "proposal_id": proposal_id,
                                    "trace_id": trace_id,
                                    "error_type": type(exc).__name__,
                                    "detail": str(exc),
                                },
                                ensure_ascii=False,
                            )
                        )
                        await _send_json_response(
                            send,
                            502,
                            {
                                "error": (
                                    "External action execution failed; proposal retained in "
                                    "APPROVED_EXECUTING for reconciliation via POST "
                                    f"/actions/{proposal_id}/reconcile."
                                ),
                                "proposal_id": proposal_id,
                                "trace_id": trace_id,
                            },
                        )
                        return
                    updated = await _complete_with_retry(
                        proposal_id,
                        approver_identity=approver_identity,
                        receipt=receipt,
                        trace_id=trace_id,
                        expected_attempt_token=claimed.attempt_token,
                        extra_checker_identities=checker_extras,
                    )
                else:
                    updated = await asyncio.to_thread(
                        decision_store.transition_status,
                        proposal_id,
                        ActionStatus.REJECTED,
                        approver=approver_identity,
                        extra_checker_identities=checker_extras,
                    )
            except KeyError as exc:
                await _send_json_response(send, 404, {"error": str(exc)})
                return
            except PermissionError as exc:
                await _send_json_response(send, 403, {"error": str(exc)})
                return
            except ValueError as exc:
                await _send_json_response(send, 409, {"error": str(exc)})
                return
            except Exception as exc:
                _A2A_LOGGER.exception(
                    json.dumps(
                        {
                            "event": "hitl_decision_store_error",
                            "proposal_id": proposal_id,
                            "trace_id": trace_id,
                            "error_type": type(exc).__name__,
                            "detail": str(exc),
                        },
                        ensure_ascii=False,
                    )
                )
                await _send_json_response(
                    send,
                    503,
                    {"error": "Action state transition failed.", "trace_id": trace_id},
                )
                return

        await _send_json_response(
            send,
            200,
            {"proposal": updated.model_dump(), "trace_id": trace_id},
        )

    async def _handle_action_reconcile(
        proposal_id: str,
        scope: dict[str, Any],
        receive: Any,
        send: Any,
    ) -> None:
        if resolved_profile in {"finance", "ops"}:
            await _send_json_response(
                send,
                403,
                {
                    "error": (
                        f"LOB_PROFILE={resolved_profile!r} does not support action reconciliation; "
                        "submit reconciliations exclusively to the dedicated ops-executor service."
                    )
                },
            )
            return

        if not rate_limiter.allow(_caller_key_from_scope(scope)):
            await _send_json_response(send, 429, {"error": "Rate limit exceeded."})
            return

        verifier = _resolve_jwt_verifier()
        if verifier is None:
            await _send_json_response(
                send,
                503,
                {"error": "JWT approver verifier is not configured; reconciliation disabled."},
            )
            return

        bearer_token = _extract_approver_token(scope)
        if not bearer_token:
            await _send_json_response(
                send,
                401,
                {"error": "Missing X-Approver-Authorization or Authorization: Bearer <jwt> header."},
            )
            return

        try:
            verified_claims = await asyncio.to_thread(verifier.verify_token, bearer_token)
        except JwtAuthenticationError as exc:
            await _send_json_response(send, 401, {"error": str(exc)})
            return

        try:
            raw_body = await _read_asgi_body(receive)
        except PayloadTooLargeError as exc:
            await _send_json_response(send, 413, {"error": str(exc)})
            return

        trace_id = _extract_trace_id(scope)
        if not raw_body.strip():
            await _send_json_response(
                send,
                400,
                {
                    "error": (
                        "Reconciliation body is required: specify {'action': 'complete', "
                        "'execution_receipt': '...'}, {'action': 'cancel'}, or {'action': 'retry'}."
                    )
                },
            )
            return

        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            await _send_json_response(send, 400, {"error": f"Invalid JSON body: {exc}"})
            return
        if not isinstance(parsed, dict):
            await _send_json_response(send, 400, {"error": "Request body must be a JSON object."})
            return
        body = parsed

        allowed_keys = {"action", "execution_receipt", "approved", "status", "reason"}
        unknown_keys = set(body.keys()) - allowed_keys
        if unknown_keys:
            await _send_json_response(
                send,
                400,
                {"error": f"Unsupported fields in reconciliation body: {sorted(unknown_keys)}"},
            )
            return

        explicit_receipt = str(body.get("execution_receipt") or "").strip()
        raw_action = str(body.get("action") or "").strip().lower()
        raw_status = str(body.get("status") or "").strip().upper()
        raw_approved = body.get("approved")

        is_cancel = (
            raw_action == "cancel"
            or raw_status == ActionStatus.REJECTED.value
            or raw_approved is False
        )
        is_complete = (
            raw_action == "complete"
            or raw_status == ActionStatus.APPROVED_EXECUTED.value
            or (bool(explicit_receipt) and not raw_action and not is_cancel)
        )
        is_retry = raw_action == "retry"

        if raw_action and raw_action not in {"complete", "cancel", "retry"}:
            await _send_json_response(
                send,
                400,
                {"error": f"Invalid action {raw_action!r}; expected 'complete', 'cancel', or 'retry'."},
            )
            return
        if raw_status and raw_status not in {ActionStatus.APPROVED_EXECUTED.value, ActionStatus.REJECTED.value}:
            await _send_json_response(
                send,
                400,
                {"error": f"Invalid status {raw_status!r}; expected 'APPROVED_EXECUTED' or 'REJECTED'."},
            )
            return
        if raw_approved is not None and not isinstance(raw_approved, bool):
            await _send_json_response(send, 400, {"error": "Field 'approved' must be a boolean."})
            return
        if sum(1 for flag in (is_cancel, is_complete, is_retry) if flag) != 1:
            await _send_json_response(
                send,
                400,
                {
                    "error": (
                        "Specify exactly one reconciliation intent: "
                        "{'action': 'complete', 'execution_receipt': '...'}, "
                        "{'action': 'cancel'} (or {'approved': false}), or {'action': 'retry'}."
                    )
                },
            )
            return
        if is_complete and not explicit_receipt:
            await _send_json_response(
                send,
                400,
                {"error": "Field 'execution_receipt' is required when completing reconciliation."},
            )
            return
        if is_cancel and explicit_receipt:
            await _send_json_response(
                send,
                400,
                {"error": "Cannot provide 'execution_receipt' when canceling a proposal."},
            )
            return
        if is_retry and explicit_receipt:
            await _send_json_response(
                send,
                400,
                {"error": "Cannot provide 'execution_receipt' when retrying execution."},
            )
            return

        proposal, ok = await _load_proposal_or_error(proposal_id, trace_id=trace_id, send=send)
        if not ok:
            return

        is_cross_entity = bool(proposal.payload.get("cross_entity_setoff_review_required", False))
        try:
            approver_identity = verifier.authorize_claims(
                proposal.action_type,
                verified_claims,
                cross_entity_setoff=is_cross_entity,
            )
            _enforce_maker_checker(
                proposal,
                approver_identity,
                extra_checker_identities=(verified_claims.email,) if verified_claims.email else (),
            )
        except JwtAuthenticationError as exc:
            await _send_json_response(send, 401, {"error": str(exc)})
            return
        except PermissionError as exc:
            await _send_json_response(send, 403, {"error": str(exc)})
            return

        async with _reconcile_lock_for(proposal_id):
            current, ok = await _load_proposal_or_error(proposal_id, trace_id=trace_id, send=send)
            if not ok:
                return
            if current.status != ActionStatus.APPROVED_EXECUTING:
                await _send_json_response(
                    send,
                    409,
                    {
                        "error": (
                            f"Proposal {proposal_id} is not in APPROVED_EXECUTING state "
                            f"(current: {current.status.value})."
                        )
                    },
                )
                return

            reconcile_extras = (verified_claims.email,) if verified_claims.email else ()
            try:
                if is_cancel:
                    _A2A_LOGGER.info(
                        json.dumps(
                            {
                                "event": "hitl_action_reconcile_cancel",
                                "proposal_id": proposal_id,
                                "original_approver": current.approver,
                                "reconciled_by": approver_identity,
                                "trace_id": trace_id,
                            },
                            ensure_ascii=False,
                        )
                    )
                    updated = await asyncio.to_thread(
                        decision_store.cancel_execution,
                        proposal_id,
                        approver=approver_identity,
                        extra_checker_identities=reconcile_extras,
                    )
                else:
                    expected_token: str | None = None
                    if is_complete:
                        receipt = explicit_receipt
                    else:
                        reclaimed = await asyncio.to_thread(
                            decision_store.reclaim_for_retry,
                            proposal_id,
                            approver=approver_identity,
                            extra_checker_identities=reconcile_extras,
                        )
                        expected_token = reclaimed.attempt_token
                        erp_approver = reclaimed.approver or approver_identity
                        _A2A_LOGGER.info(
                            json.dumps(
                                {
                                    "event": "hitl_action_reconcile_retry",
                                    "proposal_id": proposal_id,
                                    "original_approver": erp_approver,
                                    "reconciled_by": approver_identity,
                                    "trace_id": trace_id,
                                },
                                ensure_ascii=False,
                            )
                        )
                        try:
                            receipt = await asyncio.to_thread(
                                resolved_action_executor.execute,
                                reclaimed,
                                approver=erp_approver,
                            )
                        except Exception as exc:
                            if is_definite_pre_dispatch_error(exc) and hasattr(
                                decision_store, "release_execution_lease"
                            ):
                                try:
                                    await asyncio.to_thread(
                                        decision_store.release_execution_lease,
                                        proposal_id,
                                        attempt_token=expected_token,
                                    )
                                except Exception as lease_exc:
                                    _A2A_LOGGER.warning(
                                        "Failed to release execution lease during retry for %s: %s",
                                        proposal_id,
                                        type(lease_exc).__name__,
                                    )
                            raise
                    _A2A_LOGGER.info(
                        json.dumps(
                            {
                                "event": "hitl_action_reconcile_complete",
                                "proposal_id": proposal_id,
                                "original_approver": current.approver,
                                "reconciled_by": approver_identity,
                                "execution_receipt": receipt,
                                "trace_id": trace_id,
                            },
                            ensure_ascii=False,
                        )
                    )
                    updated = await _complete_with_retry(
                        proposal_id,
                        approver_identity=approver_identity,
                        receipt=receipt,
                        trace_id=trace_id,
                        expected_attempt_token=expected_token,
                        extra_checker_identities=reconcile_extras,
                    )
            except PermissionError as exc:
                await _send_json_response(send, 403, {"error": str(exc)})
                return
            except ValueError as exc:
                await _send_json_response(send, 409, {"error": str(exc)})
                return
            except Exception as exc:
                _A2A_LOGGER.exception(
                    json.dumps(
                        {
                            "event": "hitl_action_reconcile_failed",
                            "proposal_id": proposal_id,
                            "trace_id": trace_id,
                            "error_type": type(exc).__name__,
                            "detail": str(exc),
                        },
                        ensure_ascii=False,
                    )
                )
                await _send_json_response(
                    send,
                    502,
                    {"error": "Action reconciliation failed.", "proposal_id": proposal_id, "trace_id": trace_id},
                )
                return

        await _send_json_response(
            send,
            200,
            {
                "proposal": updated.model_dump(),
                "reconciled": True,
                "reconciled_by": approver_identity,
                "trace_id": trace_id,
            },
        )

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return

        method = scope["method"].upper()
        path = scope["path"]

        if method == "POST":
            decision_match = _ACTION_DECISION_PATH_RE.match(path)
            if decision_match is not None:
                await _handle_action_decision(decision_match.group(1), scope, receive, send)
                return
            reconcile_match = _ACTION_RECONCILE_PATH_RE.match(path)
            if reconcile_match is not None:
                await _handle_action_reconcile(reconcile_match.group(1), scope, receive, send)
                return

        if method == "GET" and path == "/healthz":
            await _send_json_response(send, 200, {"status": "ok"})
            return

        if method == "GET" and path == AGENT_CARD_WELL_KNOWN_PATH:
            resolved_url = _resolve_request_base_url(scope, base_url)
            await _send_json_response(
                send,
                200,
                MessageToDict(
                    build_agent_card(base_url=resolved_url, lob_profile=resolved_profile)
                ),
            )
            return

        if method == "GET" and path == AGENT_CARD_V03_WELL_KNOWN_PATH:
            resolved_url = _resolve_request_base_url(scope, base_url)
            await _send_json_response(
                send,
                200,
                build_v03_agent_card(base_url=resolved_url, lob_profile=resolved_profile),
            )
            return

        if method == "POST" and path in ("/message:send", "/v1/message:send"):
            if resolved_profile == "ops-executor":
                await _send_json_response(
                    send,
                    403,
                    {"error": "Ops Executor service does not expose chat/LLM A2A endpoints."},
                )
                return
            if not rate_limiter.allow(_caller_key_from_scope(scope)):
                await _send_json_response(send, 429, {"error": "Rate limit exceeded."})
                return
            try:
                raw_body = await _read_asgi_body(receive)
            except PayloadTooLargeError as exc:
                await _send_json_response(send, 413, {"error": str(exc)})
                return
            trace_id = _extract_trace_id(scope)
            verifier = _resolve_jwt_verifier()
            caller_subject = await _resolve_requester_subject(scope)
            if _require_verified_requester_identity(
                resolved_profile,
                has_requester_auth=(verifier is not None or bool(configured_iap_audience)),
            ) and not caller_subject:
                await _send_json_response(
                    send,
                    401,
                    {
                        "error": (
                            "Verified end-user identity (X-End-User-Authorization, Bearer JWT, "
                            "or Cloud IAP assertion) is required for Ops LoB requests."
                        ),
                        "trace_id": trace_id,
                    },
                )
                return
            try:
                body = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                await _send_json_response(send, 400, {"error": f"Invalid JSON payload: {exc}"})
                return
            if not isinstance(body, dict):
                await _send_json_response(send, 400, {"error": "Request body must be a JSON object."})
                return
            try:
                result_dict = await _dispatch_send_message(
                    body,
                    trace_id=trace_id,
                    caller_subject=caller_subject,
                )
            except ParseError as exc:
                await _send_json_response(send, 400, {"error": str(exc)})
                return
            except Exception as exc:
                if type(exc).__name__ == "InvalidParamsError":
                    await _send_json_response(send, 400, {"error": str(exc)})
                    return
                _A2A_LOGGER.exception(
                    json.dumps(
                        {
                            "event": "a2a_internal_error",
                            "trace_id": trace_id,
                            "error_type": type(exc).__name__,
                            "detail": str(exc),
                        },
                        ensure_ascii=False,
                    )
                )
                await _send_json_response(
                    send,
                    500,
                    {"error": "Internal server error", "trace_id": trace_id},
                )
                return
            await _send_json_response(send, 200, {"message": result_dict})
            return

        if method == "POST" and path in ("/", "/rpc"):
            if resolved_profile == "ops-executor":
                await _send_json_response(
                    send,
                    403,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32601,
                            "message": "Ops Executor service does not expose chat/LLM JSON-RPC.",
                        },
                    },
                )
                return
            if not rate_limiter.allow(_caller_key_from_scope(scope)):
                await _send_json_response(
                    send,
                    429,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32029, "message": "Rate limit exceeded."},
                    },
                )
                return
            try:
                raw_body = await _read_asgi_body(receive)
            except PayloadTooLargeError as exc:
                await _send_json_response(send, 413, {"error": str(exc)})
                return
            trace_id = _extract_trace_id(scope)
            try:
                rpc_req = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                await _send_json_response(
                    send,
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    },
                )
                return

            if not isinstance(rpc_req, dict):
                await _send_json_response(
                    send,
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32600,
                            "message": "Invalid Request: JSON-RPC payload must be an object.",
                        },
                    },
                )
                return

            req_id = rpc_req.get("id")
            rpc_method = rpc_req.get("method")
            if rpc_method not in JSONRPC_SEND_METHODS:
                await _send_json_response(
                    send,
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {rpc_method}"},
                    },
                )
                return

            raw_params = rpc_req.get("params", {})
            if not isinstance(raw_params, dict):
                await _send_json_response(
                    send,
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "Invalid params: expected JSON object."},
                    },
                )
                return

            try:
                verifier = _resolve_jwt_verifier()
                caller_subject = await _resolve_requester_subject(scope)
                if _require_verified_requester_identity(
                    resolved_profile,
                    has_requester_auth=(verifier is not None or bool(configured_iap_audience)),
                ) and not caller_subject:
                    await _send_json_response(
                        send,
                        401,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32001,
                                "message": (
                                    "Verified end-user identity (X-End-User-Authorization, Bearer JWT, "
                                    "or Cloud IAP assertion) is required for Ops LoB requests."
                                ),
                            },
                        },
                    )
                    return
                result_dict = await _dispatch_send_message(
                    raw_params,
                    trace_id=trace_id,
                    caller_subject=caller_subject,
                )
            except ParseError as exc:
                await _send_json_response(
                    send,
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": f"Invalid params: {exc}"},
                    },
                )
                return
            except Exception as exc:
                _A2A_LOGGER.exception(
                    json.dumps(
                        {
                            "event": "a2a_internal_error",
                            "trace_id": trace_id,
                            "error_type": type(exc).__name__,
                            "detail": str(exc),
                        },
                        ensure_ascii=False,
                    )
                )
                await _send_json_response(
                    send,
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32603,
                            "message": "Internal server error",
                            "data": {"trace_id": trace_id},
                        },
                    },
                )
                return

            await _send_json_response(
                send,
                200,
                {"jsonrpc": "2.0", "id": req_id, "result": result_dict},
            )
            return

        await _send_json_response(send, 404, {"error": f"Route not found: {method} {path}"})

    return app


def main() -> None:
    """Run the local A2A v1.0 + v0.3.0 server with uvicorn."""
    import uvicorn

    parser = argparse.ArgumentParser(description="Run GuogleStore A2A server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    args = parser.parse_args()

    base_url = _resolve_public_url(f"http://{args.host}:{args.port}")
    uvicorn.run(create_a2a_asgi_app(base_url=base_url), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
