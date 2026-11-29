"""Audit v2b suites and export the original and strengthened A/B/C datasets."""

from __future__ import annotations

import collections
import csv
import json
import math
import shutil
import tempfile
from pathlib import Path

import numpy as np

from noms_2027_scripts import _collection
from noms_2027_scripts._common import digest as sha256, read_csv
from noms_2027_scripts._coverage import verify_paired
from noms_2027_scripts._placement import SERVICES, catalogs_for


KEYS = (
    'states', 'actions', 'preferences', 'rewards', 'returns_to_go',
    'states_normalized', 'returns_to_go_normalized', 'timesteps',
    'terminals', 'trajectory_ids', 'block_ids', 'preference_labels',
)


def load_npz(path: Path) -> dict:
    if not path.is_file():
        raise FileNotFoundError(path)
    with np.load(path, allow_pickle=False) as data:
        missing = set(KEYS) - set(data.files)
        if missing:
            raise ValueError(f'{path} missing required arrays: {sorted(missing)}')
        return {key: np.asarray(data[key]) for key in KEYS}


def check_dataset(data: dict, name: str) -> dict:
    n = len(data['states'])
    shapes = {'states': (n, 28), 'actions': (n, 4),
              'preferences': (n, 3), 'rewards': (n, 3),
              'returns_to_go': (n, 3),
              'states_normalized': (n, 28),
              'returns_to_go_normalized': (n, 3)}
    for k, shape in shapes.items():
        if data[k].shape != shape:
            raise ValueError(f'{name}: {k} shape {data[k].shape}, expected {shape}')
    for k in ('timesteps','terminals','trajectory_ids','block_ids','preference_labels'):
        if data[k].shape != (n,):
            raise ValueError(f'{name}: bad shape of {k}: {data[k].shape}')
    for k in ('states','preferences','rewards','returns_to_go','states_normalized','returns_to_go_normalized'):
        if not np.isfinite(data[k]).all():
            raise ValueError(f'{name}: nonfinite {k}')
    if (data['actions'] < 0).any() or (data['actions'] >= np.array([10,15,45,28])).any():
        raise ValueError(f'{name}: action ID outside action catalog')
    by_episode = collections.defaultdict(list)
    for i, tid in enumerate(data['trajectory_ids'].astype(str)):
        by_episode[tid].append(i)
    for tid, indices in by_episode.items():
        indices = sorted(indices, key=lambda i: int(data['timesteps'][i]))
        t = data['timesteps'][indices].astype(int).tolist()
        if t != list(range(len(t))):
            raise ValueError(f'{name}: episode {tid} incomplete/duplicate timesteps {t}')
        terminals = data['terminals'][indices].astype(bool).tolist()
        if terminals != [False]*(len(t)-1)+[True]:
            raise ValueError(f'{name}: {tid} incorrect terminal flags')
        if not np.allclose(data['preferences'][indices], data['preferences'][indices[0]], atol=1e-6, rtol=0):
            raise ValueError(f'{name}: {tid} changes preference within episode')
        if not np.allclose(data['preferences'][indices].sum(axis=1), 1., atol=1e-5, rtol=0):
            raise ValueError(f'{name}: invalid preference simplex in {tid}')
        reverse = np.cumsum(data['rewards'][indices][::-1].astype(np.float64),axis=0)[::-1]
        if not np.allclose(reverse, data['returns_to_go'][indices], atol=2e-5, rtol=2e-4):
            raise ValueError(f'{name}: inconsistent RTGs in {tid}')
    return {'transitions': n, 'trajectories': len(by_episode),
            'joint_actions_distinct': len({tuple(row) for row in data['actions'].tolist()}),
            'preference_labels': dict(sorted(collections.Counter(data['preference_labels'].astype(str)).items()))}


def normalizer(scaler: dict):
    smean = np.asarray(scaler['state_mean'],dtype=np.float64)
    sscale = np.asarray(scaler['state_scale'],dtype=np.float64)
    gmean = np.asarray(scaler['rtg_mean'],dtype=np.float64)
    gscale = np.asarray(scaler['rtg_scale'],dtype=np.float64)
    if smean.shape != (28,) or sscale.shape != (28,) or gmean.shape != (3,) or gscale.shape != (3,):
        raise ValueError('Original scaler has incorrect dimensions')
    if not all(np.isfinite(x).all() for x in (smean,sscale,gmean,gscale)) or (sscale <= 0).any() or (gscale <= 0).any():
        raise ValueError('Invalid frozen scaler')
    def apply(s, g):
        return (((s.astype(np.float64)-smean)/sscale).astype(np.float32),
                ((g.astype(np.float64)-gmean)/gscale).astype(np.float32))
    return apply


def concat_datasets(a: dict, b: dict):
    if set(a) != set(b):
        raise ValueError('Dataset schema mismatch')
    out = {k: np.concatenate([a[k],b[k]],axis=0) for k in KEYS}
    if len(np.unique(out['trajectory_ids'])) != len(np.unique(a['trajectory_ids']))+len(np.unique(b['trajectory_ids'])):
        raise ValueError('Episode ID collision')
    return out


