"""Materialize the frozen H1/H2 temporal holdouts from Alibaba MCR traces."""

from __future__ import annotations

import csv
import math
from collections import defaultdict
from pathlib import Path

from noms_2027_scripts._common import (
    digest, read_json as json_read, write_json as json_write, write_csv as csv_write,
)


MCR_SERVICES = {
    'S0': '95a6f7f8345e2eca31ee74ddc19d547e7fc0f5c8e65772d7b08a68eb5214dc44',
    'S1': '1bf21ceb4b024afe56aefe9d977a0351b75863ed2e671dd9972f409ace02c664',
    'S3': '648b2a0c2f0a2c60f552c18abbc9ac747657751fc8db49d0f18cc6c5f9f81fe0',
    'S4': 'b4da54834d8c39bbe6d32e5be59e758770a5c40342f92ac34d940a61548e8fd2',
}
REVERSE = {v:k for k,v in MCR_SERVICES.items()}
STEP_MS = 60_000


def integer_timestamp(value):
    """MSRTQps timestamps may be parsed as strings like 123000 or 123000.0."""
    v = float(value)
    if not math.isfinite(v) or abs(v - round(v)) > 1e-5:
        raise ValueError(f'Invalid timestamp: {value!r}')
    return int(round(v))


def protected_profile(path):
    path = Path(path)
    with path.open(newline='', encoding='utf-8') as f:
        rows = list(csv.DictReader(f))
    if not rows or 'window_timestamp' not in rows[0]:
        raise ValueError('Expected full_50_window_operating_profile.csv with window_timestamp column')
    protected = {integer_timestamp(r['window_timestamp']) for r in rows}
    if len(protected) != len(rows):
        raise ValueError('Duplicated protected window timestamps')
    ranges = {}
    for alias in MCR_SERVICES:
        col = f'{alias}_container_rps'
        if col not in rows[0]:
            raise ValueError(f'Missing {col} from protected profile')
        vals = [float(r[col]) for r in rows]
        if not all(math.isfinite(x) and x >= 0 for x in vals):
            raise ValueError(f'Invalid {col} values')
        ranges[alias] = (min(vals), max(vals))
    return protected, ranges


def available_windows(mcr_files, *, chunksize=250000):
    try:
        import pandas as pd
    except ImportError as exc:
        raise RuntimeError('pandas is needed; use existing KubeTwin Python environment') from exc
    # Aggregate by service, time and native instance ID. The same instance/time
    # should occur only once, as checked in the original compact notebook.
    readings = defaultdict(dict)
    duplicate_rows = 0
    source_values = set(REVERSE)
    seen_selected = 0
    for p in mcr_files:
        for chunk in pd.read_csv(p, usecols=['timestamp','msname','msinstanceid','metric','value'],
                                 dtype={'msname':'string','msinstanceid':'string','metric':'string'},
                                 chunksize=chunksize):
            selected = chunk[(chunk['metric'].str.strip() == 'providerRPC_MCR') &
                             (chunk['msname'].str.strip().isin(source_values))]
            seen_selected += len(selected)
            for r in selected.itertuples(index=False):
                alias = REVERSE[str(r.msname).strip()]
                t = integer_timestamp(r.timestamp)
                inst = str(r.msinstanceid)
                v = float(r.value)
                if not math.isfinite(v) or v < 0:
                    raise ValueError(f'Invalid MCR: time={t} service={alias} value={v}')
                key = (t,alias)
                if inst in readings[key]:
                    duplicate_rows += 1
                    if readings[key][inst] != v:
                        raise ValueError(f'Conflicting duplicate MCR instance at {key} {inst}')
                readings[key][inst] = v
    aligned = {}
    for (t, alias), vals in readings.items():
        if t not in aligned: aligned[t] = {}
        # Same interpretation as the notebook's provider_profile_df: summed
        # provider MCR divided by number of reported instances.
        aligned[t][alias] = sum(vals.values())/len(vals)
    valid = {t:fields for t,fields in aligned.items() if set(fields)==set(MCR_SERVICES)}
    return valid, len(aligned), duplicate_rows, seen_selected


SERVICES = ('S0', 'S1', 'S3', 'S4')
REPLICAS = {'S0':3, 'S1':4, 'S3':8, 'S4':6}
STREAMS = {1:'W_S1_rps', 2:'W_S3_rps', 3:'W_S4_rps',
           4:'B_S1_rps', 5:'B_S3_rps', 6:'B_S4_rps'}
WINDOW_DURATION_S = 60
OFFSET_S = 2.0
SWITCH_STEP = 2
FIRST_DECISION_S = 122.0
COOLDOWN_S = 5.0
DEFAULT_BASE_SEED = 20271116


