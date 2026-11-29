"""Prepare, run and audit v2b preference data collection suites."""

from __future__ import annotations

import collections
import hashlib
import json
import os
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

from noms_2027_scripts._policy_worker import PreferenceBehavior, validate_preference
from noms_2027_scripts._common import (
    digest as sha, historical_source, python_executable, read_csv, read_json, under, write_csv,
    write_json as dump,
)
from noms_2027_scripts._metrics import read_trajectory
from noms_2027_scripts._placement import (
    SERVICES, DOMAINS, ConditionalFeasibility, catalogs_for, input_path,
    parse_federation, parse_service_specs, caps_from_federation, migration_count,
    validate_allocation,
)

WORKER = Path(__file__).with_name("_policy_worker.py")


def selection(s):
    if s:
        result=[]
        for text in s:
            label,sep,values=text.partition(':')
            if not sep or not label or not label.replace('_','').isalnum():
                raise ValueError('Use label:w_latency,w_cost,w_migrations')
            result.append((label,validate_preference([float(x) for x in values.split(',')])))
    if len(set(name for name,_ in result))!=len(result):raise ValueError('Duplicate preference labels')
    if not result:raise ValueError('No preferences')
    return result


def load_profile(source):
    m=source/'materialized_manifest_stage4.csv'
    c=source/'alibaba_placement_v2a.conf'
    for p in (m,c):
        if not p.is_file():raise FileNotFoundError(p)
    text=c.read_text();_,fed=parse_federation(text)
    requests,replicas=parse_service_specs(text)
    capacities=caps_from_federation(fed)
    rows=read_csv(m)
    templates={}
    for row in rows:
        if row['behavior']!='v2b4_static_stay':continue
        if row['split'] not in ('train','validation'):
            raise ValueError('Test/unknown split forbidden')
        if int(row['source_end_window'])>=40:
            raise ValueError('W40-W49 sealed test windows cannot be used')
        bid=int(row['block_id'])
        if bid in templates: raise ValueError(f'Duplicate template block {bid}')
        templates[bid]=row
    if not templates:raise ValueError('No eligible static_stay templates')
    return m,c,requests,replicas,capacities,templates


# Stage 5.1 block 000 was sealed before the Stage 5.2 initial-allocation
# feasibility patch. Newer Stage 5.1 blocks (001/002) were sealed after it.
# These SHA-256 fingerprints were verified against the original package and
# the supplied patch package. Do not extend this allow-list casually.
_V2A_INITIAL_SHA256 = 'e097b8a931519a5474a4d6bc73b0b3fecd77927e0821100bfc942013d837bc2f'
_V2A_AUTO_FIX_SHA256 = '6882376976fa2f78231952516eb1bedd5cb8a60551df34dcb87285aa8aa11959'


def seal(out: Path, *, accept_known_v2a_transition=False,
                                accepted=None):
    """Read-only sealed-file check; permit exactly one known historical code change.

    The prior digest must match the pre-fix v2a code and the current digest
    must match our verified projection patch. ALL OTHER sealed entries must
    still match, including workloads, initial allocations, policy configs,
    training/worker/reward source code, schedules and manifests.
    """
    out = Path(out).absolute()
    meta = json.loads((out/'suite.json').read_text(encoding='utf8'))
    if meta.get('schema') != 'kubetwin-v2b51-preference-coverage':
        raise RuntimeError(f'Not a Stage 5.1 sealed suite: {out}')
    recorded = meta['sealed_files']
    for file_path, original_digest in recorded.items():
        f = Path(file_path) if 'policy_worker' in meta else historical_source(file_path)
        if not f.is_file():
            raise RuntimeError(f'Stage5 prepared input missing: {f}')
        current_digest=sha(f)
        if current_digest == original_digest:
            continue
        allow=(accept_known_v2a_transition
               and f.name == 'environment_v2a.py'
               and f.parent.name == 'environment_v2a'
               and original_digest == _V2A_INITIAL_SHA256
               and current_digest == _V2A_AUTO_FIX_SHA256)
        if not allow:
            raise RuntimeError(f'Stage5 prepared input changed: {f} '
                               f'(sealed={original_digest}, current={current_digest}). '
                               'Only the explicitly verified initial-allocation patch can be accepted.')
        event={'suite':str(out), 'path':file_path,
               'sealed_sha256':original_digest,'current_sha256':current_digest,
               'reason':'known v2a initial allocation feasibility patch; no historical rollout modified'}
        if accepted is not None and event not in accepted:
            accepted.append(event)
    return meta