def save_json(p, obj):
    p.write_text(json.dumps(obj,indent=2,ensure_ascii=False,sort_keys=True)+'\n')


TRAIN_LAST = 29
VAL_FIRST = 30
VAL_LAST = 39
OOD_PROBES = {
    'heldout_latency_cost': (0.45, 0.45, 0.10),
    'heldout_latency_migration': (0.45, 0.10, 0.45),
    'heldout_cost_migration': (0.10, 0.45, 0.45),
}


def inspect_manifest(manifest: Path):
    rows=read_csv(manifest)
    if not rows:
        raise ValueError('Manifest contains no rows')
    required={'block_id','split','source_start_window','source_end_window','behavior',
              'behavior_replica','request_csv_path','initial_allocation_path'}
    if not required <= set(rows[0]):
        raise ValueError('Manifest lacks required fields: '+str(sorted(required-set(rows[0]))))
    groups=collections.defaultdict(list)
    for row in rows:
        bid=int(row['block_id'])
        groups[(row['split'],bid)].append(row)
    items=[]
    for (split,block),rr in sorted(groups.items()):
        samples={(int(r['source_start_window']),int(r['source_end_window'])) for r in rr}
        if len(samples)!=1:
            raise ValueError(f'Block {block}: inconsistent window bounds')
        a,b=next(iter(samples))
        valid=(split=='train' and 0<=a<=b<=TRAIN_LAST) or (
               split=='validation' and VAL_FIRST<=a<=b<=VAL_LAST)
        item={'split':split,'block_id':block,'start_window':a,'end_window':b,
              'rows':len(rr),'behaviors':sorted(set(r['behavior'] for r in rr)),
              'allowed_for_stage52':valid}
        items.append(item)
    print(f'Manifest: {manifest}; rows={len(rows)}; blocks={len(items)}')
    for item in items:
        print('  {split:10s} block={block_id:04d} W{start_window:02d}–W{end_window:02d} '
              'rows={rows} stage52={allowed_for_stage52}'.format(**item))
    if not all(t['allowed_for_stage52'] for t in items):
        print('WARNING: unsupported/mislabeled windows; Stage 5.2 will reject these inputs')
    return items


def checked_plan(blocks, min_train, min_validation, allow_no_validation):
    """Pure guard for temporal split integrity and independent workload counting."""
    if not blocks:
        raise ValueError('No source blocks')
    seen={}
    by_split=collections.defaultdict(list)
    for b in blocks:
        split=b['split']; a=int(b['start']); z=int(b['end'])
        if not (0 <= a <= z < 40):
            raise ValueError(f'Test or invalid source window: {split} W{a}–W{z}')
        if split=='train' and z>TRAIN_LAST:
            raise ValueError(f'Training block includes validation windows: W{a}–W{z}')
        if split=='validation' and a<VAL_FIRST:
            raise ValueError(f'Validation block includes training windows: W{a}–W{z}')
        if split not in ('train','validation'):
            raise ValueError(f'Unsupported split {split!r}')
        # Multiple suites must not silently duplicate the SAME workload block.
        # Different behavior seeds within one block belong to one block record.
        fingerprint=b['workload_sha256']
        if fingerprint in seen:
            previous=seen[fingerprint]
            raise ValueError(f'Duplicate workload reused in two source blocks: '
                             f'{previous["source_key"]}, {b["source_key"]}')
        seen[fingerprint]=b
        by_split[split].append(b)
    if len(by_split['train']) < min_train:
        raise ValueError(f'Only {len(by_split["train"])} training blocks, need {min_train}')
    if len(by_split['validation']) < min_validation and not allow_no_validation:
        raise ValueError(f'Only {len(by_split["validation"])} validation blocks, '
                         f'need {min_validation}; do not substitute training windows')
    train_windows={i for b in by_split['train'] for i in range(int(b['start']),int(b['end'])+1)}
    val_windows={i for b in by_split['validation'] for i in range(int(b['start']),int(b['end'])+1)}
    overlap=train_windows & val_windows
    if overlap:
        raise ValueError(f'Temporal leakage between train and validation: {sorted(overlap)}')
    return {k:len(v) for k,v in by_split.items()}


