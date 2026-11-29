#!/usr/bin/env python3
"""
Build the Decision Transformer State-v1 table from KubeTwin placement logs.

State-v1 contains 28 features:

For each service S0/S1/S3/S4 (4 x 4 = 16):
  - current_rps_mean
  - rps_imbalance = (current_rps_max - current_rps_min) / current_rps_mean
  - utilization_mean
  - queue_length_total

Current placement (4 x 2 = 8):
  - edge_fraction
  - fog_fraction
  Cloud is implicit because replica totals are fixed.

Previous decision interval performance (4):
  - mean_ttr_s
  - p95_ttr_s
  - p99_ttr_s
  - mean_queue_time_s

Only information available before the action at the decision point is used.

Example:
    python3 build_state_v1.py \
      --decisions results/placement_controller_v1/placement_decisions.csv \
      --output-dir results/state_v1
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd


SERVICE_ORDER = ["S0", "S1", "S3", "S4"]

SERVICE_KEYS = {
    "S0": "alibaba_S0",
    "S1": "alibaba_S1",
    "S3": "alibaba_S3",
    "S4": "alibaba_S4",
}

FIXED_REPLICAS = {
    "S0": 3,
    "S1": 4,
    "S3": 8,
    "S4": 6,
}


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--decisions",
        required=True,
        type=Path,
        help="placement_decisions.csv produced by the runtime placement controller",
    )
    parser.add_argument(
        "--output-dir",
        default=Path("results/state_v1"),
        type=Path,
    )
    return parser.parse_args()


def safe_ratio(numerator, denominator, eps=1e-12):
    denominator = float(denominator)
    if abs(denominator) <= eps:
        return 0.0
    return float(numerator) / denominator


def build_feature_order():
    features = []

    for alias in SERVICE_ORDER:
        prefix = alias.lower()
        features.extend([
            f"{prefix}_rps_mean",
            f"{prefix}_rps_imbalance",
            f"{prefix}_utilization_mean",
            f"{prefix}_queue_total",
        ])

    for alias in SERVICE_ORDER:
        prefix = alias.lower()
        features.extend([
            f"{prefix}_edge_fraction",
            f"{prefix}_fog_fraction",
        ])

    features.extend([
        "previous_mean_ttr_s",
        "previous_p95_ttr_s",
        "previous_p99_ttr_s",
        "previous_mean_queue_time_s",
    ])

    return features


FEATURE_ORDER = build_feature_order()


def build_state_row(row):
    state = json.loads(row["state_json"])
    allocation = json.loads(row["allocation_before_json"])

    result = {
        # Metadata: useful for inspection, but not part of the 28-D state vector.
        "decision_index": int(row["decision_index"]),
        "action_name": str(row["action_name"]),
        "simulation_time_s": float(row["simulation_time_s"]),
        "previous_interval_start_s": float(row["previous_interval_start_s"]),
        "previous_interval_end_s": float(row["previous_interval_end_s"]),
    }

    # -----------------------------------------------------------------
    # 1. Per-service dynamic state: 16 features.
    # -----------------------------------------------------------------
    for alias in SERVICE_ORDER:
        service_key = SERVICE_KEYS[alias]
        service_state = state[service_key]
        prefix = alias.lower()

        mean_rps = float(service_state["current_rps_mean"])
        min_rps = float(service_state["current_rps_min"])
        max_rps = float(service_state["current_rps_max"])

        result[f"{prefix}_rps_mean"] = mean_rps
        result[f"{prefix}_rps_imbalance"] = safe_ratio(
            max_rps - min_rps,
            mean_rps,
        )
        result[f"{prefix}_utilization_mean"] = float(
            service_state["utilization_mean"]
        )
        result[f"{prefix}_queue_total"] = float(
            service_state["queue_length_total"]
        )

    # -----------------------------------------------------------------
    # 2. Current placement: 8 features.
    #
    # Cloud is omitted because:
    # cloud_fraction = 1 - edge_fraction - fog_fraction
    # -----------------------------------------------------------------
    for alias in SERVICE_ORDER:
        service_key = SERVICE_KEYS[alias]
        counts = allocation[service_key]
        replicas = FIXED_REPLICAS[alias]
        prefix = alias.lower()

        observed_total = sum(int(value) for value in counts.values())

        if observed_total != replicas:
            raise ValueError(
                f"{service_key}: allocation has {observed_total} replicas, "
                f"expected {replicas}."
            )

        result[f"{prefix}_edge_fraction"] = (
            float(counts.get("edge", 0)) / replicas
        )
        result[f"{prefix}_fog_fraction"] = (
            float(counts.get("fog", 0)) / replicas
        )

    # -----------------------------------------------------------------
    # 3. Performance of the interval completed immediately before the
    #    decision: 4 features.
    # -----------------------------------------------------------------
    result["previous_mean_ttr_s"] = float(
        row["previous_interval_mean_ttr_s"]
    )
    result["previous_p95_ttr_s"] = float(
        row["previous_interval_p95_ttr_s"]
    )
    result["previous_p99_ttr_s"] = float(
        row["previous_interval_p99_ttr_s"]
    )
    result["previous_mean_queue_time_s"] = float(
        row["previous_interval_mean_queue_time_s"]
    )

    return result


def validate_state_table(state_df):
    if len(FEATURE_ORDER) != 28:
        raise RuntimeError(
            f"State-v1 schema should contain 28 features, found {len(FEATURE_ORDER)}."
        )

    missing = [
        column
        for column in FEATURE_ORDER
        if column not in state_df.columns
    ]
    if missing:
        raise RuntimeError(
            f"Missing State-v1 features: {missing}"
        )

    state_values = state_df[FEATURE_ORDER].to_numpy(dtype=float)

    if not np.isfinite(state_values).all():
        raise RuntimeError(
            "State-v1 contains NaN or infinite values."
        )

    # Placement fractions must be valid.
    for alias in SERVICE_ORDER:
        prefix = alias.lower()
        edge = state_df[f"{prefix}_edge_fraction"]
        fog = state_df[f"{prefix}_fog_fraction"]
        cloud = 1.0 - edge - fog

        if (
            (edge < -1e-12).any()
            or (fog < -1e-12).any()
            or (cloud < -1e-12).any()
            or (edge > 1.0 + 1e-12).any()
            or (fog > 1.0 + 1e-12).any()
            or (cloud > 1.0 + 1e-12).any()
        ):
            raise RuntimeError(
                f"Invalid placement fractions for {alias}."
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
        "decision_index"
    ).reset_index(drop=True)

    required_columns = {
        "decision_index",
        "action_name",
        "simulation_time_s",
        "previous_interval_start_s",
        "previous_interval_end_s",
        "previous_interval_mean_ttr_s",
        "previous_interval_p95_ttr_s",
        "previous_interval_p99_ttr_s",
        "previous_interval_mean_queue_time_s",
        "state_json",
        "allocation_before_json",
    }

    missing = required_columns - set(decisions.columns)
    if missing:
        raise ValueError(
            f"placement_decisions.csv is missing columns: {sorted(missing)}"
        )

    rows = [
        build_state_row(row)
        for _, row in decisions.iterrows()
    ]

    state_df = pd.DataFrame(rows)

    validate_state_table(
        state_df
    )

    # Human-readable table: metadata + the full 28-D state.
    metadata_columns = [
        "decision_index",
        "action_name",
        "simulation_time_s",
        "previous_interval_start_s",
        "previous_interval_end_s",
    ]

    state_table = state_df[
        metadata_columns
        + FEATURE_ORDER
    ]

    state_table.to_csv(
        args.output_dir
        / "state_v1.csv",
        index=False,
    )

    # Pure numerical matrix in fixed feature order.
    state_matrix = state_df[
        FEATURE_ORDER
    ].to_numpy(dtype=np.float32)

    np.save(
        args.output_dir
        / "state_v1.npy",
        state_matrix,
    )

    schema = {
        "name": "state_v1",
        "dimension": len(FEATURE_ORDER),
        "feature_order": FEATURE_ORDER,
        "service_order": SERVICE_ORDER,
        "fixed_replicas": FIXED_REPLICAS,
        "semantics": {
            "rps_imbalance":
                "(current_rps_max-current_rps_min)/current_rps_mean",
            "placement":
                "edge and fog replica fractions; cloud is implicit",
            "performance":
                "outcome of the interval completed before the current action",
            "future_information":
                "none",
        },
        "normalization":
            "No dataset-level normalization is applied here. "
            "State normalization should be fitted later using training trajectories only.",
    }

    with (
        args.output_dir
        / "state_v1_schema.json"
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
        f"State-v1 dimension: {len(FEATURE_ORDER)}"
    )
    print(
        f"Decision states: {len(state_table)}"
    )
    print()
    print(
        state_table.to_string(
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
        / "state_v1.csv"
    )
    print(
        " ",
        args.output_dir
        / "state_v1.npy"
    )
    print(
        " ",
        args.output_dir
        / "state_v1_schema.json"
    )


if __name__ == "__main__":
    main()