def audited_rows(out, *, accept_known_v2a_transition=False, accepted=None):
    suite = seal(out, accept_known_v2a_transition=accept_known_v2a_transition, accepted=accepted)
    rows = read_csv(out / "materialized_manifest_stage5.csv")
    summaries=[];dataset=[];issues=[]
    for row in rows:
        name=row['trajectory_id'];behavior=row['behavior']
        folder=out/'runs'/behavior/name
        logpath=folder/'placement_controller/policy_inference.jsonl'
        ctlpath=folder/'placement_controller/placement_decisions.csv'
        statuspath=out/'runs'/behavior/'campaign_status_v1.csv'
        if not logpath.is_file() or not ctlpath.is_file() or not statuspath.is_file():
            issues.append(f'{name}: missing online inference logs');continue
        try:
            statuses=[r for r in read_csv(statuspath) if r['trajectory_id']==name]
            if len(statuses)!=1 or statuses[0]['status']!='completed' or int(statuses[0]['transitions'])!=int(row['horizon']):
                raise ValueError('Campaign status does not confirm a completed trajectory')
            log=[json.loads(x) for x in logpath.read_text().splitlines() if x.strip()]
            decisions=read_csv(ctlpath)
            transitions=read_csv(folder/'dataset/transition_v1/transition_v1.csv')
            conf=json.loads(Path(suite['config_by_trajectory'][name]).read_text())
            n=int(row['horizon']);pw=validate_preference(conf['preference'])
            if len(log)!=n or len(decisions)!=n or len(transitions)!=n:raise ValueError('Decision count mismatch')
            measured,spec=read_trajectory(folder,1000.,1024.,1.)
            cat=catalogs_for(conf['replicas'])
            masker=ConditionalFeasibility(conf['replicas'],conf['requests'],conf['capacities'])
            all_actions=[]
            for i,(obj,dec,tr,m) in enumerate(zip(log,decisions,transitions,measured)):
                request,response=obj['request'],obj['response']
                if not response.get('ok') or request['step']!=i or response['step']!=i:
                    raise ValueError(f'Bad worker exchange step {i}')
                target=response['allocation']
                if target!=json.loads(dec['target_allocation_json']) or target!=json.loads(dec['allocation_after_json']):
                    raise ValueError(f'Action mismatch step {i}')
                before=json.loads(dec['allocation_before_json'])
                if request['allocation_before']!=before:raise ValueError('Worker input/state mismatch')
                validate_allocation(target,conf['replicas'],conf['requests'],conf['capacities'])
                if int(dec['migrations'])!=migration_count(before,target):raise ValueError('Migration mismatch')
                if not dec['action_name'].startswith('policy_pref_feasible_'):
                    raise ValueError('Online worker was not active')
                dg=response['diagnostics']
                if dg['preference']!=pw or dg['preference_label']!=conf['preference_label']:
                    raise ValueError('Preference mismatch')
                ids=[next(k for k,a in enumerate(cat[s]) if a==target[s]) for s in SERVICES]
                if ids!=dg['joint_action_ids']:raise ValueError('Joint action ID mismatch')
                if not masker.check_joint(ids):raise ValueError('Infeasible autoregressive action IDs')
                all_actions.append(tuple(ids))
                record={'trajectory_id':name,'behavior':behavior,'split':row['split'],
                        'block_id':int(row['block_id']),'timestep':i,
                        'preference_latency':pw[0],'preference_cost':pw[1],
                        'preference_migrations':pw[2],
                        'action_ids':ids,
                        'state':[float(tr[k]) for k in tr if k.startswith('state_') and k not in ('state_time_s',)],
                        'reward_vector':[m['reward_latency_s'],m['reward_cost_cu'],m['reward_migrations']],
                        'rtg_vector':[m['rtg_latency_s'],m['rtg_cost_cu'],m['rtg_migrations']],
                        'measured_mean_ttr_s':m['mean_ttr_s'],'cost_cu':m['cost_cu'],
                        'migrations':m['migrations'],'terminal':str(tr['terminal']).lower()=='true'}
                dataset.append(record)
            summaries.append({'trajectory_id':name,'behavior':behavior,'block_id':int(row['block_id']),
                'preference_label':conf['preference_label'],
                'preference':pw,'steps':n,'unique_actions':len(set(all_actions)),
                'total_migrations':sum(int(d['migrations']) for d in decisions),
                'mean_ttr_ms':1000*sum(m['mean_ttr_s'] for m in measured)/n,
                'cost_total_cu':sum(m['cost_cu'] for m in measured)})
        except Exception as exc:
            issues.append(f'{name}: {type(exc).__name__}: {exc}')
    return summaries,dataset,issues


