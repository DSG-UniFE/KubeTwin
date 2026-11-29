#!/usr/bin/env python3
"""
Resumable block-by-block runner for the materialized offline scaling campaign.

The runner consumes the root `materialized_manifest.csv` created by
materialize_scaling_campaign_v1.py. It executes trajectories sequentially,
grouped by workload block, while reusing each block's already-materialized
Alibaba request trace.

Key properties
--------------
- resumable:
    a trajectory is skipped when its final RTG transition table is already
    present and passes strict validation;
- block-by-block:
    trajectories are executed in ascending block_id order;
- safe restart:
    incomplete/invalid run directories are cleaned before rerunning, while
    previously completed valid trajectories are never recomputed unless
    --rerun-completed is explicitly requested;
- incremental status:
    campaign_status_v1.csv and campaign_progress_v1.json are atomically updated
    before/after every trajectory;
- incremental aggregate:
    offline_dataset_v1_completed.csv is rebuilt from all currently valid
    completed trajectories;
- compatible with the current KubeTwin placement controller/runtime logger and
    the State/Action/Outcome/Transition/Reward/RTG v1 builders.

Output layout
-------------
<output-dir>/
    <trajectory_id>/
        campaign.conf
        placement_schedule.json
        initial_allocation.json
        action_plan.csv
        workload_metadata.json
        run_metadata.json
        run_command.txt
        kubetwin_stdout.log
        kubetwin_stderr.log
        placement_controller/
        runtime_state/
        dataset/
            state_v1/
            action_v1/
            outcome_v1/
            transition_v1/
            reward_v1/
            rtg_v1/
    campaign_status_v1.csv
    campaign_progress_v1.json
    offline_dataset_v1_completed.csv

Typical D250 dry-run
--------------------
python3 run_scaling_campaign_v1.py \
  --kubetwin-root "$PWD" \
  --materialized-manifest results/offline_scaling_v1/materialized/D250/materialized_manifest.csv \
  --base-conf results/alibaba_kubetwin_compact/placement_v1/alibaba_placement_smoke.conf \
  --allocation-runner results/alibaba_kubetwin_compact/placement_v1/run_static_allocation.rb \
  --pipeline-dir "$PWD" \
  --output-dir results/offline_scaling_v1/runs/D250 \
  --dry-run

Recommended first real smoke
----------------------------
python3 run_scaling_campaign_v1.py \
  --kubetwin-root "$PWD" \
  --materialized-manifest results/offline_scaling_v1/materialized/D250/materialized_manifest.csv \
  --base-conf results/alibaba_kubetwin_compact/placement_v1/alibaba_placement_smoke.conf \
  --allocation-runner results/alibaba_kubetwin_compact/placement_v1/run_static_allocation.rb \
  --pipeline-dir "$PWD" \
  --output-dir results/offline_scaling_v1/runs/D250 \
  --only-block 0 \
  --max-trajectories 1

Full D250 run
-------------
Run the same command without --dry-run / --only-block / --max-trajectories.
Any already-completed valid trajectory is skipped automatically.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import numpy as np
import pandas as pd


PIPELINE_SCRIPTS = {
    "state": "build_state_v1.py",
    "action": "build_action_v1.py",
    "outcome": "build_outcome_v1.py",
    "transition": "build_transition_v1.py",
    "reward": "build_reward_v1.py",
    "rtg": "build_rtg_v1.py",
}

FINAL_RELATIVE_PATH = (
    Path("dataset")
    / "rtg_v1"
    / "transition_v1_with_reward_rtg.csv"
)

STATUS_COLUMNS = [
    "trajectory_id",
    "block_id",
    "workload_instance_id",
    "segment_id",
    "behavior",
    "behavior_replica",
    "soft_beta",
    "expected_transitions",
    "status",
    "execution_action",
    "return_code",
    "transitions",
    "trajectory_return_v1",
    "elapsed_time_s",
    "last_update_utc",
    "message",
    "run_dir",
]


def parse_args():
    p = argparse.ArgumentParser()

    p.add_argument(
        "--kubetwin-root",
        required=True,
        type=Path,
    )
    p.add_argument(
        "--materialized-manifest",
        required=True,
        type=Path,
        help="Root materialized_manifest.csv from the scaling materializer.",
    )
    p.add_argument(
        "--base-conf",
        required=True,
        type=Path,
        help=(
            "Validated project-local Edge/Fog/Cloud KubeTwin .conf. "
            "Only warmup/cooldown/duration/request CSV are patched."
        ),
    )
    p.add_argument(
        "--allocation-runner",
        required=True,
        type=Path,
        help="run_static_allocation.rb from the validated placement setup.",
    )
    p.add_argument(
        "--pipeline-dir",
        required=True,
        type=Path,
        help="Directory containing build_state_v1.py ... build_rtg_v1.py.",
    )
    p.add_argument(
        "--output-dir",
        required=True,
        type=Path,
    )

    p.add_argument(
        "--only-block",
        type=int,
        default=None,
        help="Execute only one block_id.",
    )
    p.add_argument(
        "--only-trajectory",
        default=None,
        help="Execute/inspect only one trajectory_id.",
    )
    p.add_argument(
        "--max-blocks",
        type=int,
        default=None,
        help="After filtering, execute at most the first N blocks.",
    )
    p.add_argument(
        "--max-trajectories",
        type=int,
        default=None,
        help="After filtering, execute at most the first N trajectories.",
    )

    p.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Prepare per-trajectory configs/commands/status without starting "
            "KubeTwin."
        ),
    )
    p.add_argument(
        "--continue-on-error",
        action="store_true",
        help=(
            "Continue with later trajectories when one run fails. "
            "Default: stop on first failure; rerunning is safe."
        ),
    )
    p.add_argument(
        "--rerun-completed",
        action="store_true",
        help="Force rerun even when a valid completed output already exists.",
    )
    p.add_argument(
        "--keep-incomplete",
        action="store_true",
        help=(
            "Do not clean an existing incomplete/invalid run directory before "
            "rerunning. Not recommended because stale logger files may remain."
        ),
    )

    return p.parse_args()


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def require_columns(df, required, name):
    missing = set(required) - set(df.columns)
    if missing:
        raise ValueError(
            f"{name} is missing columns: {sorted(missing)}"
        )


def resolve_materialized_path(raw, manifest_dir):
    if pd.isna(raw):
        raise ValueError("Encountered an empty materialized path.")

    path = Path(str(raw))

    if path.is_absolute():
        return path

    return (manifest_dir / path).resolve()


def patch_conf(
    base_text,
    *,
    request_csv,
    warmup_s,
    cooldown_s,
    simulation_end_s,
):
    text = base_text

    substitutions = [
        (
            r"(?m)^warmup_duration\s+Timespan\.seconds\([^)]+\)",
            f"warmup_duration Timespan.seconds({warmup_s:g})",
            "warmup_duration",
        ),
        (
            r"(?m)^cooldown_duration\s+Timespan\.seconds\([^)]+\)",
            f"cooldown_duration Timespan.seconds({cooldown_s:g})",
            "cooldown_duration",
        ),
        (
            r"(?m)^duration\s+Timespan\.seconds\([^)]+\)",
            f"duration Timespan.seconds({simulation_end_s:g})",
            "duration",
        ),
    ]

    for pattern, replacement, name in substitutions:
        text, count = re.subn(
            pattern,
            replacement,
            text,
            count=1,
        )

        if count != 1:
            raise RuntimeError(
                f"Could not patch exactly one {name} line in base config."
            )

    pattern = (
        r'(request_generation\s*\\\s*\n'
        r'\s*filename:\s*")[^"]+(")'
    )

    replacement = (
        r'\1'
        + str(request_csv)
        + r'\2'
    )

    text, count = re.subn(
        pattern,
        replacement,
        text,
        count=1,
    )

    if count != 1:
        raise RuntimeError(
            "Could not patch request_generation filename in base config."
        )

    return text


def run_command(
    cmd,
    *,
    cwd,
    env=None,
    stdout_path=None,
    stderr_path=None,
):
    stdout_file = (
        open(stdout_path, "w", encoding="utf-8")
        if stdout_path
        else subprocess.DEVNULL
    )

    stderr_file = (
        open(stderr_path, "w", encoding="utf-8")
        if stderr_path
        else subprocess.DEVNULL
    )

    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            stdout=stdout_file,
            stderr=stderr_file,
            text=True,
        )
    finally:
        if stdout_path:
            stdout_file.close()
        if stderr_path:
            stderr_file.close()

    return result.returncode


def assert_outputs(paths, context):
    missing = [
        str(path)
        for path in paths
        if not path.exists()
    ]

    if missing:
        raise RuntimeError(
            f"{context}: missing expected outputs: {missing}"
        )


def parse_bool_series(series):
    if pd.api.types.is_bool_dtype(series):
        return series.astype(bool).to_numpy()

    lowered = (
        series.astype(str)
        .str.strip()
        .str.lower()
    )

    valid = lowered.isin(
        ["true", "false", "1", "0"]
    )

    if not valid.all():
        bad = sorted(
            lowered.loc[~valid].unique().tolist()
        )
        raise ValueError(
            f"Cannot parse terminal values as booleans: {bad}"
        )

    return lowered.isin(
        ["true", "1"]
    ).to_numpy(dtype=bool)


def validate_completed_output(
    final_csv,
    *,
    trajectory_id,
    expected_horizon,
):
    """
    Strictly validate a final trajectory dataset.

    Returns:
        (True, metadata) on success
        (False, {"message": ...}) on failure
    """
    final_csv = Path(final_csv)

    if not final_csv.exists():
        return False, {
            "message": "final RTG transition table does not exist"
        }

    try:
        df = pd.read_csv(final_csv)

        required = {
            "trajectory_id",
            "timestep",
            "terminal",
            "reward_v1",
            "return_to_go_v1",
            "trajectory_return_v1",
        }

        missing = required - set(df.columns)

        if missing:
            raise ValueError(
                f"missing columns {sorted(missing)}"
            )

        if len(df) != int(expected_horizon):
            raise ValueError(
                f"expected {expected_horizon} transitions, found {len(df)}"
            )

        ids = df[
            "trajectory_id"
        ].astype(str).unique()

        if len(ids) != 1 or ids[0] != str(trajectory_id):
            raise ValueError(
                f"trajectory_id mismatch: {ids.tolist()}"
            )

        ordered = df.sort_values(
            "timestep"
        ).reset_index(drop=True)

        timesteps = ordered[
            "timestep"
        ].astype(int).to_numpy()

        expected = np.arange(
            int(expected_horizon),
            dtype=int,
        )

        if not np.array_equal(
            timesteps,
            expected,
        ):
            raise ValueError(
                "timesteps are not contiguous from 0 to H-1"
            )

        terminals = parse_bool_series(
            ordered["terminal"]
        )

        if terminals[:-1].any() or not terminals[-1]:
            raise ValueError(
                "terminal flags are invalid"
            )

        numeric_columns = [
            "reward_v1",
            "return_to_go_v1",
            "trajectory_return_v1",
        ]

        values = ordered[
            numeric_columns
        ].apply(
            pd.to_numeric,
            errors="coerce",
        ).to_numpy(dtype=float)

        if not np.isfinite(values).all():
            raise ValueError(
                "reward/RTG columns contain NaN or infinite values"
            )

        reward_sum = float(
            ordered[
                "reward_v1"
            ].sum()
        )

        trajectory_returns = ordered[
            "trajectory_return_v1"
        ].astype(float).to_numpy()

        if not np.allclose(
            trajectory_returns,
            trajectory_returns[0],
            rtol=0.0,
            atol=1e-9,
        ):
            raise ValueError(
                "trajectory_return_v1 is not constant within the trajectory"
            )

        trajectory_return = float(
            trajectory_returns[0]
        )

        if not math.isclose(
            reward_sum,
            trajectory_return,
            rel_tol=0.0,
            abs_tol=1e-8,
        ):
            raise ValueError(
                "sum(reward_v1) does not match trajectory_return_v1"
            )

        first_rtg = float(
            ordered[
                "return_to_go_v1"
            ].iloc[0]
        )

        if not math.isclose(
            first_rtg,
            trajectory_return,
            rel_tol=0.0,
            abs_tol=1e-8,
        ):
            raise ValueError(
                "first return_to_go_v1 does not match trajectory return"
            )

        return True, {
            "message": "valid completed trajectory",
            "transitions": int(len(ordered)),
            "trajectory_return_v1": trajectory_return,
        }

    except Exception as exc:
        return False, {
            "message": f"invalid completed output: {exc}"
        }


def run_postprocessing(
    *,
    trajectory_id,
    controller_dir,
    run_dir,
    pipeline,
):
    dataset_root = (
        run_dir
        / "dataset"
    )

    state_dir = dataset_root / "state_v1"
    action_dir = dataset_root / "action_v1"
    outcome_dir = dataset_root / "outcome_v1"
    transition_dir = dataset_root / "transition_v1"
    reward_dir = dataset_root / "reward_v1"
    rtg_dir = dataset_root / "rtg_v1"

    for path in [
        state_dir,
        action_dir,
        outcome_dir,
        transition_dir,
        reward_dir,
        rtg_dir,
    ]:
        path.mkdir(
            parents=True,
            exist_ok=True,
        )

    python = sys.executable

    commands = [
        [
            python,
            str(pipeline["state"]),
            "--decisions",
            str(
                controller_dir
                / "placement_decisions.csv"
            ),
            "--output-dir",
            str(state_dir),
        ],
        [
            python,
            str(pipeline["action"]),
            "--decisions",
            str(
                controller_dir
                / "placement_decisions.csv"
            ),
            "--output-dir",
            str(action_dir),
        ],
        [
            python,
            str(pipeline["outcome"]),
            "--decisions",
            str(
                controller_dir
                / "placement_decisions.csv"
            ),
            "--terminal",
            str(
                controller_dir
                / "placement_terminal_interval.csv"
            ),
            "--output-dir",
            str(outcome_dir),
        ],
        [
            python,
            str(pipeline["transition"]),
            "--state",
            str(
                state_dir
                / "state_v1.csv"
            ),
            "--action",
            str(
                action_dir
                / "action_v1.csv"
            ),
            "--outcome",
            str(
                outcome_dir
                / "outcome_v1.csv"
            ),
            "--trajectory-id",
            trajectory_id,
            "--output-dir",
            str(transition_dir),
        ],
        [
            python,
            str(pipeline["reward"]),
            "--transition",
            str(
                transition_dir
                / "transition_v1.csv"
            ),
            "--output-dir",
            str(reward_dir),
        ],
        [
            python,
            str(pipeline["rtg"]),
            "--transition-reward",
            str(
                reward_dir
                / "transition_v1_with_reward.csv"
            ),
            "--output-dir",
            str(rtg_dir),
        ],
    ]

    log_dir = (
        run_dir
        / "postprocess_logs"
    )

    log_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    for index, cmd in enumerate(commands):
        rc = run_command(
            cmd,
            cwd=Path.cwd(),
            stdout_path=
                log_dir
                / f"{index:02d}_stdout.log",
            stderr_path=
                log_dir
                / f"{index:02d}_stderr.log",
        )

        if rc != 0:
            raise RuntimeError(
                "Postprocessing command failed: "
                + " ".join(cmd)
            )

    final_csv = (
        run_dir
        / FINAL_RELATIVE_PATH
    )

    assert_outputs(
        [final_csv],
        trajectory_id,
    )

    return final_csv


def atomic_csv(df, path):
    path = Path(path)
    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )
    temp = path.with_name(
        path.name + ".tmp"
    )
    df.to_csv(
        temp,
        index=False,
    )
    temp.replace(path)


def atomic_json(data, path):
    path = Path(path)
    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )
    temp = path.with_name(
        path.name + ".tmp"
    )
    temp.write_text(
        json.dumps(
            data,
            indent=2,
        ),
        encoding="utf-8",
    )
    temp.replace(path)


def initial_status_table(manifest, output_dir):
    rows = []

    for _, row in manifest.iterrows():
        rows.append({
            "trajectory_id":
                str(row["trajectory_id"]),
            "block_id":
                int(row["block_id"]),
            "workload_instance_id":
                str(row["workload_instance_id"]),
            "segment_id":
                str(row["segment_id"]),
            "behavior":
                str(row["behavior"]),
            "behavior_replica":
                int(row["behavior_replica"]),
            "soft_beta":
                (
                    np.nan
                    if pd.isna(row["soft_beta"])
                    else float(row["soft_beta"])
                ),
            "expected_transitions":
                int(row["horizon"]),
            "status":
                "pending",
            "execution_action":
                "",
            "return_code":
                np.nan,
            "transitions":
                0,
            "trajectory_return_v1":
                np.nan,
            "elapsed_time_s":
                np.nan,
            "last_update_utc":
                utc_now(),
            "message":
                "",
            "run_dir":
                str(
                    output_dir
                    / str(row["trajectory_id"])
                ),
        })

    return pd.DataFrame(
        rows,
        columns=STATUS_COLUMNS,
    )


def merge_previous_status(current, status_path):
    if not status_path.exists():
        return current

    previous = pd.read_csv(
        status_path
    )

    if "trajectory_id" not in previous.columns:
        return current

    previous = previous.drop_duplicates(
        "trajectory_id",
        keep="last",
    ).set_index(
        "trajectory_id"
    )

    current = current.set_index(
        "trajectory_id"
    )

    mutable = [
        "status",
        "execution_action",
        "return_code",
        "transitions",
        "trajectory_return_v1",
        "elapsed_time_s",
        "last_update_utc",
        "message",
    ]

    for trajectory_id in current.index:
        if trajectory_id not in previous.index:
            continue

        for column in mutable:
            if column in previous.columns:
                current.loc[
                    trajectory_id,
                    column,
                ] = previous.loc[
                    trajectory_id,
                    column,
                ]

    return current.reset_index()[
        STATUS_COLUMNS
    ]


def update_status(
    status_df,
    trajectory_id,
    **updates,
):
    mask = (
        status_df[
            "trajectory_id"
        ].astype(str)
        == str(trajectory_id)
    )

    if int(mask.sum()) != 1:
        raise RuntimeError(
            f"Could not uniquely update status for {trajectory_id}."
        )

    for key, value in updates.items():
        if key not in status_df.columns:
            raise KeyError(key)
        status_df.loc[
            mask,
            key,
        ] = value

    status_df.loc[
        mask,
        "last_update_utc",
    ] = utc_now()


def completed_mask(status):
    return (
        status[
            "status"
        ].astype(str)
        == "completed"
    )


def build_progress(status, total_manifest):
    complete = completed_mask(
        status
    )

    completed_trajectories = int(
        complete.sum()
    )

    total_trajectories = int(
        len(total_manifest)
    )

    completed_transitions = int(
        pd.to_numeric(
            status.loc[
                complete,
                "transitions",
            ],
            errors="coerce",
        ).fillna(0).sum()
    )

    total_transitions = int(
        total_manifest[
            "horizon"
        ].astype(int).sum()
    )

    status_counts = {
        str(k): int(v)
        for k, v
        in status[
            "status"
        ].value_counts().items()
    }

    block_rows = []

    for block_id, group in status.groupby(
        "block_id",
        sort=True,
    ):
        done = (
            group[
                "status"
            ].astype(str)
            == "completed"
        )

        block_rows.append({
            "block_id":
                int(block_id),
            "completed":
                int(done.sum()),
            "total":
                int(len(group)),
        })

    return {
        "updated_utc":
            utc_now(),
        "trajectories": {
            "completed":
                completed_trajectories,
            "total":
                total_trajectories,
            "percent":
                (
                    100.0
                    * completed_trajectories
                    / total_trajectories
                    if total_trajectories
                    else 0.0
                ),
        },
        "transitions": {
            "completed":
                completed_transitions,
            "total":
                total_transitions,
            "percent":
                (
                    100.0
                    * completed_transitions
                    / total_transitions
                    if total_transitions
                    else 0.0
                ),
        },
        "status_counts":
            status_counts,
        "blocks":
            block_rows,
    }


def refresh_aggregate(
    manifest,
    output_dir,
):
    frames = []

    for _, row in manifest.iterrows():
        trajectory_id = str(
            row["trajectory_id"]
        )

        expected_horizon = int(
            row["horizon"]
        )

        final_csv = (
            output_dir
            / trajectory_id
            / FINAL_RELATIVE_PATH
        )

        valid, info = validate_completed_output(
            final_csv,
            trajectory_id=trajectory_id,
            expected_horizon=expected_horizon,
        )

        if not valid:
            continue

        df = pd.read_csv(
            final_csv
        )

        provenance = {
            "split":
                row["split"],
            "block_id":
                int(row["block_id"]),
            "workload_instance_id":
                row["workload_instance_id"],
            "segment_id":
                row["segment_id"],
            "source_start_window":
                int(row["source_start_window"]),
            "source_end_window":
                int(row["source_end_window"]),
            "request_seed":
                int(row["request_seed"]),
            "initial_seed":
                int(row["initial_seed"]),
            "behavior_seed":
                int(row["behavior_seed"]),
            "behavior":
                row["behavior"],
            "behavior_replica":
                int(row["behavior_replica"]),
            "soft_beta":
                (
                    np.nan
                    if pd.isna(row["soft_beta"])
                    else float(row["soft_beta"])
                ),
            "initial_global_action_id":
                int(row["initial_global_action_id"]),
        }

        for key, value in provenance.items():
            df[key] = value

        frames.append(
            df
        )

    aggregate_path = (
        output_dir
        / "offline_dataset_v1_completed.csv"
    )

    if not frames:
        if aggregate_path.exists():
            aggregate_path.unlink()
        return 0

    aggregate = pd.concat(
        frames,
        ignore_index=True,
    ).sort_values(
        [
            "block_id",
            "trajectory_id",
            "timestep",
        ]
    ).reset_index(drop=True)

    atomic_csv(
        aggregate,
        aggregate_path,
    )

    return int(
        len(aggregate)
    )


def persist_status_and_progress(
    status,
    *,
    status_path,
    progress_path,
    total_manifest,
):
    ordered = status.sort_values(
        [
            "block_id",
            "trajectory_id",
        ]
    ).reset_index(drop=True)

    atomic_csv(
        ordered,
        status_path,
    )

    progress = build_progress(
        ordered,
        total_manifest,
    )

    atomic_json(
        progress,
        progress_path,
    )


def prepare_run_inputs(
    *,
    row,
    manifest_dir,
    run_dir,
    base_text,
):
    schedule_path = resolve_materialized_path(
        row["schedule_path"],
        manifest_dir,
    )

    allocation_path = resolve_materialized_path(
        row["initial_allocation_path"],
        manifest_dir,
    )

    workload_metadata_path = resolve_materialized_path(
        row["workload_metadata_path"],
        manifest_dir,
    )

    request_csv_path = resolve_materialized_path(
        row["request_csv_path"],
        manifest_dir,
    )

    paths = [
        schedule_path,
        allocation_path,
        workload_metadata_path,
        request_csv_path,
    ]

    if (
        "action_plan_path"
        in row.index
        and not pd.isna(
            row["action_plan_path"]
        )
    ):
        action_plan_path = resolve_materialized_path(
            row["action_plan_path"],
            manifest_dir,
        )
        paths.append(
            action_plan_path
        )
    else:
        action_plan_path = None

    assert_outputs(
        paths,
        str(row["trajectory_id"]),
    )

    metadata = json.loads(
        workload_metadata_path.read_text(
            encoding="utf-8",
        )
    )

    expected_horizon = int(
        row["horizon"]
    )

    if int(metadata["horizon"]) != expected_horizon:
        raise ValueError(
            f"{row['trajectory_id']}: workload horizon "
            f"{metadata['horizon']} != manifest horizon {expected_horizon}."
        )

    expected_source = list(
        range(
            int(row["source_start_window"]),
            int(row["source_end_window"]) + 1,
        )
    )

    if metadata[
        "source_windows"
    ] != expected_source:
        raise ValueError(
            f"{row['trajectory_id']}: workload source windows "
            f"{metadata['source_windows']} != manifest {expected_source}."
        )

    warmup_s = float(
        metadata["warmup_s"]
    )

    cooldown_s = float(
        metadata["cooldown_s"]
    )

    simulation_end_s = float(
        metadata["simulation_end_s"]
    )

    run_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    local_schedule = (
        run_dir
        / "placement_schedule.json"
    )

    local_allocation = (
        run_dir
        / "initial_allocation.json"
    )

    local_workload_metadata = (
        run_dir
        / "workload_metadata.json"
    )

    shutil.copy2(
        schedule_path,
        local_schedule,
    )

    shutil.copy2(
        allocation_path,
        local_allocation,
    )

    shutil.copy2(
        workload_metadata_path,
        local_workload_metadata,
    )

    if action_plan_path is not None:
        shutil.copy2(
            action_plan_path,
            run_dir
            / "action_plan.csv",
        )

    patched_conf = patch_conf(
        base_text,
        request_csv=
            request_csv_path.resolve(),
        warmup_s=
            warmup_s,
        cooldown_s=
            cooldown_s,
        simulation_end_s=
            simulation_end_s,
    )

    config_path = (
        run_dir
        / "campaign.conf"
    )

    config_path.write_text(
        patched_conf,
        encoding="utf-8",
    )

    run_metadata = {
        "trajectory_id":
            str(row["trajectory_id"]),
        "block_id":
            int(row["block_id"]),
        "workload_instance_id":
            str(row["workload_instance_id"]),
        "segment_id":
            str(row["segment_id"]),
        "behavior":
            str(row["behavior"]),
        "behavior_replica":
            int(row["behavior_replica"]),
        "soft_beta":
            (
                None
                if pd.isna(row["soft_beta"])
                else float(row["soft_beta"])
            ),
        "expected_horizon":
            expected_horizon,
        "source_start_window":
            int(row["source_start_window"]),
        "source_end_window":
            int(row["source_end_window"]),
        "request_seed":
            int(row["request_seed"]),
        "initial_seed":
            int(row["initial_seed"]),
        "behavior_seed":
            int(row["behavior_seed"]),
        "initial_global_action_id":
            int(row["initial_global_action_id"]),
        "source_paths": {
            "schedule":
                str(schedule_path),
            "initial_allocation":
                str(allocation_path),
            "workload_metadata":
                str(workload_metadata_path),
            "request_csv":
                str(request_csv_path),
            "action_plan":
                (
                    None
                    if action_plan_path is None
                    else str(action_plan_path)
                ),
        },
        "timing": {
            "warmup_s":
                warmup_s,
            "cooldown_s":
                cooldown_s,
            "simulation_end_s":
                simulation_end_s,
        },
    }

    atomic_json(
        run_metadata,
        run_dir
        / "run_metadata.json",
    )

    return {
        "local_schedule":
            local_schedule,
        "local_allocation":
            local_allocation,
        "config_path":
            config_path,
        "metadata":
            metadata,
        "request_csv":
            request_csv_path,
    }


def clean_incomplete_run_dir(
    run_dir,
    *,
    previous_status,
    keep_incomplete,
):
    if not run_dir.exists():
        return

    if keep_incomplete:
        return

    # Dry-run directories contain only generated inputs/configs, so they can be
    # safely replaced without archival noise.
    if str(previous_status) == "dry_run":
        shutil.rmtree(
            run_dir
        )
        return

    # For a genuinely failed/interrupted execution, preserve a compact archive
    # by renaming the directory before the clean rerun.
    archive_root = (
        run_dir.parent
        / "incomplete_archive"
    )

    archive_root.mkdir(
        parents=True,
        exist_ok=True,
    )

    stamp = datetime.now().strftime(
        "%Y%m%dT%H%M%S"
    )

    destination = (
        archive_root
        / f"{run_dir.name}__{stamp}"
    )

    suffix = 1
    while destination.exists():
        destination = (
            archive_root
            / f"{run_dir.name}__{stamp}_{suffix}"
        )
        suffix += 1

    run_dir.rename(
        destination
    )


def main():
    args = parse_args()

    root = args.kubetwin_root.resolve()
    manifest_path = args.materialized_manifest.resolve()
    manifest_dir = manifest_path.parent
    output_dir = args.output_dir.resolve()

    if not root.exists():
        raise FileNotFoundError(
            root
        )

    for path in [
        manifest_path,
        args.base_conf,
        args.allocation_runner,
    ]:
        if not path.exists():
            raise FileNotFoundError(
                path
            )

    pipeline = {
        key:
            (
                args.pipeline_dir
                / filename
            ).resolve()
        for key, filename
        in PIPELINE_SCRIPTS.items()
    }

    for path in pipeline.values():
        if not path.exists():
            raise FileNotFoundError(
                path
            )

    manifest = pd.read_csv(
        manifest_path
    )

    require_columns(
        manifest,
        {
            "trajectory_id",
            "segment_id",
            "source_start_window",
            "source_end_window",
            "request_seed",
            "initial_seed",
            "behavior_seed",
            "behavior",
            "behavior_replica",
            "horizon",
            "soft_beta",
            "initial_global_action_id",
            "schedule_path",
            "initial_allocation_path",
            "action_plan_path",
            "split",
            "block_id",
            "workload_instance_id",
            "request_csv_path",
            "workload_metadata_path",
        },
        "materialized_manifest.csv",
    )

    if manifest[
        "trajectory_id"
    ].duplicated().any():
        raise ValueError(
            "trajectory_id must be unique."
        )

    manifest = manifest.sort_values(
        [
            "block_id",
            "trajectory_id",
        ]
    ).reset_index(drop=True)

    total_manifest = manifest.copy()

    selected = manifest.copy()

    if args.only_block is not None:
        selected = selected[
            selected[
                "block_id"
            ].astype(int)
            == int(args.only_block)
        ].copy()

    if args.only_trajectory is not None:
        selected = selected[
            selected[
                "trajectory_id"
            ].astype(str)
            == str(args.only_trajectory)
        ].copy()

    if args.max_blocks is not None:
        if args.max_blocks <= 0:
            raise ValueError(
                "--max-blocks must be > 0."
            )

        block_ids = (
            selected[
                "block_id"
            ].astype(int)
            .drop_duplicates()
            .sort_values()
            .head(
                args.max_blocks
            )
            .tolist()
        )

        selected = selected[
            selected[
                "block_id"
            ].astype(int)
            .isin(block_ids)
        ].copy()

    if args.max_trajectories is not None:
        if args.max_trajectories <= 0:
            raise ValueError(
                "--max-trajectories must be > 0."
            )

        selected = selected.head(
            args.max_trajectories
        ).copy()

    if selected.empty:
        raise ValueError(
            "No trajectories selected."
        )

    if args.dry_run and args.rerun_completed:
        raise ValueError(
            "--dry-run and --rerun-completed cannot be used together."
        )

    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    status_path = (
        output_dir
        / "campaign_status_v1.csv"
    )

    progress_path = (
        output_dir
        / "campaign_progress_v1.json"
    )

    status = initial_status_table(
        total_manifest,
        output_dir,
    )

    status = merge_previous_status(
        status,
        status_path,
    )

    base_text = args.base_conf.read_text(
        encoding="utf-8",
    )

    persist_status_and_progress(
        status,
        status_path=status_path,
        progress_path=progress_path,
        total_manifest=total_manifest,
    )

    print(
        "Resumable scaling campaign-v1"
    )
    print(
        f"selected trajectories: {len(selected)} / {len(total_manifest)}"
    )
    print(
        f"selected blocks: "
        f"{selected['block_id'].astype(int).nunique()}"
    )
    print(
        f"mode: {'DRY RUN' if args.dry_run else 'EXECUTE'}"
    )
    print()

    stop_requested = False

    grouped = selected.groupby(
        "block_id",
        sort=True,
    )

    for block_id, block in grouped:
        block = block.sort_values(
            "trajectory_id"
        ).reset_index(drop=True)

        workload_name = str(
            block[
                "workload_instance_id"
            ].iloc[0]
        )

        print(
            f"=== block {int(block_id):03d} | "
            f"{workload_name} | {len(block)} trajectories ==="
        )

        for position, (_, row) in enumerate(
            block.iterrows(),
            start=1,
        ):
            trajectory_id = str(
                row["trajectory_id"]
            )

            behavior = str(
                row["behavior"]
            )

            expected_horizon = int(
                row["horizon"]
            )

            run_dir = (
                output_dir
                / trajectory_id
            )

            final_csv = (
                run_dir
                / FINAL_RELATIVE_PATH
            )

            existing_valid, existing_info = (
                validate_completed_output(
                    final_csv,
                    trajectory_id=trajectory_id,
                    expected_horizon=expected_horizon,
                )
            )

            print(
                f"[{position:02d}/{len(block):02d}] "
                f"{trajectory_id} | {behavior}",
                end="",
                flush=True,
            )

            if (
                existing_valid
                and not args.rerun_completed
            ):
                update_status(
                    status,
                    trajectory_id,
                    status="completed",
                    execution_action="skipped_existing",
                    return_code=0,
                    transitions=int(
                        existing_info[
                            "transitions"
                        ]
                    ),
                    trajectory_return_v1=float(
                        existing_info[
                            "trajectory_return_v1"
                        ]
                    ),
                    message="valid existing output; skipped",
                )

                persist_status_and_progress(
                    status,
                    status_path=status_path,
                    progress_path=progress_path,
                    total_manifest=total_manifest,
                )

                refresh_aggregate(
                    total_manifest,
                    output_dir,
                )

                print(
                    " -> SKIP (already complete)"
                )
                continue

            previous_status = (
                status.loc[
                    status[
                        "trajectory_id"
                    ].astype(str)
                    == trajectory_id,
                    "status",
                ].iloc[0]
            )

            if run_dir.exists():
                clean_incomplete_run_dir(
                    run_dir,
                    previous_status=previous_status,
                    keep_incomplete=args.keep_incomplete,
                )

            start = None
            rc = None

            try:
                prepared = prepare_run_inputs(
                    row=row,
                    manifest_dir=manifest_dir,
                    run_dir=run_dir,
                    base_text=base_text,
                )

                config_path = prepared[
                    "config_path"
                ]

                local_allocation = prepared[
                    "local_allocation"
                ]

                local_schedule = prepared[
                    "local_schedule"
                ]

                command = [
                    "bundle",
                    "exec",
                    "ruby",
                    "-Ilib",
                    str(
                        args.allocation_runner
                        .resolve()
                    ),
                    str(
                        config_path.resolve()
                    ),
                    str(
                        local_allocation.resolve()
                    ),
                ]

                (
                    run_dir
                    / "run_command.txt"
                ).write_text(
                    " ".join(command)
                    + "\n",
                    encoding="utf-8",
                )

                if args.dry_run:
                    update_status(
                        status,
                        trajectory_id,
                        status="dry_run",
                        execution_action="prepared",
                        return_code=np.nan,
                        transitions=0,
                        trajectory_return_v1=np.nan,
                        elapsed_time_s=np.nan,
                        message=(
                            "configuration/command prepared; "
                            "KubeTwin not executed"
                        ),
                    )

                    persist_status_and_progress(
                        status,
                        status_path=status_path,
                        progress_path=progress_path,
                        total_manifest=total_manifest,
                    )

                    print(
                        " -> DRY RUN"
                    )
                    continue

                controller_dir = (
                    run_dir
                    / "placement_controller"
                )

                runtime_dir = (
                    run_dir
                    / "runtime_state"
                )

                controller_dir.mkdir(
                    parents=True,
                    exist_ok=True,
                )

                runtime_dir.mkdir(
                    parents=True,
                    exist_ok=True,
                )

                update_status(
                    status,
                    trajectory_id,
                    status="running",
                    execution_action="executing",
                    return_code=np.nan,
                    transitions=0,
                    trajectory_return_v1=np.nan,
                    elapsed_time_s=np.nan,
                    message="KubeTwin execution started",
                )

                persist_status_and_progress(
                    status,
                    status_path=status_path,
                    progress_path=progress_path,
                    total_manifest=total_manifest,
                )

                env = os.environ.copy()
                env["KUBETWIN_FINAL_ALLOCATION_DIR"] = str(run_dir.resolve())

                env[
                    "KUBETWIN_PLACEMENT_SCHEDULE"
                ] = str(
                    local_schedule.resolve()
                )

                env[
                    "KUBETWIN_PLACEMENT_LOG_DIR"
                ] = str(
                    controller_dir.resolve()
                )

                env[
                    "KUBETWIN_RUNTIME_STATE_DIR"
                ] = str(
                    runtime_dir.resolve()
                )

                if os.environ.get("KUBETWIN_FOREGROUND_QOS_DIR"):
                    env["KUBETWIN_FOREGROUND_QOS_DIR"] = str(
                        (run_dir/ "foreground_qos").resolve()
                    )
                    

                stdout_path = (
                    run_dir
                    / "kubetwin_stdout.log"
                )

                stderr_path = (
                    run_dir
                    / "kubetwin_stderr.log"
                )

                start = time.monotonic()

                rc = run_command(
                    command,
                    cwd=root,
                    env=env,
                    stdout_path=stdout_path,
                    stderr_path=stderr_path,
                )

                elapsed = (
                    time.monotonic()
                    - start
                )

                if rc != 0:
                    raise RuntimeError(
                        f"KubeTwin exited with code {rc}."
                    )

                controller_outputs = [
                    controller_dir
                    / "placement_decisions.csv",
                    controller_dir
                    / "placement_migrations.csv",
                    controller_dir
                    / "placement_terminal_interval.csv",
                ]

                runtime_outputs = [
                    runtime_dir
                    / "runtime_service_state.csv",
                    runtime_dir
                    / "runtime_pod_state.csv",
                ]

                assert_outputs(
                    controller_outputs,
                    trajectory_id,
                )

                assert_outputs(
                    runtime_outputs,
                    trajectory_id,
                )

                decisions = pd.read_csv(
                    controller_outputs[0]
                )

                if len(decisions) != expected_horizon:
                    raise RuntimeError(
                        f"Expected {expected_horizon} placement decisions, "
                        f"found {len(decisions)}."
                    )

                final_csv = run_postprocessing(
                    trajectory_id=trajectory_id,
                    controller_dir=controller_dir,
                    run_dir=run_dir,
                    pipeline=pipeline,
                )

                valid, info = validate_completed_output(
                    final_csv,
                    trajectory_id=trajectory_id,
                    expected_horizon=expected_horizon,
                )

                if not valid:
                    raise RuntimeError(
                        info["message"]
                    )

                update_status(
                    status,
                    trajectory_id,
                    status="completed",
                    execution_action="executed",
                    return_code=0,
                    transitions=int(
                        info[
                            "transitions"
                        ]
                    ),
                    trajectory_return_v1=float(
                        info[
                            "trajectory_return_v1"
                        ]
                    ),
                    elapsed_time_s=float(
                        elapsed
                    ),
                    message="execution and postprocessing completed",
                )

                persist_status_and_progress(
                    status,
                    status_path=status_path,
                    progress_path=progress_path,
                    total_manifest=total_manifest,
                )

                refresh_aggregate(
                    total_manifest,
                    output_dir,
                )

                print(
                    f" -> OK | "
                    f"R={float(info['trajectory_return_v1']):.6f} | "
                    f"{elapsed:.1f}s"
                )

            except KeyboardInterrupt:
                update_status(
                    status,
                    trajectory_id,
                    status="interrupted",
                    execution_action="interrupted",
                    return_code=np.nan,
                    transitions=0,
                    trajectory_return_v1=np.nan,
                    message="runner interrupted by user",
                )

                persist_status_and_progress(
                    status,
                    status_path=status_path,
                    progress_path=progress_path,
                    total_manifest=total_manifest,
                )

                refresh_aggregate(
                    total_manifest,
                    output_dir,
                )

                print(
                    " -> INTERRUPTED"
                )
                raise

            except Exception as exc:
                elapsed_value = np.nan

                # If execution reached the timer, retain the best available
                # elapsed value without relying on local-variable existence.
                if start is not None:
                    try:
                        elapsed_value = (
                            time.monotonic()
                            - start
                        )
                    except Exception:
                        pass

                update_status(
                    status,
                    trajectory_id,
                    status="failed",
                    execution_action=(
                        "executed"
                        if start is not None
                        else "prepare_failed"
                    ),
                    return_code=(
                        rc
                        if rc is not None
                        else np.nan
                    ),
                    transitions=0,
                    trajectory_return_v1=np.nan,
                    elapsed_time_s=elapsed_value,
                    message=str(exc),
                )

                persist_status_and_progress(
                    status,
                    status_path=status_path,
                    progress_path=progress_path,
                    total_manifest=total_manifest,
                )

                refresh_aggregate(
                    total_manifest,
                    output_dir,
                )

                print(
                    f" -> FAILED: {exc}"
                )

                if not args.continue_on_error:
                    stop_requested = True
                    break

        if stop_requested:
            break

        # Rebuild once per completed block too; cheap at D250 scale.
        refresh_aggregate(
            total_manifest,
            output_dir,
        )

        progress = build_progress(
            status,
            total_manifest,
        )

        print(
            f"block {int(block_id):03d} done | "
            f"campaign progress: "
            f"{progress['trajectories']['completed']}/"
            f"{progress['trajectories']['total']} trajectories"
        )
        print()

    aggregate_rows = refresh_aggregate(
        total_manifest,
        output_dir,
    )

    persist_status_and_progress(
        status,
        status_path=status_path,
        progress_path=progress_path,
        total_manifest=total_manifest,
    )

    progress = build_progress(
        status,
        total_manifest,
    )

    print()
    print(
        "Scaling campaign runner finished."
    )
    print(
        f"completed trajectories: "
        f"{progress['trajectories']['completed']}/"
        f"{progress['trajectories']['total']}"
    )
    print(
        f"completed transitions: "
        f"{progress['transitions']['completed']}/"
        f"{progress['transitions']['total']}"
    )
    print(
        f"aggregate rows: {aggregate_rows}"
    )
    print(
        "status:",
        status_path,
    )
    print(
        "progress:",
        progress_path,
    )

    if aggregate_rows:
        print(
            "aggregate:",
            output_dir
            / "offline_dataset_v1_completed.csv",
        )

    if stop_requested:
        print()
        print(
            "Stopped after the first failure. "
            "Fix the issue and rerun the same command; completed trajectories "
            "will be skipped automatically."
        )
        sys.exit(1)

    if args.dry_run:
        print()
        print(
            "DRY RUN only: no KubeTwin trajectory was executed."
        )


if __name__ == "__main__":
    main()
