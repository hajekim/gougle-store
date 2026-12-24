"""Reference Google ADK BaseAgent/AdkApp wrapper for native adkAgentDefinition registration.

When deploying a LangChain/LangGraph agent to Vertex AI Agent Engine:
- Use `A2aAgent` (`phase3_enterprise/deploy_agent_engine_a2a.py`) when registering via
  Gemini Enterprise `a2aAgentDefinition` — NO Google ADK dependency is required.
- Use this `BaseAgent` + `AdkApp` wrapper ONLY when registering via Gemini Enterprise's
  native `adkAgentDefinition` (Reasoning Engine / ADK native integration).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator
from typing import Any

from phase2_agent.agent import DEFAULT_LOCATION, DEFAULT_MODEL_ID, run_agent


def build_adk_wrapped_langgraph_agent(
    *,
    name: str = "guoglestore_retail_adk_wrapper",
    description: str = (
        "ADK BaseAgent wrapper delegating Korean retail analytics queries to the "
        "GuogleStore LangGraph v3 agent (BigQuery AGENTS + OKF v0.3)."
    ),
    model_id: str | None = None,
    location: str | None = None,
) -> Any:
    """Build a Google ADK BaseAgent subclass wrapping GuogleStore's LangGraph v3 agent.

    Requires `google-adk` (`pip install google-adk`) at runtime.
    """
    try:
        from google.adk.agents import BaseAgent
        from google.adk.events import Event
        from google.genai import types as genai_types
    except ImportError as exc:
        raise ImportError(
            "google-adk is required only for native adkAgentDefinition deployment. "
            "Install with: pip install google-adk"
        ) from exc

    resolved_model = model_id or os.environ.get("GEMINI_MODEL_ID", "").strip() or DEFAULT_MODEL_ID
    resolved_location = location or os.environ.get("VERTEX_LOCATION", "").strip() or DEFAULT_LOCATION

    class GuogleStoreLangGraphAdkAgent(BaseAgent):
        """Thin ADK BaseAgent delegating turn execution to LangGraph v3."""

        async def _run_async_impl(self, ctx: Any) -> AsyncGenerator[Any, None]:
            user_text = ""
            if getattr(ctx, "user_content", None) and getattr(ctx.user_content, "parts", None):
                parts = [p.text for p in ctx.user_content.parts if getattr(p, "text", None)]
                user_text = "\n".join(parts).strip()

            if not user_text:
                answer = "질문 내용이 비어 있습니다. 구오글스토어 리테일 분석 질문을 입력해 주세요."
            else:
                result = await asyncio.to_thread(
                    run_agent,
                    user_text,
                    version="v3",
                    enable_agents=True,
                    enable_okf=True,
                    model_id=resolved_model,
                    location=resolved_location,
                )
                if result.response is not None and result.response.answer_md:
                    answer = result.response.answer_md
                elif result.error:
                    answer = f"에이전트 실행 오류: {result.error}"
                else:
                    answer = "응답을 생성하지 못했습니다."

            yield Event(
                author=self.name,
                content=genai_types.Content(
                    role="model",
                    parts=[genai_types.Part(text=answer)],
                ),
            )

    return GuogleStoreLangGraphAdkAgent(name=name, description=description)


def build_adk_app(
    *,
    model_id: str | None = None,
    location: str | None = None,
    enable_tracing: bool = True,
) -> Any:
    """Wrap the ADK BaseAgent in Vertex AI `AdkApp` for `adkAgentDefinition` deployment."""
    try:
        from vertexai.agent_engines import AdkApp
    except ImportError as exc:
        raise ImportError(
            "google-cloud-aiplatform[agent_engines] is required to instantiate AdkApp."
        ) from exc

    root_agent = build_adk_wrapped_langgraph_agent(model_id=model_id, location=location)
    return AdkApp(agent=root_agent, enable_tracing=enable_tracing)
