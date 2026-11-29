# KubeTwin NOMS 2027 paper results

## Service-time validation (Figure 2)

The four panels compare the Alibaba empirical distribution with the KubeTwin
runtime distribution across the eight held-out windows. The [Alibaba
reproduction guide](../alibaba_traces_modeling/README.md) covers rebuilding
the graphs and Tables I–II from the frozen inputs or the raw traces.

| Paper service | Simulator alias | ECDF |
| --- | --- | --- |
| S0 | S0 | [PDF](figures/service_time_ecdf_S0.pdf) · [PNG](figures/service_time_ecdf_S0.png) |
| S1 | S1 | [PDF](figures/service_time_ecdf_S1.pdf) · [PNG](figures/service_time_ecdf_S1.png) |
| S2 | S3 | [PDF](figures/service_time_ecdf_S2.pdf) · [PNG](figures/service_time_ecdf_S2.png) |
| S3 | S4 | [PDF](figures/service_time_ecdf_S3.pdf) · [PNG](figures/service_time_ecdf_S3.png) |

[Window split](data/mdn_window_splits.csv) · [Runtime RPS estimator accuracy](data/runtime_rps_accuracy.csv)

## Preference switching (Figure 3)

The four panels show mean response time and placement cost for the
C-diversified Decision Transformer with context length 1 on two temporal
holdouts. The curves compare constant latency preference, constant cost
preference, and a latency-to-cost switch at decision step 2. Each point
summarizes seeds 42, 123, and 777.

| Holdout | Source windows | Mean response time | Placement cost |
| --- | --- | --- | --- |
| H1 | 57–63 | [PDF](figures/H1_mean_ttr.pdf) · [PNG](figures/H1_mean_ttr.png) | [PDF](figures/H1_placement_cost.pdf) · [PNG](figures/H1_placement_cost.png) |
| H2 | 293–299 | [PDF](figures/H2_mean_ttr.pdf) · [PNG](figures/H2_mean_ttr.png) | [PDF](figures/H2_placement_cost.pdf) · [PNG](figures/H2_placement_cost.png) |

[Common legend](figures/legend_only.pdf) · [90 decision-level observations](data/holdout_decisions.csv) · [Plotted means and sample standard deviations](data/holdout_summary.csv)

The [reproduction guide](../noms_2027_scripts/README.md) covers figure
generation from these CSVs, replay of all 144 holdout rollouts, and retraining
from the released datasets.

## Tables

| Paper table | Data | How to read it |
| --- | --- | --- |
| I · Service characterization | [Samples, RPS ranges, and empirical quantiles](data/service_characterization.csv) · [50-window operating profile](data/service_operating_profile.csv) | Counts and percentiles of the aligned downstream observations. Rates are per reported container. |
| II · MDN accuracy | [Accuracy by service](data/mdn_accuracy.csv) · [Metrics by test window](data/mdn_test_metrics_by_window.csv) | Sum sample counts and take the median KS distance and absolute quantile errors across the eight test windows. |
| III · Dataset action coverage | [Coverage by dataset](data/dataset_action_coverage.csv) | Counts from the released training NPZs. Effective actions are `exp(H)`, where `H` is the Shannon entropy of the joint-action frequencies. Singletons are actions observed once. |
| IV · Validation NLL | [Best NLL by seed](data/validation_nll_by_seed.csv) | Compute the mean and sample standard deviation across seeds by dataset and learner. DTR corresponds to `dt_context1`. |
| V · Preference switching | [Paired comparisons by seed](data/holdout_switch_comparisons.csv) | For each holdout, learner, dataset, and direction, divide successful switches by valid comparisons. A comparison is valid when `pre_switch_policy_replay_match` is true. Success also requires a post-switch action change and an improvement in the prioritized objective relative to the initial-preference control. |

Table V displays `dt_context1`, Goal-BC, and Preference-BC. The comparison
CSV also retains `dt_context5`, which contributes to the count of 17 valid
cost-to-latency comparisons on H2 reported in the text.