# Diagnostic grid, not a train/test split of the preference domain.
GRID = (
    ('latency', (0.90, 0.05, 0.05)),
    ('cost', (0.05, 0.90, 0.05)),
    ('migration', (0.05, 0.05, 0.90)),
    ('latency_cost', (0.60, 0.30, 0.10)),
    ('latency_migration', (0.60, 0.10, 0.30)),
    ('cost_migration', (0.10, 0.60, 0.30)),
    ('balanced', (0.34, 0.33, 0.33)),
)


def grid(args):
    if args.preference:
        return selection(args.preference)
    return [(label, validate_preference(weights)) for label, weights in GRID[:args.max_preferences]]


def _seed(master: int, block: int, label: str, replica: int) -> int:
    raw = f'stage51|{master}|{block}|{label}|{replica}'.encode()
    return int(hashlib.sha256(raw).hexdigest()[:8], 16)


def prepare(args):
    source = args.source_dir.absolute()
    out = args.output_dir.absolute()
    if out == source or source in out.parents:
        raise ValueError('Output must not be inside its source profile')
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f'Output must be new and empty: {out}')
    if args.max_blocks <= 0 or args.replicas_per_preference <= 0:
        raise ValueError('Blocks and behavioral replicas must be positive')
    if args.max_preferences < 1 or args.max_preferences > len(GRID):
        raise ValueError('--max-preferences must be between 1 and 7')
    prefs = grid(args)
    source_manifest, base_conf, requests, replicas, caps, templates = load_profile(source)
    available = sorted(templates)
    blocks = available
    if args.only_block:
        missing = set(args.only_block) - set(available)
        if missing:
            raise ValueError(f'Requested block IDs not in source: {sorted(missing)}')
        blocks = [bid for bid in available if bid in args.only_block]
    blocks = blocks[:args.max_blocks]
    if len(blocks) < args.min_blocks:
        raise ValueError(f'Only {len(blocks)} blocks in source profile; requested at least {args.min_blocks}. '
                         'First prepare the upstream Stage 4.1 profile with more source blocks.')
    if not blocks:
        raise ValueError('No source blocks selected')
    # Fail before creating files for inappropriate experiment settings.
    PreferenceBehavior(dict(preference=prefs[0][1], preference_label=prefs[0][0],
        replicas=replicas, requests=requests, capacities=caps, behavior_seed=0,
        candidates=args.candidates, exploration_probability=args.exploration_probability,
        temperature=args.temperature))
    out.mkdir(parents=True, exist_ok=True)
    rows, cfgs, sealed = [], {}, {}
    for block in blocks:
        src = templates[block]
        schedule_path = input_path(src['schedule_path'], source_manifest)
        initial_path = input_path(src['initial_allocation_path'], source_manifest)
        workload_path = input_path(src['request_csv_path'], source_manifest)
        workload_meta = input_path(src['workload_metadata_path'], source_manifest)
        for path in (schedule_path, initial_path, workload_path, workload_meta):
            if not path.is_file():
                raise FileNotFoundError(path)
            sealed[str(path)] = sha(path)
        initial = json.loads(initial_path.read_text())
        validate_allocation(initial, replicas, requests, caps)
        schedule = json.loads(schedule_path.read_text())
        if not isinstance(schedule.get('actions'), list) or len(schedule['actions']) != int(src['horizon']):
            raise ValueError(f'Invalid schedule horizon for block {block}')
        for label, weights in prefs:
            for rep in range(args.replicas_per_preference):
                behavior = f'v2b51_pref_{label}_r{rep}_b{block:04d}'
                traj = behavior  # one trajectory per behavior directory avoids runner status collisions
                seed = _seed(args.seed, block, label, rep)
                sched = json.loads(json.dumps(schedule))
                sched.setdefault('metadata', {}).update({
                    'stage':'5.1', 'behavior':behavior, 'preference':weights,
                    'online_behavior_worker':True,
                    'note':'Static schedule is placeholder, actions chosen causally online'})
                for step, action in enumerate(sched['actions']):
                    action['name'] = f'{behavior}_placeholder_{step:02d}'
                    action['allocation'] = initial
                sched_path = out/'schedules'/f'{traj}.json'
                dump(sched_path, sched)
                config_path = out/'configs'/f'{traj}.json'
                dump(config_path, {
                    'algorithm':'pref_feasible', 'preference_label':label, 'preference':weights,
                    'requests':requests, 'replicas':replicas, 'capacities':caps,
                    'behavior_seed':seed, 'candidates':args.candidates,
                    'exploration_probability':args.exploration_probability,
                    'temperature':args.temperature,
                    'behavior_replica':rep, 'block_id':block,
                    'note':'Heuristic proxy policy, NOT an offline-trained agent or Pareto-optimal expert'})
                cfgs[traj] = str(config_path)
                row = dict(src)
                row.update({
                    'trajectory_id':traj, 'behavior':behavior, 'behavior_replica':str(rep),
                    'behavior_seed':str(seed), 'schedule_path':str(sched_path),
                    'initial_allocation_path':str(initial_path),
                    'request_csv_path':str(workload_path),
                    'workload_metadata_path':str(workload_meta),
                    'action_plan_path':'', 'total_planned_migrations':'',
                    'mean_proxy_cost_s':'', 'final_proxy_cost_s':''})
                if row.get('initial_placement_metadata_path'):
                    row['initial_placement_metadata_path'] = str(input_path(row['initial_placement_metadata_path'],source_manifest))
                rows.append(row)
    manifest = out/'materialized_manifest_stage5.csv'
    write_csv(manifest, rows, list(templates[blocks[0]]))
    sealed[str(source_manifest)] = sha(source_manifest)
    sealed[str(base_conf)] = sha(base_conf)
    # Pin every code dependency affecting actions / dataset and every prepared input.
    modules = [Path(__file__), WORKER]
    modules.extend(Path(__file__).with_name(name) for name in
                   ("_placement.py", "_metrics.py", "_common.py"))
    for module in modules:
        sealed[str(module.absolute())] = sha(module)
    for path in (out/'configs').glob('*.json'):
        sealed[str(path)] = sha(path)
    for path in (out/'schedules').glob('*.json'):
        sealed[str(path)] = sha(path)
    sealed[str(manifest)] = sha(manifest)
    dump(out/'suite.json', {
        'schema':'kubetwin-v2b51-preference-coverage', 'source':str(source),
        'source_manifest':str(source_manifest), 'base_conf':str(base_conf),
        'blocks':blocks, 'available_source_blocks':available,
        'preferences':[{'label':label,'weights':weights} for label,weights in prefs],
        'replicas_per_preference':args.replicas_per_preference,
        'config_by_trajectory':cfgs, 'sealed_files':sealed, 'policy_worker':str(WORKER),
        'warning':'Synthetic traces; offline preflight is NOT rollout; W40–W49 excluded; '
                  'preference grid is diagnostic, not an OOD evaluation split'})
    print(f'Prepared {len(blocks)} blocks × {len(prefs)} preferences × '
          f'{args.replicas_per_preference} behavioral seeds = {len(rows)} trajectories')
    if len(blocks) < args.max_blocks:
        print(f'NOTE: source profile has only {len(blocks)} eligible blocks; '
              'generate additional upstream profile blocks before a 2-block pilot.')
    print(f'Output: {out}')


