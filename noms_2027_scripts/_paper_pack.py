"""Export the paper results and portable inputs from the sealed local results."""

from __future__ import annotations

import math
import shutil
import tempfile
import zipfile
from collections import Counter
from pathlib import Path

from noms_2027_scripts import evaluate as ev
from noms_2027_scripts._common import ROOT, digest, read_csv, read_json, under, write_csv, write_json
from noms_2027_scripts._paper import (
    BUNDLE_SCHEMA, CONFIG_PATHS, MANIFEST_PATHS, MDN_FILE, check_temporal_matrix,
)

ASSET = "kubetwin-paper-reproduction.zip"


def _provenance(value):
    """Retain identifiers and digests without exporting the local workspace path."""
    if isinstance(value, dict):
        return {_provenance(k): _provenance(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_provenance(entry) for entry in value]
    if isinstance(value, str) and value.startswith("/"):
        path = Path(value)
        return (
            path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT)
            else path.name
        )
    return value


def _copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def _stage_inputs(source, bundle):
    results = source / "environment_v2b"
    historical = results / "stage511c_temporal_holdout_campaign_20261116"
    holdouts = results / "stage511b_holdout_workloads_20261116"
    datasets = results / "stage510b_abc_strengthened_20261114"
    checkpoints = source / "preference_models_stage510c/abc_multiseed_20261114"
    feas = results / "preference_stage51_b000/configs/v2b51_pref_latency_r0_b0000.json"
    checkpoint_hashes, _ = ev.validate_checkpoints(datasets, checkpoints, feas, ev.SEEDS)
    report_path, report, materials = ev.validate_materialization(holdouts)
    _copy(feas, bundle / "simulator/feasibility.json")
    _copy(source / "alibaba_kubetwin_compact/placement_v1/run_static_allocation.rb",
          bundle / "simulator/run_static_allocation.rb")
    for arm in ev.ARMS:
        for name in ("train.npz", "validation.npz", "train_fitted_scaler.json", "schema.json"):
            _copy(datasets / arm / name, bundle / "datasets" / arm / name)
        write_json(bundle / "datasets" / arm / "summary.json",
                   _provenance(read_json(datasets / arm / "summary.json")))
    write_json(bundle / "datasets/stage510b_report.json", _provenance(read_json(datasets / "stage510b_report.json")))
    import torch

    for seed in ev.SEEDS:
        for arm, model in ev.CASES:
            key = Path(f"seed_{seed}") / arm / model
            original = checkpoints / key
            target = bundle / "checkpoints" / key
            target.mkdir(parents=True)
            payload = torch.load(original / "best.pt", map_location="cpu", weights_only=True)
            # The evaluated weights stay frozen. Only informational dataset paths
            # in the checkpoint are converted to references inside the bundle.
            for split in ("train", "validation"):
                payload[f"{split}_npz"] = f"datasets/{arm}/{split}.npz"
            torch.save(payload, target / "best.pt")
            write_json(target / "stage510c_job.json", _provenance(read_json(original / "stage510c_job.json")))
            completion = read_json(original / "stage510c_completion.json")
            completion["sha256"]["best.pt"] = digest(target / "best.pt")
            write_json(target / "stage510c_completion.json", completion)

    protocol = {}
    write_json(bundle / "workloads" / report_path.name, _provenance(report))
    simulator_config = None
    for block in ev.BLOCKS:
        campaign = historical / block
        original = ev.validate_plan(campaign)
        historic_hashes = original["train_dataset_hashes"]
        if historic_hashes != checkpoint_hashes:
            raise ValueError(f"{block}: historical checkpoint seals do not match the release inputs")
        block_proto = {key: original[key] for key in
                       ("seeds", "cases", "trajectories", "expected_rollouts", "switch_step", "limitations")}
        info = materials[block]
        metadata = info["metadata"]
        material_report = info["report_block"]
        block_proto.update(
            holdout_block=block,
            source_windows=metadata["source_windows"],
            original_plan_sha256=digest(campaign / "stage510d2_plan.json"),
            original_workload_report_sha256=digest(report_path),
            original_checkpoint_hashes=historic_hashes,
            source_stage56_pairing={key: value for key, value in original["source_stage56_pairing"].items()
                                    if key not in ("request_csv_path", "workload_metadata_path")},
        )
        check_temporal_matrix(block_proto, block, seeds=ev.SEEDS, cases=ev.CASES,
                              scenarios=ev.SCENARIOS, windows=ev.EXPECTED)
        protocol[block] = block_proto
        for kind in ("request_csv", "operating_profile", "segment_window_plan"):
            name = material_report[f"{kind}_relpath"]
            _copy(holdouts / name, bundle / "workloads" / name)
        _copy(info["summary_path"], bundle / "workloads" / block / "generation_summary.json")
        metadata["files"] = {key: material_report[f"{key}_relpath"] for key in metadata["files"]}
        write_json(bundle / "workloads" / block / "workload_metadata.json", metadata)

        base_path = Path(original["base_conf"])
        if simulator_config is None:
            simulator_config = base_path.read_text(encoding="utf8")
        elif base_path.read_text(encoding="utf8") != simulator_config:
            raise ValueError("H1 and H2 must share the simulator configuration")
        output = bundle / "evaluation" / block
        for item in block_proto["trajectories"]:
            tid = item["trajectory_id"]
            config = read_json(campaign / "configs" / f"{tid}.json")
            ckpt_key = f"seed_{item['seed']}/{item['arm']}/{item['model']}"
            frozen_inputs = (checkpoints / ckpt_key / "best.pt",
                             datasets / item["arm"] / "train.npz",
                             feas, datasets / "A_original/train.npz")
            portable_inputs = (f"checkpoints/{ckpt_key}/best.pt", f"datasets/{item['arm']}/train.npz",
                               "simulator/feasibility.json", "datasets/A_original/train.npz")
            for key, path, portable in zip(CONFIG_PATHS, frozen_inputs, portable_inputs):
                if Path(config[key]).resolve() != path.resolve():
                    raise ValueError(f"{tid}: unexpected historical {key}")
                config[key] = portable
            write_json(output / "configs" / f"{tid}.json", config)
            schedule = Path("schedules") / f"{tid}.json"
            _copy(campaign / schedule, output / schedule)
            manifest = Path("manifests") / f"{tid}.csv"
            row, = read_csv(campaign / manifest)
            for field, name in (("initial_allocation_path", "initial_allocation.json"),
                                ("initial_placement_metadata_path", "initial_placement_metadata.json")):
                relative = f"workloads/{block}/{name}"
                original_input = Path(row[field])
                target = bundle / relative
                if not target.exists():
                    _copy(original_input, target)
                if digest(target) != original["sealed_external"][str(original_input)]:
                    raise ValueError(f"{tid}: initial placement was not held fixed")
                row[field] = relative
            row.update(schedule_path=f"evaluation/{block}/{schedule.as_posix()}",
                       request_csv_path=f"workloads/{material_report['request_csv_relpath']}",
                       workload_metadata_path=f"workloads/{block}/workload_metadata.json",
                       block_dir=f"workloads/{block}")
            if any(Path(row[key]).is_absolute() for key in MANIFEST_PATHS if row.get(key)):
                raise ValueError(f"{tid}: absolute path in paper manifest")
            write_csv(output / manifest, [row], list(row))

    def copy_mdn(match):
        path = ROOT / match[2]
        name = f"simulator/mdn/{path.name}"
        _copy(path, bundle / name)
        return match[1] + name + match[3]

    portable_config, count = MDN_FILE.subn(copy_mdn, simulator_config)
    if count != 4:
        raise ValueError(f"Expected four MDN weight files, found {count}")
    (bundle / "simulator/base.conf").write_text(portable_config, encoding="utf8")
    write_json(bundle / "protocol.json", protocol)
    return historical


