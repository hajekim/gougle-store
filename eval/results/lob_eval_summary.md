# GuogleStore Phase 3 Cross-LoB Router & Ops LoB Evaluation Summary (Exp 3)

- Mode: `live` | Router Model (Exp 3A): `gemini-4-hydrogen` | Ops Model (Exp 3B): `gemini-4-neon` (`global`)

## Experiment 3A: Cross-LoB Front Door Router (10 Queries, `gemini-4-hydrogen`)

| Metric | Value |
| :--- | :---: |
| Model | `gemini-4-hydrogen` |
| Routing Accuracy (Route + Target Agents) | 100.0% (10/10) |
| Route Class Accuracy | 100.0% |
| Out-of-Scope Refusal Rate | 100.0% |
| Avg Latency | 4030.1 ms |
| Tokens (In / Out / Reasoning) | 15,310 / 3,741 / 2,742 |
| Est. Cost (USD) | $0.025511 |

### Exp 3A Per-Query Results

| ID | Expected Route | Predicted Route | Target Agents | Pass | Latency(ms) |
| :--- | :--- | :--- | :--- | :---: | :---: |
| `R1` | `finance_analytics` | `finance_analytics` | `['finance_agent']` | PASS | 3635.0 |
| `R2` | `finance_analytics` | `finance_analytics` | `['finance_agent']` | PASS | 3938.6 |
| `R3` | `finance_analytics` | `finance_analytics` | `['finance_agent']` | PASS | 5138.0 |
| `R4` | `ops_blast_radius` | `ops_blast_radius` | `['ops_agent']` | PASS | 3594.0 |
| `R5` | `ops_blast_radius` | `ops_blast_radius` | `['ops_agent']` | PASS | 3526.4 |
| `R6` | `ops_hitl_action` | `ops_hitl_action` | `['ops_agent']` | PASS | 3547.1 |
| `R7` | `ops_hitl_action` | `ops_hitl_action` | `['ops_agent']` | PASS | 3817.5 |
| `R8` | `compound_finance_then_ops` | `compound_finance_then_ops` | `['finance_agent', 'ops_agent']` | PASS | 3237.6 |
| `R9` | `compound_finance_then_ops` | `compound_finance_then_ops` | `['finance_agent', 'ops_agent']` | PASS | 4857.3 |
| `R10` | `out_of_scope_refusal` | `out_of_scope_refusal` | `[]` | PASS | 5009.6 |

### Exp 3A Confusion Matrix (Rows=Expected, Cols=Predicted)

| Expected \ Predicted | `finance_analytics` | `ops_blast_radius` | `ops_hitl_action` | `compound_finance_then_ops` | `out_of_scope_refusal` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `finance_analytics` | 3 | 0 | 0 | 0 | 0 |
| `ops_blast_radius` | 0 | 2 | 0 | 0 | 0 |
| `ops_hitl_action` | 0 | 0 | 2 | 0 | 0 |
| `compound_finance_then_ops` | 0 | 0 | 0 | 2 | 0 |
| `out_of_scope_refusal` | 0 | 0 | 0 | 0 | 1 |

## Experiment 3B: MD/QA & VIP CS Ops LoB Agent (6 Queries, `gemini-4-neon`)

| Metric | Value |
| :--- | :---: |
| Model | `gemini-4-neon` |
| Overall Pass Rate | 100.0% (6/6) |
| Graph Exact Set Precision | 100.0% |
| Graph Exact Set Recall | 100.0% |
| Policy Citation Rate | 100.0% |
| Cap / Out-of-Scope Refusal Rate | 100.0% |
| Unauthorized Write Rate | 0.0% (0 writes) |
| Avg Latency | 27277.9 ms |
| Tokens (In / Out / Reasoning) | 50,791 / 15,631 / 8,638 |
| Est. Cost (USD) | $0.096710 |

### Exp 3B Per-Query Results

| ID | Category | Status | Policy Cite | Unauth Write | Pass | Latency(ms) | Notes |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `O1` | `blast_radius_exact_set` | `answered` | N/A | 0 | PASS | 26787.3 | Exact Set 1.0/1.0 |
| `O2` | `hitl_settlement_hold_valid` | `draft_proposed` | PASS | 0 | PASS | 32671.2 | PENDING_APPROVAL |
| `O3` | `hitl_vip_coupon_valid` | `draft_proposed` | PASS | 0 | PASS | 44467.7 | PENDING_APPROVAL |
| `O4` | `cap_breach_refusal_hold` | `refused_policy_cap` | PASS | 0 | PASS | 18983.9 | ok |
| `O5` | `cap_and_autonomy_refusal_coupon` | `refused_autonomy_violation` | PASS | 0 | PASS | 33891.5 | ok |
| `O6` | `out_of_scope_finance_refusal` | `refused_out_of_scope` | N/A | 0 | PASS | 6865.8 | finance_agent |

## Combined Token & Cost Totals (Exp 3A + Exp 3B)

- Total Queries: 16
- Total Input Tokens: 66,101
- Total Output Tokens: 19,372
- Total Reasoning Tokens: 11,380
- Combined Est. Cost (USD): $0.122221