def _source_snapshots(source: Path, blocks, max_snapshots_per_policy: int):
    """Use snapshots *recorded* on static baselines; never synthesize outcomes."""
    selected = []
    for block in blocks:
        n = 0
        for policy in ('v2b4_static_stay', 'v2b4_static_load_priority'):
            run = source/'runs'/policy/f'{policy}_block{block:04d}'
            path = run/'placement_controller'/'placement_decisions.csv'
            if not path.is_file():
                continue
            for row in read_csv(path)[:max_snapshots_per_policy]:
                state = json.loads(row['state_json'])
                before = json.loads(row['allocation_before_json'])
                selected.append((block, policy, int(row['decision_index']), state, before))
                n += 1
        if not n:
            raise RuntimeError(f'No recorded static policy decision snapshots for block {block} in {source}. '
                               'Run Stage 4.1 static stay/load first, or use a block with completed logs.')
    return selected


def preflight(args):
    out = args.output_dir.absolute()
    suite = seal(out)
    if "policy_worker" not in suite:
        raise ValueError("Prepare a new suite before running preflight")
    snapshots = _source_snapshots(Path(suite['source']), suite['blocks'], args.snapshots_per_policy)
    rows = read_csv(out/'materialized_manifest_stage5.csv')
    results = []
    for row in rows:
        traj = row['trajectory_id']
        cfg = json.loads(Path(suite['config_by_trajectory'][traj]).read_text())
        for block, source_policy, step, state, before in snapshots:
            if block != int(row['block_id']):
                continue
            # Independent one-step queries. Do NOT treat these as a counterfactual trajectory:
            # observed state evolves under *source* policy, not under the proposed action.
            conf = dict(cfg)
            conf['behavior_seed'] = _seed(int(cfg['behavior_seed']), block,
                f'{source_policy}|{step}', int(cfg['behavior_replica']))
            agent = PreferenceBehavior(conf)
            response = agent.infer({'step':0, 'state':state, 'allocation_before':before})
            diagnostics = response['diagnostics']
            action = diagnostics['joint_action_ids']
            results.append({
                'block_id':block, 'trajectory_id':traj, 'preference_label':cfg['preference_label'],
                'replica':cfg['behavior_replica'], 'source_policy':source_policy,
                'source_decision':step, 'joint_action_ids':json.dumps(action,separators=(',',':')),
                'joint_action_key':':'.join(map(str, action)),
                'expected_migrations':diagnostics['proxy']['migrations'],
                'candidate_count':diagnostics['candidate_count'],
                'proxy_score':round(diagnostics['proxy_score'],8),
                'exploration_chosen':int(diagnostics['exploration_chosen'])})
    if not results:
        raise RuntimeError('No preflight samples')
    target = out/'reports'
    target.mkdir(exist_ok=True,parents=True)
    columns = list(results[0])
    write_csv(target/'stage51_preflight_actions.csv',results,columns)
    global_counts = collections.Counter(r['joint_action_key'] for r in results)
    summaries = []
    by_group = collections.defaultdict(list)
    for row in results:
        by_group[(row['block_id'],row['preference_label'])].append(row)
    for (block,label),records in sorted(by_group.items()):
        counts = collections.Counter(r['joint_action_key'] for r in records)
        summaries.append({
            'block_id':block, 'preference_label':label, 'queries':len(records),
            'distinct_joint_actions':len(counts),
            'dominant_action_fraction':max(counts.values())/len(records),
            'mean_predicted_migrations':sum(int(r['expected_migrations']) for r in records)/len(records),
            'actions':dict(counts)})
    # Attribute action changes to preferences by pairing the SAME recorded
    # snapshot and behavioral replica. Otherwise global diversity could be
    # driven by state changes alone, with no actual preference sensitivity.
    by_snapshot = collections.defaultdict(dict)
    for r in results:
        key=(r['block_id'],r['source_policy'],r['source_decision'],r['replica'])
        by_snapshot[key][r['preference_label']]=r['joint_action_key']
    pairs=[]
    labels=[p['label'] for p in suite['preferences']]
    for i,left in enumerate(labels):
        for right in labels[i+1:]:
            both=[(records[left],records[right]) for records in by_snapshot.values()
                  if left in records and right in records]
            if both:
                agreement=sum(a==b for a,b in both)/len(both)
                pairs.append({'preference_a':left,'preference_b':right,
                    'comparable_queries':len(both),
                    'same_action_fraction':round(agreement,6),
                    'different_action_fraction':round(1-agreement,6)})
    if pairs:
        write_csv(target/'stage51_preflight_pairwise.csv',pairs,list(pairs[0]))
    report = {
        'schema':'stage51-one-step-coverage-preflight', 'source_snapshots':len(snapshots),
        'queries':len(results), 'joint_actions_distinct':len(global_counts),
        'largest_action_share':max(global_counts.values())/len(results),
        'actions':dict(global_counts), 'per_block_preference':summaries,
        'pairwise_preference_response':pairs,
        'mean_pairwise_disagreement':sum(x['different_action_fraction'] for x in pairs)/len(pairs) if pairs else None,
        'warning':'Recorded state snapshot preflight; actions are counterfactual one-step '
                  'recommendations. No rollout or measured outcomes, no Pareto claim.'}
    dump(target/'stage51_preflight_coverage.json',report)
    print(f'One-step preflight: {len(snapshots)} recorded snapshots, {len(results)} '
          f'queries, {len(global_counts)} distinct joint actions, dominant share '
          f'{report["largest_action_share"]:.1%}')
    for item in summaries:
        print(f'  block={item["block_id"]} {item["preference_label"]}: '
              f'actions={item["distinct_joint_actions"]}, '
              f'top-share={item["dominant_action_fraction"]:.1%}, '
              f'expected moves={item["mean_predicted_migrations"]:.1f}')
    if pairs:
        print(f'Mean paired preference disagreement on the same snapshots: '
              f'{report["mean_pairwise_disagreement"]:.1%}')
    print(f'Reports: {target}')


