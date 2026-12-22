# Phase 3: Spanner Graph, CQRS HITL Action Subgraph, and Gemini Enterprise A2A v1.0

This package implements the Part 5 enterprise extension layer for GuogleStore:

1. **Spanner Graph DDL & ISO GQL** (`spanner_graph_schema.sql`, `spanner_blast_radius.gql`)
2. **Local Zero-Billing Graph Engine** (`local_graph_engine.py`, `networkx==3.7`)
3. **CQRS Write Plane + LangGraph HITL Subgraph** (`action_subgraph.py`)
4. **A2A Protocol v1.0 Server & Gemini Enterprise Registration Assets** (`a2a_server.py`, `gemini_enterprise_agent_card.json`)

---

## 1. Cloud Spanner Emulator Limitation & Local-First Verification

The official **Cloud Spanner Emulator does NOT support Spanner Graph** (`CREATE PROPERTY GRAPH` or ISO GQL queries). Spanner Graph is available only on managed **Cloud Spanner Enterprise** and **Enterprise Plus** instances.

To preserve a zero-billing local verification workflow:
- `spanner_graph_schema.sql` and `spanner_blast_radius.gql` provide the exact production GoogleSQL DDL and ISO GQL bidirectional variable-length traversal query (`Return -> SKU -> Supplier -[:SUBSIDIARY_OF]->{1,3} Holding <-[:SUBSIDIARY_OF]-{0,3} SiblingSupplier <-[:SUPPLIED_BY]- SKU <-[:ITEM_FOR_SKU]- OpenItem -[:ITEM_IN_ORDER]-> OpenOrder(paid) -[:PLACED_BY]-> VIPCustomer`).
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
- **Write Plane (`action_subgraph.py` / Spanner `ActionProposals`)**:
  - `propose_settlement_hold(...)` and `propose_vip_coupon(...)` can ONLY insert `PENDING_APPROVAL` drafts carrying `idempotency_key` and `evidence_query_id`.
  - `build_hitl_action_graph(...)` compiles a LangGraph `StateGraph` with `MemorySaver` and `interrupt()` so execution halts before any side effect.
  - Only after an authorized human approver resumes the thread with `Command(resume={"approved": True, "approver": "md-lead"})` does a **non-LLM deterministic Python executor** transition the proposal to `APPROVED_EXECUTED` (or `REJECTED` when `approved=False`).
  - Duplicate `idempotency_key` submissions are deduplicated atomically at the store constraint level and short-circuited in the graph.

---

## 3. Gemini Enterprise A2A v1.0 Registration & Identity Propagation

1. Deploy `phase3_enterprise.a2a_server` behind HTTPS on Cloud Run (`<CLOUD_RUN_URL>`).
2. Publish `/.well-known/agent-card.json` using `gemini_enterprise_agent_card.json` as the production template (replace `<CLOUD_RUN_URL>` and `<ORG>` via deployment env/config, never hardcoding personal IDs).
3. Register the agent in **Gemini Enterprise** via **Custom agent via A2A** (`protocolVersion: "1.0"`):
   - Configure **OAuth 2.0 3LO** (`google_oauth2_3lo` authorization code flow) so user identity is propagated end-to-end.
   - When an unauthenticated caller invokes a protected skill, return A2A `TASK_STATE_AUTH_REQUIRED` to trigger the 3LO consent flow.
   - Propagate the caller's identity to **BigQuery Row-Level Security (RLS)** and **Column-Level Security (CLS)** policies so regional MDs or finance reviewers only query rows/columns they are authorized to see.

---

## 4. Three-Tier Consumption of a Single A2A Agent Card

One standardized `/.well-known/agent-card.json` serves three distinct client tiers without duplicating business logic:

1. **Enterprise Portal (Gemini Enterprise)**: Organization-wide employee chat interface discovering skills via A2A v1.0 + OAuth 2.0 3LO + BigQuery RLS/CLS.
2. **Team Multi-Agent Orchestrator (LangGraph / ADK Supervisor)**: MD and Finance team workflows calling this service as a remote A2A sub-agent and combining its Blast Radius output with Slack approval notifications and Spanner HITL write-back.
3. **Personal Developer / Analyst Copilot (CLI / IDE)**: Individual engineers or analysts invoking the same A2A endpoint (directly via A2A client or through an MCP-to-A2A bridge) to verify revenue figures or Blast Radius impact while authoring SQL or notebooks.

---

## 5. Local Verification Commands

```bash
.venv/bin/pytest tests/test_phase3_local.py -v
.venv/bin/python -m phase3_enterprise.a2a_server --host 127.0.0.1 --port 8080
```
