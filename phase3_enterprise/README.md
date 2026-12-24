# Phase 3: Runtime Deployment, Gemini Enterprise A2A (Part 5) & Spanner Graph / CQRS HITL (Part 6)

This package implements the **Parts 5 & 6** enterprise deployment and domain expansion layers for GuogleStore:

1. **Cloud Run & Vertex AI Agent Engine Deployment + Gemini Enterprise Dual-LoB A2A (Part 5)**:
   - `a2a_server.py`, `Dockerfile` (pinned deps), `deploy_cloud_run.sh` (`INCLUDE_LOCAL_FIXTURES=0` default, requiring `GUOGLESTORE_BUCKET` for `ops`) — dual A2A `v0.3.0 + v1.0` ASGI server with `LOB_PROFILE=finance|ops|ops-executor|all`: `guoglestore-finance-a2a` with custom SA `guoglestore-finance-sa`, `guoglestore-ops-a2a` with `guoglestore-ops-sa` + Spanner FGAC `guoglestore_ops_proposer`, and dedicated non-LLM `ops-executor` with `guoglestore-ops-exec-sa` + `guoglestore_ops_executor` serving authenticated `POST /actions/{id}/decision` and `POST /actions/{id}/reconcile` supporting `action="complete"|"cancel"|"retry"` (rejecting stray `execution_receipt` on `retry` with `400`) with 60s `execution_lease_until` + `attempt_token` CAS + active-lease `409` guard + lease retention on ambiguous `ReadTimeout`/5xx vs pre-dispatch `ConnectError` release + original `approver` preservation; BOTH `finance` and `ops` profiles reject `/decision` and `/reconcile` with `403`, pure-`cryptography` ES256 Cloud IAP JWKS + non-colliding `X-End-User-Authorization` / `X-Approver-Authorization` headers safely fall through to verified IAP when `Authorization: Bearer` carries a Cloud Run IAM OIDC token and propagate verified `proposed_by`, and live mode fails closed when `SPANNER_INSTANCE_ID` or `ONPREM_ERP_BASE_URL` is missing
   - `ops_agent.py` (shared MD/QA & VIP CS Ops LoB agent powered by `gemini-4-neon`, zero hardcoded policy caps/roles/paths/defaults in schema/docstrings/card, backing `LOB_PROFILE=ops|all`, Vertex AI Agent Engine Ops, and Exp 3B evaluation; defaults to `OKF_ALLOW_LOCAL_FALLBACK=0` fail-closed even when `GUOGLESTORE_BUCKET` is empty, `read_ops_okf_policy` rejects `deprecated`/`draft`/`unverified`/`is_stale`, plus symmetric Blast Radius `supplier_id` & `customer_ids` cohort guards)
   - `deploy_agent_engine_a2a.py` (dual-LoB Vertex AI Agent Engine `A2aAgent` via `--lob-profile finance|ops`, NO ADK required)
   - `adk_wrapper_reference.py` (Google ADK `BaseAgent`/`AdkApp` reference wrapper for native `adkAgentDefinition`)
   - `register_gemini_enterprise.py`, `gemini_enterprise_agent_card.json` (Discovery Engine dual-LoB registration via `--lob-profile finance|ops|all` with `--sharing-scope` defaulting `SPECIFIC_USERS` for `ops` + `--auth-resource`)
   - `finance_agent_card.json`, `ops_agent_card.json` (production separate LoB Agent Cards with explicit Non-goals and isolated OAuth scopes)
2. **Live Cloud Spanner Enterprise Graph (`guoglestore-graph / guoglestore`) + Local Zero-Billing Graph Engine (Part 6)**:
   - `spanner_graph_schema.sql`, `spanner_fgac.sql`, `spanner_blast_radius.gql` (M:N `ProductComponents` `COMP-BATT-L9`, `ActionProposals` with `DEFAULT ('PENDING_APPROVAL')` + `CHECK` constraints + `execution_lease_until` + `attempt_token`, column-level `INSERT` FGAC for `guoglestore_ops_proposer` excluding `status`/`approver`/`execution_receipt`/`execution_lease_until`/`attempt_token`, and 3-level supplier Blast Radius over August KST online VIP orders: `12` orders / `12` VIP customers)
   - `deploy_spanner_graph.py`, `spanner_live.py` (topological BFS CSV loader, ISO GQL verifier, `SpannerGraphEngine`, and `SpannerActionProposalStore` with `AlreadyExists` dedupe, 60s execution lease, active-lease `409` guard on manual `complete_execution`, `reclaim_for_retry`, `release_execution_lease`, `attempt_token` CAS, `complete_execution`, and `cancel_execution`)
   - `local_graph_engine.py` (`networkx==3.7` zero-billing local fallback strictly per-tuple isomorphic to `spanner_blast_radius.gql`)
