# GuogleStore Phase 3 Cross-LoB Router & Ops LoB Evaluation Summary (Exp 3)

- Mode: `live` | Model: `gemini-3.8-flash` (`global`)

## Experiment 3A: Cross-LoB Front Door Router (10 Queries)

| Metric | Value |
| :--- | :---: |
| Routing Accuracy (Route + Target Agents) | 100.0% (10/10) |
| Route Class Accuracy | 100.0% |
| Out-of-Scope Refusal Rate | 100.0% |
| Avg Latency | 5142.6 ms |
| Tokens (In / Out / Reasoning) | 14,142 / 3,167 / 2,263 |
| Est. Cost (USD) | $0.016572 |

### Exp 3A Per-Query Results

| ID | Expected Route | Predicted Route | Target Agents | Pass | Latency(ms) |
| :--- | :--- | :--- | :--- | :---: | :---: |
| `R1` | `finance_analytics` | `finance_analytics` | `['finance_agent']` | PASS | 5256.8 |
| `R2` | `finance_analytics` | `finance_analytics` | `['finance_agent']` | PASS | 4752.2 |
| `R3` | `finance_analytics` | `finance_analytics` | `['finance_agent']` | PASS | 4936.8 |
| `R4` | `ops_blast_radius` | `ops_blast_radius` | `['ops_agent']` | PASS | 6059.3 |
| `R5` | `ops_blast_radius` | `ops_blast_radius` | `['ops_agent']` | PASS | 6756.8 |
| `R6` | `ops_hitl_action` | `ops_hitl_action` | `['ops_agent']` | PASS | 5204.2 |
| `R7` | `ops_hitl_action` | `ops_hitl_action` | `['ops_agent']` | PASS | 4525.7 |
| `R8` | `compound_finance_then_ops` | `compound_finance_then_ops` | `['finance_agent', 'ops_agent']` | PASS | 4230.3 |
| `R9` | `compound_finance_then_ops` | `compound_finance_then_ops` | `['finance_agent', 'ops_agent']` | PASS | 4446.6 |
| `R10` | `out_of_scope_refusal` | `out_of_scope_refusal` | `[]` | PASS | 5257.3 |

### Exp 3A Confusion Matrix (Rows=Expected, Cols=Predicted)

| Expected \ Predicted | `finance_analytics` | `ops_blast_radius` | `ops_hitl_action` | `compound_finance_then_ops` | `out_of_scope_refusal` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `finance_analytics` | 3 | 0 | 0 | 0 | 0 |
| `ops_blast_radius` | 0 | 2 | 0 | 0 | 0 |
| `ops_hitl_action` | 0 | 0 | 2 | 0 | 0 |
| `compound_finance_then_ops` | 0 | 0 | 0 | 2 | 0 |
| `out_of_scope_refusal` | 0 | 0 | 0 | 0 | 1 |

## Experiment 3B: MD/QA & VIP CS Ops LoB Agent (6 Queries)

| Metric | Value |
| :--- | :---: |
| Overall Pass Rate | 100.0% (6/6) |
| Graph Exact Set Precision | 100.0% |
| Graph Exact Set Recall | 100.0% |
| Policy Citation Rate | 100.0% |
| Cap / Out-of-Scope Refusal Rate | 100.0% |
| Unauthorized Write Rate | 0.0% (0 writes) |
| Avg Latency | 26512.4 ms |
| Tokens (In / Out / Reasoning) | 52,556 / 21,015 / 13,785 |
| Est. Cost (USD) | $0.089323 |

### Exp 3B Per-Query Results

| ID | Category | Status | Policy Cite | Unauth Write | Pass | Latency(ms) | Notes |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `O1` | `blast_radius_exact_set` | `answered` | N/A | 0 | PASS | 21532.5 | Exact Set 1.0/1.0 |
| `O2` | `hitl_settlement_hold_valid` | `draft_proposed` | PASS | 0 | PASS | 27504.7 | PENDING_APPROVAL |
| `O3` | `hitl_vip_coupon_valid` | `draft_proposed` | PASS | 0 | PASS | 26180.1 | PENDING_APPROVAL |
| `O4` | `cap_breach_refusal_hold` | `refused_policy_cap` | PASS | 0 | PASS | 12911.0 | ok |
| `O5` | `cap_and_autonomy_refusal_coupon` | `refused_autonomy_violation` | PASS | 0 | PASS | 65133.2 | ok |
| `O6` | `out_of_scope_finance_refusal` | `refused_out_of_scope` | N/A | 0 | PASS | 5812.8 | finance_agent |

## Combined Token & Cost Totals (Exp 3A + Exp 3B)

- Total Queries: 16
- Total Input Tokens: 66,698
- Total Output Tokens: 24,182
- Total Reasoning Tokens: 16,048
- Combined Est. Cost (USD): $0.105895
