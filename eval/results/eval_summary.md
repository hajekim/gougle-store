# GuogleStore Phase 2 Live Evaluation Summary

- Model: `gemini-4-hydrogen` (`location="global"`, `thinking_level=medium`)

## Experiment 1: Staged Hill-Climbing (`combined` mode)

| Version | Dev Overall | Tier 1 SQL | Tier 1 Any | Tier 2 Sidecar | Gov | 1st-Try SQL | Step<=10 | Avg Turns | Avg SQL | Avg Proc/Billed(MB) | Cache Hits | Avg Latency(ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `v0` | 80% | 80% | 100% | 100% | 100% | 80% | 100% | 5.2 | 4.2 | 0.181/64.0 | 0 | 40583 |
| `v1` | 60% | 60% | 100% | 100% | 100% | 60% | 100% | 5.4 | 4.4 | 0.192/72.0 | 0 | 49253 |
| `v2` | 60% | 60% | 100% | 100% | 100% | 80% | 100% | 5.2 | 3.2 | 0.143/64.0 | 0 | 38610 |
| `v3` | 100% | 100% | 100% | 100% | 100% | 100% | 100% | 4.8 | 1.0 | 0.056/34.0 | 0 | 50592 |

### Holdout(3) Generalization (`k=3`)

| Version | `pass@1` | `pass^3` | H1 | H2 | H3 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `v0` | 66.7% | 66.7% | 0/3 | 3/3 | 3/3 |
| `v3` | 100.0% | 100.0% | 3/3 | 3/3 | 3/3 |

## Experiment 2: 4-Mode Ablation (Frozen `v3`, All 8 Queries)

| Mode | `enable_agents` | `enable_okf` | Overall | Tier 1 SQL | Tier 1 Any | Tier 2 Sidecar | Gov | 1st-Try SQL | Avg SQL | Avg Proc/Billed(MB) | Cache Hits | Avg Latency(ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `before_raw` | `False` | `False` | 75.0% | 100.0% | 100.0% | 87.5% | 87.5% | 0.0% | 5.62 | 0.215/67.5 | 0 | 39413 |
| `agents_only` | `True` | `False` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 75.0% | 1.38 | 0.078/43.8 | 0 | 38266 |
| `okf_only` | `False` | `True` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 12.5% | 4.12 | 0.166/57.5 | 0 | 41385 |
| `combined` | `True` | `True` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 75.0% | 1.25 | 0.080/43.8 | 0 | 44010 |

## Experiment 2B: Unhinted Natural-Language Ablation (N1-N5, Frozen `v3`, `k=1`)

| Mode | Overall | Tier 1 SQL | Tier 1 Any | Tier 2 Sidecar | Gov | 1st-Try SQL | Avg SQL | Avg Proc/Billed(MB) | Cache Hits | Avg Latency(ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `before_raw` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 0.0% | 5.0 | 0.236/68.0 | 0 | 106111 |
| `combined` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 60.0% | 1.8 | 0.085/42.0 | 0 | 54602 |

> **Accounting & Scope Notes**:
> - `Avg SQL` counts analytical `run_bigquery_sql` calls only (excluding `AGENTS` catalog lookup jobs such as `preload_agents_root` [1 job] and `search_agents_catalog` [3 jobs/call]), whereas `Avg Proc/Billed(MB)` sums ALL BigQuery jobs recorded in `executed_sqls`.
> - Experiment 2B (`N1`–`N5`, `k=1`) reuses the exact `ground_truth_sql` of `D2`–`D5` and `H1` with all backtick column/enum/policy hints stripped (backtick-hint sensitivity control, not an independent unseen task set).