def collect(suite_paths, min_train, min_validation, allow_no_validation, *,
            accept_known_v2a_transition=False, accepted=None):
    """Read audited results from preexisting Stage 5.1 suites."""
    if len(set(str(x.resolve()) for x in suite_paths)) != len(suite_paths):
        raise ValueError('The same suite was supplied twice')
    blocks=[]; records=[]; trajectory_summaries=[]; global_feature_order=None
    global_catalog_sizes=None; all_preferences=[]; source_fingerprints={}
    expected_environment=None; expected_behavior_settings=None
    for suite_index, path in enumerate(suite_paths):
        path=path.absolute()
        meta = _collection.seal(path, accept_known_v2a_transition=accept_known_v2a_transition)
        conf=Path(meta['base_conf'])
        if not conf.is_file():raise FileNotFoundError(conf)
        env_sha=sha256(conf)
        if expected_environment is None:expected_environment=env_sha
        elif env_sha!=expected_environment:
            raise ValueError('Suites use different KubeTwin v2a configurations/capacities; do not merge')
        manifest=path/'materialized_manifest_stage5.csv'
        manifest_rows=read_csv(manifest)
        summaries,data,issues = _collection.audited_rows(
            path, accept_known_v2a_transition=accept_known_v2a_transition, accepted=accepted)
        if issues or len(summaries)!=len(manifest_rows):
            raise RuntimeError(f'Suite {path} is incomplete: valid={len(summaries)}/'
                               f'{len(manifest_rows)}; issues={issues[:3]}')
        if not manifest_rows:
            raise ValueError(f'Empty suite {path}')
        by_traj={r['trajectory_id']:r for r in manifest_rows}
        if len(by_traj)!=len(manifest_rows):
            raise ValueError(f'Duplicate trajectory IDs in {path}')
        if len({d['trajectory_id'] for d in data})!=len(manifest_rows):
            raise ValueError(f'Invalid trajectory grouping in {path}')
        # All samples in a suite must share the same action catalog and state order.
        for summary in summaries:
            tid=summary['trajectory_id']; row=by_traj[tid]
            state_path=path/'runs'/row['behavior']/tid/'dataset/transition_v1/transition_v1.csv'
            with state_path.open(newline='',encoding='utf8') as f:
                cols=next(csv.DictReader(f)).keys()
            cols=[col for col in cols if col.startswith('state_') and col!='state_time_s']
            if len(cols)!=28:
                raise ValueError(f'{tid}: expected 28 State-v1 features, found {len(cols)}')
            if global_feature_order is None: global_feature_order=cols
            elif global_feature_order!=cols:
                raise ValueError(f'{tid}: state feature ordering mismatch')
            cfg=json.loads(Path(meta['config_by_trajectory'][tid]).read_text())
            keys=('algorithm','requests','replicas','capacities','candidates',
                  'exploration_probability','temperature')
            settings={k:cfg.get(k) for k in keys}
            if expected_behavior_settings is None:expected_behavior_settings=settings
            elif settings!=expected_behavior_settings:
                raise ValueError('Different behavior-policy parameters across suites')
            catalog=[len(catalogs_for(cfg['replicas'])[s]) for s in SERVICES]
            if global_catalog_sizes is None: global_catalog_sizes=catalog
            elif global_catalog_sizes != catalog:
                raise ValueError(f'{tid}: action catalog differs from previous suite')
        records_in_block=collections.defaultdict(list)
        for row in manifest_rows: records_in_block[int(row['block_id'])].append(row)
        for block, same in sorted(records_in_block.items()):
            ends={(int(r['source_start_window']),int(r['source_end_window']),r['split']) for r in same}
            if len(ends)!=1:
                raise ValueError(f'{path} block {block}: mixed splits/window bounds')
            start,end,split=next(iter(ends))
            workload_paths={str(Path(r['request_csv_path']).resolve()) for r in same}
            if len(workload_paths)!=1:
                raise ValueError(f'{path} block {block}: different workloads across preferences')
            request=Path(next(iter(workload_paths)))
            if not request.is_file(): raise FileNotFoundError(request)
            source_key=f'suite{suite_index}:block{block:04d}'
            file_hash=sha256(request)
            blocks.append({'source_key':source_key,'split':split,'start':start,'end':end,
                           'block_id':block,'workload_sha256':file_hash,
                           'workload_instance_id':same[0].get('workload_instance_id',''),
                           'request_seed':same[0].get('request_seed',''),
                           'initial_seed':same[0].get('initial_seed','')})
            source_fingerprints[str(request)]=file_hash
        for raw in data:
            tid=raw['trajectory_id']; r=by_traj[tid]; block=int(r['block_id'])
            item=dict(raw)
            item['episode_id']=f'suite{suite_index}:{tid}'
            item['source_key']=f'suite{suite_index}:block{block:04d}'
            item['source_start_window']=int(r['source_start_window'])
            item['source_end_window']=int(r['source_end_window'])
            item['preference_label']=json.loads(Path(meta['config_by_trajectory'][tid]).read_text())['preference_label']
            records.append(item)
        for summ in summaries:
            r=by_traj[summ['trajectory_id']]
            trajectory_summaries.append({**summ,'episode_id':f'suite{suite_index}:{summ["trajectory_id"]}',
                'source_key':f'suite{suite_index}:block{int(r["block_id"]):04d}',
                'split':r['split'], 'source_start_window':int(r['source_start_window']),
                'source_end_window':int(r['source_end_window'])})
        all_preferences.extend([tuple(p['weights']) for p in meta['preferences']])
        source_fingerprints[str(manifest)]=sha256(manifest)
    counts=checked_plan(blocks,min_train,min_validation,allow_no_validation)
    # Validate full temporal groups, gamma=1 and RTG definition.
    grouped=collections.defaultdict(list)
    for record in records:
        grouped[record['episode_id']].append(record)
    for episode, trajectory in grouped.items():
        trajectory.sort(key=lambda r:int(r['timestep']))
        if [int(v['timestep']) for v in trajectory] != list(range(len(trajectory))):
            raise ValueError(f'{episode}: missing/duplicate timesteps')
        if [bool(v['terminal']) for v in trajectory] != [False]*(len(trajectory)-1)+[True]:
            raise ValueError(f'{episode}: wrong terminal flags')
        weights=[float(trajectory[0][k]) for k in ('preference_latency','preference_cost','preference_migrations')]
        if not math.isclose(sum(weights),1.,abs_tol=1e-5):
            raise ValueError(f'{episode}: preference not on simplex')
        acc=[0.,0.,0.]
        for row in reversed(trajectory):
            if any(abs(float(row[k])-w)>1e-5 for k,w in zip(('preference_latency','preference_cost','preference_migrations'),weights)):
                raise ValueError(f'{episode}: preferences changed within a fixed-preference episode')
            if len(row['state'])!=28 or len(row['action_ids'])!=4 or len(row['reward_vector'])!=3 or len(row['rtg_vector'])!=3:
                raise ValueError(f'{episode}: dimension mismatch')
            for j in range(3):
                acc[j]+=float(row['reward_vector'][j])
                if abs(acc[j]-float(row['rtg_vector'][j]))>max(2e-5,2e-4*abs(acc[j])):
                    raise ValueError(f'{episode}: RTG inconsistent at step {row["timestep"]} dim {j}')
    # Reserve preference probes not present in any behavior data.
    for label, probe in OOD_PROBES.items():
        if any(max(abs(x-y) for x,y in zip(probe,p))<1e-5 for p in all_preferences):
            raise ValueError(f'OOD probe {label} already present in behavior data')
    return {'blocks':blocks,'counts':counts,'records':records,'summaries':trajectory_summaries,
            'feature_order':global_feature_order,'action_catalog_sizes':global_catalog_sizes,
            'source_fingerprints':source_fingerprints}


