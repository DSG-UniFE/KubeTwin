#!/usr/bin/env python3
"""
Join State-v1, Action-v1 and Outcome-v1 into the canonical offline transition
table:

    (s_t, a_t, o_{t+1})

The script performs explicit causal/alignment checks:

1. decision_index and action_name agree across the three inputs;
2. state time == action time == outcome action time;
3. outcome interval starts exactly when the action is applied;
4. for non-terminal transitions, the outcome interval ends at the next state;
5. the current action's target placement becomes the next state's placement;
6. the current outcome's performance becomes the "previous performance"
   portion of the next state.

No reward or return-to-go is introduced here.

Example:
    python3 build_transition_v1.py \
      --state results/state_v1/state_v1.csv \
      --action results/action_v1/action_v1.csv \
      --outcome results/outcome_v1/outcome_v1.csv \
      --trajectory-id smoke_0001 \
      --output-dir results/transition_v1
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd


STATE_FEATURE_ORDER = [
    "s0_rps_mean",
    "s0_rps_imbalance",
    "s0_utilization_mean",
    "s0_queue_total",
    "s1_rps_mean",
    "s1_rps_imbalance",
    "s1_utilization_mean",
    "s1_queue_total",
    "s3_rps_mean",
    "s3_rps_imbalance",
    "s3_utilization_mean",
    "s3_queue_total",
    "s4_rps_mean",
    "s4_rps_imbalance",
    "s4_utilization_mean",
    "s4_queue_total",
    "s0_edge_fraction",
    "s0_fog_fraction",
    "s1_edge_fraction",
    "s1_fog_fraction",
    "s3_edge_fraction",
    "s3_fog_fraction",
    "s4_edge_fraction",
    "s4_fog_fraction",
    "previous_mean_ttr_s",
    "previous_p95_ttr_s",
    "previous_p99_ttr_s",
    "previous_mean_queue_time_s",
]

ACTION_FEATURE_ORDER = [
    "s0_edge",
    "s0_fog",
    "s1_edge",
    "s1_fog",
    "s3_edge",
    "s3_fog",
    "s4_edge",
    "s4_fog",
]

OUTCOME_FEATURE_ORDER = [
    "mean_ttr_s",
    "p95_ttr_s",
    "p99_ttr_s",
    "mean_queue_time_s",
    "migrations",
    "closed",
]

FIXED_REPLICAS = {
    "s0": 3,
    "s1": 4,
    "s3": 8,
    "s4": 6,
}

TIME_TOLERANCE_S = 1e-6
VALUE_TOLERANCE = 1e-9


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--action", required=True, type=Path)
    parser.add_argument("--outcome", required=True, type=Path)
    parser.add_argument(
        "--trajectory-id",
        required=True,
        help="Stable identifier for this simulator trajectory/run.",
    )
    parser.add_argument(
        "--output-dir",
        default=Path("results/transition_v1"),
        type=Path,
    )
    return parser.parse_args()


def require_columns(df, columns, name):
    missing = set(columns) - set(df.columns)
    if missing:
        raise ValueError(
            f"{name} is missing columns: {sorted(missing)}"
        )


def close_enough(a, b, tol=VALUE_TOLERANCE):
    return abs(float(a) - float(b)) <= tol


def validate_alignment(state_df, action_df, outcome_df):
    if not (
        len(state_df) == len(action_df) == len(outcome_df)
    ):
        raise ValueError(
            "State, action and outcome tables must contain the same "
            f"number of rows; found {len(state_df)}, {len(action_df)}, "
            f"{len(outcome_df)}."
        )

    if state_df.empty:
        raise ValueError("No transitions found.")

    expected_ids = state_df["decision_index"].tolist()

    if action_df["decision_index"].tolist() != expected_ids:
        raise ValueError(
            "Action decision_index sequence does not match State-v1."
        )

    if outcome_df["decision_index"].tolist() != expected_ids:
        raise ValueError(
            "Outcome decision_index sequence does not match State-v1."
        )

    if action_df["action_name"].tolist() != state_df["action_name"].tolist():
        raise ValueError(
            "action_name mismatch between State-v1 and Action-v1."
        )

    if outcome_df["action_name"].tolist() != state_df["action_name"].tolist():
        raise ValueError(
            "action_name mismatch between State-v1 and Outcome-v1."
        )

    # Exact decision-time causality.
    for i in range(len(state_df)):
        state_time = float(state_df.loc[i, "simulation_time_s"])
        action_time = float(action_df.loc[i, "simulation_time_s"])
        outcome_action_time = float(outcome_df.loc[i, "action_time_s"])
        outcome_start = float(
            outcome_df.loc[i, "outcome_interval_start_s"]
        )

        if not close_enough(
            state_time, action_time, TIME_TOLERANCE_S
        ):
            raise ValueError(
                f"Row {i}: state time {state_time} != action time "
                f"{action_time}."
            )

        if not close_enough(
            state_time, outcome_action_time, TIME_TOLERANCE_S
        ):
            raise ValueError(
                f"Row {i}: state/action time {state_time} != "
                f"outcome action time {outcome_action_time}."
            )

        if not close_enough(
            state_time, outcome_start, TIME_TOLERANCE_S
        ):
            raise ValueError(
                f"Row {i}: post-action outcome interval starts at "
                f"{outcome_start}, expected {state_time}."
            )

    # Sequential consistency for every non-terminal transition.
    for i in range(len(state_df) - 1):
        if bool(outcome_df.loc[i, "terminal_outcome"]):
            raise ValueError(
                f"Row {i}: transition is marked terminal but another "
                "decision state follows."
            )

        outcome_end = float(
            outcome_df.loc[i, "outcome_interval_end_s"]
        )
        next_state_time = float(
            state_df.loc[i + 1, "simulation_time_s"]
        )

        if not close_enough(
            outcome_end, next_state_time, TIME_TOLERANCE_S
        ):
            raise ValueError(
                f"Row {i}: outcome ends at {outcome_end}, but next "
                f"state is at {next_state_time}."
            )

        # Action a_t must become the placement represented in s_{t+1}.
        for service, replicas in FIXED_REPLICAS.items():
            expected_edge = (
                float(action_df.loc[i, f"{service}_edge"])
                / replicas
            )
            expected_fog = (
                float(action_df.loc[i, f"{service}_fog"])
                / replicas
            )

            actual_edge = float(
                state_df.loc[i + 1, f"{service}_edge_fraction"]
            )
            actual_fog = float(
                state_df.loc[i + 1, f"{service}_fog_fraction"]
            )

            if not close_enough(expected_edge, actual_edge):
                raise ValueError(
                    f"Row {i}: {service} Edge action does not match "
                    "next-state placement."
                )

            if not close_enough(expected_fog, actual_fog):
                raise ValueError(
                    f"Row {i}: {service} Fog action does not match "
                    "next-state placement."
                )

        # Outcome o_{t+1} must become the previous-performance block
        # observed in the next state.
        performance_pairs = [
            ("mean_ttr_s", "previous_mean_ttr_s"),
            ("p95_ttr_s", "previous_p95_ttr_s"),
            ("p99_ttr_s", "previous_p99_ttr_s"),
            ("mean_queue_time_s", "previous_mean_queue_time_s"),
        ]

        for outcome_col, next_state_col in performance_pairs:
            if not close_enough(
                outcome_df.loc[i, outcome_col],
                state_df.loc[i + 1, next_state_col],
            ):
                raise ValueError(
                    f"Row {i}: outcome {outcome_col} does not match "
                    f"next-state {next_state_col}."
                )

    if not bool(outcome_df.loc[len(outcome_df) - 1, "terminal_outcome"]):
        raise ValueError(
            "The final transition must be closed by a terminal outcome "
            "for this trajectory."
        )


def main():
    args = parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)

    state_df = pd.read_csv(args.state).sort_values(
        "decision_index"
    ).reset_index(drop=True)

    action_df = pd.read_csv(args.action).sort_values(
        "decision_index"
    ).reset_index(drop=True)

    outcome_df = pd.read_csv(args.outcome).sort_values(
        "decision_index"
    ).reset_index(drop=True)

    require_columns(
        state_df,
        [
            "decision_index",
            "action_name",
            "simulation_time_s",
            *STATE_FEATURE_ORDER,
        ],
        "State-v1",
    )
    require_columns(
        action_df,
        [
            "decision_index",
            "action_name",
            "simulation_time_s",
            *ACTION_FEATURE_ORDER,
        ],
        "Action-v1",
    )
    require_columns(
        outcome_df,
        [
            "decision_index",
            "action_name",
            "action_time_s",
            "outcome_interval_start_s",
            "outcome_interval_end_s",
            "outcome_interval_duration_s",
            "terminal_outcome",
            *OUTCOME_FEATURE_ORDER,
        ],
        "Outcome-v1",
    )

    validate_alignment(
        state_df,
        action_df,
        outcome_df,
    )

    states = state_df[
        STATE_FEATURE_ORDER
    ].to_numpy(dtype=np.float32)

    actions = action_df[
        ACTION_FEATURE_ORDER
    ].to_numpy(dtype=np.int16)

    outcomes = outcome_df[
        OUTCOME_FEATURE_ORDER
    ].to_numpy(dtype=np.float32)

    # Canonical human-readable transition table. Prefixes make the
    # three semantic blocks explicit and collision-free.
    transition = pd.DataFrame({
        "trajectory_id": [args.trajectory_id] * len(state_df),
        "timestep": np.arange(len(state_df), dtype=int),
        "decision_index": state_df["decision_index"].astype(int),
        "action_name": state_df["action_name"].astype(str),
        "state_time_s": state_df["simulation_time_s"].astype(float),
        "outcome_interval_start_s":
            outcome_df["outcome_interval_start_s"].astype(float),
        "outcome_interval_end_s":
            outcome_df["outcome_interval_end_s"].astype(float),
        "outcome_interval_duration_s":
            outcome_df["outcome_interval_duration_s"].astype(float),
        "terminal": outcome_df["terminal_outcome"].astype(bool),
    })

    for column in STATE_FEATURE_ORDER:
        transition[f"state_{column}"] = state_df[column]

    for column in ACTION_FEATURE_ORDER:
        transition[f"action_{column}"] = action_df[column]

    for column in OUTCOME_FEATURE_ORDER:
        transition[f"outcome_{column}"] = outcome_df[column]

    transition.to_csv(
        args.output_dir / "transition_v1.csv",
        index=False,
    )

    # Machine-facing bundle without duplicating state/action/outcome data
    # into one flat numerical matrix.
    np.savez_compressed(
        args.output_dir / "transition_v1.npz",
        states=states,
        actions=actions,
        outcomes=outcomes,
        timesteps=np.arange(len(state_df), dtype=np.int32),
        decision_indices=state_df["decision_index"].to_numpy(
            dtype=np.int32
        ),
        state_times_s=state_df["simulation_time_s"].to_numpy(
            dtype=np.float32
        ),
        outcome_interval_start_s=outcome_df[
            "outcome_interval_start_s"
        ].to_numpy(dtype=np.float32),
        outcome_interval_end_s=outcome_df[
            "outcome_interval_end_s"
        ].to_numpy(dtype=np.float32),
        terminals=outcome_df["terminal_outcome"].to_numpy(dtype=bool),
    )

    schema = {
        "name": "transition_v1",
        "trajectory_id": args.trajectory_id,
        "num_transitions": len(transition),
        "state": {
            "dimension": len(STATE_FEATURE_ORDER),
            "feature_order": STATE_FEATURE_ORDER,
        },
        "action": {
            "dimension": len(ACTION_FEATURE_ORDER),
            "feature_order": ACTION_FEATURE_ORDER,
            "semantics": "8-D integer target placement; Cloud is implicit.",
        },
        "outcome": {
            "dimension": len(OUTCOME_FEATURE_ORDER),
            "feature_order": OUTCOME_FEATURE_ORDER,
            "semantics": "Raw metrics measured after the action.",
        },
        "causal_layout": (
            "Each row stores state s_t observed before action a_t, "
            "action a_t applied at state_time_s, and raw outcome o_{t+1} "
            "measured over the immediately following interval."
        ),
        "reward": None,
        "return_to_go": None,
        "validation_checks": [
            "decision_index alignment",
            "action_name alignment",
            "state/action/outcome time alignment",
            "post-action interval continuity",
            "action-to-next-state placement continuity",
            "outcome-to-next-state performance continuity",
            "terminal trajectory closure",
        ],
    }

    with (
        args.output_dir / "transition_v1_schema.json"
    ).open("w", encoding="utf-8") as f:
        json.dump(schema, f, indent=2)

    print("Transition-v1 validation: OK")
    print(f"Trajectory: {args.trajectory_id}")
    print(f"Transitions: {len(transition)}")
    print(f"State shape:   {states.shape}")
    print(f"Action shape:  {actions.shape}")
    print(f"Outcome shape: {outcomes.shape}")
    print()
    print(
        transition[
            [
                "trajectory_id",
                "timestep",
                "decision_index",
                "action_name",
                "state_time_s",
                "outcome_interval_start_s",
                "outcome_interval_end_s",
                "terminal",
                "outcome_mean_ttr_s",
                "outcome_p95_ttr_s",
                "outcome_p99_ttr_s",
                "outcome_migrations",
                "outcome_closed",
            ]
        ].to_string(index=False)
    )
    print()
    print("Saved:")
    print(" ", args.output_dir / "transition_v1.csv")
    print(" ", args.output_dir / "transition_v1.npz")
    print(" ", args.output_dir / "transition_v1_schema.json")


if __name__ == "__main__":
    main()
