#!/usr/bin/env python3
"""
Build Return-to-Go v1 for Decision Transformer trajectories.

Canonical definition (gamma = 1 by default):

    RTG_t = sum_{k=t}^{T} r_k

The script computes RTG independently for each trajectory_id, in reverse
timestep order. A discounted variant is supported through --gamma, but the
recommended v1 configuration is gamma=1.0 (undiscounted episodic return), which
matches the standard Decision Transformer conditioning setup.

Example:
    python3 build_rtg_v1.py \
      --transition-reward results/reward_v1/transition_v1_with_reward.csv \
      --output-dir results/rtg_v1
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd


REWARD_COLUMN = "reward_v1"
RTG_COLUMN = "return_to_go_v1"


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--transition-reward",
        required=True,
        type=Path,
        help="transition_v1_with_reward.csv produced by build_reward_v1.py",
    )
    parser.add_argument(
        "--output-dir",
        default=Path("results/rtg_v1"),
        type=Path,
    )
    parser.add_argument(
        "--gamma",
        type=float,
        default=1.0,
        help=(
            "Return discount factor. Recommended v1 value: 1.0 "
            "(undiscounted episodic return)."
        ),
    )
    return parser.parse_args()


def discounted_return_to_go(rewards, gamma):
    rewards = np.asarray(rewards, dtype=np.float64)
    rtg = np.zeros_like(rewards, dtype=np.float64)

    running = 0.0
    for i in range(len(rewards) - 1, -1, -1):
        running = rewards[i] + gamma * running
        rtg[i] = running

    return rtg


def validate_trajectory(group, trajectory_id):
    group = group.sort_values("timestep").reset_index(drop=True)

    timesteps = group["timestep"].astype(int).to_numpy()

    if len(np.unique(timesteps)) != len(timesteps):
        raise ValueError(
            f"{trajectory_id}: duplicate timesteps."
        )

    expected = np.arange(len(group), dtype=int)

    if not np.array_equal(timesteps, expected):
        raise ValueError(
            f"{trajectory_id}: timesteps must be contiguous and start at 0; "
            f"found {timesteps.tolist()}."
        )

    terminals = group["terminal"].astype(bool).to_numpy()

    if terminals[:-1].any():
        raise ValueError(
            f"{trajectory_id}: a terminal transition appears before the "
            "last timestep."
        )

    if not terminals[-1]:
        raise ValueError(
            f"{trajectory_id}: final transition is not terminal."
        )

    rewards = group[REWARD_COLUMN].astype(float).to_numpy()

    if not np.isfinite(rewards).all():
        raise ValueError(
            f"{trajectory_id}: reward contains NaN or infinite values."
        )

    return group, rewards


def main():
    args = parse_args()

    if not (0.0 <= args.gamma <= 1.0):
        raise ValueError("--gamma must be in [0, 1].")

    args.output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    transitions = pd.read_csv(
        args.transition_reward
    )

    required = {
        "trajectory_id",
        "timestep",
        "decision_index",
        "action_name",
        "state_time_s",
        "terminal",
        REWARD_COLUMN,
    }

    missing = required - set(transitions.columns)

    if missing:
        raise ValueError(
            "transition_v1_with_reward.csv is missing columns: "
            f"{sorted(missing)}"
        )

    output_groups = []

    for trajectory_id, group in transitions.groupby(
        "trajectory_id",
        sort=False,
    ):
        group, rewards = validate_trajectory(
            group,
            trajectory_id,
        )

        rtg = discounted_return_to_go(
            rewards,
            args.gamma,
        )

        group = group.copy()
        group[RTG_COLUMN] = rtg
        group["trajectory_return_v1"] = rtg[0]
        group["remaining_steps_including_current"] = (
            len(group) - group["timestep"].astype(int)
        )

        output_groups.append(
            group
        )

    with_rtg = pd.concat(
        output_groups,
        ignore_index=True,
    )

    # Human-readable compact table.
    compact = with_rtg[
        [
            "trajectory_id",
            "timestep",
            "decision_index",
            "action_name",
            "state_time_s",
            "terminal",
            REWARD_COLUMN,
            RTG_COLUMN,
            "trajectory_return_v1",
            "remaining_steps_including_current",
        ]
    ].copy()

    compact.to_csv(
        args.output_dir / "rtg_v1.csv",
        index=False,
    )

    # Complete canonical transition table with reward + RTG.
    with_rtg.to_csv(
        args.output_dir / "transition_v1_with_reward_rtg.csv",
        index=False,
    )

    # Machine-facing arrays grouped by trajectory.
    payload = {}

    for trajectory_id, group in with_rtg.groupby(
        "trajectory_id",
        sort=False,
    ):
        group = group.sort_values("timestep")

        safe_id = str(trajectory_id).replace("/", "_")

        payload[f"{safe_id}__rewards"] = group[
            REWARD_COLUMN
        ].to_numpy(dtype=np.float32)

        payload[f"{safe_id}__returns_to_go"] = group[
            RTG_COLUMN
        ].to_numpy(dtype=np.float32)

        payload[f"{safe_id}__timesteps"] = group[
            "timestep"
        ].to_numpy(dtype=np.int32)

        payload[f"{safe_id}__terminals"] = group[
            "terminal"
        ].to_numpy(dtype=bool)

    np.savez_compressed(
        args.output_dir / "rtg_v1.npz",
        **payload,
    )

    schema = {
        "name": "return_to_go_v1",
        "definition": (
            "RTG_t = r_t + gamma*r_{t+1} + gamma^2*r_{t+2} + ... "
            "within the same trajectory"
        ),
        "gamma": args.gamma,
        "recommended_v1_gamma": 1.0,
        "reward_source": REWARD_COLUMN,
        "reward_definition": "reward_v1 = - outcome_mean_ttr_s",
        "optimization_direction": (
            "Higher RTG is better; with negative-latency rewards, "
            "better returns are closer to zero."
        ),
        "normalization": (
            "None at this stage. Any reward/RTG scaling or normalization "
            "for model training should be fitted using training trajectories only."
        ),
        "trajectory_requirements": [
            "timesteps start at 0",
            "timesteps are contiguous",
            "only the final transition is terminal",
            "RTG never crosses trajectory boundaries",
        ],
    }

    with (
        args.output_dir / "rtg_v1_schema.json"
    ).open(
        "w",
        encoding="utf-8",
    ) as f:
        json.dump(
            schema,
            f,
            indent=2,
        )

    print("RTG-v1 validation: OK")
    print(f"gamma = {args.gamma}")
    print(
        f"trajectories = {with_rtg['trajectory_id'].nunique()}"
    )
    print(
        f"transitions = {len(with_rtg)}"
    )
    print()
    print(
        compact.to_string(
            index=False
        )
    )
    print()
    print("Saved:")
    print(" ", args.output_dir / "rtg_v1.csv")
    print(" ", args.output_dir / "rtg_v1.npz")
    print(" ", args.output_dir / "transition_v1_with_reward_rtg.csv")
    print(" ", args.output_dir / "rtg_v1_schema.json")


if __name__ == "__main__":
    main()
