# Phase 3: Runtime Deployment, Gemini Enterprise A2A (Part 5) & Spanner Graph / CQRS HITL (Part 6)

This package implements the **Parts 5 & 6** enterprise deployment and domain expansion layers for GuogleStore:

1. **Cloud Run & Vertex AI Agent Engine Deployment + Gemini Enterprise Dual-LoB A2A (Part 5)**:
   - `a2a_server.py`, `Dockerfile`, `deploy_cloud_run.sh` (dual A2A `v0.3.0 + v1.0` ASGI server with `LOB_PROFILE=finance|ops|all` for dual Cloud Run deployment: `guoglestore-finance-a2a` with dedicated custom SA `guoglestore-finance-sa` & `guoglestore-ops-a2a` with dedicated custom SA `guoglestore-ops-sa` via `--service-account`)
   - `ops_agent.py` (shared MD/QA & VIP CS Ops LoB agent powered by `gemini-4-neon`, backing `LOB_PROFILE=ops|all`, Vertex AI Agent Engine Ops, and Exp 3B evaluation)
   - `deploy_agent_engine_a2a.py` (dual-LoB Vertex AI Agent Engine `A2aAgent` via `--lob-profile finance|ops`, NO ADK required)
   - `adk_wrapper_reference.py` (Google ADK `BaseAgent`/`AdkApp` reference wrapper for native `adkAgentDefinition`)
   - `register_gemini_enterprise.py`, `gemini_enterprise_agent_card.json` (Discovery Engine dual-LoB registration via `--lob-profile finance|ops|all` for `GuogleStore Finance Agent` & `GuogleStore Ops Agent` + OAuth 2.0 3LO template)
   - `finance_agent_card.json`, `ops_agent_card.json` (production separate LoB Agent Cards with explicit Non-goals and isolated OAuth scopes)
2. **Live Cloud Spanner Enterprise Graph (`guoglestore-graph / guoglestore`) + Local Zero-Billing Graph Engine (Part 6)**:
   - `spanner_graph_schema.sql`, `spanner_blast_radius.gql` (`SharedComponents` `COMP-BATT-L9` + 3-level supplier Blast Radius)
   - `deploy_spanner_graph.py`, `spanner_live.py` (live Cloud Spanner Enterprise CSV loader, ISO GQL verifier, `SpannerGraphEngine`, and `SpannerActionProposalStore` — 0 DDL/GQL errors, 100% match with NetworkX)
   - `local_graph_engine.py` (`networkx==3.7` zero-billing local fallback)
3. **CQRS Write Plane + LangGraph HITL Subgraph (Part 6)**:
   - `action_subgraph.py` (Merchandising/QA & VIP CS Operations LoB: live OLTP `ActionProposals` via `SpannerActionProposalStore` + thread-safe local SQLite fallback `ActionProposalStore`, Approver RBAC `APPROVER_ROLES_BY_ACTION`, policy caps `50,000,000 KRW` hold / `50,000 KRW` VIP coupon, `policy_ref` / `trace_id`)
4. **Exp 3 Cross-LoB Router & Ops LoB Evaluation Suite + Exp 4 RAG vs OKF Comparison**:
   - `eval/routing_queries.yaml` (10), `eval/lob_ops_queries.yaml` (6), `eval/run_lob_eval.py` (`--mode local|live`), `eval/results/exp3_lob_routing_ops.json`, `eval/results/lob_eval_summary.md` (3-tier live Gemini models: `gemini-4-hydrogen` Exp 3A Router **10/10** `4.03s` `USD 0.026`, `gemini-3.8-flash` Finance LoB, `gemini-4-neon` Exp 3B Ops **6/6** `27.28s` `USD 0.097` / **0.0% Unauthorized Write**, combined Exp 3 `USD 0.12`, estimated at uniform Gemini 3.8 Flash reference rates `$0.75/$3.75` per 1M tokens)
   - `eval/run_rag_vs_okf.py` (`--mode local|live`), `eval/results/exp4_rag_vs_okf.json`, `eval/results/rag_vs_okf_summary.md` (live Exp 4: Naive RAG **33.3%** Top-3 contamination / **50.0%** governance pass vs OKF v0.3 **0.0%** contamination / **100.0%** pass, `USD 0.053`)