def export_dataset(collected, target, allow_no_validation):
    import numpy as np
    records=collected['records']
    train=[r for r in records if r['split']=='train']
    val=[r for r in records if r['split']=='validation']
    if not train or (not val and not allow_no_validation):
        raise ValueError('Missing training or required validation data')
    if target.exists():
        raise FileExistsError(f'Refusing to overwrite a dataset: {target}')
    # Fit transformations only on train; constant State-v1 dimensions get scale 1.
    train_s=np.asarray([r['state'] for r in train],dtype=np.float64)
    train_g=np.asarray([r['rtg_vector'] for r in train],dtype=np.float64)
    mean=train_s.mean(axis=0)
    std=train_s.std(axis=0)
    scale=np.where(std>1e-6,std,1.)
    # No independent per-objective goals: vector RTGs kept intact and normalized
    # with a common train-derived transform for all splits.
    rtg_mean=train_g.mean(axis=0)
    rtg_std=train_g.std(axis=0)
    rtg_scale=np.where(rtg_std>1e-6,rtg_std,1.)
    target.mkdir(parents=True,exist_ok=False)
    def write(split,items):
        n=len(items)
        states=np.asarray([r['state'] for r in items],dtype=np.float32).reshape(n,28)
        actions=np.asarray([r['action_ids'] for r in items],dtype=np.int32).reshape(n,4)
        weights=np.asarray([[r['preference_latency'],r['preference_cost'],r['preference_migrations']] for r in items],dtype=np.float32).reshape(n,3)
        rewards=np.asarray([r['reward_vector'] for r in items],dtype=np.float32).reshape(n,3)
        rtg=np.asarray([r['rtg_vector'] for r in items],dtype=np.float32).reshape(n,3)
        arrays={'states':states,'actions':actions,'preferences':weights,'rewards':rewards,
          'returns_to_go':rtg,
          'states_normalized':((states.astype(np.float64)-mean)/scale).astype(np.float32),
          'returns_to_go_normalized':((rtg.astype(np.float64)-rtg_mean)/rtg_scale).astype(np.float32),
          'timesteps':np.asarray([r['timestep'] for r in items],dtype=np.int32),
          'terminals':np.asarray([r['terminal'] for r in items],dtype=np.bool_),
          'trajectory_ids':np.asarray([r['episode_id'] for r in items],dtype=np.str_),
          'block_ids':np.asarray([r['source_key'] for r in items],dtype=np.str_),
          'preference_labels':np.asarray([r['preference_label'] for r in items],dtype=np.str_)}
        if not all(np.all(np.isfinite(a)) for key,a in arrays.items() if np.issubdtype(a.dtype,np.number)):
            raise ValueError(f'Non-finite numeric values in {split}')
        np.savez_compressed(target/f'{split}.npz',**arrays)
        return {'transitions':n,'trajectories':len(set(arrays['trajectory_ids'].tolist())),
                'joint_actions_distinct':len(set(map(tuple, actions.tolist()))),
                'preference_labels':dict(collections.Counter(arrays['preference_labels'].tolist()))}
    result={'train':write('train',train)}
    if val:result['validation']=write('validation',val)
    save_json(target/'train_fitted_scaler.json',{
      'state_mean':mean.tolist(),'state_scale':scale.tolist(),
      'state_constant_features':np.flatnonzero(std<=1e-6).tolist(),
      'rtg_mean':rtg_mean.tolist(),'rtg_scale':rtg_scale.tolist(),
      'normalization':'zscore, fitted on train transitions only; zero-variance scale set to 1',
      'conditioning':'Preference weights and vector RTG are distinct inputs; do not combine best return components independently'})
    save_json(target/'schema.json',{'stage':'5.2','state_dim':28,'action_dim':4,
      'preference_dim':3,'reward_dim':3,'rtg_dim':3,
      'feature_order':collected['feature_order'],
      'action_catalog_sizes':collected['action_catalog_sizes'],
      'reward_order':['-mean_ttr_s','-relative_cost_cu','-migrations'],
      'source':'KubeTwin validated Stage 5.1 completed closed-loop trajectories',
      'splits':'train W00–W29; validation W30–W39; test W40–W49 excluded',
      'preference_probes_held_out':OOD_PROBES,
      'warning':'Small correlated trajectory sets can overfit DT. Train/validation trajectories must not share workload windows; no OOD claims from this export.'})
    save_json(target/'summary.json',{
      'counts':collected['counts'],'datasets':result,'source_blocks':collected['blocks'],
      'source_sha256':collected['source_fingerprints'],
       'accepted_historical_code_transitions':collected.get('accepted_historical_code_transitions',[]),
      'validation_available':bool(val),
      'ready_for_model_selection':bool(val),
      'evaluation_protocol':'Hold-out preference probes are test queries, not synthetic demonstrations. No test window W40–W49 touched.'})
    with (target/'trajectories.csv').open('w',encoding='utf8',newline='') as f:
        cols=['episode_id','split','source_key','source_start_window','source_end_window',
              'preference_label','steps','unique_actions','mean_ttr_ms','cost_total_cu','total_migrations']
        w=csv.DictWriter(f,fieldnames=cols,extrasaction='ignore');w.writeheader();w.writerows(collected['summaries'])
    print(f'Stage 5.2 exported: train={result["train"]["trajectories"]} trajectories / '
          f'{result["train"]["transitions"]} transitions',end='')
    if 'validation' in result:
        print(f', validation={result["validation"]["trajectories"]} trajectories / '
              f'{result["validation"]["transitions"]} transitions')
    else:
        print(' — TRAIN ONLY (not ready for model selection)')
    print('Dataset:',target)