def _stage_tables(source, historical, data):
    import numpy as np

    _copy(source / "alibaba_kubetwin_compact/dynamic_workload/full_50_window_operating_profile.csv",
          data / "service_operating_profile.csv")

    datasets = source / "environment_v2b/stage510b_abc_strengthened_20261114"
    coverage = []
    for arm in ev.ARMS:
        with np.load(datasets / arm / "train.npz", allow_pickle=False) as dataset:
            actions = Counter(map(tuple, dataset["actions"]))
            transitions = len(dataset["actions"])
            trajectories = len(np.unique(dataset["trajectory_ids"]))
        frequencies = [count / transitions for count in actions.values()]
        entropy = -math.fsum(p * math.log(p) for p in frequencies)
        coverage.append({
            "arm": arm,
            "trajectories": trajectories,
            "transitions": transitions,
            "distinct_actions": len(actions),
            "effective_actions": f"{math.exp(entropy):.2f}",
            "singletons": sum(count == 1 for count in actions.values()),
        })
    write_csv(data / "dataset_action_coverage.csv", coverage, list(coverage[0]))

    model_dir = source / "preference_models_stage510c/abc_multiseed_20261114"
    nll = [row for row in read_csv(model_dir / "stage510c_validation_by_seed.csv")
           if row["model"] in ("preference_bc", "goal_bc", "dt_context1")]
    if len(nll) != 27:
        raise ValueError("Expected 27 validation NLL scores for Table IV")
    write_csv(data / "validation_nll_by_seed.csv", nll,
              ("arm", "model", "seed", "best_epoch", "best_validation_nll"))

    comparisons = [dict(row, holdout=block) for block in ev.BLOCKS
                   for row in read_csv(historical / block / "reports/stage510d2_paired_comparisons.csv")]
    if len(comparisons) != 72:
        raise ValueError("Expected 72 paired-switch comparisons across the two holdouts")
    write_csv(data / "holdout_switch_comparisons.csv", comparisons, (
        "holdout", "arm", "model", "seed", "scenario",
        "pre_switch_actions_equal", "pre_switch_allocations_equal", "initial_goal_equal",
        "pre_switch_policy_replay_match", "any_post_switch_action_changed", "target_objective",
        "switched_primary", "initial_control_primary", "target_control_primary",
        "switched_minus_initial_control", "switched_minus_target_control",
        "improved_target_objective",
    ))


