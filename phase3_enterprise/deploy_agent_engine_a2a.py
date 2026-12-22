"""Deploy GuogleStore LangGraph v3 AgentExecutor to Vertex AI Agent Engine via A2aAgent.

Architecture note:
- Uses `vertexai.preview.reasoning_engines.templates.a2a.A2aAgent` directly with
  LangChain/LangGraph (`phase2_agent.agent.run_agent(version="v3")`) — NO Google ADK
  dependency is required.
- SDK version constraint (verified against `google-cloud-aiplatform==2.13.0`):
  Vertex AI Agent Engine's `A2aAgent` template expects `a2a-sdk>=0.3.0,<1.0.0`
  (specifically `a2a.types.TransportProtocol` and `a2a.server.apps.rest.rest_adapter.RESTAdapter`),
  whereas the standalone Cloud Run server (`phase3_enterprise/a2a_server.py`) uses
  `a2a-sdk==1.4.1` (A2A v1.0). Run this deployer from an environment with
  `google-cloud-aiplatform[agent_engines]` and `a2a-sdk[http-server]>=0.3.0,<1.0.0`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
from typing import Any

import httpx

DEFAULT_REGION = "us-central1"
DEFAULT_DISPLAY_NAME = "guoglestore-a2a-agent-engine"
DEFAULT_VERTEX_LOCATION = "global"
DEFAULT_MODEL_ID = "gemini-3.8-flash"

AGENT_ENGINE_REQUIREMENTS: list[str] = [
    "google-cloud-aiplatform[agent_engines]>=2.13.0",
    "a2a-sdk[http-server]>=0.3.20,<1.0.0",
    "langchain==1.7.1",
    "langgraph==1.3.5",
    "langchain-google-genai>=4.0.0,<4.6.0",
    "google-cloud-bigquery==3.47.2",
    "google-cloud-storage==3.18.2",
    "pydantic>=2.10.0",
    "pyyaml>=6.0.2",
]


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


def build_a2a_agent_executor_factory() -> Any:
    """Return a cloudpickle-safe factory creating the LangGraph v3 A2A AgentExecutor."""

    def _create_executor(**_kwargs: Any) -> Any:
        from a2a.server.agent_execution import AgentExecutor, RequestContext
        from a2a.server.events import EventQueue
        from a2a.utils import new_agent_text_message

        class GuogleStoreAgentEngineExecutor(AgentExecutor):
            """A2A AgentExecutor wrapping GuogleStore LangGraph v3 (BigQuery AGENTS + OKF v0.3)."""

            async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
                from phase2_agent.agent import run_agent

                user_text = context.get_user_input()
                model_id = os.environ.get("GEMINI_MODEL_ID", DEFAULT_MODEL_ID)
                vertex_location = os.environ.get("VERTEX_LOCATION", DEFAULT_VERTEX_LOCATION)
                result = await asyncio.to_thread(
                    run_agent,
                    user_text,
                    version="v3",
                    enable_agents=True,
                    enable_okf=True,
                    model_id=model_id,
                    location=vertex_location,
                )
                if result.response is not None and result.response.answer_md:
                    answer = result.response.answer_md
                elif result.error:
                    answer = f"Agent error: {result.error}"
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
    display_name: str = DEFAULT_DISPLAY_NAME,
) -> Any:
    """Build the Vertex AI A2aAgent instance backed by GuogleStore LangGraph v3."""
    _assert_compatible_a2a_sdk()
    from a2a.types import AgentSkill
    from vertexai.preview.reasoning_engines.templates.a2a import A2aAgent, create_agent_card

    skills = [
        AgentSkill(
            id="retail_analytics",
            name="Korean Retail Analytics",
            description=(
                "Answer GMV, Net Recognized Revenue (Korean VAT Act Art. 29(5)), "
                "KST monthly boundaries, and PG webhook deduplication questions via "
                "BigQuery AGENTS schema and OKF v0.3."
            ),
            tags=["bigquery", "agents-schema", "okf", "korean-retail", "langgraph"],
            examples=[
                "2026년 8월 자사 앱(own_app)과 네이버 스마트스토어의 GMV 및 순매출을 알려줘",
            ],
        ),
    ]
    agent_card = create_agent_card(
        agent_name=display_name,
        description=(
            "GuogleStore Korean Retail Analytics Agent (LangGraph v3 + BigQuery AGENTS + "
            "OKF v0.3) deployed on Vertex AI Agent Engine via A2aAgent without ADK."
        ),
        skills=skills,
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        streaming=False,
    )
    return A2aAgent(
        agent_card=agent_card,
        agent_executor_builder=build_a2a_agent_executor_factory(),
    )


def deploy_agent_engine(
    *,
    project_id: str,
    bucket_name: str,
    region: str = DEFAULT_REGION,
    display_name: str = DEFAULT_DISPLAY_NAME,
    vertex_location: str = DEFAULT_VERTEX_LOCATION,
    model_id: str = DEFAULT_MODEL_ID,
) -> Any:
    """Deploy GuogleStore A2aAgent to Vertex AI Agent Engine and return the remote handle."""
    import vertexai
    from vertexai import agent_engines

    staging_bucket = os.environ.get("AGENT_ENGINE_STAGING_BUCKET", f"gs://{bucket_name}")
    vertexai.init(project=project_id, location=region, staging_bucket=staging_bucket)

    a2a_app = build_agent_engine_a2a_app(display_name=display_name)
    remote_agent = agent_engines.create(
        agent_engine=a2a_app,
        requirements=AGENT_ENGINE_REQUIREMENTS,
        extra_packages=["phase2_agent"],
        display_name=display_name,
        description=(
            "GuogleStore Korean Retail Analytics Agent (LangGraph v3) deployed as A2aAgent "
            "on Vertex AI Agent Engine."
        ),
        env_vars={
            "GUOGLESTORE_BUCKET": bucket_name,
            "VERTEX_LOCATION": vertex_location,
            "GEMINI_MODEL_ID": model_id,
        },
    )
    return remote_agent


def verify_remote_a2a_agent(
    *,
    resource_name: str,
    region: str = DEFAULT_REGION,
    query: str = "2026년 8월 15일 PG 웹훅 중복 장애의 중복 주문 건수와 과다계상 GMV 금액을 간단히 요약해 줘.",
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
    parser = argparse.ArgumentParser(
        description="Deploy and verify GuogleStore A2aAgent on Vertex AI Agent Engine."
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
        default=os.environ.get("AGENT_ENGINE_DISPLAY_NAME", DEFAULT_DISPLAY_NAME),
    )
    parser.add_argument(
        "--verify-only",
        default="",
        help="Existing Reasoning Engine resource name to verify without redeploying.",
    )
    args = parser.parse_args()

    if args.verify_only:
        verification = verify_remote_a2a_agent(
            resource_name=args.verify_only,
            region=args.region,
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
        display_name=args.display_name,
    )
    resource_name = remote_agent.resource_name
    print(f"DEPLOYED_AGENT_ENGINE={resource_name}", flush=True)
    verification = verify_remote_a2a_agent(
        resource_name=resource_name,
        region=args.region,
    )
    print(json.dumps(verification, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
