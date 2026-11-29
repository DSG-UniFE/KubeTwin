#!/usr/bin/env python3
"""
Build Action-v1 for the fixed-replica placement problem.

Semantic action
---------------
The action is the desired placement of the existing replicas across Edge/Fog/Cloud.
Replica totals are fixed:

    S0 = 3
    S1 = 4
    S3 = 8
    S4 = 6

Because Cloud is implicit,

    n_cloud = N - n_edge - n_fog

the compact action vector has 8 integer dimensions:

    [
      s0_edge, s0_fog,
      s1_edge, s1_fog,
      s3_edge, s3_fog,
      s4_edge, s4_fog
    ]

The script also derives a factorized categorical encoding with one placement ID
per service. This encoding automatically satisfies the per-service replica-sum
constraint and can later be useful for a multi-head / autoregressive Decision
Transformer.

Example:
    python3 build_action_v1.py \
      --decisions results/placement_controller_v1/placement_decisions.csv \
      --output-dir results/action_v1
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

CLUSTERS = ["edge", "fog", "cloud"]

# Current placement-v1 resource model.
POD_CPU_MCPU = 100
POD_MEMORY_MB = 100

CLUSTER_CAPACITY = {
    "edge":  {"cpu_mcpu": 4000, "memory_mb": 4096},
    "fog":   {"cpu_mcpu": 4000, "memory_mb": 4096},
    "cloud": {"cpu_mcpu": 4000, "memory_mb": 4096},
}


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--decisions",
        required=True,
        type=Path,
        help="placement_decisions.csv produced by the placement controller",
    )
    parser.add_argument(
        "--output-dir",
        default=Path("results/action_v1"),
        type=Path,
    )
    parser.add_argument(
        "--export-global-catalog",
        action="store_true",
        help=(
            "Also export every global action combination. "
            "There are 189,000 combinations in the current problem."
        ),
    )
    return parser.parse_args()


def enumerate_service_placements(n_replicas):
    """
    Deterministic catalog of all non-negative integer triples
    (edge, fog, cloud) that sum to n_replicas.
    """
    placements = []

    for edge in range(n_replicas + 1):
        for fog in range(n_replicas - edge + 1):
            cloud = n_replicas - edge - fog
            placements.append(
                (edge, fog, cloud)
            )

    return placements


SERVICE_CATALOGS = {
    alias: enumerate_service_placements(
        FIXED_REPLICAS[alias]
    )
    for alias in SERVICE_ORDER
}

SERVICE_LOOKUP = {
    alias: {
        placement: placement_id
        for placement_id, placement
        in enumerate(SERVICE_CATALOGS[alias])
    }
    for alias in SERVICE_ORDER
}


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

ACTION_ID_ORDER = [
    "s0_placement_id",
    "s1_placement_id",
    "s3_placement_id",
    "s4_placement_id",
]


def action_space_size():
    result = 1
    for alias in SERVICE_ORDER:
        result *= len(
            SERVICE_CATALOGS[alias]
        )
    return result


def normalize_target(target):
    normalized = {}

    for alias in SERVICE_ORDER:
        service_key = SERVICE_KEYS[alias]

        if service_key not in target:
            raise ValueError(
                f"Target action is missing {service_key}."
            )

        counts = {
            cluster:
                int(
                    target[service_key]
                    .get(cluster, 0)
                )
            for cluster in CLUSTERS
        }

        if any(
            value < 0
            for value in counts.values()
        ):
            raise ValueError(
                f"{service_key}: negative replica count."
            )

        if sum(counts.values()) != FIXED_REPLICAS[alias]:
            raise ValueError(
                f"{service_key}: target has "
                f"{sum(counts.values())} replicas, "
                f"expected {FIXED_REPLICAS[alias]}."
            )

        normalized[alias] = counts

    return normalized


def resource_feasible(normalized_target):
    totals = {
        cluster: 0
        for cluster in CLUSTERS
    }

    for alias in SERVICE_ORDER:
        for cluster in CLUSTERS:
            totals[cluster] += (
                normalized_target[alias][cluster]
            )

    for cluster in CLUSTERS:
        cpu = (
            totals[cluster]
            * POD_CPU_MCPU
        )
        memory = (
            totals[cluster]
            * POD_MEMORY_MB
        )

        capacity = CLUSTER_CAPACITY[
            cluster
        ]

        if (
            cpu
            > capacity["cpu_mcpu"]
            or memory
            > capacity["memory_mb"]
        ):
            return False

    return True


def build_action_row(row):
    target_raw = json.loads(
        row["target_allocation_json"]
    )

    target = normalize_target(
        target_raw
    )

    result = {
        # Metadata: not part of the action vector.
        "decision_index":
            int(
                row["decision_index"]
            ),
        "action_name":
            str(
                row["action_name"]
            ),
        "simulation_time_s":
            float(
                row["simulation_time_s"]
            ),
    }

    for alias in SERVICE_ORDER:
        prefix = alias.lower()
        counts = target[alias]

        result[
            f"{prefix}_edge"
        ] = counts["edge"]

        result[
            f"{prefix}_fog"
        ] = counts["fog"]

        # Keep Cloud in the human-readable CSV as a validation/debug field,
        # even though it is excluded from the 8-D model-facing vector.
        result[
            f"{prefix}_cloud"
        ] = counts["cloud"]

        placement = (
            counts["edge"],
            counts["fog"],
            counts["cloud"],
        )

        result[
            f"{prefix}_placement_id"
        ] = SERVICE_LOOKUP[
            alias
        ][placement]

    result[
        "resource_feasible"
    ] = resource_feasible(
        target
    )

    return result


def decode_action_vector(vector):
    if len(vector) != 8:
        raise ValueError(
            "Action-v1 vector must have 8 entries."
        )

    decoded = {}
    cursor = 0

    for alias in SERVICE_ORDER:
        edge = int(vector[cursor])
        fog = int(vector[cursor + 1])
        cursor += 2

        cloud = (
            FIXED_REPLICAS[alias]
            - edge
            - fog
        )

        if (
            edge < 0
            or fog < 0
            or cloud < 0
        ):
            raise ValueError(
                f"Invalid action entries for {alias}: "
                f"edge={edge}, fog={fog}, cloud={cloud}"
            )

        decoded[alias] = {
            "edge": edge,
            "fog": fog,
            "cloud": cloud,
        }

    return decoded


def validate_roundtrip(action_df):
    matrix = action_df[
        ACTION_FEATURE_ORDER
    ].to_numpy(dtype=int)

    for idx, vector in enumerate(matrix):
        decoded = decode_action_vector(
            vector
        )

        for alias in SERVICE_ORDER:
            prefix = alias.lower()

            expected = {
                "edge":
                    int(
                        action_df.loc[
                            idx,
                            f"{prefix}_edge"
                        ]
                    ),
                "fog":
                    int(
                        action_df.loc[
                            idx,
                            f"{prefix}_fog"
                        ]
                    ),
                "cloud":
                    int(
                        action_df.loc[
                            idx,
                            f"{prefix}_cloud"
                        ]
                    ),
            }

            if decoded[alias] != expected:
                raise RuntimeError(
                    f"Action roundtrip failed at "
                    f"row {idx}, service {alias}."
                )


def export_service_catalogs(output_dir):
    for alias in SERVICE_ORDER:
        rows = []

        for placement_id, (
            edge,
            fog,
            cloud,
        ) in enumerate(
            SERVICE_CATALOGS[alias]
        ):
            rows.append({
                "placement_id":
                    placement_id,
                "edge":
                    edge,
                "fog":
                    fog,
                "cloud":
                    cloud,
            })

        pd.DataFrame(
            rows
        ).to_csv(
            output_dir
            / f"{alias.lower()}_placement_catalog.csv",
            index=False,
        )


def export_global_catalog(output_dir):
    rows = []

    global_id = 0

    for s0_id, s0 in enumerate(
        SERVICE_CATALOGS["S0"]
    ):
        for s1_id, s1 in enumerate(
            SERVICE_CATALOGS["S1"]
        ):
            for s3_id, s3 in enumerate(
                SERVICE_CATALOGS["S3"]
            ):
                for s4_id, s4 in enumerate(
                    SERVICE_CATALOGS["S4"]
                ):
                    normalized = {
                        "S0": dict(
                            zip(
                                CLUSTERS,
                                s0,
                            )
                        ),
                        "S1": dict(
                            zip(
                                CLUSTERS,
                                s1,
                            )
                        ),
                        "S3": dict(
                            zip(
                                CLUSTERS,
                                s3,
                            )
                        ),
                        "S4": dict(
                            zip(
                                CLUSTERS,
                                s4,
                            )
                        ),
                    }

                    rows.append({
                        "global_action_id":
                            global_id,
                        "s0_placement_id":
                            s0_id,
                        "s1_placement_id":
                            s1_id,
                        "s3_placement_id":
                            s3_id,
                        "s4_placement_id":
                            s4_id,
                        "resource_feasible":
                            resource_feasible(
                                normalized
                            ),
                    })

                    global_id += 1

    pd.DataFrame(
        rows
    ).to_csv(
        output_dir
        / "global_action_catalog.csv",
        index=False,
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

    required = {
        "decision_index",
        "action_name",
        "simulation_time_s",
        "target_allocation_json",
    }

    missing = (
        required
        - set(
            decisions.columns
        )
    )

    if missing:
        raise ValueError(
            "placement_decisions.csv is "
            f"missing columns: {sorted(missing)}"
        )

    action_rows = [
        build_action_row(row)
        for _, row in decisions.iterrows()
    ]

    action_df = pd.DataFrame(
        action_rows
    )

    validate_roundtrip(
        action_df
    )

    if not action_df[
        "resource_feasible"
    ].all():
        raise RuntimeError(
            "At least one recorded action is "
            "resource-infeasible."
        )

    # Human-readable table.
    action_df.to_csv(
        args.output_dir
        / "action_v1.csv",
        index=False,
    )

    # Model-facing semantic vector:
    # 8 integer placement counts.
    action_matrix = action_df[
        ACTION_FEATURE_ORDER
    ].to_numpy(
        dtype=np.int16
    )

    np.save(
        args.output_dir
        / "action_v1.npy",
        action_matrix,
    )

    # Optional factorized categorical representation:
    # one placement ID per service.
    action_ids = action_df[
        ACTION_ID_ORDER
    ].to_numpy(
        dtype=np.int16
    )

    np.save(
        args.output_dir
        / "action_v1_factorized_ids.npy",
        action_ids,
    )

    export_service_catalogs(
        args.output_dir
    )

    if args.export_global_catalog:
        export_global_catalog(
            args.output_dir
        )

    per_service_sizes = {
        alias:
            len(
                SERVICE_CATALOGS[
                    alias
                ]
            )
        for alias in SERVICE_ORDER
    }

    total_space = (
        action_space_size()
    )

    schema = {
        "name":
            "action_v1",
        "semantic_dimension":
            8,
        "semantic_feature_order":
            ACTION_FEATURE_ORDER,
        "factorized_categorical_order":
            ACTION_ID_ORDER,
        "factorized_category_sizes":
            per_service_sizes,
        "global_action_space_size":
            total_space,
        "fixed_replicas":
            FIXED_REPLICAS,
        "clusters":
            CLUSTERS,
        "cloud_semantics":
            (
                "cloud count is implicit: "
                "N - edge - fog"
            ),
        "resource_model": {
            "pod_cpu_mcpu":
                POD_CPU_MCPU,
            "pod_memory_mb":
                POD_MEMORY_MB,
            "cluster_capacity":
                CLUSTER_CAPACITY,
        },
        "recommended_model_encoding": (
            "Keep the 8-D integer target-placement "
            "vector as the canonical dataset action. "
            "For the DT output layer, consider four "
            "factorized categorical placement IDs "
            "(10,15,45,28 categories) rather than "
            "one 189000-way categorical head."
        ),
    }

    with (
        args.output_dir
        / "action_v1_schema.json"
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
        "Per-service placement counts:"
    )
    for alias in SERVICE_ORDER:
        print(
            f"  {alias}: "
            f"{per_service_sizes[alias]}"
        )

    print()
    print(
        "Global action-space size:",
        f"{total_space:,}",
    )

    print()
    print(
        "Action-v1 semantic dimension:",
        len(
            ACTION_FEATURE_ORDER
        ),
    )

    print()
    print(
        action_df.to_string(
            index=False
        )
    )

    print()
    print(
        "Saved outputs to:",
        args.output_dir,
    )


if __name__ == "__main__":
    main()