SCHEMA = 'stage510b-abc-strengthened-v1'
REQUIRED_ARMS = ('baseline','diversified')
STYLES = ('edge_heavy','balanced','cloud_heavy')
PREFS = ('latency','cost','balanced')
EXPECTED_TRAIN_HASH = '60154bfbf81f502077328e4fab04df69fab15c39aa44e32e6b43275000f030d8'


def load_audited_suite(info: dict, plan: dict):
    from noms_2027_scripts._collection import audited_rows

    suite_path = Path(info['suite']).absolute()
    manifest = read_csv(suite_path/'materialized_manifest_stage5.csv')
    n = int(info['expected_trajectories'])
    if len(manifest) != n:
        raise ValueError(f'{suite_path}: manifest length {len(manifest)}, expected {n}')
    audit_file = suite_path/'reports'/'stage51_closed_loop_audit.json'
    if not audit_file.is_file():
        raise FileNotFoundError(f'Run Stage 5.10a audit before assembly: {audit_file}')
    audit = json.loads(audit_file.read_text())
    if audit['issues'] or int(audit['valid_trajectories']) != n:
        raise ValueError(f'{suite_path}: incomplete audit')
    summaries,records,issues = audited_rows(suite_path)
    if issues or len(summaries)!=n or len(records)!=5*n:
        raise ValueError(f'{suite_path}: invalid audited data: issues={issues[:3]}')
    by_id={r['trajectory_id']:r for r in manifest}
    by_summary={r['trajectory_id']:r for r in summaries}
    if len(by_id)!=n or set(by_id)!=set(by_summary):
        raise ValueError(f'{suite_path}: invalid/duplicate trajectory IDs')
    suite_meta=json.loads((suite_path/'suite.json').read_text())
    configs={tid: json.loads(Path(suite_meta['config_by_trajectory'][tid]).read_text())
             for tid in by_id}
    settings=plan['arms'][info['arm']]
    for tid, r in by_id.items():
        a,z=int(r['source_start_window']),int(r['source_end_window'])
        if r['split']!='train' or not (0<=a<=z<=29):
            raise ValueError(f'{tid}: nontraining or validation/test workload in Stage 5.10a')
        cfg=configs[tid]
        if cfg['preference_label'] not in PREFS:
            raise ValueError(f'{tid}: unknown preference {cfg["preference_label"]!r}')
        for k,v in settings.items():
            if abs(float(cfg[k])-float(v))>1e-10:
                raise ValueError(f'{tid}: arm behavior setting {k} != Stage 5.10a plan')
        if cfg['preference_label'] != by_summary[tid]['preference_label']:
            raise ValueError(f'{tid}: preference label mismatch')
    if {str(r['trajectory_id']) for r in records}!=set(by_id):
        raise ValueError(f'{suite_path}: audited transition IDs do not match manifest')
    return by_id,configs,records