def get_route_probabilities(path):
    with Path(path).open(newline='', encoding='utf8') as f:
        rows = list(csv.DictReader(f))
    required = {'alias','normalized_route_probability'}
    if not rows or not required.issubset(rows[0]):
        raise ValueError(f'{path}: expected columns {sorted(required)}')
    probs = {str(r['alias']).strip(): float(r['normalized_route_probability']) for r in rows}
    expected = {'S1','S3','S4'}
    if set(probs) != expected or any(not math.isfinite(x) or x < 0 for x in probs.values()) or abs(sum(probs.values())-1.0) > 1e-6:
        raise ValueError(f'{path}: bad retained workflow probabilities: {probs}')
    return probs


def validate_frozen_selection(selection, probe, *, selection_path, probe_path):
    if selection.get('schema') != 'stage511-temporal-holdout-selection-v1' or \
       probe.get('schema') != 'stage511-raw-mcr-holdout-probe-v1':
        raise ValueError('Wrong Stage 5.11 selection/probe schema')
    if selection['candidates_source_sha256'] != digest(probe_path):
        raise ValueError('Candidate source changed since holdout selection')
    if selection['protected_profile'] != probe['protected_profile'] or \
       selection['protected_windows'] != probe['protected_timestamps_count']:
        raise ValueError('Profile provenance mismatch')
    if [b['id'] for b in selection['blocks']] != ['H1','H2']:
        raise ValueError('Expected pre-registered H1/H2 blocks only')
    ranked = sorted(probe['candidates'], key=lambda c: c['start_timestamp_ms'])
    for b,c in zip(selection['blocks'], (ranked[0],ranked[-1])):
        if b['window_timestamps_ms'] != c['window_timestamps_ms'] or \
           b['start_timestamp_ms'] != c['start_timestamp_ms'] or \
           b['end_timestamp_ms'] != c['end_timestamp_ms']:
            raise ValueError(f'{b["id"]}: holdout time selection changed')
    sets = [set(b['window_timestamps_ms']) for b in selection['blocks']]
    if sets[0] & sets[1]:
        raise ValueError('Selected H1/H2 windows overlap')
    return [t for b in selection['blocks'] for t in b['window_timestamps_ms']]


