"""Prepare, execute and audit the v2b multiseed switching protocol."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from noms_2027_scripts._common import (
    ROOT, digest, historical_source, read_csv, read_json, under, write_csv, write_json,
)

from noms_2027_scripts._paper import PLAN_SCHEMA, add_prepare_command, check_temporal_matrix

WORKER = Path(__file__).with_name("_policy_worker.py")

ARMS = ('A_original', 'B_scaled', 'C_diversified')
SCENARIOS = ('cost_to_latency', 'latency_to_cost', 'constant_cost', 'constant_latency')
CASES = (('A_original', 'dt_context1'), ('B_scaled', 'dt_context1'),
         ('C_diversified', 'dt_context1'), ('C_diversified', 'preference_bc'),
         ('C_diversified', 'goal_bc'), ('C_diversified', 'dt_context5'))
SOURCE_MODEL = {'dt_context1': 'dt_context1', 'preference_bc': 'bc',
                'goal_bc': 'goal_bc', 'dt_context5': 'dt'}
ALGORITHM = {'dt_context1': 'dt', 'preference_bc': 'bc',
             'goal_bc': 'goal_bc', 'dt_context5': 'dt'}
SHORT_ARM = {'A_original': 'A', 'B_scaled': 'B', 'C_diversified': 'C'}
SEEDS = (42, 123, 777)
SUFFIX = 'b0000'


def runtime_provenance():
    worker_sources = [WORKER.with_name(name) for name in
                      ("_learned_policy.py", "_common.py", "_metrics.py", "_placement.py")]
    trainer = ROOT / "preference_learning"
    worker_sources.extend(trainer / name for name in
                          ("feasibility.py", "models.py",
                           "multihead_bc_v1.py", "multihead_dt_v1.py"))
    return {"worker": str(WORKER), "worker_sha256": digest(WORKER),
            "runtime_sources": {str(path): digest(path) for path in worker_sources}}


def scenario_prefs(scenario):
    if scenario == 'cost_to_latency':
        return 'cost', 'latency'
    if scenario == 'latency_to_cost':
        return 'latency', 'cost'
    if scenario == 'constant_cost':
        return 'cost', None
    if scenario == 'constant_latency':
        return 'latency', None
    raise ValueError(scenario)


def source_scenario(s):
    return scenario_prefs(s)


def case_key(seed, arm, model):
    return f'{arm}:{model}:seed{seed}'


def run_id(seed, arm, model, scenario):
    return f'v2b510d2_s{seed}_{SHORT_ARM[arm]}_{model}_{scenario}_{SUFFIX}'


def source_id(model, scenario):
    return f'v2b56_{SOURCE_MODEL[model]}_{scenario}_{SUFFIX}'


def validate_checkpoints(dataset_root, ckpt_root, feasibility_config, seeds):
    """Fail closed on model/dataset/feasibility compatibility and Stage 5.10c provenance."""
    import torch
    from preference_learning.feasibility import ExactFeasibility
    masker = ExactFeasibility(feasibility_config)
    hashes, scalers, validations = {}, [], []
    feas_sha = digest(feasibility_config)
    for seed in seeds:
        for arm, model in CASES:
            target = ckpt_root / f'seed_{seed}' / arm / model
            check = target / 'best.pt'
            job_path = target / 'stage510c_job.json'
            completion_path = target / 'stage510c_completion.json'
            train = dataset_root / arm / 'train.npz'
            valid = dataset_root / arm / 'validation.npz'
            scaler = dataset_root / arm / 'train_fitted_scaler.json'
            for p in (check, job_path, completion_path, train, valid, scaler):
                if not p.is_file():
                    raise FileNotFoundError(p)
            shas = {'checkpoint': digest(check), 'train': digest(train),
                    'validation': digest(valid), 'scaler': digest(scaler),
                    'job':digest(job_path), 'completion':digest(completion_path)}
            job = read_json(job_path)
            completion = read_json(completion_path)
            if (job.get('schema') != 'stage510c-job-v1' or
                job.get('seed') != seed or job.get('arm') != arm or job.get('model') != model or
                job.get('train_sha256') != shas['train'] or
                job.get('validation_sha256') != shas['validation'] or
                job.get('scaler_sha256') != shas['scaler'] or
                job.get('feasibility_sha256') != feas_sha or
                completion.get('sha256', {}).get('best.pt') != shas['checkpoint']):
                raise ValueError(f'{target}: Stage 5.10c completion/job provenance mismatch')
            payload = torch.load(check, map_location='cpu', weights_only=True)
            expected_family = ('preference_dt_stage52' if model.startswith('dt_')
                               else 'preference_bc_stage52')
            if payload['algorithm'] != expected_family:
                raise ValueError(f'{check}: wrong model family')
            hp = payload['hyperparameters']
            if model.startswith('dt_') and int(hp['context_len']) != (1 if model == 'dt_context1' else 5):
                raise ValueError(f'{check}: wrong DT context length')
            if model == 'goal_bc' and not hp['bc_use_rtg']:
                raise ValueError(f'{check}: not Goal-BC')
            if model == 'preference_bc' and hp['bc_use_rtg']:
                raise ValueError(f'{check}: not Preference-BC')
            if payload['feasibility_spec'] != masker.spec:
                raise ValueError(f'{check}: feasibility specification changed')
            if (payload['dataset_sha256']['train'] != shas['train'] or
                payload['dataset_sha256'].get('validation') != shas['validation'] or
                payload['dataset_sha256'].get('feasibility_config') != feas_sha):
                raise ValueError(f'{check}: checkpoint dataset/feasibility provenance mismatch')
            if payload.get('train_fitted_scaler') != read_json(scaler):
                raise ValueError(f'{check}: embedded normalization differs from frozen scaler')
            scalers.append(shas['scaler']); validations.append(shas['validation'])
            hashes[case_key(seed,arm,model)] = shas
    if len(set(scalers)) != 1 or len(set(validations)) != 1:
        raise ValueError('A/B/C and all seeds must share same scaler and validation data')
    return hashes, masker.spec


def prepare_development(args):
    source = args.stage56_dir.resolve(strict=True)
    dataset_root = args.dataset_root.resolve(strict=True)
    checkpoints_root = args.checkpoints_root.resolve(strict=True)
    feas = args.feasibility_config.resolve(strict=True)
    output = args.output_dir.resolve()
    if any(under(output, p) or under(p, output) for p in (source, dataset_root, checkpoints_root)):
        raise ValueError('Output must be a new directory outside all source trees')
    if output.exists():
        raise FileExistsError(f'Output directory already exists: {output}')
    parent_worker = historical_source(ROOT / 'environment_v2b' / 'stage56_switch_worker.py')
    source_plan_path = source / 'stage56_plan.json'
    source_plan = read_json(source_plan_path)
    if source_plan.get('schema') != 'stage56-exploratory-switch-v1' or int(source_plan['evaluation_switch_step']) != 2:
        raise ValueError('Expected Stage 5.6 source plan with switch at step 2')
    if digest(parent_worker) != source_plan['worker_sha256']:
        raise ValueError('Historical Stage 5.6 switch worker has changed')
    dataset_report_path = dataset_root / 'stage510b_report.json'
    if not dataset_report_path.is_file():
        raise FileNotFoundError(dataset_report_path)
    dataset_report = read_json(dataset_report_path)
    expected_counts = {'A_original':(42,210), 'B_scaled':(78,390), 'C_diversified':(78,390)}
    if (dataset_report.get('schema') != 'stage510b-abc-strengthened-v1' or
        dataset_report.get('new_episode_counts') != {'baseline':36, 'diversified':36}):
        raise ValueError('Not the audited Stage 5.10b strengthened A/B/C dataset')
    for arm,(eps,steps) in expected_counts.items():
        record=dataset_report.get('datasets',{}).get(arm,{})
        if (record.get('trajectories'),record.get('transitions')) != (eps,steps):
            raise ValueError(f'{arm}: Stage 5.10b episode/transition counts mismatch')
    if (digest(dataset_root/'A_original'/'train.npz') != dataset_report['original_train_sha256'] or
        digest(dataset_root/'A_original'/'validation.npz') != dataset_report['original_validation_sha256'] or
        digest(dataset_root/'A_original'/'train_fitted_scaler.json') != dataset_report['original_scaler_sha256']):
        raise ValueError('Original A data, validation or scaler changed since Stage 5.10b')
    common_train = dataset_root / 'A_original' / 'train.npz'
    if not common_train.is_file():
        raise FileNotFoundError(common_train)
    seeds = list(args.seeds)
    if not seeds or len(set(seeds)) != len(seeds) or any(seed < 0 for seed in seeds):
        raise ValueError('Provide distinct, non-negative training seeds')
    if tuple(seeds) != SEEDS:
        raise ValueError(f'For the predeclared 72-run protocol, use seeds {SEEDS}')
    hashes, feasibility_spec = validate_checkpoints(dataset_root, checkpoints_root, feas, seeds)
    common_hash = digest(common_train)
    if common_hash != hashes[case_key(seeds[0], 'A_original', 'dt_context1')]['train']:
        raise ValueError('Common A train NPZ not identical to A checkpoint train NPZ')
    # Ensure training window split is disjoint from this exploratory test window.
    for arm in ARMS:
        info = read_json(dataset_root / arm / 'summary.json')
        for b in info.get('source_blocks', []):
            split = b.get('split')
            start, end = int(b['start']), int(b['end'])
            if split == 'train' and not (0 <= start <= end <= 29):
                raise ValueError(f'{arm}: training source overlaps held-out windows')
            elif split == 'validation' and not (30 <= start <= end <= 39):
                raise ValueError(f'{arm}: invalid validation source windows')
            elif split not in ('train', 'validation'):
                raise ValueError(f'{arm}: unsupported source split {split}')
    source_manifest = {x['trajectory_id']: x for x in source_plan['trajectories']}
    planned, sealed, reference_pair = [], {}, source_plan['pairing']
    generated = []
    # Fully preflight all source inputs BEFORE creating any directory.
    for seed in seeds:
      for arm, model in CASES:
        for scenario in SCENARIOS:
            srcid = source_id(model, scenario)
            src_cfg = source / 'configs' / f'{srcid}.json'
            src_sched = source / 'schedules' / f'{srcid}.json'
            src_manifest = source / 'manifests' / f'{srcid}.csv'
            for p in (src_cfg, src_sched, src_manifest):
                rel = str(p.relative_to(source))
                if not p.is_file() or digest(p) != source_plan['generated_hashes'].get(rel):
                    raise ValueError(f'Historical Stage 5.6 source missing or changed: {p}')
            if srcid not in source_manifest:
                raise ValueError(f'Missing historical source trajectory {srcid}')
            cfg = read_json(src_cfg)
            row = read_csv(src_manifest)
            if len(row) != 1:
                raise ValueError(f'{srcid}: expected one manifest row')
            row = row[0]
            if int(row['source_start_window']) < 40 or int(row['source_end_window']) > 49 or row['split'] != 'test':
                raise ValueError(f'{srcid}: not a held-out test block')
            if int(row['horizon']) != 5:
                raise ValueError(f'{srcid}: expected five decisions')
            for k, val in reference_pair.items():
                if str(row[k]) != str(val):
                    raise ValueError(f'{srcid}: pairing key {k} differs')
            for k in ('request_csv_path', 'workload_metadata_path', 'initial_allocation_path'):
                if not Path(row[k]).is_file():
                    raise FileNotFoundError(row[k])
            if cfg['algorithm'] != ALGORITHM[model] or cfg.get('goal_protocol') != 'support_reanchor_v1':
                raise ValueError(f'{srcid}: unexpected algorithm/goal protocol')
            if cfg['feasibility_spec'] != feasibility_spec:
                raise ValueError(f'{srcid}: feasibility mismatch with Stage 5.8 checkpoint')
            if int(scenario_prefs(scenario)[1] is not None) != len(cfg.get('preference_switch_schedule', [])):
                raise ValueError(f'{srcid}: unexpected switch schedule')
            if scenario_prefs(scenario)[1] and int(cfg['preference_switch_schedule'][0]['step']) != 2:
                raise ValueError(f'{srcid}: unexpected switch step')
            generated.append((seed, arm, model, scenario, srcid, src_cfg, src_sched, src_manifest, cfg, row))
    if not Path(source_plan['base_conf']).is_file():
        raise FileNotFoundError(source_plan['base_conf'])
    # Inputs are valid. Create immutable schedule/config/manifest variants.
    output.mkdir(parents=True)
    for seed, arm, model, scenario, srcid, src_cfg, src_sched, src_manifest, cfg, src_row in generated:
        tid = run_id(seed, arm, model, scenario)
        cfg = dict(cfg)
        cfg['checkpoint'] = str((checkpoints_root / f'seed_{seed}' / arm / model / 'best.pt').resolve())
        cfg['train_npz'] = str((dataset_root / arm / 'train.npz').resolve())
        cfg['feasibility_config'] = str(feas)
        cfg['device'] = args.device
        cfg['model_label'] = model
        cfg['stage59b_common_train_npz'] = str(common_train.resolve())
        cfg['stage59b_common_train_sha256'] = common_hash
        cfg['stage59b_case'] = case_key(seed, arm, model)
        cfg['stage510d2_seed'] = seed
        cfg.pop('stage56_exploratory', None)
        for k in ('goal_training_trajectory', 'goal_vector_from_training', 'goal_vector_override',
                  'goal_vector_override_source_training_trajectory'):
            cfg.pop(k, None)
        cfg['goal_selection'] = 'shared_A_train_joint_RTG_support'
        cfg['stage59b_provenance'] = dict(source_stage56_id=srcid, source_stage56_config_sha256=digest(src_cfg),
                                         fixed_A_goal_support=True, exploratory_test=True)
        cfgpath = output / 'configs' / f'{tid}.json'
        write_json(cfgpath, cfg)
        schedule = read_json(src_sched)
        schedule['metadata']['behavior'] = tid
        schedule['metadata']['stage'] = '5.10d.2 multi-seed exploratory closed-loop preference switch'
        schedule['metadata']['switch_scenario'] = scenario
        for i, action in enumerate(schedule['actions']):
            action['name'] = f'{tid}_placeholder_{i:02d}'
        if len(schedule['actions']) != 5:
            raise ValueError(f'{srcid}: wrong action count')
        schedule_path = output / 'schedules' / f'{tid}.json'
        write_json(schedule_path, schedule)
        new_row = dict(src_row)
        new_row['trajectory_id'] = tid
        new_row['behavior'] = tid
        new_row['schedule_path'] = str(schedule_path)
        manifest = output / 'manifests' / f'{tid}.csv'
        write_csv(manifest, [new_row], list(src_row))
        for p in (cfgpath, schedule_path, manifest):
            sealed[str(p.relative_to(output))] = digest(p)
        original, target = scenario_prefs(scenario)
        planned.append(dict(trajectory_id=tid, case=case_key(seed, arm, model),
                            seed=seed, arm=arm, model=model,
                            scenario=scenario, initial_preference=original, target_preference=target,
                            switch_step=2 if target is not None else None, source_stage56_id=srcid))
    external = {str(feas): digest(feas), str(common_train): common_hash,
                str(dataset_report_path): digest(dataset_report_path),
                str(Path(source_plan['base_conf'])): digest(source_plan['base_conf'])}
    for seed, arm, model, scenario, srcid, src_cfg, src_sched, src_manifest, cfg, src_row in generated:
        for path in (src_cfg, src_sched, src_manifest, Path(src_row['request_csv_path']),
                     Path(src_row['workload_metadata_path']), Path(src_row['initial_allocation_path'])):
            external[str(path)] = digest(path)
    for case, d in hashes.items():
        arm, model, seed_str = case.split(':')
        t = checkpoints_root / f'seed_{int(seed_str.removeprefix("seed"))}' / arm / model
        external[str(t / 'best.pt')] = d['checkpoint']
        external[str(t / 'stage510c_job.json')] = d['job']
        external[str(t / 'stage510c_completion.json')] = d['completion']
        external[str(dataset_root / arm / 'train.npz')] = d['train']
        external[str(dataset_root / arm / 'validation.npz')] = d['validation']
        external[str(dataset_root / arm / 'train_fitted_scaler.json')] = d['scaler']
    plan = dict(schema='stage510d2-multiseed-closed-loop-v1', exploratory=True, switch_step=2,
                seeds=seeds, workload_role='development_only', expected_rollouts=len(planned),
                source_stage56_plan=str(source_plan_path), source_stage56_sha256=digest(source_plan_path),
                source_stage56_dir=str(source), source_stage56_pairing=reference_pair,
                stage56_worker_sha256=digest(parent_worker), **runtime_provenance(),
                common_goal_support_sha256=common_hash, train_dataset_hashes=hashes,
                base_conf=source_plan['base_conf'], sealed_generated=sealed, sealed_external=external,
                cases=[case_key(seed,a,m) for seed in seeds for a,m in CASES], trajectories=planned,
                limitations=['W40-W46 has already informed model development; not an independent final test',
                             'Three training seeds are not independent workload replicates',
                             'All cases share ONE test workload instance and initial placement',
                             'Switch targets are observed train suffix RTGs but may be unreachable from current state',
                             'Foreground QoS is aggregated by workload phase, not by post-switch interval'])
    write_json(output / 'stage510d2_plan.json', plan)
    print(f'PREPARED {len(planned)} trajectories = {len(seeds)} seeds x '
          f'{len(CASES)} checkpoint cases x {len(SCENARIOS)} scenarios')
    print('  cases:', ', '.join(plan['cases']))
    print('  goal support: A_original/train.npz shared for all checkpoints')
    print('  separate output:', output)
    print('  No KubeTwin run executed')


def validate_plan(output):
    output = Path(output).resolve(strict=True)
    p = read_json(output / 'stage510d2_plan.json')
    original_worker = p.get("runtime_sources") is None
    if p.get("schema") == PLAN_SCHEMA:
        block = p["holdout_block"]
        check_temporal_matrix(p, block, seeds=SEEDS, cases=CASES, scenarios=SCENARIOS, windows=EXPECTED)
        if original_worker:
            raise ValueError("Paper campaign is missing runtime provenance")
    elif p.get("schema") == "stage510d2-multiseed-closed-loop-v1":
        if digest(p["source_stage56_plan"]) != p["source_stage56_sha256"]:
            raise ValueError("Source Stage 5.6 plan changed")
        source_worker = historical_source(ROOT / "environment_v2b" / "stage56_switch_worker.py")
        if digest(source_worker) != p["stage56_worker_sha256"]:
            raise ValueError("Stage 5.6 switch worker changed since prepare")
    else:
        raise ValueError("Wrong closed-loop plan schema")
    worker = historical_source(p["worker"]) if original_worker else Path(p["worker"])
    if digest(worker) != p["worker_sha256"]:
        raise ValueError("Policy worker changed since prepare")
    if not original_worker:
        if Path(p["worker"]) != WORKER or p["runtime_sources"] != runtime_provenance()["runtime_sources"]:
            raise ValueError("Policy worker source changed since preparation")
    for rel, expected in p['sealed_generated'].items():
        if digest(output / rel) != expected:
            raise ValueError(f'Generated prepared input changed: {rel}')
    for path, expected in p['sealed_external'].items():
        if digest(path) != expected:
            raise ValueError(f'External prepared input changed: {path}')
    if (p.get('seeds') != list(SEEDS) or len(p['trajectories']) != len(SEEDS)*len(CASES)*len(SCENARIOS) or
        len(set(x['trajectory_id'] for x in p['trajectories'])) != len(p['trajectories'])):
        raise ValueError('Incomplete campaign plan')
    return p


def completed(output, tid):
    status = output / 'runs' / tid / 'campaign_status_v1.csv'
    policy_log = output / 'runs' / tid / tid / 'placement_controller' / 'policy_inference.jsonl'
    if not status.is_file() or not policy_log.is_file():
        return False
    try:
        s = [r for r in read_csv(status) if r['trajectory_id'] == tid]
        if len(s) != 1 or s[0]['status'] != 'completed' or int(s[0]['transitions']) != 5:
            return False
        entries = [json.loads(line) for line in policy_log.read_text().splitlines() if line.strip()]
        return len(entries) == 5 and all(x['response'].get('ok') for x in entries)
    except (ValueError, KeyError, json.JSONDecodeError):
        return False


def run(args):
    output = args.output_dir.resolve(strict=True)
    plan = validate_plan(output)
    if 'runtime_sources' not in plan:
        raise ValueError("Prepare a new campaign to run the consolidated policy worker")
    repo = args.kubetwin_root.resolve(strict=True)
    runner = args.campaign_runner if args.campaign_runner.is_absolute() else repo / args.campaign_runner
    alloc = args.allocation_runner or plan.get("allocation_runner")
    if alloc is None:
        raise ValueError("--allocation-runner is required for this campaign")
    alloc = Path(alloc)
    alloc = alloc if alloc.is_absolute() else repo / alloc
    if plan["schema"] == PLAN_SCHEMA and alloc.resolve() != Path(plan["allocation_runner"]):
        raise ValueError("Use the allocation runner sealed in the paper campaign")
    runner, alloc = runner.resolve(strict=True), alloc.resolve(strict=True)
    pipeline = args.pipeline_dir.resolve(strict=True)
    if 'KUBETWIN_FOREGROUND_QOS_DIR' not in runner.read_text(encoding='utf8'):
        raise RuntimeError('Campaign runner is missing foreground QoS recording support')
    interpreter = shutil.which(args.worker_python) or str(Path(args.worker_python).expanduser())
    if not Path(interpreter).is_file():
        raise FileNotFoundError(f'Worker Python: {args.worker_python}')
    chosen = [item for item in plan['trajectories'] if (not args.case or item['case'] in args.case)
              and (not args.scenario or item['scenario'] in args.scenario)
              and (not args.seed or item['seed'] in args.seed)]
    if args.max_trajectories:
        chosen = chosen[:args.max_trajectories]
    if not chosen:
        raise ValueError('No selected trajectories')
    for i, item in enumerate(chosen, 1):
        tid = item['trajectory_id']
        if completed(output, tid):
            print(f'[{i}/{len(chosen)}] SKIP completed {tid}', flush=True)
            continue
        env = dict(os.environ)
        for k in list(env):
            if k.startswith('KUBETWIN_POLICY_'):
                env.pop(k)
        env['KUBETWIN_POLICY_CONFIG'] = str(output / 'configs' / f'{tid}.json')
        env['KUBETWIN_POLICY_WORKER'] = plan['worker']
        env['KUBETWIN_POLICY_PYTHON'] = str(Path(interpreter).absolute())
        env['KUBETWIN_FOREGROUND_QOS_DIR'] = str(output / 'foreground_enabled')
        cmd = [sys.executable, str(runner), '--kubetwin-root', str(repo),
               '--materialized-manifest', str(output / 'manifests' / f'{tid}.csv'),
               '--base-conf', str(plan['base_conf']), '--allocation-runner', str(alloc),
               '--pipeline-dir', str(pipeline), '--output-dir', str(output / 'runs' / tid)]
        if not args.execute:
            cmd.append('--dry-run')
        print(f'[{i}/{len(chosen)}] {"EXECUTE" if args.execute else "DRY RUN"} {tid}', flush=True)
        proc = subprocess.run(cmd, env=env, cwd=repo, capture_output=True, text=True, check=False)
        log = output / 'logs' / f'{tid}.log'
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(proc.stdout + '\n' + proc.stderr, encoding='utf8')
        print(proc.stdout[-1800:], flush=True)
        if proc.returncode:
            raise RuntimeError(f'{tid}: exit {proc.returncode}; see {log}')
        if args.execute and not completed(output, tid):
            raise RuntimeError(f'{tid}: runner returned success but completion proof missing')
    print('Stage 5.10d.2 runner finished')


def audit(args):
    from noms_2027_scripts._metrics import calc_cost
    from noms_2027_scripts._placement import migration_count
    output = args.output_dir.resolve(strict=True)
    plan = validate_plan(output)
    rows, decisions, issues = [], [], []
    for item in plan['trajectories']:
        tid, scenario = item['trajectory_id'], item['scenario']
        folder = output / 'runs' / tid / tid
        try:
            if not completed(output, tid):
                raise ValueError('No valid 5-step completed run')
            logs = [json.loads(s) for s in (folder / 'placement_controller' / 'policy_inference.jsonl').read_text().splitlines() if s.strip()]
            outcomes = read_csv(folder / 'dataset' / 'outcome_v1' / 'outcome_v1.csv')
            if len(outcomes) != 5:
                raise ValueError('Expected exactly five KubeTwin outcome intervals')
            fg = read_csv(folder / 'foreground_qos' / 'foreground_qos_by_phase.csv')
            aggregate = [x for x in fg if x['phase'] == 'all_phases' and x['workflow_id'] == 'foreground_all']
            if len(aggregate) != 1 or int(aggregate[0]['closed']) <= 0:
                raise ValueError('Invalid foreground QoS aggregate')
            cfg = read_json(output / 'configs' / f'{tid}.json')
            meta = read_json(folder / 'run_metadata.json')
            for k in ('request_seed', 'initial_seed', 'workload_instance_id', 'initial_global_action_id'):
                if str(meta[k]) != str(plan['source_stage56_pairing'][k]):
                    raise ValueError(f'Paired source mismatch: {k}')
            ttr, p95, costs, moves, actions, allocations = [], [], [], [], [], []
            previous_action = None
            for t, (log, outcome) in enumerate(zip(logs, outcomes)):
                request, response = log['request'], log['response']
                diag = response['diagnostics']
                if not response['ok'] or int(request['step']) != t or int(response['step']) != t:
                    raise ValueError(f'Step {t} mismatch')
                if not diag.get('stage59b_closed_loop_abc') or diag['stage59b_case'] != item['case']:
                    raise ValueError(f'Step {t} from unexpected worker or case')
                if diag['stage59b_common_train_sha256'] != plan['common_goal_support_sha256']:
                    raise ValueError(f'Step {t} common training goal-support SHA changed')
                if previous_action is not None and request['allocation_before'] != previous_action:
                    raise ValueError(f'Step {t}: learned action not applied as next allocation')
                previous_action = response['allocation']
                expected_pref = (item['target_preference'] if item['switch_step'] is not None and t >= 2
                                 else item['initial_preference'])
                if diag['active_preference_label'] != expected_pref:
                    raise ValueError(f'Step {t}: active preference mismatch')
                expected_switch = item['switch_step'] is not None and t == 2
                if (diag.get('switch_event') is not None) != expected_switch:
                    raise ValueError(f'Step {t}: switch event mismatch')
                if expected_switch:
                    ev = diag['switch_event']
                    if ev['goal_selection']['source_timestep'] != t or not ev['goal_selection']['joint_vector_observed_in_train']:
                        raise ValueError('Switch target must be whole TRAIN suffix RTG at this step')
                    if not diag['goal_source_is_achieved_train_suffix']:
                        raise ValueError('Switch target audit flag missing')
                predicted = int(diag['predicted_migrations'])
                realized = int(outcome['migrations'])
                if predicted != realized:
                    raise ValueError(f'Step {t}: realized {realized} vs predicted {predicted} migrations')
                from_alloc = int(migration_count(request['allocation_before'], response['allocation']))
                if from_alloc != realized:
                    raise ValueError(f'Step {t}: allocation migration count mismatch')
                if int(outcome['decision_index']) != t:
                    raise ValueError('Outcomes out of order')
                ttr_ms = 1000 * float(outcome['mean_ttr_s'])
                p95_ms = 1000 * float(outcome['p95_ttr_s'])
                cost = float(calc_cost(response['allocation'], cfg['cost_spec'],
                                       float(outcome['outcome_interval_duration_s']), 1000., 1024.)['cost_cu'])
                ids = tuple(int(z) for z in diag['joint_action_ids'])
                ttr.append(ttr_ms); p95.append(p95_ms); costs.append(cost); moves.append(realized)
                actions.append(ids); allocations.append(response['allocation'])
                decisions.append(dict(trajectory_id=tid, case=item['case'], seed=item['seed'],
                                      arm=item['arm'], model=item['model'], scenario=scenario, step=t,
                                      active_preference=expected_pref,
                                      switch_event=bool(expected_switch), action_ids=json.dumps(ids),
                                      migrations=realized, mean_ttr_ms=ttr_ms, p95_ttr_ms=p95_ms,
                                      cost_cu=cost))
            rows.append(dict(trajectory_id=tid, case=item['case'], seed=item['seed'],
                             model=item['model'], arm=item['arm'],
                             scenario=scenario, initial_preference=item['initial_preference'],
                             target_preference=item['target_preference'], switch_step=item['switch_step'],
                             pre_ttr_ms=sum(ttr[:2])/2, post_ttr_ms=sum(ttr[2:])/3,
                             post_mean_p95_ttr_ms=sum(p95[2:])/3, post_cost_cu=sum(costs[2:]),
                             pre_cost_cu=sum(costs[:2]), post_migrations=sum(moves[2:]),
                             total_migrations=sum(moves),
                             post_migrating_decisions=sum(1 for x in moves[2:] if x > 0),
                             foreground_mean_ttr_ms=float(aggregate[0]['mean_ttr_ms']),
                             foreground_p95_ttr_ms=float(aggregate[0]['p95_ttr_ms']),
                             actions=[list(x) for x in actions], allocations=allocations,
                             pre_switch_allocation_before=[x['request']['allocation_before'] for x in logs[:2]],
                             state_sha_before_switch=digest_json([(x['request']['state'], x['request']['allocation_before']) for x in logs[:2]]),
                             initial_rtg=logs[0]['response']['diagnostics']['remaining_goal_rtg_before_action'],
                             selected_switch_rtg=(logs[2]['response']['diagnostics']['remaining_goal_rtg_before_action']
                                                  if item['switch_step'] is not None else None)))
        except Exception as exc:
            issues.append(f'{tid}: {type(exc).__name__}: {exc}')
    # Derive paired comparisons without rejecting valid rollouts for independent-run
    # numerical state variation. If pre-switch actions/allocations/goals disagree,
    # report an unpaired comparison; do NOT claim a switch-caused effect.
    by_key = {(r['case'], r['scenario']): r for r in rows}
    comparisons = []
    for case in plan['cases']:
        for scenario in ('cost_to_latency', 'latency_to_cost'):
            switch = by_key.get((case, scenario))
            initial_pref = 'cost' if scenario == 'cost_to_latency' else 'latency'
            target_pref = 'latency' if initial_pref == 'cost' else 'cost'
            old = by_key.get((case, 'constant_' + initial_pref))
            target = by_key.get((case, 'constant_' + target_pref))
            if not switch or not old or not target:
                continue
            same_pre_actions = switch['actions'][:2] == old['actions'][:2]
            same_pre_allocs = (switch['pre_switch_allocation_before'] ==
                               old['pre_switch_allocation_before'])
            same_pre_states = switch['state_sha_before_switch'] == old['state_sha_before_switch']
            same_initial_goal = switch['initial_rtg'] == old['initial_rtg']
            replay_ok = same_pre_actions and same_pre_allocs and same_initial_goal
            post_changed = any(a != b for a, b in zip(switch['actions'][2:],old['actions'][2:]))
            primary = 'post_ttr_ms' if scenario == 'cost_to_latency' else 'post_cost_cu'
            delta = float(switch[primary])-float(old[primary])
            comparisons.append(dict(case=case, seed=switch['seed'], arm=switch['arm'],
                model=switch['model'], scenario=scenario,
                pre_switch_policy_replay_match=replay_ok,
                pre_switch_observation_exact_match=same_pre_states,
                pre_switch_actions_equal=same_pre_actions,
                pre_switch_allocations_equal=same_pre_allocs,
                initial_goal_equal=same_initial_goal,
                first_post_switch_action_changed=switch['actions'][2] != old['actions'][2],
                any_post_switch_action_changed=post_changed,
                post_switch_changed_steps=sum(a != b for a,b in zip(switch['actions'][2:],old['actions'][2:])),
                target_objective=primary,
                switched_primary=float(switch[primary]), initial_control_primary=float(old[primary]),
                target_control_primary=float(target[primary]),
                switched_minus_initial_control=delta,
                switched_minus_target_control=float(switch[primary])-float(target[primary]),
                improved_target_objective=(bool(replay_ok and post_changed and delta < -1e-10)),
                switched_post_ttr_ms=switch['post_ttr_ms'], initial_control_post_ttr_ms=old['post_ttr_ms'],
                target_control_post_ttr_ms=target['post_ttr_ms'],
                switched_post_cost_cu=switch['post_cost_cu'], initial_control_post_cost_cu=old['post_cost_cu'],
                target_control_post_cost_cu=target['post_cost_cu'],
                switched_post_migrations=switch['post_migrations'],
                initial_control_post_migrations=old['post_migrations'],
                target_control_post_migrations=target['post_migrations'],
                switched_actions=json.dumps(switch['actions']),
                initial_control_actions=json.dumps(old['actions']),
                target_control_actions=json.dumps(target['actions'])))
    from collections import defaultdict
    from statistics import mean, stdev
    group = defaultdict(list)
    for r in comparisons:
        group[(r['arm'],r['model'],r['scenario'])].append(r)
    aggregate_rows = []
    for (arm,model,scenario), cc in sorted(group.items()):
        cc = sorted(cc, key=lambda r:r['seed'])
        ok = [r for r in cc if r['pre_switch_policy_replay_match']]
        ds = [r['switched_minus_initial_control'] for r in ok]
        aggregate_rows.append(dict(arm=arm, model=model, scenario=scenario,
            n_seed_runs=len(cc), n_valid_paired=len(ok),
            n_post_action_changed=sum(bool(r['any_post_switch_action_changed']) for r in ok),
            n_objective_improved_with_action_change=sum(bool(r['improved_target_objective']) for r in ok),
            mean_primary_delta=(mean(ds) if ds else None),
            std_primary_delta=(stdev(ds) if len(ds)>1 else None),
            min_primary_delta=(min(ds) if ds else None),
            max_primary_delta=(max(ds) if ds else None),
            mean_post_migrations=(mean(r['switched_post_migrations'] for r in ok) if ok else None)))
    # Explicitly match B vs C for *the same optimizer seed and same scenario*.
    pair_lookup={(r['seed'],r['arm'],r['model'],r['scenario']): r for r in comparisons}
    bc_pairs = []
    for seed in plan['seeds']:
        for scenario in ('cost_to_latency','latency_to_cost'):
            b = pair_lookup.get((seed, 'B_scaled','dt_context1',scenario))
            c = pair_lookup.get((seed, 'C_diversified','dt_context1',scenario))
            if not b or not c:
                continue
            bc_pairs.append(dict(seed=seed,scenario=scenario,
                B_paired=b['pre_switch_policy_replay_match'],
                C_paired=c['pre_switch_policy_replay_match'],
                B_changed=b['any_post_switch_action_changed'],
                C_changed=c['any_post_switch_action_changed'],
                B_primary_delta=b['switched_minus_initial_control'],
                C_primary_delta=c['switched_minus_initial_control'],
                C_minus_B_primary_delta=(c['switched_minus_initial_control']-b['switched_minus_initial_control']
                                          if b['pre_switch_policy_replay_match'] and c['pre_switch_policy_replay_match'] else None),
                B_post_migrations=b['switched_post_migrations'],
                C_post_migrations=c['switched_post_migrations']))
    workload_note = 'W40-W46 is a previously consulted development workload, NOT a new test.'
    if plan["schema"] == PLAN_SCHEMA:
        first, last = plan["source_windows"][0], plan["source_windows"][-1]
        workload_note = f'{plan["holdout_block"]} is a temporal holdout covering source windows {first}–{last}.'
    report = dict(schema='stage510d2-multiseed-audit-v1', expected=len(plan['trajectories']),
                  valid=len(rows), issues=issues, cases=plan['cases'], seeds=plan['seeds'],
                  trajectories=rows, comparisons=comparisons,
                  aggregate_by_model_seed=aggregate_rows, B_C_paired_comparison=bc_pairs,
                  limitations=plan['limitations'],
                  notes=[workload_note,
                         'Post-switch TTR/p95 are unweighted means of three interval-level aggregates.',
                         'Post-switch cost sums costs of actual three decision intervals.',
                         'Post-switch foreground p95 is not available from phase aggregates.',
                         'Pre-switch numeric observations from independent runs may differ slightly.',
                         'Pre-switch actions, allocations, and goals must match for switch-control attribution.',
                         'If pre-switch behavior differs, comparison is reported unpaired, not attributed to switching.',
                         'Training seeds are not independent workload replicates; no confirmatory significance claims.',
                         'RTG training suffix support might not be achievable from current state.',
                         'An improved metric without an action change can be run-to-run noise.'])
    report_dir = args.report_dir
    if report_dir is None:
        if 'runtime_sources' not in plan:
            raise ValueError("Specify --report-dir to audit a historical campaign")
        report_dir = output / 'reports'
    elif 'runtime_sources' not in plan and under(report_dir, output):
        raise ValueError("Historical reports must be written outside the source campaign")
    write_json(report_dir / 'stage510d2_report.json', report)
    if rows:
        fields = [k for k in rows[0] if k not in
                  ('actions','allocations','pre_switch_allocation_before','initial_rtg','selected_switch_rtg')]
        write_csv(report_dir / 'stage510d2_trajectories.csv',rows,fields)
    if decisions:
        write_csv(report_dir / 'stage510d2_decisions.csv',decisions,list(decisions[0]))
    if comparisons:
        write_csv(report_dir / 'stage510d2_paired_comparisons.csv',comparisons,list(comparisons[0]))
    if aggregate_rows:
        write_csv(report_dir / 'stage510d2_aggregate_by_seed.csv',aggregate_rows,list(aggregate_rows[0]))
    if bc_pairs:
        write_csv(report_dir / 'stage510d2_BC_pairs.csv',bc_pairs,list(bc_pairs[0]))
    print(f'STAGE 5.10d.2 AUDIT: {len(rows)}/{len(plan["trajectories"])} valid, '
          f'issues={len(issues)}, paired comparisons={len(comparisons)} '
          f'(strict={sum(r["pre_switch_policy_replay_match"] for r in comparisons)})')
    for r in aggregate_rows:
        print(f'  {r["arm"]}:{r["model"]} {r["scenario"]}: '
              f'paired={r["n_valid_paired"]}/{r["n_seed_runs"]}, '
              f'changed={r["n_post_action_changed"]}, '
              f'improved={r["n_objective_improved_with_action_change"]}, '
              f'primary_delta={r["mean_primary_delta"]}')
    if issues and not args.allow_incomplete:
        raise SystemExit(2)


def digest_json(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode('utf8')).hexdigest()


BLOCKS = ('H1', 'H2')
EXPECTED = {'H1': [57,58,59,60,61,62,63], 'H2':[293,294,295,296,297,298,299]}
STAGE = 'stage511c-temporal-holdout-v1'


def require(cond, message):
    if not cond:
        raise ValueError(message)


def validate_materialization(holdouts, *, relative_paths=False):
    report_file = holdouts / 'stage511b_materialization_report.json'
    require(report_file.is_file(), f'Missing report: {report_file}')
    report = read_json(report_file)
    require(report.get('schema') == 'stage511b-materialized-holdout-workloads-v1', 'Wrong materialization schema')
    require(report.get('status') == 'requests_generated_not_yet_kubetwin_audited', 'Wrong source status')
    require(report.get('model_checkpoint_status') == 'NOT_READ_OR_MODIFIED', 'Unexpected checkpoint change')
    blocks = {b['id']:b for b in report['blocks']}
    require(set(blocks) == set(BLOCKS), 'Expected H1 and H2 only')
    seen = set()
    validated = {}
    for block in BLOCKS:
        b=blocks[block]; folder=holdouts / block
        wm_path=folder / 'workload_metadata.json'
        summary_path=folder / 'generation_summary.json'
        require(wm_path.is_file() and summary_path.is_file(), f'{block}: metadata/summary missing')
        wm, summary=read_json(wm_path),read_json(summary_path)
        require(wm.get('split')=='test_temporal_holdout',f'{block}: split changed')
        win=wm.get('source_windows')
        require(win==EXPECTED[block] == b.get('source_window_indices'), f'{block}: non-predeclared windows')
        require(not (seen & set(win)),f'{block}: overlapping holdout windows')
        seen.update(win)
        require(wm.get('horizon')==5 and wm.get('decision_times_s') == [122.,182.,242.,302.,362.], f'{block}: wrong decision schedule')
        require(wm.get('warmup_s')==62 and wm.get('cooldown_s')==5 and wm.get('simulation_end_s')==427, f'{block}: wrong timing')
        require(wm.get('predecision_windows')==2 and wm.get('window_seconds')==60, f'{block}: wrong source interval')
        require(wm.get('phase_modulation',{}).get('type') == 'synthetic_mix_shift_calibration', f'{block}: mix missing')
        require(int(summary['generated_requests']) == int(wm['generated_requests']) == int(b['generated_requests']),f'{block}: request count mismatch')
        require(int(summary['reassigned_requests'])==int(wm['phase_modulation']['reassigned_requests']),f'{block}: mix mismatch')
        require(len(summary['per_window'])==7 and sum(int(x['raw_requests']) for x in summary['per_window'])==b['generated_requests'],f'{block}: count by window mismatch')
        for name in ('request_csv','operating_profile','segment_window_plan'):
            path=holdouts / b[name+'_relpath']
            require(path.is_file() and path.is_relative_to(folder), f'{block}: invalid {name} path')
            require(digest(path)==b[name+'_sha256'],f'{block}: SHA mismatch for {name}')
        req=holdouts / b['request_csv_relpath']
        with req.open('r',encoding='utf8') as f:
            require(f.readline().rstrip('\r\n')=='generation_time,workflow_type_id,customer_id',f'{block}: request CSV schema changed')
        plan=read_csv(holdouts / b['segment_window_plan_relpath'])
        require(len(plan)==7 and [int(r['source_window_index']) for r in plan]==win, f'{block}: plan windows inconsistent')
        meta_files=wm['files']
        for field, key in [('request_csv','request_csv_relpath'),('operating_profile','operating_profile_relpath'),('segment_window_plan','segment_window_plan_relpath')]:
            recorded = Path(meta_files[field])
            if relative_paths:
                require(not recorded.is_absolute() and ".." not in recorded.parts,
                        f'{block}: invalid relative metadata path')
                recorded = holdouts / recorded
            require(recorded.resolve() == (holdouts / b[key]).resolve(), f'{block}: metadata path does not match actual file')
        validated[block] = {'metadata':wm, 'report_block':b, 'request_path':req,
                             'metadata_path':wm_path,'summary_path':summary_path}
    return report_file,report,validated


def verify_original_template(template):
    """Intentionally use Stage 5.10d.2's existing strict integrity checker."""
    plan=validate_plan(template)
    require(plan['expected_rollouts']==72 and len(plan['trajectories'])==72,
            'Expected the original frozen 72-run protocol')
    require(plan['workload_role']=='development_only', 'Not the original W40–W46 template')
    require(plan['seeds']==list(SEEDS), 'Unexpected seeds')
    require(len(plan['cases']) == 18, 'Unexpected checkpoint selection')
    require(len({(r['case'],r['scenario']) for r in plan['trajectories']})==72,'Duplicate template cases')
    return plan