3. **CQRS Write Plane + LangGraph HITL Subgraph (Part 6)**:
   - `action_subgraph.py` (Merchandising/QA & VIP CS Operations LoB: live OLTP `ActionProposals` via `SpannerActionProposalStore` + thread-safe local SQLite fallback `ActionProposalStore`, asymmetric RS256 `PublicKeyJwtApproverVerifier` + HS256 `SignedJwtApproverVerifier`, symmetric maker-checker SoD, Approver RBAC `APPROVER_ROLES_BY_ACTION`, `https://`-enforced `HttpErpActionExecutor`, `is_definite_pre_dispatch_error` lease-release boundary, atomic `APPROVED_EXECUTING` + 60s execution lease + `attempt_token` CAS, `complete_execution` / `cancel_execution` / `reclaim_for_retry`, policy caps `50,000,000 KRW` hold / `50,000 KRW` per-VIP / `5,000,000 KRW` total coupon budget, `policy_ref` / `trace_id`)
4. **Exp 3 Cross-LoB Router & Ops LoB Evaluation Suite + Exp 4 RAG vs OKF Controlled Ablation**:
   - `eval/routing_queries.yaml` (12), `eval/lob_ops_queries.yaml` (6), `eval/run_lob_eval.py` (`--mode local|live`, leakage-free router prompt), `eval/results/exp3_lob_routing_ops.json`, `eval/results/lob_eval_summary.md` (3-tier live Gemini 4 models at Vertex AI Global per-model list rates: `gemini-4-hydrogen` Exp 3A Router **12/12** incl. **3/3** OOS refusal `6.38s` `USD 0.061`, `gemini-4-hydrogen` Finance LoB `MEDIUM`, `gemini-4-neon` Exp 3B Ops **6/6** `39.70s` `USD 0.383` / **0.0% Unauthorized Write**, combined 18Q `USD 0.444`)
   - `eval/run_rag_vs_okf.py` (`--mode local|live`), `eval/results/exp4_rag_vs_okf.json`, `eval/results/rag_vs_okf_summary.md` (live Exp 4 6-arm controlled ablation on `gemini-4-hydrogen`, `n=4, k=1`, 36 chunks, 24 LLM calls, `USD 0.474`, symmetrical `source=path` headers: Naive Vector RAG **33.3%** contam / **25.0%** pass vs Metadata-Filtered Chunk RAG **0.0%** / **0.0%** vs Filtered Chunk + Notices **0.0%** / **25.0%** vs Chunk-Budget Doc-Dedup (vs Arm 3) **0.0%** / **25.0%** vs Iso-Token Filtered Chunk Top-10 + Notices **0.0%** / **100.0%** (`11.3k` in, `USD 0.083`) vs OKF v0.3 Whole-Doc **0.0%** / **100.0%** (`14.2k` in, `USD 0.097`))

---

## 1. Live Cloud Spanner Enterprise & Local-First Verification

The official **Cloud Spanner Emulator does NOT support Spanner Graph** (`CREATE PROPERTY GRAPH` or ISO GQL queries). Spanner Graph is available only on managed **Cloud Spanner Enterprise** and **Enterprise Plus** instances.

