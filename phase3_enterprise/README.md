# Phase 3: Runtime Deployment, Gemini Enterprise A2A (Part 5) & Spanner Graph / CQRS HITL (Part 6)

This package implements the **Parts 5 & 6** enterprise deployment and domain expansion layers for GuogleStore:

1. **Cloud Run & Vertex AI Agent Engine Deployment + Gemini Enterprise Dual-LoB A2A (Part 5)**:
   - `a2a_server.py`, `Dockerfile`, `deploy_cloud_run.sh` (dual A2A `v0.3.0 + v1.0` ASGI server with `LOB_PROFILE=finance|ops|all` for dual Cloud Run deployment: `guoglestore-finance-a2a` & `guoglestore-ops-a2a`)
   - `ops_agent.py` (shared MD/QA & VIP CS Ops LoB agent powering `LOB_PROFILE=ops|all` and Exp 3B evaluation)
   - `deploy_agent_engine_a2a.py` (Vertex AI Agent Engine `A2aAgent`, no ADK required; live Agent Engine deployment hosts Finance LoB only)
   - `adk_wrapper_reference.py` (Google ADK `BaseAgent`/`AdkApp` reference wrapper for native `adkAgentDefinition`)
   - `register_gemini_enterprise.py`, `gemini_enterprise_agent_card.json` (Discovery Engine dual-LoB registration via `--lob-profile finance|ops|all` for `GuogleStore Finance Agent` & `GuogleStore Ops Agent` + OAuth 2.0 3LO template)
   - `finance_agent_card.json`, `ops_agent_card.json` (production separate LoB Agent Cards with explicit Non-goals and isolated OAuth scopes)
2. **Spanner Graph DDL & ISO GQL + Local Zero-Billing Graph Engine (Part 6)**:
   - `spanner_graph_schema.sql`, `spanner_blast_radius.gql` (`SharedComponents` `COMP-BATT-L9` + 3-level supplier Blast Radius)
   - `local_graph_engine.py` (`networkx==3.7`)
3. **CQRS Write Plane + LangGraph HITL Subgraph (Part 6)**:
   - `action_subgraph.py` (Merchandising/QA & VIP CS Operations LoB: Approver RBAC `APPROVER_ROLES_BY_ACTION`, policy caps `50,000,000 KRW` hold / `50,000 KRW` VIP coupon, `policy_ref` / `trace_id`)
4. **Exp 3 Cross-LoB Router & Ops LoB Evaluation Suite + Exp 4 RAG vs OKF Comparison**:
   - `eval/routing_queries.yaml` (10), `eval/lob_ops_queries.yaml` (6), `eval/run_lob_eval.py` (`--mode local|live`), `eval/results/exp3_lob_routing_ops.json`, `eval/results/lob_eval_summary.md` (Exp 3A uses a self-built LLM router emulating Gemini Enterprise routing via Agent Card metadata; live Exp 3A/3B: **10/10 Router, 6/6 Ops, 0.0% Unauthorized Write**)
   - `eval/run_rag_vs_okf.py` (`--mode local|live`), `eval/results/exp4_rag_vs_okf.json`, `eval/results/rag_vs_okf_summary.md` (live Exp 4: Naive RAG **33.3%** Top-3 contamination / **50.0%** governance pass vs OKF v0.3 **0.0%** contamination / **100.0%** pass, `USD 0.053`)

---

## 1. Cloud Spanner Emulator Limitation & Local-First Verification

The official **Cloud Spanner Emulator does NOT support Spanner Graph** (`CREATE PROPERTY GRAPH` or ISO GQL queries). Spanner Graph is available only on managed **Cloud Spanner Enterprise** and **Enterprise Plus** instances.

