# Preference-conditioned placement policies

The NOMS 2027 training scripts and KubeTwin policy worker share this package.
It implements Preference-BC, Goal-BC, and Preference-DT using the KubeTwin
multihead decoder.

## Rationale

- **Preference-BC:** state 28 + preference 3 -> original MLP encoder and
  the **unchanged four-head autoregressive placement decoder**.
- **Goal-BC (important control):** state 28 + preference 3 + vector RTG 3,
  with the same decoder. Comparison against DT isolates history modeling better
  than BC without an RTG target. Both BC variants get per-step features only.
- **Preference-DT:** reuse original HF `DecisionTransformerGPT2Model` and the
  original action decoder. Causal token sequence is `(vectorRTG_t, [state_t,
  preference_t], action_t)`; each state token predicts current action using
  histories of *earlier* timesteps but **not** the current action token.
- **Global placement feasibility:** all training targets and predicted actions
  are masked using exactly `noms_2027_scripts._placement.ConditionalFeasibility`.
  Mask for head `i` depends on the already-selected heads `0...i-1` and on
  existence of a complete feasible suffix (both CPU and memory).

### Training data

The train and validation NPZ files contain the following arrays, indexed by
transition. Each transition records a terminal flag and string trajectory ID.

```
  states_normalized           [N, 28]
  actions                     [N, 4]
  preferences                 [N, 3]
  returns_to_go_normalized    [N, 3]
  returns_to_go               [N, 3] (RAW)
  rewards                     [N, 3] (RAW)
  trajectory_ids              [N]    per-transition STRING, not v1 numeric index!
  timesteps                   [N]
  terminals                   [N]
```

The loader reconstructs trajectories from IDs, verifies contiguous time,
terminal boundaries, fixed intra-episode preferences, causal RTG sums, finite
values and placement class bounds. It **never fits** scalers on validation.
The `train_fitted_scaler.json` is embedded in saved checkpoints when
present next to `train.npz`.

## Installation

Set up `PYTHON` and install the dependencies using the
[NOMS 2027 guide](../README_NOMS_2027.md#1-set-up-the-environment). Run the
smoke tests from the repository root.

```bash
"$PYTHON" -m unittest preference_learning.test_preference_learning -v
```

The DT test is skipped if `transformers` is not installed. An important check
compares predictions after altering the **current** action token to catch
causal leakage.

## Before training

Extract the reproduction bundle as described in the
[NOMS 2027 guide](../README_NOMS_2027.md#3-replay-the-holdout-experiments).
With the same `$BUNDLE` shell variable, use the frozen A dataset and its
matching feasibility configuration for the smoke runs below.

```bash
CONFIG="$BUNDLE/simulator/feasibility.json"
TRAIN="$BUNDLE/datasets/A_original/train.npz"
```

### Train-only smoke: Preference-BC

```
"$PYTHON" -m preference_learning.train \
  --algorithm bc --train-npz "$TRAIN" \
  --feasibility-config "$CONFIG" \
  --output-dir paper_runs/preference_models/smoke_bc \
  --epochs 3 --seed 42
```

### Train-only smoke: Goal-BC (BC with vector RTG)

```
"$PYTHON" -m preference_learning.train \
  --algorithm bc --bc-use-rtg --train-npz "$TRAIN" \
  --feasibility-config "$CONFIG" \
  --output-dir paper_runs/preference_models/smoke_goal_bc \
  --epochs 3 --seed 42
```

### Train-only smoke: Preference-DT

```
"$PYTHON" -m preference_learning.train \
  --algorithm dt --train-npz "$TRAIN" \
  --feasibility-config "$CONFIG" \
  --output-dir paper_runs/preference_models/smoke_dt \
  --context-len 5 --n-layer 2 --n-head 4 --epochs 3 --seed 42
```

**Do not use any smoke `best_train.pt` for model selection or paper results.**

### Train with validation

Add `--validation-npz "$BUNDLE/datasets/A_original/validation.npz"` to use
validation NLL for checkpoint selection. The [scripts guide](../noms_2027_scripts/README.md#retrain-from-the-frozen-datasets)
gives the complete A/B/C retraining command.

## Scientific and implementation caveats

1. Preference-DT uses Hugging Face `transformers` for its backbone.
2. Evaluate checkpoints with the
   [holdout replay](../noms_2027_scripts/README.md#replay-h1-and-h2) to measure
   closed-loop performance.
3. DT and Goal-BC require achievable desired RTG **vectors** at inference.
   Do not set each RTG component independently to its marginal maximum. Choose
   joint target triples from observed *training* episodes or a defensible joint
   return construction. With gamma=1, `G_raw[t+1] = G_raw[t] - r_raw[t]`, then
   standardize with **training** `rtg_mean` and `rtg_scale`.
4. Preference-only BC versus DT differs in **both** temporal context and RTG
   conditioning. Include Goal-BC as a control to isolate the temporal benefit.
5. Offline teacher-forced accuracy/NLL is not closed-loop microservice latency,
   migration count, Pareto hypervolume or regret. Final comparisons need paired
   KubeTwin evaluations on held-out workload windows and unseen preferences.
6. These 42 short trajectories are small for a Transformer. Monitor validation
   overfitting; the two-layer DT is a smaller first comparison than the 3-layer
   original. No scientific superiority is claimed from smoke tests.
7. Filtered-BC-v1 is **not** adapted here. Filtering by one scalar total return
   can erase preference-dependent trade-offs and would require redesign.

## Files

- `multihead_bc_v1.py`, `multihead_dt_v1.py`: shared encoder, decoder, and Decision Transformer backbone.
- `dataset.py`: NPZ validation and data loaders for BC and DT.
- `feasibility.py`: exact masks from the NOMS 2027 placement module.
- `models.py`: BC/Goal-BC/DT wrappers, minimal architectural changes.
- `train.py`: training and checkpoint loop for all three models.
- `test_preference_learning.py`: data, masking, BC and optional HF-DT smoke tests.
- `test_feasibility_config.json`: representative configuration used only by tests.