def records_to_arrays(records, by_id, cfg, arm: str, block: int, style: str,
                      normalize, block_fingerprint: str):
    records=sorted(records,key=lambda r:(r['trajectory_id'],int(r['timestep'])))
    n=len(records)
    s=np.asarray([r['state'] for r in records],dtype=np.float32).reshape(n,28)
    a=np.asarray([r['action_ids'] for r in records],dtype=np.int32).reshape(n,4)
    p=np.asarray([[r[k] for k in ('preference_latency','preference_cost','preference_migrations')]
                  for r in records],dtype=np.float32).reshape(n,3)
    r=np.asarray([row['reward_vector'] for row in records],dtype=np.float32).reshape(n,3)
    g=np.asarray([row['rtg_vector'] for row in records],dtype=np.float32).reshape(n,3)
    sn,gn=normalize(s,g)
    # Note: the same block fingerprint is shared by styles/arms. It is not
    # a separate independent workload merely because it has another name.
    prefix=f'stage510a_{arm}:block{block:04d}:{style}'
    bkey=f'stage510a:W{by_id[records[0]["trajectory_id"]]["source_start_window"]}-W{by_id[records[0]["trajectory_id"]]["source_end_window"]}:{block_fingerprint[:16]}'
    out={
        'states':s,'actions':a,'preferences':p,'rewards':r,'returns_to_go':g,
        'states_normalized':sn,'returns_to_go_normalized':gn,
        'timesteps':np.asarray([row['timestep'] for row in records],dtype=np.int32),
        'terminals':np.asarray([row['terminal'] for row in records],dtype=np.bool_),
        'trajectory_ids':np.asarray([prefix+':'+row['trajectory_id'] for row in records],dtype=np.str_),
        'block_ids':np.asarray([bkey]*n,dtype=np.str_),
        'preference_labels':np.asarray([cfg[row['trajectory_id']]['preference_label'] for row in records],dtype=np.str_),
    }
    check_dataset(out,prefix)
    return out