To preserve a zero-billing local verification workflow:
- `spanner_graph_schema.sql` and `spanner_blast_radius.gql` provide the production GoogleSQL DDL and ISO GQL bidirectional variable-length traversal design (`Return -> SKU -> Supplier -[:SUBSIDIARY_OF]->{0,2} DefectiveBranch -[:SUBSIDIARY_OF]-> Holding <-[:SUBSIDIARY_OF]- SiblingBranch <-[:SUBSIDIARY_OF]-{0,2} SiblingSupplier <-[:SUPPLIED_BY]- SKU <-[:ITEM_FOR_SKU]- OpenItem -[:ITEM_IN_ORDER]-> OpenOrder(paid) -[:PLACED_BY]-> VIPCustomer` — 1-3 hops up to `holding` and 1-3 hops down via `sibling_branch` + `{0,2}`). No live Spanner instance is provisioned; local and Cloud Run executions use the local NetworkX graph engine and SQLite `ActionProposalStore` stand-in.
- `local_graph_engine.py` loads the deterministic Phase 1 CSVs (`generated/csv/`) into a typed `networkx.MultiDiGraph` and executes the exact same bidirectional variable-length traversal locally with zero cloud billing.

### Local-to-Spanner Enterprise Promotion Criteria

Keep fixed-depth 2-3 table analytical aggregations in BigQuery SQL. Promote operational graph workloads from local NetworkX/BigQuery to managed **Cloud Spanner Enterprise (Spanner Graph)** when all or most of the following hold:

| Dimension | Stay on BigQuery / Local | Promote to Spanner Graph (Enterprise) |
| :--- | :--- | :--- |
| Traversal Depth | Fixed 2-3 joins, batch post-hoc analytics | Variable-depth multi-hop paths (1-5+ hops) across supplier, SKU, order, and customer entities |
| Latency SLA | Seconds (BI / analytical Q&A) | Sub-second OLTP operational lookup during live incident response |
| Transactional Write-Back | Read-only reporting | Same-transaction ACID write-back of `ActionProposals` (`PENDING_APPROVAL` / `APPROVED_EXECUTED`) with `UNIQUE(idempotency_key)` |
| Cost Justification | Ad-hoc exploration or small demo volume | Sustained operational throughput justifying Spanner Enterprise node/processing-unit baseline |

---

## 2. CQRS Read Plane vs. Write Plane & HITL Gate

- **Read Plane (BigQuery)**: The analytics agent service account remains strictly Read-Only (`roles/bigquery.dataViewer` + `roles/bigquery.jobUser` + `maximum_bytes_billed`).
- **Write Plane (`action_subgraph.py` local SQLite stand-in; Spanner `ActionProposals` DDL as production design)**:
  - `propose_settlement_hold(...)` and `propose_vip_coupon(...)` can ONLY insert `PENDING_APPROVAL` drafts carrying `idempotency_key`, `evidence_query_id`, `policy_ref`, and `trace_id`.
  - Policy caps are enforced deterministically before persistence: `SETTLEMENT_HOLD` is capped at `50,000,000 KRW` (`policies/supply-recall-settlement-hold.md`) and `VIP_COUPON` is capped at `50,000 KRW` (`policies/vip-compensation-coupon.md`).
  - `build_hitl_action_graph(...)` compiles a LangGraph `StateGraph` with `MemorySaver` and `interrupt()` so execution halts before any side effect.
  - Approver RBAC (`APPROVER_ROLES_BY_ACTION`) restricts execution by action type (`md-lead` / `finance-controller` for `SETTLEMENT_HOLD`; `cs-lead` for `VIP_COUPON`). Only after an authorized human approver resumes the thread with `Command(resume={"approved": True, "approver": "md-lead"})` does a **non-LLM deterministic Python executor** transition the proposal to `APPROVED_EXECUTED` (or `REJECTED` when `approved=False`).
  - Duplicate `idempotency_key` submissions are deduplicated atomically at the store constraint level and short-circuited in the graph.

---

## 3. Gemini Enterprise A2A (`v0.3.0` + `v1.0`) Registration & Identity Propagation

