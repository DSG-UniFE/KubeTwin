# ragbench, 3 clusters, 4 RPS: baselines vs KubeTwin (Bologna, 9-10 December 2026)

**What**: Elisa deployed the replica budgets of A, B and C (solutions 47, 36,
24 of `../opt3c_edge4_rps4`, 17 / 18 / 22 replicas plus the guardrail) with
two standard Kubernetes mechanisms instead of the OPTIMUUM placement:

- **default**: the Kubernetes scheduler (`ZONE=any`), three rounds;
- **topology**: a topology spread constraint (configuration to be confirmed
  with Elisa), three rounds, plus rounds 4-5 of solution 47.

4 RPS, 300 s after 30 s warm-up, k6 on the VM next to cluster1, same
injected delays as round 4 (median call latency 67.5 / 106.9 / 169.8 ms vs
66.8 / 107.4 / 169.2 ms in round 4) and the same CPU time per request for
every service (e.g. llm-generate 153.8-153.9 ms vs 154.0 ms): the testbed is
the one of round 4, only the placement changes.

Data: `~/code/KubeTwin/Baseline_Results.zip` (not in git).

**Not in the paper for now** (decision of 14 December 2026): only the
measurements go into Section 6.5; this KubeTwin re-evaluation stays here.

## Placements actually deployed

From the pods of `run_4RPS.json` (guardrail excluded, `allocations_measured.json`).
f2 = mean normalized Gini over the microservices, as in KubeTwin (`f2.py`
reproduces 0.31 / 0.57 / 0.68 for C / B / A).

- default: every microservice evenly spread, f2 = 0 (gateway 3/3/3, 2/2/2,
  1/2/2); the same placement in every round (C: embedder 1/1/2 or 1/2/1).
  Guardrail on an edge.
- topology: f2 = 0.53 / 0.67 / 0.68 for C / B / A, fewer pods on cluster1
  (4-7 vs 13), no gateway on cluster1 for A and B, reranker and
  llm-generate 2 on cluster1; the placement changes between rounds.
- 5 of 11 topology runs have failed requests (A rounds 1-3: 160-323, B
  rounds 2-3: 79-87): `dial: i/o timeout` to the NodePort
  192.168.17.200:30090, plus about 205 60-s request timeouts in A rounds 1
  and 3. Excluded below. All default runs: 0 errors.

## Measured (clean runs, mean of runs), ms

| | runs | pods C1/C2/C3 | f2 | mean | p50 | p95 | p99 | mean vs OPTIMUUM |
|---|---|---|---|---|---|---|---|---|
| A OPTIMUUM | 3 | 13/5/0 | 0.68 | 671 ± 8 | 594 | 1162 | 1632 | |
| A default | 3 | 5/7/6 | 0 | 1264 ± 50 | 1013 | 2750 | 4211 | +88% |
| A topology | 2 | 4/7/7 | 0.68 | 1366 ± 66 | 1110 | 2744 | 3643 | +103% |
| B OPTIMUUM | 3 | 13/5/1 | 0.57 | 698 ± 6 | 625 | 1168 | 1546 | |
| B default | 3 | 6/6/7 | 0 | 1031 ± 33 | 894 | 1903 | 2508 | +48% |
| B topology | 1 | 5/7/7 | 0.67 | 1139 | 971 | 2081 | 2908 | +63% |
| C OPTIMUUM | 3 | 13/7/3 | 0.31 | 753 ± 9 | 677 | 1285 | 1756 | |
| C default | 3 | 7/8/8 | 0 | 908 ± 5 | 826 | 1580 | 2102 | +21% |
| C topology | 3 | 7/8/8 | 0.53 | 942 ± 14 | 845 | 1640 | 2167 | +25% |

Client time before the trace starts (client mean - root span mean): 110-133
ms for A-C, 159 / 283 / 499 ms for default C / B / A, 176 / 342 / 550 ms for
topology; the trace itself grows less (539-642 -> 748-815 ms).

## KubeTwin on the deployed placements

`run_percentiles.sh`: same model and seeds as the A-C prediction
(`examples/ragbench_3c_2rtt_client_edge4.conf`, seeds 1000-1009) on the
placements of every run -> `kt_percentiles_measured.csv`. Not blind: the
placements are known only after the runs.

Measured (mean of clean runs) / KubeTwin (mean of the runs' predictions), ms:

| | sol | runs | mean | p50 | p90 | p95 | p99 |
|---|---|---|---|---|---|---|---|
| default | A47 | 3 | 1264 / 1277 (+1.0%) | 1013 / 1058 (+4.5%) | 2127 / 2139 (+0.5%) | 2750 / 2610 (-5.1%) | 4211 / 3652 (-13.3%) |
| default | B36 | 3 | 1031 / 1086 (+5.3%) | 894 / 939 (+5.0%) | 1631 / 1702 (+4.3%) | 1903 / 2069 (+8.7%) | 2508 / 2889 (+15.2%) |
| default | C24 | 3 | 908 / 943 (+3.9%) | 826 / 859 (+4.0%) | 1342 / 1372 (+2.2%) | 1580 / 1605 (+1.6%) | 2102 / 2156 (+2.6%) |
| topology | A47 | 2 | 1366 / 1459 (+6.8%) | 1110 / 1189 (+7.1%) | 2322 / 2490 (+7.2%) | 2744 / 3035 (+10.6%) | 3643 / 4143 (+13.7%) |
| topology | B36 | 1 | 1139 / 1215 (+6.7%) | 971 / 1026 (+5.6%) | 1772 / 1930 (+8.9%) | 2081 / 2314 (+11.2%) | 2908 / 3239 (+11.4%) |
| topology | C24 | 3 | 942 / 985 (+4.5%) | 845 / 889 (+5.2%) | 1385 / 1425 (+2.9%) | 1640 / 1669 (+1.8%) | 2167 / 2214 (+2.2%) |

- Mean within +1.0 to +6.8% (per clean run: -3.0 to +11.2%), mostly an
  overestimate; p99 within 16% (the measured p99 of default A varies by
  17% between runs, 3429-4880 ms).
- The order of the placements is the measured one: C < B < A for both
  strategies, and every baseline slower than A-C.
- The error is larger than for A-C (+0.9 to +3.1%) on placements that put
  most gateways on the edges, i.e. where the entry hop and the gateway queue
  dominate: to investigate if this goes into the paper.

## Files

- `allocations_measured.json`: placements of every run (guardrail cluster
  and errors recorded, not simulated).
- `measured_runs.tsv`: per-run statistics (`baseline_stats.py DEFAULT TOPOLOGY ROUND4`).
- `run_percentiles.sh` -> `kt_percentiles_measured.csv`, `.log`.
- `f2.py`: spreading index of an allocation file.
