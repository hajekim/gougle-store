# GuogleStore Phase 2 Live Evaluation Summary

## Experiment 1: Single-Variable Hill-Climbing (`combined` mode)

| Version | Dev Overall | Tier 1 SQL | Tier 2 Sidecar | Gov | Catalog/OKF | 1st-Try SQL | Step<=10 | Avg Turns | Avg In/Out Tok | Avg Latency(ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `v0` | 40% | 40% | 40% | 40% | 100% | 100% | 20% | 15.6 | 112210/5297 | 88465 |
| `v1` | 60% | 60% | 80% | 80% | 100% | 100% | 0% | 13.2 | 128823/7374 | 98913 |
| `v2` | 40% | 40% | 100% | 60% | 100% | 100% | 20% | 13.8 | 117778/7204 | 110338 |
| `v3` | 100% | 100% | 100% | 100% | 100% | 100% | 60% | 9.8 | 73464/6472 | 90400 |

### Holdout(3) Generalization (`k=3`)

| Version | `pass@1` | `pass^3` | H1 | H2 | H3 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `v0` | 22.2% | 0.0% | 2/3 | 0/3 | 0/3 |
| `v3` | 100.0% | 100.0% | 3/3 | 3/3 | 3/3 |

## Experiment 2: 4-Mode Ablation (Frozen `v3`, All 8 Queries)

| Mode | `enable_agents` | `enable_okf` | Overall | Tier 1 SQL | Tier 2 Sidecar | Gov | 1st-Try SQL | Avg Latency(ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `before_raw` | `False` | `False` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 77358 |
| `agents_only` | `True` | `False` | 100.0% | 100.0% | 100.0% | 100.0% | 87.5% | 81595 |
| `okf_only` | `False` | `True` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 77888 |
| `combined` | `True` | `True` | 100.0% | 100.0% | 100.0% | 100.0% | 75.0% | 94392 |