def reconstruct_profiles(selection, avail, protected, ranges, *, probs):
    blocks = {}
    for block in selection['blocks']:
        timestamps = block['window_timestamps_ms']
        if len(timestamps) != 7 or any(t in protected for t in timestamps):
            raise ValueError(f'{block["id"]}: incorrect or protected timestamps')
        for t in timestamps:
            if t not in avail or set(avail[t]) != set(SERVICES):
                raise ValueError(f'{block["id"]}: missing four-service raw MCR window {t}')
        profile = []
        plan = []
        outside = 0
        for idx,t in enumerate(timestamps):
            rps = avail[t]
            for s in SERVICES:
                lo,hi = ranges[s]
                outside += int(rps[s]<lo or rps[s]>hi)
            p = {'window_index':idx, 'source_window_index':t//STEP_MS, 'window_timestamp':t}
            p.update({f'{s}_container_rps':float(rps[s]) for s in SERVICES})
            profile.append(p)
            fg_total = REPLICAS['S0']*rps['S0']
            foreground = {a:fg_total*probs[a] for a in ('S1','S3','S4')}
            background = {a:REPLICAS[a]*rps[a]-foreground[a] for a in ('S1','S3','S4')}
            if any(not math.isfinite(v) or v < -1e-8 for v in background.values()):
                raise ValueError(f'{block["id"]}: foreground exceeds background at source t={t}: {background}')
            b = dict(p)
            b.update({f'W_{a}_rps':foreground[a] for a in ('S1','S3','S4')})
            b.update({f'B_{a}_rps':max(0.0,background[a]) for a in ('S1','S3','S4')})
            for a in SERVICES:
                b[f'{a}_target_aggregate_rps'] = REPLICAS[a]*rps[a]
            plan.append(b)
        if outside != block['out_of_original_profile_rps_values_count_out_of_28']:
            raise ValueError(f'{block["id"]}: MCR support mismatch {outside} != frozen report {block["out_of_original_profile_rps_values_count_out_of_28"]}')
        blocks[block['id']] = {'profile':profile,'plan':plan,'outside':outside,'source_windows':[t//STEP_MS for t in timestamps]}
    return blocks


def generate_requests(plan, path, *, base_seed, mix_seed):
    """Stream events per window to limit RAM; preserve all arrivals in strong mix shift."""
    import numpy as np
    import pandas as pd
    rng = np.random.default_rng(base_seed)
    mix_rng = np.random.default_rng(mix_seed)
    stats=[];total_count=0; total_rewrites=0
    with path.open('w', newline='', encoding='utf8') as f:
        f.write('generation_time,workflow_type_id,customer_id\n')
        for row in plan:
            idx = int(row['window_index'])
            t0 = OFFSET_S + idx*WINDOW_DURATION_S
            times_parts=[];id_parts=[]
            n_by_workflow={}
            for workflow_id,col in STREAMS.items():
                rate=float(row[col])
                if rate < 0 or not math.isfinite(rate):
                    raise ValueError('Invalid stream RPS')
                n=int(rng.poisson(rate*WINDOW_DURATION_S))
                n_by_workflow[workflow_id]=n
                if n:
                    times_parts.append(t0 + rng.random(n)*WINDOW_DURATION_S)
                    id_parts.append(np.full(n,workflow_id,dtype=np.uint8))
            if not times_parts:
                continue
            times = np.concatenate(times_parts)
            ids = np.concatenate(id_parts)
            order=np.argsort(times,kind='mergesort')
            times=times[order];ids=ids[order]
            before = {k:int(np.sum(ids==k)) for k in STREAMS}
            original_five=(ids==5)
            into_s1=original_five & (times >= 182.0) & (times < 302.0)
            into_s4=original_five & (times >= 302.0)
            idx_s1=np.flatnonzero(into_s1)
            idx_s4=np.flatnonzero(into_s4)
            change_s1=idx_s1[mix_rng.random(len(idx_s1)) < .05]
            change_s4=idx_s4[mix_rng.random(len(idx_s4)) < .02]
            ids[change_s1]=4
            ids[change_s4]=6
            n_changed=len(change_s1)+len(change_s4)
            total_rewrites += n_changed
            total_count += len(times)
            after = {k:int(np.sum(ids==k)) for k in STREAMS}
            if sum(before.values()) != sum(after.values()) or len(times) != sum(before.values()):
                raise ValueError('Mix shift changed total arrivals')
            frame=pd.DataFrame({'generation_time':times,'workflow_type_id':ids.astype(np.int8),
                                'customer_id':np.ones(len(times),dtype=np.int8)})
            frame.to_csv(f,header=False,index=False,float_format='%.6f')
            stats.append({'window_index':idx,'source_window_timestamp_ms':int(row['window_timestamp']),
                          'raw_requests':len(times),'mix_reassigned_requests':n_changed,
                          'per_workflow_before':before,'per_workflow_after':after})
    return {'generated_requests':total_count,'reassigned_requests':total_rewrites,'per_window':stats}


def prepare(args):
    selection_path=args.selection.resolve(strict=True)
    probe_path=args.probe.resolve(strict=True)
    profile_path=args.aligned_profile.resolve(strict=True)
    route_path=args.route_mix.resolve(strict=True)
    sel=json_read(selection_path); probe=json_read(probe_path)
    validate_frozen_selection(sel,probe,selection_path=selection_path,probe_path=probe_path)
    if str(profile_path) != str(Path(sel['protected_profile']).resolve()):
        raise ValueError('Using a different protected original profile')
    protected,ranges=protected_profile(profile_path)
    if len(protected)!=sel['protected_windows']:
        raise ValueError('Original protected profile has changed')
    mcr_files=[args.mcr_dir/f'MSRTQps_{i}.csv' for i in range(10)]
    if any(not p.is_file() for p in mcr_files):
        raise FileNotFoundError('At least one of the original ten MCR source files is missing')
    if [str(p.resolve()) for p in mcr_files] != probe['mcr_files']:
        raise ValueError('Source MCR paths differ from the original probe')
    probs=get_route_probabilities(route_path)
    print('Reading fixed four-service MCR source files for H1/H2 profiles...')
    avail,raw_n,duplicate_n,selected_count=available_windows(mcr_files,chunksize=args.chunk_size)
    if raw_n!=probe['raw_timestamps_seen'] or len(avail)!=probe['fully_aligned_four_service_timestamps'] or duplicate_n!=0 or selected_count!=probe['raw_provider_selected_rows']:
        raise ValueError('Raw MCR source changed since probe')
    blocks=reconstruct_profiles(sel,avail,protected,ranges,probs=probs)
    output=args.output_dir.resolve()
    if output.exists():
        raise FileExistsError(f'Output already exists (never overwrite): {output}')
    if any(output==p or output in p.parents for p in (profile_path,route_path,probe_path,selection_path)):
        raise ValueError('Output is nested within a source input directory')
    output.mkdir(parents=True)
    report={'schema':'stage511b-materialized-holdout-workloads-v1',
            'status':'profiles_only' if args.profiles_only else 'requests_generated_not_yet_kubetwin_audited',
            'selection_sha256':digest(selection_path),'probe_sha256':digest(probe_path),
            'original_profile_sha256':digest(profile_path),'route_mix_sha256':digest(route_path),
            'mcr_files':[str(p.resolve()) for p in mcr_files],
            'model_checkpoint_status':'NOT_READ_OR_MODIFIED','route_probabilities':probs,'replicas':REPLICAS,
            'source_trace_notice':'Held-out times from SAME Alibaba trace family; not external deployment validation',
            'model_fidelity_notice':'New MCR RPS values exceed original MDN training domain. QoS predictions require explicit caveat.',
            'workload_transformation_notice':'Workflow mix strong reassignment synthetic, not a raw Alibaba workflow observation.',
            'blocks':[]}
    for b in sel['blocks']:
        name=b['id']; data=blocks[name]; parent=output/name;parent.mkdir()
        profile=parent/'operating_profile.csv';plan=parent/'segment_window_plan.csv'
        csv_write(profile,data['profile'],list(data['profile'][0]))
        csv_write(plan,data['plan'],list(data['plan'][0]))
        rec={'id':name,'source_window_indices':data['source_windows'],
             'outside_old_MDN_rate_range_count_of_28':data['outside'],
             'operating_profile_relpath':str(profile.relative_to(output)),
             'operating_profile_sha256':digest(profile),
             'segment_window_plan_relpath':str(plan.relative_to(output)),
             'segment_window_plan_sha256':digest(plan)}
        if not args.profiles_only:
            request_file=parent/'requests.csv'
            seed=args.base_seed+data['source_windows'][0]
            summary=generate_requests(data['plan'],request_file,base_seed=seed,
                                      mix_seed=seed+1_000_000)
            rec.update({'request_csv_relpath':str(request_file.relative_to(output)),
                        'request_csv_sha256':digest(request_file),
                        'request_seed':seed,'mix_seed':seed+1_000_000,
                        'generated_requests':summary['generated_requests'],
                        'reassigned_requests':summary['reassigned_requests']})
            json_write(parent/'generation_summary.json',summary)
            meta={'schema':'stage511b-workload-metadata-v1',
                  'name':'offline_workload_v1','split':'test_temporal_holdout',
                  'segment_id':f'raw_mcr_{data["source_windows"][0]}_{data["source_windows"][-1]}',
                  'source_windows':data['source_windows'],
                  'window_seconds':60,'required_windows':7,'horizon':5,'predecision_windows':2,
                  'decision_times_s':[122.,182.,242.,302.,362.],
                  'first_decision_s':FIRST_DECISION_S,'decision_interval_s':60,
                  'warmup_s':62,'cooldown_s':5,'workload_end_s':422,'simulation_end_s':427,
                  'request_offset_s':OFFSET_S,'request_seed':seed,
                  'generated_requests':summary['generated_requests'],
                  'observed_windows_for_actions':data['source_windows'][1:6],
                  'post_action_outcome_windows':data['source_windows'][2:7],
                  'files':{'request_csv':str(request_file.resolve()),
                           'segment_window_plan':str(plan.resolve()),
                           'operating_profile':str(profile.resolve())},
                  'phase_modulation':{'type':'synthetic_mix_shift_calibration',
                                      'intensity':'strong','s1_heavy_start_s':182.,
                                      's4_heavy_start_s':302.,'s1_rewrite_probability':0.05,
                                      's4_rewrite_probability':0.02,
                                      'reassigned_requests':summary['reassigned_requests']},
                  'validity_notice':report['model_fidelity_notice']}
            json_write(parent/'workload_metadata.json',meta)
        report['blocks'].append(rec)
        print(f'  {name}: raw windows {data["source_windows"][0]}..{data["source_windows"][-1]}, '
              f'MDN-range-out={data["outside"]}/28, '
              f'generated={rec.get("generated_requests", "profiles-only")}')
    json_write(output/'stage511b_materialization_report.json',report)
    print('Stage 5.11b:',report['status'],'output:',output)


def configure_parser(ap):
    ap.add_argument('--selection',type=Path,required=True)
    ap.add_argument('--probe',type=Path,required=True)
    ap.add_argument('--aligned-profile',type=Path,required=True)
    ap.add_argument('--route-mix',type=Path,required=True)
    ap.add_argument('--mcr-dir',type=Path,required=True)
    ap.add_argument('--output-dir',type=Path,required=True)
    ap.add_argument('--base-seed',type=int,default=DEFAULT_BASE_SEED)
    ap.add_argument('--chunk-size',type=int,default=250000)
    ap.add_argument('--profiles-only',action='store_true',
                    help='Check source rates and write 7-window plans without generating requests')
    ap.set_defaults(handler=prepare)
