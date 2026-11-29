"""Verify portable paper inputs and prepare the original H1/H2 protocol."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path, PurePosixPath

from noms_2027_scripts._common import digest, read_csv, read_json, under, write_csv, write_json

BUNDLE_SCHEMA = "kubetwin-paper-reproduction-v1"
PLAN_SCHEMA = "kubetwin-paper-holdout-v1"
CONFIG_PATHS = ("checkpoint", "train_npz", "feasibility_config", "stage59b_common_train_npz")
MANIFEST_PATHS = ("schedule_path", "initial_allocation_path", "initial_placement_metadata_path",
                  "action_plan_path", "request_csv_path", "workload_metadata_path",
                  "block_campaign_manifest_path", "block_dir")
CHECKPOINT_FILES = ("best.pt", "stage510c_job.json", "stage510c_completion.json")
MDN_FILE = re.compile(r'(:mdn_file\s*=>\s*")([^"]+)(")')


def check_relative(root, name):
    relative = PurePosixPath(name)
    if not relative.parts or relative.is_absolute() or ".." in relative.parts or name != relative.as_posix():
        raise ValueError(f"Invalid bundle path: {name}")
    path = root / relative
    if not path.resolve().is_relative_to(root):
        raise ValueError(f"Bundle path escapes its root: {name}")
    return path


def verify_bundle(root):
    root = root.resolve(strict=True)
    manifest = read_json(root / "manifest.json")
    if manifest.get("schema") != BUNDLE_SCHEMA or not manifest.get("sha256"):
        raise ValueError("Invalid KubeTwin paper bundle manifest")
    recorded = manifest["sha256"]
    actual = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    if actual != {*recorded, "manifest.json"} or "manifest.json" in recorded:
        raise ValueError("Bundle contents differ from the SHA-256 manifest")
    for name, expected in recorded.items():
        path = check_relative(root, name)
        if not path.is_file() or digest(path) != expected:
            raise ValueError(f"Missing or altered bundle input: {name}")
    return recorded


def bundled_file(root, hashes, name):
    path = check_relative(root, name)
    if name not in hashes:
        raise ValueError(f"Unsealed bundle input: {name}")
    return path


def check_temporal_matrix(plan, block, *, seeds, cases, scenarios, windows):
    records = plan["trajectories"]
    expected = {(seed, arm, model, scenario)
                for seed in seeds for arm, model in cases for scenario in scenarios}
    observed = {(r["seed"], r["arm"], r["model"], r["scenario"]) for r in records}
    expected_cases = {f"{arm}:{model}:seed{seed}" for seed in seeds for arm, model in cases}
    if (plan["seeds"] != list(seeds) or plan["expected_rollouts"] != len(expected)
            or set(plan["cases"]) != expected_cases or len(plan["cases"]) != len(expected_cases)
            or plan["switch_step"] != 2
            or len(records) != len(expected) or expected != observed
            or len({r["trajectory_id"] for r in records}) != len(records)
            or plan["source_windows"] != windows[block]
            or any(r["holdout_block"] != block for r in records)):
        raise ValueError(f"{block}: unexpected paper holdout matrix")


def _prepare_block(bundle, hashes, staging, output, block, source, workload, checkpoint_root,
                   checkpoint_hashes, feasibility_spec, sim_config, runner, runtime, ev):
    folder = staging / block
    final = output / block
    plan = dict(source)
    external = {str(bundle / name): sha for name, sha in hashes.items()}
    external[str(bundle / "manifest.json")] = digest(bundle / "manifest.json")
    pair = dict(source["source_stage56_pairing"])
    pair["request_csv_path"] = str(workload["request_path"])
    meta = workload["metadata"]
    if int(pair["request_seed"]) != int(meta["request_seed"]):
        raise ValueError(f"{block}: workload and manifest request seeds differ")
    meta["files"] = {key: str(bundle / "workloads" / name) for key, name in meta["files"].items()}
    write_json(folder / "workload_metadata.json", meta)
    pair["workload_metadata_path"] = str(final / "workload_metadata.json")
    sealed = {"workload_metadata.json": digest(folder / "workload_metadata.json")}
    initial = None
    for item in source["trajectories"]:
        tid = item["trajectory_id"]
        expected_case = ev.case_key(item["seed"], item["arm"], item["model"])
        original, target = ev.scenario_prefs(item["scenario"])
        if (not re.fullmatch(r"[A-Za-z0-9_-]+", tid) or item["case"] != expected_case
                or item["initial_preference"] != original or item["target_preference"] != target
                or item["switch_step"] != (2 if target else None)):
            raise ValueError(f"{block}: invalid case {tid}")
        relative = f"evaluation/{block}"
        config = read_json(bundled_file(bundle, hashes, f"{relative}/configs/{tid}.json"))
        manifest_file = f"manifests/{tid}.csv"
        rows = read_csv(bundled_file(bundle, hashes, f"{relative}/{manifest_file}"))
        schedule_file = f"schedules/{tid}.json"
        schedule = read_json(bundled_file(bundle, hashes, f"{relative}/{schedule_file}"))
        if len(rows) != 1:
            raise ValueError(f"{tid}: expected a single manifest row")
        row = rows[0]
        reported = config["stage511c_holdout"]
        if (row["trajectory_id"] != tid or row["behavior"] != tid or row["split"] != "test"
                or int(row["block_id"]) != ev.BLOCKS.index(block)
                or int(row["horizon"]) != 5 or len(schedule["actions"]) != 5
                or row["request_csv_path"] != f"workloads/{workload['report_block']['request_csv_relpath']}"
                or row["workload_metadata_path"] != f"workloads/{block}/workload_metadata.json"
                or row["schedule_path"] != f"{relative}/{schedule_file}"
                or row["action_plan_path"] or row["block_campaign_manifest_path"]
                or [int(row["source_start_window"]), int(row["source_end_window"])]
                   != [plan["source_windows"][0], plan["source_windows"][-1]]
                or reported["block"] != block or reported["source_windows"] != plan["source_windows"]
                or reported["workload_request_sha256"] != workload["report_block"]["request_csv_sha256"]):
            raise ValueError(f"{tid}: holdout or schedule differs from the paper protocol")
        for key in ("request_seed", "initial_seed", "workload_instance_id", "initial_global_action_id",
                    "first_decision_s", "decision_interval_s"):
            if str(row[key]) != str(pair[key]):
                raise ValueError(f"{tid}: paired input changed for {key}")
        if (config["algorithm"] != ev.ALGORITHM[item["model"]]
                or config["model_label"] != item["model"] or config["stage59b_case"] != expected_case
                or config["stage510d2_seed"] != item["seed"]
                or config["feasibility_spec"] != feasibility_spec
                or config["goal_selection"] != "shared_A_train_joint_RTG_support"
                or config["goal_protocol"] != "support_reanchor_v1"
                or config["preference_label"] != original):
            raise ValueError(f"{tid}: policy configuration does not match its case")
        switches = config["preference_switch_schedule"]
        if (len(switches) != int(target is not None)
                or (switches and (int(switches[0]["step"]) != 2 or switches[0]["preference_label"] != target))):
            raise ValueError(f"{tid}: preference switch protocol changed")

        checkpoint = checkpoint_root / f"seed_{item['seed']}" / item["arm"] / item["model"]
        for file, field in zip(CHECKPOINT_FILES, ("checkpoint", "job", "completion")):
            external[str(checkpoint / file)] = checkpoint_hashes[expected_case][field]
        packaged_checkpoint = (f"checkpoints/seed_{item['seed']}/{item['arm']}/"
                               f"{item['model']}/best.pt")
        expected_paths = {
            "checkpoint": packaged_checkpoint,
            "train_npz": f"datasets/{item['arm']}/train.npz",
            "feasibility_config": "simulator/feasibility.json",
            "stage59b_common_train_npz": "datasets/A_original/train.npz",
        }
        if any(config[key] != name for key, name in expected_paths.items()):
            raise ValueError(f"{tid}: frozen model or dataset reference changed")
        config.update({key: str(bundled_file(bundle, hashes, name))
                       for key, name in expected_paths.items()})
        config["checkpoint"] = str(checkpoint / "best.pt")
        reported["no_retraining"] = checkpoint_root == bundle / "checkpoints"
        if config["stage59b_common_train_sha256"] != hashes[expected_paths["stage59b_common_train_npz"]]:
            raise ValueError(f"{tid}: common training goal support changed")

        initial_path = bundled_file(bundle, hashes, row["initial_allocation_path"])
        initial_meta = bundled_file(bundle, hashes, row["initial_placement_metadata_path"])
        current = (initial_path, initial_meta)
        if initial is None:
            initial = current
        if current != initial:
            raise ValueError(f"{tid}: initial placement differs across paired cases")
        row.update(schedule_path=str(final / schedule_file), initial_allocation_path=str(initial_path),
                   initial_placement_metadata_path=str(initial_meta),
                   request_csv_path=pair["request_csv_path"],
                   workload_metadata_path=pair["workload_metadata_path"],
                   block_dir=str(workload["request_path"].parent))
        config_file = f"configs/{tid}.json"
        write_json(folder / config_file, config)
        write_json(folder / schedule_file, schedule)
        write_csv(folder / manifest_file, [row], list(row))
        sealed.update({name: digest(folder / name) for name in (config_file, schedule_file, manifest_file)})

    external[str(output / sim_config.relative_to(staging))] = digest(sim_config)
    plan.update(runtime, schema=PLAN_SCHEMA, workload_role="test_temporal_holdout",
                allocation_runner=str(runner), base_conf=str(output / sim_config.relative_to(staging)),
                common_goal_support_sha256=hashes["datasets/A_original/train.npz"],
                source_stage56_pairing=pair, sealed_external=external, sealed_generated=sealed,
                train_dataset_hashes=checkpoint_hashes)
    write_json(folder / "stage510d2_plan.json", plan)


def prepare_paper(args):
    from noms_2027_scripts import evaluate as ev

    bundle = args.bundle.resolve(strict=True)
    output = args.output_dir.resolve()
    if output.exists() or under(output, bundle) or under(bundle, output):
        raise ValueError("Use a new output directory outside the bundle")
    hashes = verify_bundle(bundle)
    protocol = read_json(bundled_file(bundle, hashes, "protocol.json"))
    if set(protocol) != set(ev.BLOCKS):
        raise ValueError("The paper bundle must contain H1 and H2")
    for block in ev.BLOCKS:
        check_temporal_matrix(protocol[block], block, seeds=ev.SEEDS, cases=ev.CASES,
                              scenarios=ev.SCENARIOS, windows=ev.EXPECTED)
    _, _, workloads = ev.validate_materialization(bundle / "workloads", relative_paths=True)
    feasibility = bundled_file(bundle, hashes, "simulator/feasibility.json")
    checkpoint_root = args.checkpoints_root.resolve(strict=True) if args.checkpoints_root else bundle / "checkpoints"
    checkpoint_hashes, feasibility_spec = ev.validate_checkpoints(
        bundle / "datasets", checkpoint_root, feasibility, ev.SEEDS)
    if checkpoint_root == bundle / "checkpoints":
        for seed in ev.SEEDS:
            for arm, model in ev.CASES:
                for name in CHECKPOINT_FILES:
                    bundled_file(bundle, hashes, f"checkpoints/seed_{seed}/{arm}/{model}/{name}")
    runner = bundled_file(bundle, hashes, "simulator/run_static_allocation.rb")
    config = bundled_file(bundle, hashes, "simulator/base.conf").read_text(encoding="utf8")
    config, model_count = MDN_FILE.subn(
        lambda match: match[1] + str(bundled_file(bundle, hashes, match[2])) + match[3], config)
    if model_count != 4:
        raise ValueError("Expected four sealed MDN models in the simulator configuration")
    output.parent.mkdir(parents=True, exist_ok=True)
    runtime = ev.runtime_provenance()
    with tempfile.TemporaryDirectory(prefix=".paper-", dir=output.parent) as temp:
        staging = Path(temp) / output.name
        sim_config = staging / "simulator.conf"
        staging.mkdir()
        sim_config.write_text(config, encoding="utf8")
        for block in ev.BLOCKS:
            _prepare_block(bundle, hashes, staging, output, block, protocol[block], workloads[block],
                           checkpoint_root, checkpoint_hashes, feasibility_spec, sim_config, runner,
                           runtime, ev)
        staging.rename(output)
    print(f"Prepared H1=72 and H2=72 at {output}")


def add_prepare_command(kinds):
    parser = kinds.add_parser("paper", help="Prepare H1/H2 from the portable reproduction bundle")
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--checkpoints-root", type=Path, help="Use validated checkpoints from a new training campaign")
    parser.set_defaults(handler=prepare_paper)