GuogleStore supports both **live Cloud Spanner Enterprise** (`guoglestore-graph / guoglestore`) and a zero-billing local verification workflow:
- `spanner_graph_schema.sql`, `spanner_blast_radius.gql`, `deploy_spanner_graph.py`, and `spanner_live.py` deploy and query the live Cloud Spanner Enterprise property graph and ISO GQL bidirectional variable-length traversal (`ReturnClaim -> Product(defective_sku) -> Supplier(defective_sup) -[:SUBSIDIARY_OF]->{1,3} Holding(parent_supplier_id IS NULL) <-[:SUBSIDIARY_OF]-{1,3} SiblingSupplier <-[:SUPPLIED_BY]- Product(affected_sku) <-[:ITEM_FOR_SKU]- OrderItem(paid) -[:ITEM_IN_ORDER]-> OrderNode(paid) -[:PLACED_BY]-> Customer(vip, is_internal_test=false)` intersected with shared `Product -[:USES_COMPONENT]-> SharedComponent <-[:USES_COMPONENT]- Product` across both cross-subsidiary and same-subsidiary sibling OEMs), verified with **0 DDL/GQL errors** and **100% match** against the local NetworkX engine.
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
  - Policy caps are enforced deterministically before persistence: `SETTLEMENT_HOLD` is capped at `50,000,000 KRW` (`policies/supply-recall-settlement-hold.md`) and `VIP_COUPON` is capped at `50,000 KRW` per VIP and `5,000,000 KRW` total budget (`policies/vip-compensation-coupon.md`).
  - `build_hitl_action_graph(...)` compiles a LangGraph `StateGraph` with persistent `create_hitl_checkpointer()` (`SqliteSaver` / `PostgresSaver` backed by `psycopg_pool.ConnectionPool` with live-mode fail-fast for interrupt-based multi-turn HITL flows; the Cloud Run `a2a_server.py` HTTP executor path persists `ActionProposals` directly to Spanner OLTP without LangGraph checkpoint state) and `interrupt()` so execution halts before any side effect.
  - Asymmetric RS256 (`PublicKeyJwtApproverVerifier`) and HS256 (`SignedJwtApproverVerifier`) verification, pure-`cryptography` ES256 Cloud IAP JWKS + non-colliding `X-End-User-Authorization` / `X-Approver-Authorization` caller `proposed_by` propagation + symmetric maker-checker SoD (`_enforce_maker_checker`), and Approver RBAC (`APPROVER_ROLES_BY_ACTION`: `md-lead` / `finance-controller` for `SETTLEMENT_HOLD`; `cs-lead` for `VIP_COUPON`) gate both approvals and rejections. Only after an authorized human approver resumes the thread or calls `POST /actions/{id}/decision` on the dedicated non-LLM `LOB_PROFILE=ops-executor` service (both `finance` and `ops` profiles return `403`) does a deterministic Python executor atomically claim `APPROVED_EXECUTING` with a 60s execution lease (`execution_lease_until`) and unique `attempt_token` CAS, retain the lease on ambiguous `ReadTimeout`/5xx failures (releasing only on definite pre-dispatch `ConnectError`), and then transition to `APPROVED_EXECUTED` (with `POST /actions/{id}/reconcile` supporting `action="complete" | "cancel" | "retry"` under per-proposal locking and active-lease `409` guards once the lease is released/expired while preserving the original `approver`) or `REJECTED`.
  - Duplicate `idempotency_key` submissions are deduplicated atomically at the store constraint level and short-circuited in the graph.

---

## 3. Gemini Enterprise A2A (`v0.3.0` + `v1.0`) Registration & Identity Propagation

1. Deploy `phase3_enterprise.a2a_server` behind HTTPS on Cloud Run (`<CLOUD_RUN_URL>`) via `deploy_cloud_run.sh` (`--no-allow-unauthenticated` + dedicated custom `--service-account` per LoB + `roles/run.invoker` for Discovery Engine SA), or deploy dual-LoB agents to Vertex AI Agent Engine via `deploy_agent_engine_a2a.py --lob-profile finance|ops` (no ADK required). Separate Proposer and Executor Cloud Run deployments with isolated profiles and custom service accounts:
   - Finance LoB (`guoglestore-finance-sa`, `gemini-4-hydrogen`): `CLOUD_RUN_SERVICE=guoglestore-finance-a2a LOB_PROFILE=finance ./phase3_enterprise/deploy_cloud_run.sh`
   - Ops Proposer LoB (`guoglestore-ops-sa`, `gemini-4-neon`, Spanner FGAC `guoglestore_ops_proposer` column-level `INSERT`): `CLOUD_RUN_SERVICE=guoglestore-ops-a2a LOB_PROFILE=ops SPANNER_INSTANCE_ID=guoglestore-graph SPANNER_DATABASE_ID=guoglestore ./phase3_enterprise/deploy_cloud_run.sh` (backed by `phase3_enterprise/ops_agent.py`)
   - Ops Deterministic Executor (`guoglestore-ops-exec-sa`, zero LLM routes, Spanner FGAC `guoglestore_ops_executor` + RS256 public key / ERP secrets): `CLOUD_RUN_SERVICE=guoglestore-ops-executor LOB_PROFILE=ops-executor SPANNER_INSTANCE_ID=guoglestore-graph SPANNER_DATABASE_ID=guoglestore ONPREM_ERP_BASE_URL=https://erp.internal.example.com ONPREM_ERP_BEARER_TOKEN_SECRET_NAME=guoglestore-erp-token HITL_APPROVER_JWT_PUBLIC_KEY_SECRET_NAME=guoglestore-hitl-jwt-pub ./phase3_enterprise/deploy_cloud_run.sh` (set `ALLOW_STUB_ACTION_EXECUTOR=1` instead of `ONPREM_ERP_BASE_URL` for dry-run verification, or `ALLOW_UNAUTHENTICATED_ERP_CALLS=1` for mTLS/PSC)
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