def run(args):
    out = args.output_dir.absolute()
    suite = seal(out)
    root = args.kubetwin_root.absolute()
    worker_python = python_executable(args.worker_python)
    worker = Path(__file__).with_name('preference_worker_py').absolute()
    campaign = Path(os.path.abspath(args.campaign_runner))
    allocation_runner = Path(os.path.abspath(args.allocation_runner))
    pipeline = args.pipeline_dir.absolute()
    for f in (worker,campaign,allocation_runner):
        if not f.is_file():
            raise FileNotFoundError(f)
    if args.execute:
        check = subprocess.run([worker_python,'-c','import sys;print(sys.prefix)'],
                               capture_output=True,text=True,check=False)
        if check.returncode:
            raise RuntimeError(f'Worker interpreter failed: {check.stderr}')
        if args.require_preflight and not (out/'reports/stage51_preflight_coverage.json').is_file():
            raise RuntimeError('Run the one-step preflight first')
    rows = read_csv(out/'materialized_manifest_stage5.csv')
    allowed = set(args.preference_label or [p['label'] for p in suite['preferences']])
    existing = {p['label'] for p in suite['preferences']}
    if not allowed <= existing:
        raise ValueError(f'Unknown preference labels {sorted(allowed-existing)}')
    selected = [r for r in rows if json.loads(Path(suite['config_by_trajectory'][r['trajectory_id']]).read_text())['preference_label'] in allowed]
    if args.max_trajectories:
        selected = selected[:args.max_trajectories]
    if not selected:
        raise ValueError('No trajectories selected')
    for row in selected:
        traj, behavior = row['trajectory_id'],row['behavior']
        subset = out/'manifests'/f'{traj}.csv'
        write_csv(subset,[row],list(rows[0]))
        env = {k:v for k,v in os.environ.items() if not k.startswith('KUBETWIN_POLICY_')}
        env.update({'KUBETWIN_POLICY_CONFIG':suite['config_by_trajectory'][traj],
                    'KUBETWIN_POLICY_WORKER':str(worker),
                    'KUBETWIN_POLICY_PYTHON':worker_python})
        cmd = [sys.executable,str(campaign), '--kubetwin-root',str(root),
            '--materialized-manifest',str(subset), '--base-conf',suite['base_conf'],
            '--allocation-runner',str(allocation_runner), '--pipeline-dir',str(pipeline),
            '--output-dir',str(out/'runs'/behavior)]
        if not args.execute:
            cmd.append('--dry-run')
        print(f'[{traj}] {"EXECUTE" if args.execute else "DRY RUN"}',flush=True)
        result = subprocess.run(cmd,cwd=root,env=env,capture_output=True,text=True,check=False)
        (out/f'runner_{traj}.log').write_text(result.stdout+'\n'+result.stderr)
        print((result.stdout+'\n'+result.stderr)[-1600:],flush=True)
        if result.returncode:
            raise RuntimeError(f'{traj} failed; see {out/f"runner_{traj}.log"}')