def create_block_plan(*, block, info, source, old_plan, output, report_file, report):
    folder=output / block
    require(not folder.exists(),f'Output already exists: {folder}')
    tid_map={}
    generated={}
    src_to_new={}
    new_cases=[]
    for r in old_plan['trajectories']:
        oldid=r['trajectory_id']
        newtid = oldid.replace('v2b510d2_',f'v2b511c_{block}_',1)
        require(newtid!=oldid and newtid not in tid_map.values(),f'Invalid trajectory name {oldid}')
        tid_map[oldid]=newtid
        cfg=read_json(source / 'configs' / f'{oldid}.json')
        sched=read_json(source / 'schedules' / f'{oldid}.json')
        rows=read_csv(source / 'manifests' / f'{oldid}.csv')
        require(len(rows)==1,f'{oldid}: template should contain one manifest row')
        manifest=rows[0]
        require(cfg.get('goal_selection') == 'shared_A_train_joint_RTG_support' and cfg.get('goal_protocol')=='support_reanchor_v1',f'{oldid}: unexpected goal protocol')
        require(int(manifest['horizon'])==5 and float(manifest['first_decision_s'])==122. and float(manifest['decision_interval_s'])==60.,f'{oldid}: incompatible schedule')
        require(len(sched.get('actions',[]))==5, f'{oldid}: wrong placeholder count')
        cfg['stage511c_holdout']={'role':'temporally_held_out_within_same_Alibaba_trace_family',
                                'block':block,'source_windows':info['metadata']['source_windows'],
                                'workload_request_sha256':info['report_block']['request_csv_sha256'],
                                'stage510d2_template_id':oldid,
                                'no_retraining':True,
                                'synthetic_mix_shift':True,
                                'mdn_out_of_range_count_of_28': info['report_block']['outside_old_MDN_rate_range_count_of_28']}
        cfg['stage59b_provenance']=dict(cfg.get('stage59b_provenance',{}),exploratory_test=False,
                                        stage511c_holdout=block,template_stage510d2_id=oldid)
        sched['metadata']['behavior']=newtid
        sched['metadata']['stage']='Stage 5.11c temporally held-out evaluation'
        sched['metadata']['holdout_block']=block
        for i,a in enumerate(sched['actions']):
            a['name']=f'{newtid}_placeholder_{i:02d}'
        manifest.update(trajectory_id=newtid, behavior=newtid,
                        segment_id=info['metadata']['segment_id'],
                        source_start_window=str(info['metadata']['source_windows'][0]),
                        source_end_window=str(info['metadata']['source_windows'][-1]),
                        split='test', # campaign runner's existing 'test' split, provenance clarified in plan
                        request_seed=str(info['metadata']['request_seed']),
                        request_csv_path=str(info['request_path'].resolve()),
                        workload_metadata_path=str(info['metadata_path'].resolve()),
                        workload_instance_id=f'stage511b_{block}_{info["metadata"]["segment_id"]}_mix_strong',
                        block_id=('0' if block=='H1' else '1'),
                        block_dir=str((info['request_path'].parent).resolve()),
                        block_campaign_manifest_path='',
                        schedule_path=str((folder / 'schedules' / f'{newtid}.json').resolve()))
        # Reuse the same initial allocation / seed across all cases.
        require(bool(manifest['initial_allocation_path']), f'{oldid}: initial allocation missing')
        cfg_path=folder / 'configs' / f'{newtid}.json'
        schedule_path=folder / 'schedules' / f'{newtid}.json'
        manifest_path=folder / 'manifests' / f'{newtid}.csv'
        write_json(cfg_path,cfg)
        write_json(schedule_path,sched)
        write_csv(manifest_path,[manifest],list(rows[0]))
        for path in (cfg_path,schedule_path,manifest_path):
            generated[str(path.relative_to(folder))]=digest(path)
        item=dict(r,trajectory_id=newtid,source_stage510d2_template_id=oldid,holdout_block=block)
        new_cases.append(item)
        src_to_new[newtid]=manifest
    require(len(src_to_new)==72 and len(new_cases)==72, 'Incomplete block')
    pair=set((r['request_seed'],r['initial_seed'],r['workload_instance_id'],r['initial_global_action_id'],r['initial_allocation_path']) for r in src_to_new.values())
    require(len(pair)==1,f'{block}: not all cases paired on input and initial allocation')
    init=next(iter(src_to_new.values()))
    pair_keys=dict(old_plan['source_stage56_pairing'])
    pair_keys.update(request_seed=init['request_seed'],initial_seed=init['initial_seed'],
                     initial_global_action_id=init['initial_global_action_id'],
                     workload_instance_id=init['workload_instance_id'],
                     request_csv_path=init['request_csv_path'],
                     workload_metadata_path=init['workload_metadata_path'])
    # Only input files actually needed by the new runs are sealed. The Stage 5.6
    # plan is still a frozen *template* for configurations, not the workload.
    external={}
    for r in src_to_new.values():
        for key in ('initial_allocation_path','initial_placement_metadata_path'):
            val=r.get(key)
            if val:
                path=Path(val)
                require(path.is_file(),f'Missing {key}: {path}')
                external[str(path)]=digest(path)
    for name in ('request_csv','operating_profile','segment_window_plan'):
        path=info['request_path'].parent / (name + '.csv')
        # The actual request filename is requests.csv, not request_csv.csv.
        if name=='request_csv':path=info['request_path']
        require(path.is_file(),f'Missing holdout file {path}')
        external[str(path)]=digest(path)
    external[str(info['metadata_path'])]=digest(info['metadata_path'])
    external[str(info['summary_path'])]=digest(info['summary_path'])
    external[str(report_file)]=digest(report_file)
    for r in new_cases:
        tid=r['trajectory_id']; cfg=read_json(folder/'configs'/f'{tid}.json')
        for key in ('checkpoint','train_npz','feasibility_config','stage59b_common_train_npz'):
            p=Path(cfg[key]);require(p.is_file(),f'Missing frozen dependency {p}')
            external[str(p)]=digest(p)
    require(Path(old_plan['base_conf']).is_file(),'Missing frozen base conf')
    external[str(Path(old_plan['base_conf']))]=digest(old_plan['base_conf'])
    template_path = source / "stage510d2_plan.json"
    external[str(template_path)] = digest(template_path)
    p=dict(old_plan)
    p.update(runtime_provenance())
    p.update(schema='stage510d2-multiseed-closed-loop-v1',
             exploratory=False,workload_role='test_temporal_holdout',
             expected_rollouts=72,trajectories=new_cases,
             source_stage56_pairing=pair_keys,
             sealed_generated=generated,sealed_external=external,
             limitations=['H1/H2 are disjoint temporal holdouts from the SAME Alibaba trace family, not external deployment replication',
                          'Stage 5.10d.2 configs/schedules reused only as frozen templates; W40-W46 request CSV is NOT used',
                          'MDN extrapolates beyond some original workload-rate training support; QoS fidelity is not established for these windows',
                          'Two source workload blocks are NOT 144 statistically independent workloads',
                          'Mix_strong is a synthetic workflow mix modulation, not Alibaba-observed route switching',
                          'Training seeds are not independent workload realizations',
                          'Hold/Switch pre-switch actions and allocations must be compared before attributing improvements',
                          'Foreground QoS is phase-based, not independently post-switch-resolved'])
    p['stage511c_provenance']=dict(schema=STAGE,block=block,
                                 selection_method='first_and_last_temporally_eligible_before_any_policy_outcome',
                                 stage510d2_template=str((source/'stage510d2_plan.json').resolve()),
                                 stage510d2_template_sha256=digest(source/'stage510d2_plan.json'),
                                 stage511b_report_sha256=digest(report_file),
                                 source_windows=info['metadata']['source_windows'],
                                 request_csv_sha256=info['report_block']['request_csv_sha256'],
                                 source_trace_family='Alibaba microservices v2021',
                                 synthetic_mix_shift=True,
                                 mdn_out_of_range_count_of_28=info['report_block']['outside_old_MDN_rate_range_count_of_28'])
    write_json(folder / 'stage510d2_plan.json',p)
    # Exercise exactly the validator later used by `run` and `audit`.
    validate_plan(folder)
    return {'block':block,'directory':str(folder),'requests':info['report_block']['generated_requests'],
            'request_sha256':info['report_block']['request_csv_sha256'],
            'source_windows':info['metadata']['source_windows'],
            'prepared_rollouts':len(new_cases),
            'plan_sha256':digest(folder/'stage510d2_plan.json')}