1. Deploy `phase3_enterprise.a2a_server` behind HTTPS on Cloud Run (`<CLOUD_RUN_URL>`) via `deploy_cloud_run.sh` (`--no-allow-unauthenticated` + `roles/run.invoker` for Discovery Engine SA), or deploy to Vertex AI Agent Engine via `deploy_agent_engine_a2a.py`. For dual-LoB production deployment, run `deploy_cloud_run.sh` twice with isolated profiles:
   - Finance LoB: `CLOUD_RUN_SERVICE=guoglestore-finance-a2a LOB_PROFILE=finance ./phase3_enterprise/deploy_cloud_run.sh`
   - Ops LoB: `CLOUD_RUN_SERVICE=guoglestore-ops-a2a LOB_PROFILE=ops ./phase3_enterprise/deploy_cloud_run.sh` (backed by `phase3_enterprise/ops_agent.py`)
2. Register the dual-LoB agents in **Gemini Enterprise** via `register_gemini_enterprise.py` (`a2aAgentDefinition`, `protocolVersion: "0.3.0"` for current Gemini Enterprise compatibility; `a2a_server.py` also serves `v1.0` clients via `/.well-known/agent-card.json` and `/message:send`):
   - `--lob-profile finance --cloud-run-url <FINANCE_CLOUD_RUN_URL>` -> registers **`GuogleStore Finance Agent`**
   - `--lob-profile ops --cloud-run-url <OPS_CLOUD_RUN_URL>` -> registers **`GuogleStore Ops Agent`**
3. For **production multi-LoB security** (implemented in `finance_agent_card.json` and `ops_agent_card.json`, with `gemini_enterprise_agent_card.json` as the combined `LOB_PROFILE=all` demo template):
   - Deploy Finance Analytics LoB (`guoglestore-finance-a2a`, `finance_agent_card.json`, `bigquery.readonly`) and MD/QA/VIP CS Ops LoB (`guoglestore-ops-a2a`, `ops_agent_card.json`, `spanner.data` scope as production design — current runtime uses NetworkX + local/in-memory SQLite stand-in) as **separate A2A services with separate service accounts, explicit Non-goals, and isolated Agent Cards** (`LOB_PROFILE=all` bundles all 3 skills strictly for demo/CI convenience).
   - Configure **OAuth 2.0 3LO** (`google_oauth2_3lo` authorization code flow) and return `TASK_STATE_AUTH_REQUIRED` for unauthenticated calls to protected skills.
   - Propagate caller identity to **BigQuery Row-Level Security (RLS)** and **Column-Level Security (CLS)** policies.

---

## 4. Three-Tier Consumption of a Single A2A Agent Card

One standardized `/.well-known/agent-card.json` serves three distinct client tiers without duplicating business logic:

1. **Enterprise Portal (Gemini Enterprise)**: Organization-wide employee chat interface discovering skills via A2A (`v0.3.0 / v1.0`) + OAuth 2.0 3LO + BigQuery RLS/CLS.
2. **Team Multi-Agent Orchestrator (LangGraph / ADK Supervisor)**: MD and Finance team workflows calling this service as a remote A2A sub-agent and combining its Blast Radius output with Slack approval notifications and live Spanner HITL write-back (**design only** — Slack integration and live Spanner write-back are not implemented; HITL persistence currently uses a local SQLite stand-in verified in `tests/test_phase3_local.py`).
3. **Personal Developer / Analyst Copilot (CLI / IDE)**: Individual engineers or analysts invoking the same A2A endpoint (directly via A2A client or through an MCP-to-A2A bridge) to verify revenue figures or Blast Radius impact while authoring SQL or notebooks.

---

## 5. Local Verification Commands

```bash
.venv/bin/pytest tests/test_phase3_local.py tests/test_lob_eval.py tests/test_rag_vs_okf.py -v
.venv/bin/python eval/run_lob_eval.py --mode local
.venv/bin/python eval/run_rag_vs_okf.py --mode local
LOB_PROFILE=finance .venv/bin/python -m phase3_enterprise.a2a_server --host 127.0.0.1 --port 8080
LOB_PROFILE=ops .venv/bin/python -m phase3_enterprise.a2a_server --host 127.0.0.1 --port 8081
```
