# GuogleStore Phase 2 Live Evaluation Summary

## Experiment 1: Staged Hill-Climbing (`combined` mode)

| Version | Dev Overall | Tier 1 SQL | Tier 1 Any | Tier 2 Sidecar | Gov | 1st-Try SQL | Step<=10 | Avg Turns | Avg SQL | Avg Proc/Billed(MB) | Cache Hits | Avg Latency(ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `v0` | 80% | 80% | 80% | 80% | 80% | 80% | 20% | 13.6 | 9.2 | 0.339/110.0 | 0 | 71392 |
| `v1` | 80% | 80% | 80% | 80% | 80% | 80% | 0% | 13.0 | 9.2 | 0.328/132.0 | 0 | 64842 |
| `v2` | 20% | 40% | 100% | 60% | 80% | 80% | 20% | 14.6 | 8.0 | 0.326/124.0 | 0 | 69604 |
| `v3` | 100% | 100% | 100% | 100% | 100% | 100% | 100% | 8.0 | 1.2 | 0.057/36.0 | 0 | 62277 |

### Holdout(3) Generalization (`k=3`)

| Version | `pass@1` | `pass^3` | H1 | H2 | H3 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `v0` | 0.0% | 0.0% | 0/3 | 0/3 | 0/3 |
| `v3` | 77.8% | 33.3% | 2/3 | 3/3 | 2/3 |

## Experiment 2: 4-Mode Ablation (Frozen `v3`, All 8 Queries)

| Mode | `enable_agents` | `enable_okf` | Overall | Tier 1 SQL | Tier 1 Any | Tier 2 Sidecar | Gov | 1st-Try SQL | Avg SQL | Avg Proc/Billed(MB) | Cache Hits | Avg Latency(ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `before_raw` | `False` | `False` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 37.5% | 7.12 | 0.305/120.0 | 0 | 64484 |
| `agents_only` | `True` | `False` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 50.0% | 2.5 | 0.083/47.5 | 0 | 88699 |
| `okf_only` | `False` | `True` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 50.0% | 4.25 | 0.197/85.0 | 0 | 56723 |
| `combined` | `True` | `True` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 75.0% | 2.25 | 0.081/47.5 | 0 | 78688 |

## Experiment 2B: Unhinted Natural-Language Ablation (N1-N5, Frozen `v3`, `k=1`)

| Mode | Overall | Tier 1 SQL | Tier 1 Any | Tier 2 Sidecar | Gov | 1st-Try SQL | Avg SQL | Avg Proc/Billed(MB) | Cache Hits | Avg Latency(ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `before_raw` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 40.0% | 7.0 | 0.351/114.0 | 0 | 65724 |
| `combined` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 60.0% | 3.4 | 0.086/56.0 | 0 | 86008 |

> **Accounting & Scope Notes**:
> - `Avg SQL` counts analytical `run_bigquery_sql` calls only (excluding `AGENTS` catalog lookup jobs such as `preload_agents_root` [1 job] and `search_agents_catalog` [3 jobs/call]), whereas `Avg Proc/Billed(MB)` sums ALL BigQuery jobs recorded in `executed_sqls`.
> - Experiment 2B (`N1`–`N5`, `k=1`) reuses the exact `ground_truth_sql` of `D2`–`D5` and `H1` with all backtick column/enum/policy hints stripped (backtick-hint sensitivity control, not an independent unseen task set).
