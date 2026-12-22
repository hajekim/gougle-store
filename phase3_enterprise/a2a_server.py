"""A2A Protocol v1.0 server wrapping GuogleStore analytics, Blast Radius, and CQRS HITL."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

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
    propose_settlement_hold,
    propose_vip_coupon,
)
from phase3_enterprise.local_graph_engine import DEFAULT_CSV_DIR, LocalSupplyGraphEngine

DEFAULT_TRUTH_PATH = Path(__file__).resolve().parent.parent / "generated" / "expected_ground_truth.json"
JSONRPC_SEND_METHODS = frozenset({"SendMessage", "message/send"})

LiveAgentHook = Callable[[str], str]


def build_agent_card(base_url: str = "http://127.0.0.1:8080") -> AgentCard:
    """Build the A2A v1.0 AgentCard for GuogleStore Enterprise Retail Agent."""
    root_url = base_url.rstrip("/")
    return AgentCard(
        name="GuogleStore Enterprise Retail Agent",
        description=(
            "Korean retail analytics (BigQuery AGENTS + OKF v0.3), supply-chain "
            "Blast Radius graph traversal, and CQRS HITL action proposal drafting."
        ),
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(
                url=f"{root_url}/",
                protocol_binding="JSONRPC",
                protocol_version=PROTOCOL_VERSION_1_0,
            ),
            AgentInterface(
                url=root_url,
                protocol_binding="HTTP+JSON",
                protocol_version=PROTOCOL_VERSION_1_0,
            ),
        ],
        capabilities=AgentCapabilities(
            streaming=False,
            push_notifications=False,
            extended_agent_card=False,
        ),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/plain", "application/json"],
        skills=[
            AgentSkill(
                id="retail_analytics",
                name="Korean Retail Analytics",
                description=(
                    "Answer GMV and Net Recognized Revenue questions following Korean "
                    "VAT Act Art. 29(5), KST monthly boundaries, and PG webhook deduplication."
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
                    "Traverse variable-depth supplier hierarchies (1..3 hops up, 0..3 hops down) "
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
        ],
    )


def _extract_idempotency_key(text: str, prefix: str) -> str:
    match = re.search(r"idempotency_key[=:\s]+([A-Za-z0-9._-]+)", text)
    if match:
        return match.group(1)
    digest = abs(hash(text)) % 10**10
    return f"{prefix}-{digest:010d}"


class GuogleStoreA2AExecutor(AgentExecutor):
    """A2A AgentExecutor with zero-billing local routing and pluggable live hook."""

    def __init__(
        self,
        *,
        graph_engine: LocalSupplyGraphEngine | None = None,
        action_store: ActionProposalStore | None = None,
        ground_truth: dict[str, Any] | None = None,
        live_agent_hook: LiveAgentHook | None = None,
    ) -> None:
        self.graph_engine = graph_engine
        self.action_store = action_store or ActionProposalStore()
        self.ground_truth = ground_truth
        self.live_agent_hook = live_agent_hook

    @classmethod
    def from_local_artifacts(
        cls,
        *,
        csv_dir: Path | None = None,
        truth_path: Path | None = None,
        action_store: ActionProposalStore | None = None,
        live_agent_hook: LiveAgentHook | None = None,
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
        )

    def _route_local_request(self, user_text: str) -> dict[str, Any]:
        lower = user_text.lower()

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
                proposed_by="a2a-server",
            )
            return {
                "skill": "hitl_action_proposal",
                "created": created,
                "proposal": draft.model_dump(),
            }

        if any(token in lower for token in ("coupon", "쿠폰")):
            if self.graph_engine is None:
                raise RuntimeError("LocalSupplyGraphEngine is not configured.")
            report = self.graph_engine.run_blast_radius()
            draft, created = propose_vip_coupon(
                self.action_store,
                customer_ids=report.affected_vip_customer_ids,
                coupon_amount_krw=20_000,
                reason="Proactive VIP care for sibling-subsidiary open paid orders",
                evidence_query_id="local-blast-radius-2026-08",
                idempotency_key=_extract_idempotency_key(user_text, "a2a-coupon"),
                proposed_by="a2a-server",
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
                raise RuntimeError("LocalSupplyGraphEngine is not configured.")
            report = self.graph_engine.run_blast_radius()
            return {
                "skill": "supply_blast_radius",
                "report": report.model_dump(),
            }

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


async def _read_asgi_body(receive: Callable[[], Awaitable[dict[str, Any]]]) -> bytes:
    chunks: list[bytes] = []
    while True:
        event = await receive()
        body = event.get("body", b"")
        if body:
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


def create_a2a_asgi_app(
    *,
    base_url: str = "http://127.0.0.1:8080",
    executor: GuogleStoreA2AExecutor | None = None,
) -> Callable[[dict[str, Any], Any, Any], Awaitable[None]]:
    """Create a lightweight ASGI 3.0 A2A v1.0 server powered by a2a-sdk."""
    agent_card = build_agent_card(base_url=base_url)
    card_payload = MessageToDict(agent_card)
    resolved_executor = executor or GuogleStoreA2AExecutor.from_local_artifacts()
    request_handler = DefaultRequestHandler(
        agent_executor=resolved_executor,
        task_store=InMemoryTaskStore(),
        agent_card=agent_card,
    )

    async def _dispatch_send_message(params_dict: dict[str, Any]) -> dict[str, Any]:
        send_req = ParseDict(params_dict, SendMessageRequest())
        result = await request_handler.on_message_send(send_req, ServerCallContext())
        return MessageToDict(result)

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return

        method = scope["method"].upper()
        path = scope["path"]

        if method == "GET" and path == "/healthz":
            await _send_json_response(send, 200, {"status": "ok"})
            return

        if method == "GET" and path == AGENT_CARD_WELL_KNOWN_PATH:
            await _send_json_response(send, 200, card_payload)
            return

        if method == "POST" and path in ("/message:send", "/v1/message:send"):
            raw_body = await _read_asgi_body(receive)
            try:
                body = json.loads(raw_body.decode("utf-8"))
                result_dict = await _dispatch_send_message(body)
            except (json.JSONDecodeError, ParseError, ValueError) as exc:
                await _send_json_response(send, 400, {"error": str(exc)})
                return
            await _send_json_response(send, 200, {"message": result_dict})
            return

        if method == "POST" and path in ("/", "/rpc"):
            raw_body = await _read_asgi_body(receive)
            try:
                rpc_req = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError as exc:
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

            try:
                result_dict = await _dispatch_send_message(rpc_req.get("params", {}))
            except (ParseError, ValueError) as exc:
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

            await _send_json_response(
                send,
                200,
                {"jsonrpc": "2.0", "id": req_id, "result": result_dict},
            )
            return

        await _send_json_response(send, 404, {"error": f"Route not found: {method} {path}"})

    return app


def main() -> None:
    """Run the local A2A v1.0 server with uvicorn."""
    import uvicorn

    parser = argparse.ArgumentParser(description="Run GuogleStore A2A v1.0 local server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    args = parser.parse_args()

    base_url = os.environ.get("A2A_BASE_URL", f"http://{args.host}:{args.port}")
    uvicorn.run(create_a2a_asgi_app(base_url=base_url), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