def prepare_holdout(args):
    template=args.stage510d2_dir.resolve(strict=True)
    holdouts=args.holdout_dir.resolve(strict=True)
    output=args.output_dir.resolve()
    require(not output.exists(),'Output directory must be new')
    require(not any(under(output,x) or under(x,output) for x in (template,holdouts)),
            'Output must be outside source trees')
    old=verify_original_template(template)
    report_file, report, infos=validate_materialization(holdouts)
    result=[]
    output.mkdir(parents=True)
    for block in BLOCKS:
        result.append(create_block_plan(block=block,info=infos[block],source=template,
                                       old_plan=old,output=output,report_file=report_file,report=report))
    write_json(output/'stage511c_preparation_report.json',{
        'schema':STAGE, 'status':'prepared_no_kubetwin_runs',
        'source_materialization_report_sha256':digest(report_file),
        'template_plan_sha256':digest(template/'stage510d2_plan.json'),
        'blocks':result,'total_rollouts':sum(x['prepared_rollouts'] for x in result),
        'model_training_performed':False,
        'independence_note':'Two source-time holdouts from one trace family; no external deployment validation'})
    print('STAGE 5.11c PREPARED: H1=72, H2=72, total=144; NO simulations executed')
    print('H1:',output/'H1')
    print('H2:',output/'H2')
    print('Check source hashes and perform one H1 smoke rollout using evaluate.py run')


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    prepare_parser = sub.add_parser("prepare", help="Seal a development or temporal holdout campaign")
    kinds = prepare_parser.add_subparsers(dest="workload", required=True)
    pre = kinds.add_parser("development", help="Build the 72-run development campaign")
    pre.add_argument('--stage56-dir', type=Path, required=True)
    pre.add_argument('--dataset-root', type=Path, required=True)
    pre.add_argument('--checkpoints-root', type=Path, required=True)
    pre.add_argument('--feasibility-config', type=Path, required=True)
    pre.add_argument('--output-dir', type=Path, required=True)
    pre.add_argument('--device', choices=('cpu','auto','cuda'), default='cpu')
    pre.add_argument('--seeds', type=int, nargs='+', default=list(SEEDS))
    runp = sub.add_parser('run', help='Invoke the existing KubeTwin campaign runner; dry-run by default')
    runp.add_argument('--output-dir', type=Path, required=True)
    runp.add_argument('--kubetwin-root', type=Path, required=True)
    runp.add_argument('--allocation-runner', type=Path)
    runp.add_argument('--pipeline-dir', type=Path, required=True)
    runp.add_argument('--campaign-runner', type=Path, default=Path('run_scaling_campaign_v1.py'))
    runp.add_argument('--worker-python', required=True)
    runp.add_argument('--case', choices=tuple(case_key(seed,a,m) for seed in SEEDS for a,m in CASES),
                      action='append', default=[])
    runp.add_argument('--seed', type=int, choices=SEEDS, action='append', default=[])
    runp.add_argument('--scenario', choices=SCENARIOS, action='append', default=[])
    runp.add_argument('--max-trajectories', type=int, default=0)
    runp.add_argument('--execute', action='store_true')
    auditp = sub.add_parser('audit', help='Audit runs and paired switch effects')
    auditp.add_argument('--output-dir', type=Path, required=True)
    auditp.add_argument('--allow-incomplete', action='store_true')
    auditp.add_argument("--report-dir", type=Path, help="Separate report directory for historical results")
    holdout = kinds.add_parser("holdout", help="Build the H1 and H2 campaigns")
    holdout.add_argument("--stage510d2-dir", type=Path, required=True,
                         help="Sealed development campaign used as the configuration template")
    holdout.add_argument("--holdout-dir", type=Path, required=True)
    holdout.add_argument("--output-dir", type=Path, required=True)
    pre.set_defaults(handler=prepare_development)
    holdout.set_defaults(handler=prepare_holdout)
    add_prepare_command(kinds)
    runp.set_defaults(handler=run)
    auditp.set_defaults(handler=audit)
    from noms_2027_scripts import _fixed_state
    _fixed_state.configure_parser(sub.add_parser("fixed-state", help="Screen policy sensitivity at fixed states"))
    args = p.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    main()
