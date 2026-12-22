# GuogleStore Phase 2 Live Evaluation Summary

## Experiment 1: Single-Variable Hill-Climbing (`combined` mode)

| Version | Dev Overall | Tier 1 SQL | Tier 2 Sidecar | Gov | Catalog/OKF | 1st-Try SQL | Step<=10 | Avg Turns | Avg In/Out Tok | Avg Latency(ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `v0` | 60% | 60% | 80% | 60% | 100% | 100% | 20% | 13.4 | 88171/5906 | 87598 |
| `v1` | 60% | 80% | 80% | 80% | 100% | 80% | 40% | 13.0 | 129396/7041 | 103265 |
| `v2` | 40% | 40% | 60% | 40% | 100% | 100% | 40% | 13.8 | 117121/4790 | 90176 |
| `v3` | 100% | 100% | 100% | 100% | 100% | 80% | 60% | 10.4 | 79206/6165 | 75213 |

### Holdout(3) Generalization (`k=3`)

| Version | `pass@1` | `pass^3` | H1 | H2 | H3 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `v0` | 22.2% | 0.0% | 2/3 | 0/3 | 0/3 |
| `v3` | 66.7% | 66.7% | 3/3 | 0/3 | 3/3 |

## Experiment 2: 4-Mode Ablation (Frozen `v3`, All 8 Queries)

| Mode | `enable_agents` | `enable_okf` | Overall | Tier 1 SQL | Tier 2 Sidecar | Gov | 1st-Try SQL | Avg Latency(ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `before_raw` | `False` | `False` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 73800 |
| `agents_only` | `True` | `False` | 75.0% | 87.5% | 75.0% | 75.0% | 62.5% | 85212 |
| `okf_only` | `False` | `True` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 87832 |
| `combined` | `True` | `True` | 87.5% | 100.0% | 87.5% | 87.5% | 75.0% | 94053 |