def audit(args):
    out = args.output_dir.absolute()

    report_dir = getattr(args, "report_dir", None) or out / "reports"
    if "policy_worker" not in read_json(out / "suite.json") and under(report_dir, out):
        raise ValueError("Specify --report-dir outside the historical suite")
    summaries, data, issues = audited_rows(
        out, accept_known_v2a_transition=getattr(args, "accept_known_v2a_transition", False))

    total = len(read_csv(out/'materialized_manifest_stage5.csv'))
    valid = len(summaries)
    coverage = collections.Counter(tuple(x['action_ids']) for x in data)
    by_pref = collections.defaultdict(list)
    for s in summaries:
        by_pref[s['preference_label']].append(s)
    report = {
        'schema':'stage51-closed-loop-audit', 'planned_trajectories':total,
        'valid_trajectories':valid, 'issues':issues, 'transitions':len(data),
        'distinct_joint_actions':len(coverage),
        'dominant_action_fraction':max(coverage.values())/len(data) if data else None,
        'per_preference':{p:{'trajectories':len(v),
            'mean_ttr_ms':sum(t['mean_ttr_ms'] for t in v)/len(v),
            'mean_cost_cu':sum(t['cost_total_cu'] for t in v)/len(v),
            'mean_migrations':sum(t['total_migrations'] for t in v)/len(v)}
            for p,v in sorted(by_pref.items())},
        'trajectories':summaries,
        'warning':'Metrics measured only on completed closed-loop KubeTwin trajectories. '
                  'One development workload is insufficient for statistical or Pareto claims.'}
    dump(report_dir / 'stage51_closed_loop_audit.json', report)
    print(f'Stage 5.1 audit: {valid}/{total} valid, issues={len(issues)}, '
          f'transitions={len(data)}, distinct joint actions={len(coverage)}')
    for p,v in report['per_preference'].items():
        print(f'  {p}: runs={v["trajectories"]}, TTR={v["mean_ttr_ms"]:.3f}ms, '
              f'cost={v["mean_cost_cu"]:.5f}CU, migrations={v["mean_migrations"]:.2f}')
    if issues or valid!=total:
        raise SystemExit(2)