def _stage_public(source, historical, public):
    from noms_2027_scripts import plot

    columns = ("holdout", "arm", "model", "scenario", "seed", "step", "mean_ttr_ms", "cost_cu")
    observations = []
    for block in plot.HOLDOUTS:
        rows = read_csv(historical / block / "reports/stage510d2_decisions.csv")
        observations.extend(dict(row, holdout=block) for row in rows
                            if row["arm"] == "C_diversified" and row["model"] == "dt_context1"
                            and row["scenario"] in plot.SCENARIOS)
    if len(observations) != 90:
        raise ValueError("Expected 90 decision-level observations for the paper figures")
    decision_path = public / "data/holdout_decisions.csv"
    write_csv(decision_path, observations, columns)
    summary = plot.load_summary(decision_path, "C_diversified", "dt_context1", decisions=True)
    original = plot.load_summary(historical, "C_diversified", "dt_context1")
    if not summary.equals(original):
        raise ValueError("Public CSV changes the paper series")
    summary.to_csv(public / "data/holdout_summary.csv", index=False)
    _stage_tables(source, historical, public / "data")
    figures = source / "environment_v2b/figures"
    panels = [f"{block}_{meta['name']}" for block in plot.HOLDOUTS for meta in plot.METRICS.values()]
    for panel in (*panels, "legend_only"):
        for fmt in ("pdf", "png"):
            name = f"{panel}.{fmt}"
            _copy(figures / name, public / "figures" / name)


def package_paper(args):
    source = args.source_results.resolve(strict=True)
    output = args.output_dir.resolve()
    if output.exists() or under(output, source) or under(source, output):
        raise ValueError("Use a new output directory outside the source results")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".paper-package-", dir=output.parent) as temp:
        working = Path(temp)
        bundle = working / "bundle"
        staged = working / "release"
        staged.mkdir()
        historical = _stage_inputs(source, bundle)
        _stage_public(source, historical, staged / "public")
        paths = sorted(path for path in bundle.rglob("*") if path.is_file())
        write_json(bundle / "manifest.json",
                   {"schema": BUNDLE_SCHEMA, "sha256": {p.relative_to(bundle).as_posix(): digest(p) for p in paths}})
        archive = staged / ASSET
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
            for path in [*paths, bundle / "manifest.json"]:
                zipped.write(path, path.relative_to(bundle).as_posix())
        (staged / f"{ASSET}.sha256").write_text(f"{digest(archive)}  {ASSET}\n", encoding="utf8")
        staged.rename(output)
    print(f"Prepared {output / ASSET} and public figure and table data")


def add_package_command(commands):
    parser = commands.add_parser("package-paper", help="Export the paper bundle from local historical results")
    parser.add_argument("--source-results", type=Path, default=Path("results"))
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.set_defaults(handler=package_paper)
