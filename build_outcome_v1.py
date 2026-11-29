#!/usr/bin/env python3
"""
Build Outcome-v1 by temporally aligning each placement action with the
performance interval that follows it.

The controller log has a deliberately causal layout:

- row i of placement_decisions.csv describes the state observed at t_i,
  the action applied at t_i, and the performance of the interval BEFORE t_i;
- therefore, the outcome of action i is stored:
    * in row i+1 as "previous_interval_*", for every non-terminal action;
    * in placement_terminal_interval.csv for the final action.

Outcome-v1 contains six raw metrics:

    [
      mean_ttr_s,
      p95_ttr_s,
      p99_ttr_s,
      mean_queue_time_s,
      migrations,
      closed
    ]

The interval duration is retained as metadata rather than as an outcome feature.

Example:
    python3 build_outcome_v1.py \
      --decisions results/placement_controller_v1/placement_decisions.csv \
      --terminal results/placement_controller_v1/placement_terminal_interval.csv \
      --output-dir results/outcome_v1
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd


OUTCOME_FEATURE_ORDER = [
    "mean_ttr_s",
    "p95_ttr_s",
    "p99_ttr_s",
    "mean_queue_time_s",
    "migrations",
    "closed",
]

TIME_TOLERANCE_S = 1e-6


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--decisions",
        required=True,
        type=Path,
        help="placement_decisions.csv produced by the placement controller",
    )
    parser.add_argument(
        "--terminal",
        required=True,
        type=Path,
        help="placement_terminal_interval.csv produced at simulation end",
    )
    parser.add_argument(
        "--output-dir",
        default=Path("results/outcome_v1"),
        type=Path,
    )
    return parser.parse_args()


def close_enough(a, b, tol=TIME_TOLERANCE_S):
    return abs(float(a) - float(b)) <= tol


def require_columns(df, required, name):
    missing = set(required) - set(df.columns)
    if missing:
        raise ValueError(
            f"{name} is missing columns: {sorted(missing)}"
        )


def build_nonterminal_outcome(current_row, next_row):
    """
    Action at current_row.simulation_time_s is active during the interval
    summarized by next_row.previous_interval_*.
    """
    action_time = float(current_row["simulation_time_s"])
    interval_start = float(next_row["previous_interval_start_s"])
    interval_end = float(next_row["previous_interval_end_s"])
    next_decision_time = float(next_row["simulation_time_s"])

    if not close_enough(interval_start, action_time):
        raise ValueError(
            "Temporal alignment error: action at "
            f"{action_time}s, but next previous interval starts at "
            f"{interval_start}s."
        )

    if not close_enough(interval_end, next_decision_time):
        raise ValueError(
            "Temporal alignment error: next previous interval ends at "
            f"{interval_end}s, but next decision occurs at "
            f"{next_decision_time}s."
        )

    return {
        "outcome_interval_start_s": interval_start,
        "outcome_interval_end_s": interval_end,
        "mean_ttr_s": float(next_row["previous_interval_mean_ttr_s"]),
        "p95_ttr_s": float(next_row["previous_interval_p95_ttr_s"]),
        "p99_ttr_s": float(next_row["previous_interval_p99_ttr_s"]),
        "mean_queue_time_s": float(
            next_row["previous_interval_mean_queue_time_s"]
        ),
        "closed": int(next_row["previous_interval_closed"]),
        "terminal_outcome": False,
    }


def build_terminal_outcome(current_row, terminal_row):
    """
    The final action has no following decision row, so its outcome is closed
    by placement_terminal_interval.csv.
    """
    action_time = float(current_row["simulation_time_s"])
    interval_start = float(terminal_row["interval_start_s"])
    interval_end = float(terminal_row["interval_end_s"])

    if not close_enough(interval_start, action_time):
        raise ValueError(
            "Terminal temporal alignment error: final action at "
            f"{action_time}s, but terminal interval starts at "
            f"{interval_start}s."
        )

    if interval_end <= interval_start:
        raise ValueError(
            "Terminal interval must have positive duration."
        )

    return {
        "outcome_interval_start_s": interval_start,
        "outcome_interval_end_s": interval_end,
        "mean_ttr_s": float(terminal_row["mean_ttr_s"]),
        "p95_ttr_s": float(terminal_row["p95_ttr_s"]),
        "p99_ttr_s": float(terminal_row["p99_ttr_s"]),
        "mean_queue_time_s": float(terminal_row["mean_queue_time_s"]),
        "closed": int(terminal_row["closed"]),
        "terminal_outcome": True,
    }


def validate_outcomes(outcome_df):
    if len(OUTCOME_FEATURE_ORDER) != 6:
        raise RuntimeError(
            f"Outcome-v1 should contain 6 features, found "
            f"{len(OUTCOME_FEATURE_ORDER)}."
        )

    values = outcome_df[OUTCOME_FEATURE_ORDER].to_numpy(dtype=float)

    if not np.isfinite(values).all():
        raise RuntimeError(
            "Outcome-v1 contains NaN or infinite values."
        )

    nonnegative_columns = [
        "mean_ttr_s",
        "p95_ttr_s",
        "p99_ttr_s",
        "mean_queue_time_s",
        "migrations",
        "closed",
        "outcome_interval_duration_s",
    ]

    for column in nonnegative_columns:
        if (outcome_df[column] < 0).any():
            raise RuntimeError(
                f"Outcome-v1 contains negative values in {column}."
            )

    if (
        outcome_df["p95_ttr_s"]
        < outcome_df["mean_ttr_s"]
    ).any():
        print(
            "WARNING: at least one p95 TTR is below mean TTR."
        )

    if (
        outcome_df["p99_ttr_s"]
        < outcome_df["p95_ttr_s"]
    ).any():
        raise RuntimeError(
            "p99 TTR must not be below p95 TTR."
        )


def main():
    args = parse_args()

    args.output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    decisions = pd.read_csv(
        args.decisions
    ).sort_values(
        ["simulation_time_s", "decision_index"]
    ).reset_index(drop=True)

    terminal = pd.read_csv(
        args.terminal
    )

    require_columns(
        decisions,
        {
            "decision_index",
            "action_name",
            "simulation_time_s",
            "migrations",
            "previous_interval_start_s",
            "previous_interval_end_s",
            "previous_interval_closed",
            "previous_interval_mean_ttr_s",
            "previous_interval_p95_ttr_s",
            "previous_interval_p99_ttr_s",
            "previous_interval_mean_queue_time_s",
        },
        "placement_decisions.csv",
    )

    require_columns(
        terminal,
        {
            "simulation_time_s",
            "interval_start_s",
            "interval_end_s",
            "closed",
            "mean_ttr_s",
            "p95_ttr_s",
            "p99_ttr_s",
            "mean_queue_time_s",
        },
        "placement_terminal_interval.csv",
    )

    if decisions.empty:
        raise ValueError(
            "placement_decisions.csv contains no actions."
        )

    if len(terminal) != 1:
        raise ValueError(
            "placement_terminal_interval.csv must contain exactly one row; "
            f"found {len(terminal)}."
        )

    if decisions["decision_index"].duplicated().any():
        raise ValueError(
            "decision_index must be unique."
        )

    if decisions["simulation_time_s"].duplicated().any():
        raise ValueError(
            "Only one placement decision per simulation timestamp is "
            "supported by Outcome-v1."
        )

    rows = []

    for i, current_row in decisions.iterrows():
        if i + 1 < len(decisions):
            next_row = decisions.iloc[i + 1]
            outcome = build_nonterminal_outcome(
                current_row,
                next_row,
            )
            next_decision_index = int(
                next_row["decision_index"]
            )
        else:
            outcome = build_terminal_outcome(
                current_row,
                terminal.iloc[0],
            )
            next_decision_index = None

        interval_duration = (
            outcome["outcome_interval_end_s"]
            - outcome["outcome_interval_start_s"]
        )

        if interval_duration <= 0:
            raise ValueError(
                f"Decision {current_row['decision_index']} has a "
                "non-positive outcome interval."
            )

        rows.append({
            "decision_index": int(
                current_row["decision_index"]
            ),
            "action_name": str(
                current_row["action_name"]
            ),
            "action_time_s": float(
                current_row["simulation_time_s"]
            ),
            "next_decision_index": next_decision_index,
            "outcome_interval_start_s":
                outcome["outcome_interval_start_s"],
            "outcome_interval_end_s":
                outcome["outcome_interval_end_s"],
            "outcome_interval_duration_s":
                interval_duration,
            "terminal_outcome":
                outcome["terminal_outcome"],
            "mean_ttr_s":
                outcome["mean_ttr_s"],
            "p95_ttr_s":
                outcome["p95_ttr_s"],
            "p99_ttr_s":
                outcome["p99_ttr_s"],
            "mean_queue_time_s":
                outcome["mean_queue_time_s"],
            "migrations":
                int(current_row["migrations"]),
            "closed":
                outcome["closed"],
        })

    outcome_df = pd.DataFrame(
        rows
    )

    validate_outcomes(
        outcome_df
    )

    outcome_df.to_csv(
        args.output_dir
        / "outcome_v1.csv",
        index=False,
    )

    outcome_matrix = outcome_df[
        OUTCOME_FEATURE_ORDER
    ].to_numpy(
        dtype=np.float32
    )

    np.save(
        args.output_dir
        / "outcome_v1.npy",
        outcome_matrix,
    )

    schema = {
        "name": "outcome_v1",
        "dimension": len(OUTCOME_FEATURE_ORDER),
        "feature_order": OUTCOME_FEATURE_ORDER,
        "temporal_semantics": (
            "Outcome row i summarizes the interval beginning immediately "
            "after action i is applied and ending at the next placement "
            "decision, or at simulation termination for the last action."
        ),
        "feature_semantics": {
            "mean_ttr_s":
                "Mean end-to-end request response time in the post-action interval.",
            "p95_ttr_s":
                "95th percentile end-to-end request response time.",
            "p99_ttr_s":
                "99th percentile end-to-end request response time.",
            "mean_queue_time_s":
                "Mean request queueing time in the post-action interval.",
            "migrations":
                "Number of pod migrations required to realize the action.",
            "closed":
                "Number of requests completed in the post-action interval.",
        },
        "metadata_not_in_outcome_vector": [
            "decision_index",
            "action_name",
            "action_time_s",
            "next_decision_index",
            "outcome_interval_start_s",
            "outcome_interval_end_s",
            "outcome_interval_duration_s",
            "terminal_outcome",
        ],
        "reward_policy": (
            "No scalar reward is computed at this stage. "
            "Reward should be derived later from raw outcomes so that "
            "objective definitions and weights can be changed without "
            "regenerating simulator trajectories."
        ),
    }

    with (
        args.output_dir
        / "outcome_v1_schema.json"
    ).open(
        "w",
        encoding="utf-8",
    ) as f:
        json.dump(
            schema,
            f,
            indent=2,
        )

    print(
        f"Outcome-v1 dimension: {len(OUTCOME_FEATURE_ORDER)}"
    )
    print(
        f"Aligned action outcomes: {len(outcome_df)}"
    )
    print()
    print(
        outcome_df.to_string(
            index=False
        )
    )
    print()
    print(
        "Saved:"
    )
    print(
        " ",
        args.output_dir
        / "outcome_v1.csv"
    )
    print(
        " ",
        args.output_dir
        / "outcome_v1.npy"
    )
    print(
        " ",
        args.output_dir
        / "outcome_v1_schema.json"
    )


if __name__ == "__main__":
    main()
