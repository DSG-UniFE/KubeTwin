#!/usr/bin/env python3
"""
Build Reward-v1 from the canonical Transition-v1 table.

Reward-v1 intentionally uses the simplest objective that is fully grounded in
the current placement-only environment:

    r_t = - mean_TTR_{t+1}

where mean_TTR_{t+1} is the mean end-to-end response time measured during the
interval immediately following action a_t.

Why only mean TTR in v1?
------------------------
- it directly measures the main effect of placement in the current setup;
- higher reward means lower latency;
- it introduces no arbitrary trade-off coefficients;
- p95/p99, queueing, migrations and completed requests remain preserved as raw
  outcomes, so later reward definitions can be recomputed without re-running
  KubeTwin.

No normalization is applied here. Reward/RTG normalization should be fitted
later using the training split only.

Example:
    python3 build_reward_v1.py \
      --transition results/transition_v1/transition_v1.csv \
      --output-dir results/reward_v1
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd


REWARD_SOURCE_COLUMN = "outcome_mean_ttr_s"
REWARD_COLUMN = "reward_v1"


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--transition",
        required=True,
        type=Path,
        help="transition_v1.csv",
    )
    parser.add_argument(
        "--output-dir",
        default=Path("results/reward_v1"),
        type=Path,
    )
    return parser.parse_args()


def main():
    args = parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)

    transitions = pd.read_csv(args.transition)

    required = {
        "trajectory_id",
        "timestep",
        "decision_index",
        "action_name",
        "state_time_s",
        "terminal",
        REWARD_SOURCE_COLUMN,
        "outcome_p95_ttr_s",
        "outcome_p99_ttr_s",
        "outcome_mean_queue_time_s",
        "outcome_migrations",
        "outcome_closed",
    }

    missing = required - set(transitions.columns)
    if missing:
        raise ValueError(
            f"transition_v1.csv is missing columns: {sorted(missing)}"
        )

    mean_ttr = transitions[REWARD_SOURCE_COLUMN].astype(float)

    if not np.isfinite(mean_ttr.to_numpy()).all():
        raise ValueError("Mean TTR contains NaN or infinite values.")

    if (mean_ttr < 0).any():
        raise ValueError("Mean TTR must be non-negative.")

    reward = -mean_ttr

    reward_df = transitions[
        [
            "trajectory_id",
            "timestep",
            "decision_index",
            "action_name",
            "state_time_s",
            "terminal",
            REWARD_SOURCE_COLUMN,
            "outcome_p95_ttr_s",
            "outcome_p99_ttr_s",
            "outcome_mean_queue_time_s",
            "outcome_migrations",
            "outcome_closed",
        ]
    ].copy()

    reward_df[REWARD_COLUMN] = reward
    reward_df["reward_v1_ms_equivalent"] = 1000.0 * reward

    reward_df.to_csv(
        args.output_dir / "reward_v1.csv",
        index=False,
    )

    np.save(
        args.output_dir / "reward_v1.npy",
        reward.to_numpy(dtype=np.float32),
    )

    transition_with_reward = transitions.copy()
    transition_with_reward[REWARD_COLUMN] = reward

    transition_with_reward.to_csv(
        args.output_dir / "transition_v1_with_reward.csv",
        index=False,
    )

    schema = {
        "name": "reward_v1",
        "dimension": 1,
        "definition": "reward_v1 = - outcome_mean_ttr_s",
        "unit": "negative seconds of mean end-to-end response time",
        "optimization_direction": "maximize",
        "interpretation": (
            "A larger reward is better. Because rewards are negative latency, "
            "lower mean TTR produces a value closer to zero."
        ),
        "why_v1_is_latency_only": [
            "avoids arbitrary multi-objective weights",
            "mean TTR directly captures placement-sensitive performance",
            "all other raw outcomes remain available for later reward redesign",
        ],
        "not_in_reward_v1": {
            "p95_ttr": "retained as evaluation/raw outcome",
            "p99_ttr": "retained as evaluation/raw outcome",
            "queue_time": "retained as evaluation/raw outcome",
            "migrations": (
                "retained as a raw action cost; migration penalty can be added "
                "in a later reward version"
            ),
            "closed_requests": (
                "not rewarded because workload is exogenous and current runs "
                "complete all requests"
            ),
        },
        "normalization": (
            "None at this stage. If rewards/returns are normalized for the "
            "Decision Transformer, fit the transformation on training "
            "trajectories only."
        ),
    }

    with (
        args.output_dir / "reward_v1_schema.json"
    ).open("w", encoding="utf-8") as f:
        json.dump(schema, f, indent=2)

    print("Reward-v1 validation: OK")
    print("Definition: r_t = -mean_TTR_{t+1}")
    print()
    print(
        reward_df[
            [
                "trajectory_id",
                "timestep",
                "action_name",
                REWARD_SOURCE_COLUMN,
                REWARD_COLUMN,
                "reward_v1_ms_equivalent",
                "outcome_migrations",
                "terminal",
            ]
        ].to_string(index=False)
    )
    print()
    print("Saved:")
    print(" ", args.output_dir / "reward_v1.csv")
    print(" ", args.output_dir / "reward_v1.npy")
    print(" ", args.output_dir / "transition_v1_with_reward.csv")
    print(" ", args.output_dir / "reward_v1_schema.json")


if __name__ == "__main__":
    main()