def build(args):
    original=args.original_dataset.expanduser().absolute()
    campaign=args.stage510a_dir.expanduser().absolute()
    target=args.output_dir.expanduser().absolute()
    if target.exists():
        raise FileExistsError(f'Output directory already exists; use a new path: {target}')
    if not original.is_dir() or not campaign.is_dir():
        raise FileNotFoundError('Original Stage 5.2 dataset / Stage 5.10a campaign missing')
    original_hash=sha256(original/'train.npz')
    if args.expected_original_sha256 and original_hash!=args.expected_original_sha256:
        raise ValueError(f'Frozen original train SHA mismatch: {original_hash}; expected {args.expected_original_sha256}')
    base=load_npz(original/'train.npz')
    val=load_npz(original/'validation.npz')
    base_stats=check_dataset(base,'original train')
    val_stats=check_dataset(val,'original validation')
    if base_stats['trajectories'] != 42 or base_stats['transitions'] != 210:
        raise ValueError('Expected Stage 5.2 original training set of 42 episodes and 210 transitions')
    if set(base['trajectory_ids'].astype(str)) & set(val['trajectory_ids'].astype(str)):
        raise ValueError('Original training and validation have overlapping trajectory identifiers')
    schema=json.loads((original/'schema.json').read_text())
    summary=json.loads((original/'summary.json').read_text())
    if schema.get('action_catalog_sizes')!=[10,15,45,28] or not summary.get('ready_for_model_selection'):
        raise ValueError('Original Stage 5.2 schema / validation not ready or unexpected action catalog')
    scaler_path=original/'train_fitted_scaler.json'
    scaler=json.loads(scaler_path.read_text())
    normalize=normalizer(scaler)
    for name,d in [('train',base),('validation',val)]:
        sn,gn=normalize(d['states'],d['returns_to_go'])
        if not (np.allclose(sn,d['states_normalized'],atol=1e-4,rtol=1e-4)
                and np.allclose(gn,d['returns_to_go_normalized'],atol=1e-4,rtol=1e-4)):
            raise ValueError(f'Frozen scaler does not reproduce original normalized {name}')
    val_blocks=[b for b in summary['source_blocks'] if b['split']=='validation']
    if not val_blocks:
        raise ValueError('Original Stage 5.2 has no validation block provenance')
    plan=json.loads((campaign/'stage510a_plan.json').read_text())
    if plan.get('schema')!='stage510a-initial-state-diversification-v1':
        raise ValueError('Unexpected Stage 5.10a campaign schema')
    suites=verify_paired(campaign)
    if len(suites)!=12 or int(plan['planned_trajectories'])!=72:
        raise ValueError('Expected 12 suites / 72 paired trajectories in Stage 5.10a')
    pairs=collections.defaultdict(dict)
    for info in suites:
        key=(int(info['block']),info['style'])
        if info['style'] not in STYLES or info['arm'] not in REQUIRED_ARMS:
            raise ValueError(f'Unexpected arm or style {info}')
        pairs[key][info['arm']]=info
    if len(pairs)!=6 or any(set(x)!=set(REQUIRED_ARMS) for x in pairs.values()):
        raise ValueError('Expected exactly six paired block/style groups')
    # Block fingerprints and temporal labels cannot overlap validation.
    seen_by_block={}
    for (block,style),group in pairs.items():
        for info in group.values():
            fingerprint=info['workload_sha256']
            if block in seen_by_block and seen_by_block[block]!=fingerprint:
                raise ValueError(f'Block {block} changes workload across styles')
            seen_by_block[block]=fingerprint
    if len(set(seen_by_block.values()))!=2:
        raise ValueError('Two chosen train blocks do not have distinct workloads')
    episodes=[]
    augmented={arm: [] for arm in REQUIRED_ARMS}
    for (block,style),group in sorted(pairs.items()):
        for arm in REQUIRED_ARMS:
            info=group[arm]
            by_id,configs,records=load_audited_suite(info,plan)
            for tid, m in by_id.items():
                a,z=int(m['source_start_window']),int(m['source_end_window'])
                for vb in val_blocks:
                    v0,v1=int(vb['start']),int(vb['end'])
                    if not (z<v0 or a>v1):
                        raise ValueError(f'New train W{a}-W{z} overlaps validation W{v0}-W{v1}')
                episodes.append(dict(arm=arm,block=block,style=style,
                   source_start_window=a,source_end_window=z,
                   source_workload_sha256=info['workload_sha256'],
                   initial_allocation_sha256=info['initial_allocation_sha256'],
                   preference_label=configs[tid]['preference_label'],
                   trajectory_id=tid))
            augmented[arm].append(records_to_arrays(records,by_id,configs,arm,block,style,
                                                    normalize,info['workload_sha256']))
    combined={}
    for arm,parts in augmented.items():
        if len(parts)!=6:raise ValueError('Missing parts')
        d=parts[0]
        for part in parts[1:]:d=concat_datasets(d,part)
        stats=check_dataset(d,'stage510a '+arm)
        if stats['trajectories']!=36 or stats['transitions']!=180:
            raise ValueError(f'Stage 5.10a {arm} unexpected sizes: {stats}')
        combined[arm]=d
    # Strict paired sample composition, independent of policy outputs.
    for group in pairs.values():
        left,right=group['baseline'],group['diversified']
        if (left['initial_allocation_sha256'],left['workload_sha256'])!=(right['initial_allocation_sha256'],right['workload_sha256']):
            raise ValueError('Paired arms differ in source workload or placement')
    datasets={'A_original':base,
              'B_scaled':concat_datasets(base,combined['baseline']),
              'C_diversified':concat_datasets(base,combined['diversified'])}
    stats={name:check_dataset(data,name) for name,data in datasets.items()}
    for name in ('B_scaled','C_diversified'):
        if stats[name]['trajectories']!=78 or stats[name]['transitions']!=390:
            raise ValueError(f'Unexpected augmented dataset dimensions for {name}: {stats[name]}')
    if not np.array_equal(datasets['B_scaled']['states'][:len(base['states'])],base['states']) or not np.array_equal(datasets['C_diversified']['states'][:len(base['states'])],base['states']):
        raise ValueError('Original transitions not retained byte-for-byte in augmented arrays')
    result={
      'schema':SCHEMA, 'original_train_sha256':original_hash,
      'original_validation_sha256':sha256(original/'validation.npz'),
      'original_scaler_sha256':sha256(scaler_path),
      'stage510a_plan_sha256':sha256(campaign/'stage510a_plan.json'),
      'stage510a_campaign':str(campaign),'source_workload_sha256s':seen_by_block,
      'new_episode_counts':{'baseline':36,'diversified':36},
      'datasets':stats,'validation':val_stats,
      'notes':[
        'Validation file and frozen Stage 5.2 train-fitted scaler are byte-identical in all arms.',
        'The 36 added episodes in each variant reuse only TWO source workload blocks, each across styles/preferences/seeds.',
        'The new episodes retain fixed preferences for the whole trajectory. No artificial preference-switch demos.',
        'Compared B/C arms pair workload, seed, preference and initial allocation; exploration epsilon and temperature change jointly.',
        'Only three preference labels are augmented; the 4 other original labels do not receive additional samples.',
        'Independent test workloads are required; W40-W46 already informed development and are not a final test.',
        'Stage 5.10a work windows may also be present in the original training dataset; do not treat as new independent workloads.',
      ],
    }
    target.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.stage510b_tmp_',dir=target.parent) as tmp:
        work=Path(tmp)
        for name,data in datasets.items():
            dest=work/name;dest.mkdir()
            if name=='A_original':shutil.copy2(original/'train.npz',dest/'train.npz')
            else:np.savez_compressed(dest/'train.npz',**data)
            for fname in ('validation.npz','train_fitted_scaler.json'):
                shutil.copy2(original/fname,dest/fname)
            sd=dict(schema);sd['stage510b_arm']=name;sd['stage510b_frozen_normalization']=True
            save_json(dest/'schema.json',sd)
            summ=dict(summary)
            summ['datasets']={**summary['datasets'],'train':stats[name]}
            summ['stage510b_provenance']={
                'original_train_sha256':original_hash,
                'additional_behavior_arm':None if name=='A_original' else ('baseline' if name=='B_scaled' else 'diversified'),
                'source_stage510a':str(campaign),
                'additional_trajectories':0 if name=='A_original' else 36,
                'source_workload_independence':'2 source blocks; 3 placements per block',
                'validation_and_scaler_frozen':True,
            }
            save_json(dest/'summary.json',summ)
            if sha256(dest/'validation.npz')!=result['original_validation_sha256'] or sha256(dest/'train_fitted_scaler.json')!=result['original_scaler_sha256']:
                raise RuntimeError('Validation or scaler byte identity violated')
        save_json(work/'stage510b_report.json',result)
        with (work/'stage510b_new_episodes.csv').open('w',newline='',encoding='utf-8') as f:
            writer=csv.DictWriter(f,fieldnames=list(episodes[0]));writer.writeheader();writer.writerows(episodes)
        shutil.move(str(work),str(target))
    print('STAGE 5.10b ASSEMBLED (no training):')
    for name,st in stats.items():
        print(f'  {name}: {st["trajectories"]} trajectories, {st["transitions"]} transitions, {st["joint_actions_distinct"]} joint actions')
    print(f'  Validation and scaler frozen, byte-identical; output: {target}')