---

## 1. Live Cloud Spanner Enterprise & Local-First Verification

The official **Cloud Spanner Emulator does NOT support Spanner Graph** (`CREATE PROPERTY GRAPH` or ISO GQL queries). Spanner Graph is available only on managed **Cloud Spanner Enterprise** and **Enterprise Plus** instances.

GuogleStore supports both **live Cloud Spanner Enterprise** (`guoglestore-graph / guoglestore`) and a zero-billing local verification workflow:
- `spanner_graph_schema.sql`, `spanner_blast_radius.gql`, `deploy_spanner_graph.py`, and `spanner_live.py` deploy and query the live Cloud Spanner Enterprise property graph and ISO GQL bidirectional variable-length traversal (`Return -> SKU -> Supplier -[:SUBSIDIARY_OF]->{0,2} DefectiveBranch -[:SUBSIDIARY_OF]-> Holding <-[:SUBSIDIARY_OF]- SiblingBranch <-[:SUBSIDIARY_OF]-{0,2} SiblingSupplier <-[:SUPPLIED_BY]- SKU <-[:ITEM_FOR_SKU]- OpenItem -[:ITEM_IN_ORDER]-> OpenOrder(paid) -[:PLACED_BY]-> VIPCustomer` — 1-3 hops up to `holding` and 1-3 hops down via `sibling_branch` + `{0,2}`), verified with **0 DDL/GQL errors** and **100% match** against the local NetworkX engine.
- `local_graph_engine.py` loads the deterministic Phase 1 CSVs (`generated/csv/`) into a typed `networkx.MultiDiGraph` and executes the exact same bidirectional variable-length traversal locally with zero cloud billing when `SPANNER_INSTANCE_ID` / `SPANNER_DATABASE_ID` are not configured.
- **Cost Hygiene (Teardown after Live Verification)**: After verifying live DDL, ISO GQL, and OLTP `ActionProposals` on the 100 PU Spanner Enterprise instance (~USD 3/day if left idle), remove `SPANNER_INSTANCE_ID` and `SPANNER_DATABASE_ID` from Cloud Run (`gcloud run services update guoglestore-ops-a2a --remove-env-vars=SPANNER_INSTANCE_ID,SPANNER_DATABASE_ID`) so it falls back to zero-billing NetworkX + SQLite, then delete the Spanner instance (`gcloud spanner instances delete guoglestore-graph --project=<PROJECT_ID> --quiet`).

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
- **Write Plane (`spanner_live.py` live OLTP `ActionProposals` + `action_subgraph.py` thread-safe local SQLite fallback)**:
  - `propose_settlement_hold(...)` and `propose_vip_coupon(...)` can ONLY insert `PENDING_APPROVAL` drafts carrying `idempotency_key`, `evidence_query_id`, `policy_ref`, and `trace_id`.
  - Policy caps are enforced deterministically before persistence: `SETTLEMENT_HOLD` is capped at `50,000,000 KRW` (`policies/supply-recall-settlement-hold.md`) and `VIP_COUPON` is capped at `50,000 KRW` (`policies/vip-compensation-coupon.md`).
  - `build_hitl_action_graph(...)` compiles a LangGraph `StateGraph` with `MemorySaver` and `interrupt()` so execution halts before any side effect.
  - Approver RBAC (`APPROVER_ROLES_BY_ACTION`) restricts execution by action type (`md-lead` / `finance-controller` for `SETTLEMENT_HOLD`; `cs-lead` for `VIP_COUPON`). Only after an authorized human approver resumes the thread with `Command(resume={"approved": True, "approver": "md-lead"})` does a **non-LLM deterministic Python executor** transition the proposal to `APPROVED_EXECUTED` (or `REJECTED` when `approved=False`).
  - Duplicate `idempotency_key` submissions are deduplicated atomically at the store constraint level and short-circuited in the graph.

---

