"""Deploy GuogleStore Finance or Ops LangGraph AgentExecutor to Vertex AI Agent Engine via A2aAgent.

Architecture note:
- Uses `vertexai.preview.reasoning_engines.templates.a2a.A2aAgent` directly with
  LangChain/LangGraph (`phase2_agent.agent.run_agent` for Finance LoB,
  `phase3_enterprise.ops_agent.run_ops_agent` for Ops LoB) — NO Google ADK
  dependency is required.
- SDK version constraint (verified against `google-cloud-aiplatform==2.13.0`):
  The `vertexai.preview.reasoning_engines.templates.a2a.A2aAgent` template used here
  expects `a2a-sdk>=0.3.0,<1.0.0` (specifically `a2a.types.TransportProtocol` and
  `a2a.server.apps.rest.rest_adapter.RESTAdapter`), whereas the GA template
  `vertexai.agent_engines.templates.a2a` in `2.13.0` supports `a2a-sdk>=1.0`
  (note `google-cloud-aiplatform==2.13.0` still pins `google-genai<3.0.0`).
  The standalone Cloud Run server (`phase3_enterprise/a2a_server.py`) runs on
  `a2a-sdk==1.4.1` and `google-genai==3.12.0` without this constraint. Run this
  deployer from an isolated environment with `google-cloud-aiplatform[agent_engines]`
  and `a2a-sdk[http-server]>=0.3.0,<1.0.0`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import subprocess
from typing import Any
import uuid

import httpx

_AE_LOGGER = logging.getLogger(__name__)

DEFAULT_REGION = "us-central1"
DEFAULT_LOB_PROFILE = "finance"
VALID_LOB_PROFILES = ("finance", "ops")
DEFAULT_DISPLAY_NAME = "guoglestore-a2a-agent-engine"
DEFAULT_OPS_DISPLAY_NAME = "guoglestore-ops-a2a-engine"
DEFAULT_VERTEX_LOCATION = "global"
DEFAULT_MODEL_ID = "gemini-4-hydrogen"
DEFAULT_OPS_MODEL_ID = "gemini-4-neon"
DEFAULT_SPANNER_DATABASE_ID = "guoglestore"

DEFAULT_FINANCE_VERIFY_QUERY = (
    "2026년 8월 15일 PG 웹훅 중복 장애의 중복 주문 건수와 과대계상 GMV 금액을 간단히 요약해 줘."
)
DEFAULT_OPS_VERIFY_QUERY = (
    "SKU-ELEC-001 8월 불량 반품의 공급망 Blast Radius와 노출 VIP 고객, 담당 MD를 요약해 줘."
)

AGENT_ENGINE_REQUIREMENTS: list[str] = [
    "google-cloud-aiplatform[agent_engines]>=2.13.0",
    "a2a-sdk[http-server]>=0.3.20,<1.0.0",
    "langchain==1.7.1",
    "langgraph==1.3.5",
    "langchain-google-genai>=4.0.0,<4.6.0",
    "google-cloud-bigquery==3.47.2",
    "google-cloud-storage==3.18.2",
    "httpx>=0.28.0",
    "pydantic>=2.10.0",
    "pyyaml>=6.0.2",
]

OPS_EXTRA_REQUIREMENTS: list[str] = [
    "google-cloud-spanner>=3.50.0",
    "networkx>=3.4.0",
]


def _resolve_lob_profile(lob_profile: str) -> str:
    resolved = lob_profile.strip().lower()
    if resolved not in VALID_LOB_PROFILES:
        raise ValueError(
            f"Unsupported lob_profile {resolved!r}; expected one of {list(VALID_LOB_PROFILES)}."
        )
    return resolved


def get_requirements_for_profile(lob_profile: str = DEFAULT_LOB_PROFILE) -> list[str]:
    """Return Agent Engine pip requirements for the selected LoB profile."""
    profile = _resolve_lob_profile(lob_profile)
    if profile == "ops":
        return [*AGENT_ENGINE_REQUIREMENTS, *OPS_EXTRA_REQUIREMENTS]
    return list(AGENT_ENGINE_REQUIREMENTS)


def _profile_defaults(
    lob_profile: str,
    *,
    spanner_instance_id: str = "",
) -> tuple[str, str, list[str], str]:
    profile = _resolve_lob_profile(lob_profile)
    if profile == "ops":
        packages = ["phase2_agent", "phase3_enterprise", "okf_bundle"]
        if not spanner_instance_id.strip() and Path("generated").is_dir():
            packages.append("generated")
        return (
            DEFAULT_OPS_DISPLAY_NAME,
            DEFAULT_OPS_MODEL_ID,
            packages,
            DEFAULT_OPS_VERIFY_QUERY,
        )
    return (
        DEFAULT_DISPLAY_NAME,
        DEFAULT_MODEL_ID,
        ["phase2_agent"],
        DEFAULT_FINANCE_VERIFY_QUERY,
    )


def _assert_compatible_a2a_sdk() -> None:
    try:
        import a2a.types as a2a_types
        from a2a.server.apps.rest.rest_adapter import RESTAdapter  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "Vertex AI Agent Engine A2aAgent requires a2a-sdk[http-server]>=0.3.20,<1.0.0 "
            "(a2a-sdk 1.x removed a2a.types.TransportProtocol and a2a.server.apps.rest.RESTAdapter)."
        ) from exc
    if not hasattr(a2a_types, "TransportProtocol"):
        raise RuntimeError(
            "Installed a2a-sdk lacks TransportProtocol (likely a2a-sdk>=1.0). "
            "Use an isolated venv with `a2a-sdk[http-server]>=0.3.20,<1.0.0` for Agent Engine deploy."
        )


def build_a2a_agent_executor_factory(lob_profile: str = DEFAULT_LOB_PROFILE) -> Any:
    """Return a cloudpickle-safe factory creating the Finance or Ops A2A AgentExecutor."""
    profile = _resolve_lob_profile(lob_profile)

    def _create_executor(**_kwargs: Any) -> Any:
        from a2a.server.agent_execution import AgentExecutor, RequestContext
        from a2a.server.events import EventQueue
        from a2a.utils import new_agent_text_message

        class GuogleStoreAgentEngineExecutor(AgentExecutor):
            """A2A AgentExecutor wrapping GuogleStore Finance or Ops LangGraph agent."""

            def __init__(self) -> None:
                self._graph_engine: Any = None
                self._action_store: Any = None

            def _get_ops_backends(self) -> tuple[Any, Any]:
                if self._graph_engine is not None and self._action_store is not None:
                    return self._graph_engine, self._action_store
                spanner_instance_id = os.environ.get("SPANNER_INSTANCE_ID", "").strip()
                if spanner_instance_id:
                    from phase3_enterprise.spanner_live import (
                        SpannerActionProposalStore,
                        SpannerGraphEngine,
                    )

                    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
                    spanner_db = (
                        os.environ.get("SPANNER_DATABASE_ID", DEFAULT_SPANNER_DATABASE_ID).strip()
                        or DEFAULT_SPANNER_DATABASE_ID
                    )
                    db_role = os.environ.get("SPANNER_DATABASE_ROLE", "").strip() or None
                    self._graph_engine = SpannerGraphEngine(
                        project_id=project_id,
                        instance_id=spanner_instance_id,
                        database_id=spanner_db,
                        database_role=db_role,
                    )
                    self._action_store = SpannerActionProposalStore(
                        project_id=project_id,
                        instance_id=spanner_instance_id,
                        database_id=spanner_db,
                        database_role=db_role,
                    )
                else:
                    live_enabled = os.environ.get("GUOGLESTORE_LIVE_MODE", "").strip().lower() in {
                        "1",
                        "true",
                        "yes",
                    }
                    allow_local = os.environ.get(
                        "ALLOW_LOCAL_SPANNER_FALLBACK", ""
                    ).strip().lower() in {"1", "true", "yes"}
                    if live_enabled and not allow_local:
                        raise RuntimeError(
                            "SPANNER_INSTANCE_ID is required for live Agent Engine Ops profile "
                            "(set ALLOW_LOCAL_SPANNER_FALLBACK=1 only for non-production local demos)."
                        )
                return self._graph_engine, self._action_store

            async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
                user_text = context.get_user_input()
                vertex_location = os.environ.get("VERTEX_LOCATION", "").strip() or DEFAULT_VERTEX_LOCATION

                req_trace_id = str(getattr(context, "task_id", "") or "").strip() or uuid.uuid4().hex
                if profile == "ops":
                    from phase3_enterprise.ops_agent import run_ops_agent

                    model_id = (
                        os.environ.get("OPS_GEMINI_MODEL_ID", "").strip()
                        or os.environ.get("GEMINI_MODEL_ID", "").strip()
                        or DEFAULT_OPS_MODEL_ID
                    )
                    graph_engine, action_store = self._get_ops_backends()
                    # Never trust unsigned client-supplied RequestContext.metadata for caller
                    # attribution; keep static fallback so REQUIRE_VERIFIED_REQUESTER_IDENTITY=1
                    # fails closed unless an authenticated identity gateway is attached.
                    try:
                        ops_resp = await asyncio.to_thread(
                            run_ops_agent,
                            user_text,
                            graph_engine=graph_engine,
                            action_store=action_store,
                            model_id=model_id,
                            location=vertex_location,
                            trace_id=req_trace_id,
                            proposed_by="ops-lob-agent",
                        )
                        answer = ops_resp.answer_md or "No response produced."
                    except Exception:
                        logging.getLogger("guoglestore.agent_engine").exception(
                            "Ops agent execution failed (trace_id=%s)",
                            req_trace_id,
                        )
                        answer = (
                            f"Agent execution failed (trace_id={req_trace_id}). "
                            "Check server logs for diagnostic details."
                        )
                else:
                    from phase2_agent.agent import run_agent

                    model_id = os.environ.get("GEMINI_MODEL_ID", "").strip() or DEFAULT_MODEL_ID
                    result = await asyncio.to_thread(
                        run_agent,
                        user_text,
                        version="v3",
                        enable_agents=True,
                        enable_okf=True,
                        model_id=model_id,
                        location=vertex_location,
                        trace_id=req_trace_id,
                    )
                    if result.response is not None and result.response.answer_md:
                        answer = result.response.answer_md
                    elif result.error:
                        logging.getLogger("guoglestore.agent_engine").error(
                            "Finance agent execution failed (trace_id=%s): %s",
                            req_trace_id,
                            result.error,
                        )
                        answer = (
                            f"Agent execution failed (trace_id={req_trace_id}). "
                            "Check server logs for diagnostic details."
                        )
                    else:
                        answer = "No response produced."

                await event_queue.enqueue_event(
                    new_agent_text_message(
                        answer,
                        context_id=context.context_id,
                        task_id=context.task_id,
                    )
                )

            async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
                raise NotImplementedError("Task cancellation is not enabled.")

        return GuogleStoreAgentEngineExecutor()

    return _create_executor


def build_agent_engine_a2a_app(
    *,
    display_name: str | None = None,
    lob_profile: str = DEFAULT_LOB_PROFILE,
) -> Any:
    """Build the Vertex AI A2aAgent instance backed by GuogleStore Finance or Ops LangGraph."""
    _assert_compatible_a2a_sdk()
    from a2a.types import AgentSkill
    from vertexai.preview.reasoning_engines.templates.a2a import A2aAgent, create_agent_card

    profile = _resolve_lob_profile(lob_profile)
    default_name, _, _, _ = _profile_defaults(profile)
    resolved_name = display_name or default_name

    if profile == "ops":
        skills = [
            AgentSkill(
                id="supply_blast_radius",
                name="Supply-Chain Blast Radius Graph",
                description=(
                    "Traverse variable-depth supplier hierarchies (1..3 hops up, 1..3 hops down) "
                    "from defective shared-component returns to sibling-subsidiary open paid VIP orders."
                ),
                tags=["ops", "spanner-graph", "networkx", "blast-radius", "supply-chain"],
                examples=[
                    "SKU-ELEC-001 8월 불량 반품의 공급망 Blast Radius와 노출 VIP 고객을 분석해줘",
                ],
            ),
            AgentSkill(
                id="hitl_action_proposal",
                name="CQRS HITL Action Proposal",
                description=(
                    "Create PENDING_APPROVAL operational drafts (SETTLEMENT_HOLD and VIP_COUPON) "
                    "subject to OKF v0.3 operational policy caps, Blast Radius verification, "
                    "and Approver RBAC enforcement (never executes autonomously)."
                ),
                tags=["ops", "cqrs", "hitl", "langgraph", "settlement-hold", "vip-coupon"],
                examples=[
                    "SUP-OEM-01 정산 보류 15000000원 승인 초안을 생성해줘",
                    "영향 VIP 고객 대상 20000원 사과 쿠폰 승인 초안을 생성해줘",
                ],
            ),
        ]
        description = (
            "GuogleStore MD/QA & VIP CS Operations Agent (Spanner Graph + OKF v0.3 + "
            "CQRS HITL) deployed on Vertex AI Agent Engine via A2aAgent without ADK."
        )
    else:
        skills = [
            AgentSkill(
                id="retail_analytics",
                name="Korean Retail Analytics",
                description=(
                    "Answer GMV, Net Recognized Revenue (Korean VAT Act Art. 29(3)/29(5)/29(7)/30), "
                    "KST monthly boundaries, and PG webhook deduplication questions via "
                    "BigQuery AGENTS schema and OKF v0.3."
                ),
                tags=["bigquery", "agents-schema", "okf", "korean-retail", "langgraph"],
                examples=[
                    "2026년 8월 자사 앱(own_app)과 네이버 스마트스토어의 GMV 및 순매출을 알려줘",
                ],
            ),
        ]
        description = (
            "GuogleStore Korean Retail Analytics Agent (LangGraph v3 + BigQuery AGENTS + "
            "OKF v0.3) deployed on Vertex AI Agent Engine via A2aAgent without ADK."
        )

    agent_card = create_agent_card(
        agent_name=resolved_name,
        description=description,
        skills=skills,
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        streaming=False,
    )
    return A2aAgent(
        agent_card=agent_card,
        agent_executor_builder=build_a2a_agent_executor_factory(lob_profile=profile),
    )


def deploy_agent_engine(
    *,
    project_id: str,
    bucket_name: str,
    region: str = DEFAULT_REGION,
    display_name: str | None = None,
    vertex_location: str = DEFAULT_VERTEX_LOCATION,
    model_id: str | None = None,
    lob_profile: str = DEFAULT_LOB_PROFILE,
    spanner_instance_id: str = "",
    spanner_database_id: str = DEFAULT_SPANNER_DATABASE_ID,
    service_account: str = "",
    allow_local_spanner_fallback: bool = False,
) -> Any:
    """Deploy GuogleStore Finance or Ops A2aAgent to Vertex AI Agent Engine."""
    import vertexai
    from vertexai import agent_engines

    profile = _resolve_lob_profile(lob_profile)
    if profile == "ops" and not spanner_instance_id.strip() and not allow_local_spanner_fallback:
        raise ValueError(
            "Ops Agent Engine deployment requires --spanner-instance-id "
            "(pass --allow-local-spanner-fallback only for non-prod dry runs)."
        )
    default_name, default_model, extra_packages, _ = _profile_defaults(
        profile, spanner_instance_id=spanner_instance_id
    )
    resolved_name = display_name or default_name
    resolved_model = model_id or default_model
    resolved_sa = service_account.strip() or os.environ.get("AGENT_ENGINE_SERVICE_ACCOUNT", "").strip()
    if profile == "ops" and not resolved_sa:
        _AE_LOGGER.warning(
            "Deploying Agent Engine Ops profile without a dedicated --service-account; "
            "production multi-LoB isolation should use Cloud Run (guoglestore-ops-sa) or pass a custom LoB SA."
        )

    staging_bucket = os.environ.get("AGENT_ENGINE_STAGING_BUCKET", f"gs://{bucket_name}")
    vertexai.init(project=project_id, location=region, staging_bucket=staging_bucket)

    a2a_app = build_agent_engine_a2a_app(
        display_name=resolved_name,
        lob_profile=profile,
    )
    env_vars: dict[str, str] = {
        "GUOGLESTORE_LIVE_MODE": "1",
        "LOB_PROFILE": profile,
        "VERTEX_LOCATION": vertex_location,
        "GEMINI_MODEL_ID": resolved_model,
    }
    if bucket_name:
        env_vars["GUOGLESTORE_BUCKET"] = bucket_name
    if profile == "ops" and spanner_instance_id.strip():
        env_vars["SPANNER_INSTANCE_ID"] = spanner_instance_id.strip()
        env_vars["SPANNER_DATABASE_ID"] = spanner_database_id.strip() or DEFAULT_SPANNER_DATABASE_ID
        env_vars["SPANNER_DATABASE_ROLE"] = (
            os.environ.get("SPANNER_DATABASE_ROLE", "").strip()
            or "guoglestore_ops_proposer"
        )
    elif profile == "ops" and allow_local_spanner_fallback:
        env_vars["ALLOW_LOCAL_SPANNER_FALLBACK"] = "1"

    desc_label = (
        "MD/QA & VIP CS Operations Agent (Spanner Graph + CQRS HITL)"
        if profile == "ops"
        else "Korean Retail Analytics Agent (LangGraph v3)"
    )
    create_kwargs: dict[str, Any] = {
        "agent_engine": a2a_app,
        "requirements": get_requirements_for_profile(profile),
        "extra_packages": extra_packages,
        "display_name": resolved_name,
        "description": f"GuogleStore {desc_label} deployed as A2aAgent on Vertex AI Agent Engine.",
        "env_vars": env_vars,
    }
    if resolved_sa:
        create_kwargs["service_account"] = resolved_sa
    remote_agent = agent_engines.create(**create_kwargs)
    return remote_agent


def verify_remote_a2a_agent(
    *,
    resource_name: str,
    region: str = DEFAULT_REGION,
    query: str = DEFAULT_FINANCE_VERIFY_QUERY,
) -> dict[str, Any]:
    """Verify the deployed Agent Engine A2aAgent card and live message:send endpoint."""
    token = subprocess.run(
        ["gcloud", "auth", "print-access-token"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    base_url = f"https://{region}-aiplatform.googleapis.com/v1beta1/{resource_name}/a2a/v1"

    with httpx.Client(timeout=180.0) as client:
        card_resp = client.get(f"{base_url}/card", headers=headers)
        card_data: Any = (
            card_resp.json() if card_resp.is_success else {"status": card_resp.status_code, "text": card_resp.text[:400]}
        )

        send_payload = {
            "message": {
                "messageId": "verify-ae-a2a-1",
                "role": "ROLE_USER",
                "content": [{"text": query}],
            }
        }
        send_resp = client.post(f"{base_url}/message:send", headers=headers, json=send_payload)
        send_data: Any = (
            send_resp.json() if send_resp.is_success else {"status": send_resp.status_code, "text": send_resp.text[:600]}
        )

    return {
        "resource_name": resource_name,
        "card_status": card_resp.status_code,
        "card": card_data,
        "send_status": send_resp.status_code,
        "send_response": send_data,
    }


def main() -> None:
    env_lob = os.environ.get("LOB_PROFILE", "").strip().lower()
    default_lob = env_lob if env_lob in VALID_LOB_PROFILES else DEFAULT_LOB_PROFILE
    parser = argparse.ArgumentParser(
        description="Deploy and verify GuogleStore Finance or Ops A2aAgent on Vertex AI Agent Engine."
    )
    parser.add_argument(
        "--lob-profile",
        choices=VALID_LOB_PROFILES,
        default=default_lob,
        help="LoB profile to deploy ('finance' or 'ops').",
    )
    parser.add_argument(
        "--project-id",
        default=os.environ.get("GOOGLE_CLOUD_PROJECT", ""),
    )
    parser.add_argument(
        "--bucket",
        default=os.environ.get("GUOGLESTORE_BUCKET", ""),
    )
    parser.add_argument(
        "--region",
        default=os.environ.get("AGENT_ENGINE_LOCATION", DEFAULT_REGION),
    )
    parser.add_argument(
        "--display-name",
        default=os.environ.get("AGENT_ENGINE_DISPLAY_NAME", ""),
    )
    parser.add_argument(
        "--model-id",
        default="",
    )
    parser.add_argument(
        "--spanner-instance-id",
        default=os.environ.get("SPANNER_INSTANCE_ID", "").strip(),
    )
    parser.add_argument(
        "--spanner-database-id",
        default=os.environ.get("SPANNER_DATABASE_ID", "").strip() or DEFAULT_SPANNER_DATABASE_ID,
    )
    parser.add_argument(
        "--service-account",
        default=os.environ.get("AGENT_ENGINE_SERVICE_ACCOUNT", ""),
        help="Optional custom runtime Service Account email for per-LoB IAM isolation on Agent Engine.",
    )
    parser.add_argument(
        "--allow-local-spanner-fallback",
        action="store_true",
        help="Allow Ops Agent Engine deploy without --spanner-instance-id (non-prod dry runs only).",
    )
    parser.add_argument(
        "--verify-only",
        default="",
        help="Existing Reasoning Engine resource name to verify without redeploying.",
    )
    args = parser.parse_args()

    profile = _resolve_lob_profile(args.lob_profile)
    default_name, default_model, _, default_verify_query = _profile_defaults(profile)
    display_name = args.display_name.strip() or default_name
    env_model = (
        os.environ.get("OPS_GEMINI_MODEL_ID", "").strip()
        if profile == "ops"
        else os.environ.get("GEMINI_MODEL_ID", "").strip()
    )
    model_id = args.model_id.strip() or env_model or default_model

    if args.verify_only:
        verification = verify_remote_a2a_agent(
            resource_name=args.verify_only,
            region=args.region,
            query=default_verify_query,
        )
        print(json.dumps(verification, ensure_ascii=False, indent=2))
        return

    if not args.project_id:
        raise ValueError("GOOGLE_CLOUD_PROJECT env var or --project-id is required.")
    if not args.bucket:
        raise ValueError("GUOGLESTORE_BUCKET env var or --bucket is required.")

    remote_agent = deploy_agent_engine(
        project_id=args.project_id,
        bucket_name=args.bucket,
        region=args.region,
        display_name=display_name,
        model_id=model_id,
        lob_profile=profile,
        spanner_instance_id=args.spanner_instance_id,
        spanner_database_id=args.spanner_database_id,
        service_account=args.service_account,
        allow_local_spanner_fallback=args.allow_local_spanner_fallback,
    )
    resource_name = remote_agent.resource_name
    print(f"DEPLOYED_AGENT_ENGINE={resource_name}", flush=True)
    verification = verify_remote_a2a_agent(
        resource_name=resource_name,
        region=args.region,
        query=default_verify_query,
    )
    print(json.dumps(verification, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