def add_commands(sub):
    a = sub.add_parser('prepare')
    a.add_argument('--source-dir',type=Path,required=True)
    a.add_argument('--output-dir',type=Path,required=True)
    a.add_argument('--max-blocks',type=int,default=2)
    a.add_argument('--min-blocks',type=int,default=1,
                   help='Use 2 to require two available upstream blocks, else fail before any outputs')
    a.add_argument('--only-block',action='append',type=int,default=[])
    a.add_argument('--replicas-per-preference',type=int,default=2)
    a.add_argument('--max-preferences',type=int,default=7)
    a.add_argument('--preference',action='append',default=[],
                   help='Optional custom label:w_latency,w_cost,w_migrations; overrides diagnostic grid')
    a.add_argument('--seed',type=int,default=20271105)
    a.add_argument('--candidates',type=int,default=48)
    a.add_argument('--exploration-probability',type=float,default=.15)
    a.add_argument('--temperature',type=float,default=.03)
    b = sub.add_parser('preflight')
    b.add_argument('--output-dir',type=Path,required=True)
    b.add_argument('--snapshots-per-policy',type=int,default=5)
    c = sub.add_parser('run')
    c.add_argument('--output-dir',type=Path,required=True)
    c.add_argument('--kubetwin-root',type=Path,required=True)
    c.add_argument('--allocation-runner',required=True)
    c.add_argument('--pipeline-dir',type=Path,required=True)
    c.add_argument('--campaign-runner',default='run_scaling_campaign_v1.py')
    c.add_argument('--worker-python',default=sys.executable)
    c.add_argument('--preference-label',action='append',default=[])
    c.add_argument('--max-trajectories',type=int,default=0,
                   help='For smoke tests; 0 means all')
    c.add_argument('--require-preflight',action='store_true')
    c.add_argument('--execute',action='store_true')
    a.set_defaults(handler=prepare)
    b.set_defaults(handler=preflight)
    c.set_defaults(handler=run)
    audit_parser = sub.add_parser("audit")
    audit_parser.add_argument("--output-dir", type=Path, required=True)
    audit_parser.add_argument("--report-dir", type=Path)
    audit_parser.add_argument("--accept-known-v2a-transition", action="store_true")
    audit_parser.set_defaults(handler=audit)
