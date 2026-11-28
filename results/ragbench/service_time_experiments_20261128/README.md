# ragbench service-time experiments (28 November 2026)

Diagnostic experiments, **not blind** and not used for any prediction: they
look for the source of KubeTwin's overestimate against round 3 measured from
a VM next to cluster1 (ragbench `results/multicluster_round3vm_20261128/`:
mean A +8.5, B +7.7, C +3.0, D -1.9, E +5.2%, blind predictions of
`../opt3c_edge4_rps4/reeval/kt_percentiles_candidates.csv`).

All runs: `examples/ragbench_3c_2rtt_client_edge4.conf` (or a copy with a
different service-time model), the five round-3 allocations
(`../opt3c_edge4_rps4/allocations_bologna_edge4_rps4.json`), seeds 1000-1009,
`../opt3c_rps4/reeval/kt_percentiles.rb`. The inter-cluster per-call latency
already matches the traces (66 / 107 / 169 ms measured, 64 / 104 / 164
model), so the suspects were the service times and the gateway queue.

## 1. Service times drift between campaigns (`self_times.py`, `self_vs_load.py`)

Processing time of a service = sum of its self segments in a request, the
MDN's training target (`tools/mdn/train_ragbench.py`). Means (ms):

| | gateway | embedder | vector-search | reranker | llm-generate |
|---|---|---|---|---|---|
| training: one-cluster baseline, 1 RPS (6 Nov data) | 56.3 | 66.9 | 53.4 | 84.0 | 156.8 |
| round 3 VM, five placements, 4 RPS (27 Nov) | 53.8-54.3 | 63.0-63.6 | 51.5-52.2 | 81.7-82.3 | 151.2-151.7 |

Every service is 2-6% faster in round 3, the same for all five placements,
and faster than at any load of the one-cluster campaign
(`self_vs_load.txt`: there the means grow by only 1-3% from 1 to 6 RPS, the
p95 by up to 10-13% at 6 RPS). So the difference is between campaigns
(session, host state: not checked), not load or placement.

## 2. MDNs rescaled to round 3's service times (`scaled_mdn/`)

`make_scaled.py` shifts each MDN's `log_pt_mean` by ln f, f = VM / training
mean (gateway 0.961, embedder 0.945, vector-search 0.971, reranker 0.977,
llm-generate 0.966): every MDN sampler draws in log space, so this scales
the sampled times by f (`scaled_mdn/mdn_models/`, run from that directory).
`compare.txt`:

| | blind | rescaled |
|---|---|---|
| mean \|error\| on the mean | 5.2% | 2.9% |
| max \|error\| on the mean | 8.5% | 5.0% |
| signed mean error | +4.5% | 0.0% |
| per placement (A B C D E) | +8.5 +7.7 +3.0 -1.9 +5.2 | +4.6 +2.8 -0.5 -5.0 -1.9 |

The drift accounts for the whole average overestimate. What remains depends
on spreading (A +4.6% ... D -5.0%): the model underestimates the cost of
spreading (A to D 413 ms predicted, 497 measured). Not explained yet.

**Consequence**: a short calibration run (baseline, 1 RPS, ~6 min) in the
same session as each campaign, to train the service-time model; the
predictions stay blind with respect to the placements.

## 3. A mixture of lognormals instead of the MDN (`lognormal_mixture/`)

ragbench's MDNs are trained on one RPS level and the confs set
`use_configured_rps: true`, so the MDN always gets the same input and builds
one fixed mixture of 5 lognormals per service (`MDN#build_sampler`, cached;
checked: identical at RPS 1 and 5). `tools/mdn/fit_lognormal_mixture.py`
fits that mixture directly with EM (Gaussian mixture on log times, sklearn,
seed 12345) from the same data; `fit_k*.log` lists k = 1..5 with BIC (best
at 2-3 components).

`compare.txt`, mean response time vs VM:

| | MDN | EM k=3 | EM k=5 | EM k=5, ERV mixture |
|---|---|---|---|---|
| mean \|error\| | 5.2% | 6.3% | 5.3% | 6.0% |
| p99 \|error\| | 7.9% | 13.5% | 9.4% | 13.8% |
| mean \|diff\| from the MDN, same seeds | - | 1.3% | 0.7% | 1.2% |

- With 5 components EM reproduces the MDN within the seed-to-seed
  variability (sd 12-36 ms on the mean); 3 components lose some tail.
- `conf_k5.conf` used a `:lognormal_mixture` conf key sampled with
  `MDNSampler`; that key was **removed** (it duplicated ERV), so this conf no
  longer runs. `conf_erv_k5.conf` writes the same mixture as an ERV
  `:mixture` of `:lognorm` components, with no code change: that is the
  supported way. ERV cannot fit, hence the Python script.
- ERV seeding caveat (code reading): each component has its own
  `Random.new(seed)` from the conf and `MixtureDistribution` always uses its
  default seed 12345 for the component choice, so all replicas of a service
  draw the same sequence, and it does not change with the simulation seed
  (as for the Gaussians of the existing confs). `MDNSampler` uses the global
  `rand`, re-seeded per simulation. Fixing it needs a seed/RNG for
  `MixtureDistribution` in ruby-erv.

**Consequence for the paper**: for ragbench (one load level) the
service-time model is a mixture of lognormals fitted from traces; the MDN
matters where its input varies (Bookinfo, local RPS). An MDN conditioned on
load would learn only +1-3% from 1 to 6 RPS, in the opposite direction of
the round-3 gap, so it is not pursued here.

## The client clock jumps did not reach the MDN

The MDNs are trained on server spans (node clocks), never on k6 times, and
the one-cluster campaign has no impossible client latencies (minimum 403.5
ms over the 15 scenario x RPS levels, none below 400 ms). The jumps only
affect the client side of round 3 from the laptop.

## Files

| | |
|---|---|
| `self_times.py` | self times per service, training data vs VM runs |
| `self_vs_load.py`, `self_vs_load.txt` | self times vs load, one-cluster campaign and VM runs |
| `scaled_mdn/make_scaled.py` | rescaled MDN weights -> `scaled_mdn/mdn_models/` |
| `scaled_mdn/kt_scaled.csv`, `compare.py`, `compare.txt` | predictions with the rescaled MDNs |
| `lognormal_mixture/mix_k{3,5}.json`, `fit_k{3,5}.log` | EM mixtures (`tools/mdn/fit_lognormal_mixture.py`) |
| `lognormal_mixture/make_conf.py`, `conf_k5.conf` | conf with the removed `:lognormal_mixture` key (historical) |
| `lognormal_mixture/make_conf_erv.py`, `conf_erv_k5.conf` | same mixture as an ERV conf |
| `lognormal_mixture/kt_k{3,5}.csv`, `kt_erv_k5.csv`, `compare.py`, `compare.txt` | predictions and comparison |