def export_command(args):
    accepted = []
    collected = collect(args.suite, args.min_train_blocks, args.min_validation_blocks,
                        args.allow_no_validation,
                        accept_known_v2a_transition=args.accept_known_v2a_transition,
                        accepted=accepted)
    collected["accepted_historical_code_transitions"] = accepted
    print(f'Validated {len(collected["summaries"])} trajectories across '
          f'{len(collected["blocks"])} distinct workload blocks, '
          f'{len(collected["records"])} transitions')
    if args.command == "export":
        export_dataset(collected, args.output_dir, args.allow_no_validation)


def add_commands(sub):
    i=sub.add_parser('inspect-manifest',help='Inspect original materialized source manifest and split/window availability')
    i.add_argument('--manifest',type=Path,required=True)
    for name in ('audit-dataset','export'):
        p=sub.add_parser(name,help='Audit/merge completed Stage 5.1 suites')
        p.add_argument('--suite',type=Path,action='append',required=True,
                       help='Repeat for existing and newly generated Stage 5.1 suites')
        p.add_argument('--min-train-blocks',type=int,default=2)
        p.add_argument('--min-validation-blocks',type=int,default=1)
        p.add_argument('--allow-no-validation',action='store_true',
                       help='Only a temporary train-only export; NOT sufficient for checkpoint selection')
        if name=='export':p.add_argument('--output-dir',type=Path,required=True)
    for name in ('audit-dataset','export'):
        # Added to both subparsers: safe opt-in, no permanent mutation.
        sub.choices[name].add_argument('--accept-known-v2a-transition',action='store_true',
            help='Accept ONLY the verified v2a original-to-Stage5.2 patch SHA-256 code transition; all other sealed inputs remain strict')
    i.set_defaults(handler=lambda args: inspect_manifest(args.manifest))
    for name in ("audit-dataset", "export"):
        sub.choices[name].set_defaults(handler=export_command)
    p = sub.add_parser("assemble-abc", help="Build the strengthened A/B/C datasets")
    p.add_argument('--original-dataset',type=Path,required=True,
                    help='Original exported dataset with train.npz and validation.npz')
    p.add_argument('--stage510a-dir',type=Path,required=True,
                    help='Stage 5.10a campaign with suites/ and audited reports')
    p.add_argument('--output-dir',type=Path,required=True,
                    help='New directory: never overwrites existing results')
    p.add_argument('--expected-original-sha256',default=EXPECTED_TRAIN_HASH,
                    help='SHA-256 of frozen original train.npz')
    p.set_defaults(handler=build)
