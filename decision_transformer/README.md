# Multi-head Decision Transformer v1 — NOMS 2027

Experimental, single-objective DT compatible with Placement State/Action-v1.

## What was reused

- **Hugging Face** `DecisionTransformerGPT2Model`: randomly initialized causal Transformer backbone. No custom attention/GPT implementation.
- **Our PyTorch implementation** `AutoregressivePlacementDecoder` from unchanged `multihead_bc_v1.py`. No changes to BC/FBC algorithms.
- **Our sequence adapters** for return, state and 4 categorical action tokens; dataset loading and training loop.

Reference: https://huggingface.co/docs/transformers/model_doc/decision_transformer
Original paper code: https://github.com/kzl/decision-transformer

## Installation

Run using the same environment as BC (Python, PyTorch, NumPy, pandas), plus:

```bash
python -m pip install 'transformers==4.57.3'
```

This exact version is a **suggested pinned target, not tested in the provided execution environment**. Confirm version compatibility and lock all dependency versions before publication.

## Expected NPZ schema

From Phase II dataset assembler, **not** from individual run-level `rtg_v1.npz` files:

| array | expected shape | meaning |
|---|---|---|
| `states_norm` | `[N,28]` | states normalized with training-fitted scaler |
| `action_labels` | `[N,4]` | integer classes 10/15/45/28 |
| `trajectory_index` | `[N]` | contiguous IDs 0..T-1 |
| `trajectory_ids` | `[T]` | unique strings |
| `timesteps` | `[N]` | integer, 0-based per trajectory |
| `returns_to_go` | `[N]` | undiscounted RTG in seconds (alternates: `rtgs`, `returns_to_go_v1`) |

The **same training-fitted state scaler** must be applied to held-out validation. `rtg_scale` is an explicit fixed divisor, not re-estimated from validation.

## Smoke test without validation

```bash
python train_dt_v1.py \
  --train-npz /PATH/TO/train/learner_dataset_v1.npz \
  --output-dir results/dt_v1/smoke_seed42 \
  --epochs 3 --context-len 5 --rtg-scale 0.1 --seed 42
```

Smoke test outputs `best_train.pt`, `last.pt`, `training_history.csv` and `training_summary.json`. **Do not use smoke training losses for scientific model selection.**

## With temporally held-out validation

```bash
python train_dt_v1.py \
  --train-npz /PATH/TO/train/learner_dataset_v1.npz \
  --validation-npz /PATH/TO/validation/learner_dataset_v1.npz \
  --output-dir results/dt_v1/D250_seed42 \
  --epochs 200 --batch-size 16 --context-len 5 \
  --rtg-scale 0.1 --seed 42
```

Outputs `best.pt` selected on unfiltered held-out validation NLL. Do not supply test split for training or model selection.

## Behavioral semantics / caveats

- Standard triplets in causal token order: `RTG_t, S_t, A_t`. Hidden representation at `S_t` predicts the entire placement `A_t`. `A_t` is only visible to subsequent timesteps; it never leaks into its own prediction.
- For training, `RTG_t` is the recorded return from time t, not a quantity assumed known ahead of time at runtime.
- At **runtime**, choose an **achievable target return** from TRAIN return distribution, and update `desired_RTG_next = desired_RTG_current - observed_reward` (when gamma=1). Never use future realized rewards as model inputs.
- To get policy actions, call `model.act` with states, past logged/chosen actions, desired RTGs, timesteps, and attention masks; placeholder action of the queried timestep cannot affect output by causal masking. This release **does not integrate the closed-loop KubeTwin rollout adaptor**.
- `ar_joint_acc_logged_history` is autoregressive over the 4 placement heads, but uses **logged prior-time actions**. It is **not** an on-policy simulator metric.
- When comparing BC/FBC/DT: prefer common workloads, seeds, and closed-loop TTR; raw loss and accuracy may not be directly comparable because DT conditions on RTG and history.
- Sequence windows never cross trajectories. With 5-decision trajectories, `--context-len 5` uses one window per trajectory.
- No feasibility masks, vector reward/RTG, or multi-objective preference token yet (Phase IV/V).

## Quick integrity smoke

```bash
python smoke_test_dt_v1.py
```

Checks forward shapes, finite training loss, gradients, greedy action output,
and causal non-leakage from the **current** action token. Run this after
installing Transformers. It is not a KubeTwin policy evaluation.

## Status of supplied code

- Local Python syntax verification: passed.
- D250 sequence loading (50 trajectories × 5 timesteps) from the supplied raw runs: passed with a temporary training-only normalization for **integration tests only**.
- Training-loop and causal-mask logic: exercised with a diagnostic replacement Transformer API; **not** an actual HF model smoke test.
- Exact HF `DecisionTransformerGPT2Model` runtime with Transformers 4.57.3: **not verified in this environment** (the package is unavailable and network installation failed).
- Actual Phase-II aggregated `learner_dataset_v1.npz` schema: **must be checked**, since it was not included in the uploaded archive. If RTG field is named differently, adjust dataset adapter only.