## 3. Gemini Enterprise A2A (`v0.3.0` + `v1.0`) Registration & Identity Propagation

1. Deploy `phase3_enterprise.a2a_server` behind HTTPS on Cloud Run (`<CLOUD_RUN_URL>`) via `deploy_cloud_run.sh` (`--no-allow-unauthenticated` + dedicated custom `--service-account` per LoB + `roles/run.invoker` for Discovery Engine SA), or deploy dual-LoB agents to Vertex AI Agent Engine via `deploy_agent_engine_a2a.py --lob-profile finance|ops` (no ADK required). For dual-LoB Cloud Run deployment, run `deploy_cloud_run.sh` twice with isolated profiles and custom service accounts:
   - Finance LoB (`guoglestore-finance-sa`, `gemini-3.8-flash`): `CLOUD_RUN_SERVICE=guoglestore-finance-a2a LOB_PROFILE=finance ./phase3_enterprise/deploy_cloud_run.sh`
   - Ops LoB (`guoglestore-ops-sa`, `gemini-4-neon`, live Spanner `guoglestore-graph / guoglestore`): `CLOUD_RUN_SERVICE=guoglestore-ops-a2a LOB_PROFILE=ops SPANNER_INSTANCE_ID=guoglestore-graph SPANNER_DATABASE_ID=guoglestore ./phase3_enterprise/deploy_cloud_run.sh` (backed by `phase3_enterprise/ops_agent.py`)
2. Register the dual-LoB agents in **Gemini Enterprise** via `register_gemini_enterprise.py` (`a2aAgentDefinition`, `protocolVersion: "0.3.0"` for current Gemini Enterprise compatibility; `a2a_server.py` also serves `v1.0` clients via `/.well-known/agent-card.json` and `/message:send`):
   - `--lob-profile finance --cloud-run-url <FINANCE_CLOUD_RUN_URL>` -> registers **`GuogleStore Finance Agent`**
   - `--lob-profile ops --cloud-run-url <OPS_CLOUD_RUN_URL>` -> registers **`GuogleStore Ops Agent`**
3. For **production multi-LoB security** (implemented in `finance_agent_card.json` and `ops_agent_card.json`, with `gemini_enterprise_agent_card.json` as the combined `LOB_PROFILE=all` demo template):
   - Deploy Finance Analytics LoB (`guoglestore-finance-a2a`, `guoglestore-finance-sa`, `finance_agent_card.json`, `bigquery.readonly`) and MD/QA/VIP CS Ops LoB (`guoglestore-ops-a2a`, `guoglestore-ops-sa`, `ops_agent_card.json`, `spanner.data` scope backed by live Cloud Spanner Enterprise `guoglestore-graph / guoglestore` with NetworkX + thread-safe SQLite fallback for local/CI) as **separate A2A services with dedicated least-privilege custom service accounts, explicit Non-goals, and isolated Agent Cards** (`LOB_PROFILE=all` bundles all 3 skills strictly for demo/CI convenience).
   - Configure **OAuth 2.0 3LO** (`google_oauth2_3lo` authorization code flow) and return `TASK_STATE_AUTH_REQUIRED` for unauthenticated calls to protected skills.
   - Propagate caller identity to **BigQuery Row-Level Security (RLS)** and **Column-Level Security (CLS)** policies.

---

## 4. Three-Tier Consumption of a Single A2A Agent Card

One standardized `/.well-known/agent-card.json` serves three distinct client tiers without duplicating business logic:

1. **Enterprise Portal (Gemini Enterprise)**: Organization-wide employee chat interface discovering skills via A2A (`v0.3.0 / v1.0`) + OAuth 2.0 3LO + BigQuery RLS/CLS.
2. **Team Multi-Agent Orchestrator (LangGraph / ADK Supervisor)**: MD and Finance team workflows calling this service as a remote A2A sub-agent and combining its Blast Radius output with live Cloud Spanner OLTP `ActionProposals` write-back (`SpannerActionProposalStore`, with thread-safe local SQLite fallback verified in `tests/test_phase3_local.py`) and Slack approval notifications (**Slack integration remains design-only**).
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
