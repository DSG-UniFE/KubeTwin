"""Generate and verify paired initial-state and behavior exploration suites."""

from __future__ import annotations

import collections
import csv
import hashlib
import json
import math
import random
import sys
from argparse import Namespace
from pathlib import Path

from noms_2027_scripts import _collection
from noms_2027_scripts._common import ROOT, digest as sha, read_csv, under, write_json as dump
from noms_2027_scripts._placement import (
    SERVICES, DOMAINS, ConditionalFeasibility, catalogs_for, greedy_allocation,
    input_path, validate_allocation,
)


ARMS = {
    'baseline': {'candidates': 48, 'exploration_probability': 0.15, 'temperature': 0.03},
    'diversified': {'candidates': 48, 'exploration_probability': 0.35, 'temperature': 0.10},
}
PREFS = ['latency:0.90,0.05,0.05', 'cost:0.05,0.90,0.05', 'balanced:0.34,0.33,0.33']
STYLES = ('edge_heavy', 'balanced', 'cloud_heavy')
SCHEMA = 'stage510a-initial-state-diversification-v1'


def write_csv(path,rows,fields=None):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    if not rows and fields is None: return
    fields=fields or list(rows[0])
    with path.open('w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=fields,extrasaction='ignore');w.writeheader();w.writerows(rows)


def selected_source(source, block_ids, nblocks):
    manifest,conf,req,reps,caps,templates=_collection.load_profile(source)
    candidates=[]
    for bid,row in sorted(templates.items()):
        a=int(row['source_start_window']);b=int(row['source_end_window'])
        if row['split']=='train' and 0<=a<=b<=29:
            candidates.append(bid)
    if block_ids:
        if len(set(block_ids))!=len(block_ids):raise ValueError('Duplicate --only-block')
        if not set(block_ids)<=set(candidates):
            raise ValueError(f'Block is missing or not TRAIN: {block_ids}; available {candidates}')
        selected=sorted(block_ids)
    else:
        selected=candidates[:nblocks]
    if len(selected)!=nblocks:
        raise ValueError(f'Requested {nblocks} distinct TRAIN blocks, only {selected} selected; '
                         f'available {candidates}. Do not silently reuse or relabel validation/test.')
    windows={}
    for block in selected:
        row=templates[block]
        span=set(range(int(row['source_start_window']),int(row['source_end_window'])+1))
        for old,prior in windows.items():
            if span & prior:
                raise ValueError(f'TRAIN block {block} overlaps block {old} in source windows: {sorted(span & prior)}')
        windows[block]=span
    fp=[]
    for block in selected:
        row=templates[block]
        workload=input_path(row['request_csv_path'],manifest)
        if not workload.is_file():raise FileNotFoundError(workload)
        fp.append(sha(workload))
    if len(set(fp))!=len(fp):
        raise ValueError('Selected blocks reuse identical workload files; need distinct source blocks')
    return (manifest,conf,req,reps,caps,templates,selected,fp)


def key_allocation(a, services, domains):
    return tuple(int(a[s][d]) for s in services for d in domains)


def totals(a,services,domains):
    return {d:sum(int(a[s][d]) for s in services) for d in domains}


def choose_allocations(reps,req,caps,seed,samples=700):
    """Deterministic preference-independent feasible candidate pool and 3 diverse anchors."""
    rng=random.Random(seed)
    masker=ConditionalFeasibility(reps,req,caps)
    cats=catalogs_for(reps)
    pool={}
    def add(a):
        validate_allocation(a,reps,req,caps)
        pool[key_allocation(a,SERVICES,DOMAINS)] = a
    for order in (tuple(SERVICES),tuple(reversed(SERVICES))):
        for ds in (( 'edge','fog','cloud'),('cloud','fog','edge'),('fog','edge','cloud')):
            add(greedy_allocation(reps,req,caps,order,ds))
    # Exact suffix-feasible prefix sampler, same admissibility as Stage 5.1.
    for _ in range(samples):
        ids=[]
        for s in SERVICES:
            allowed=[i for i,is_ok in enumerate(masker.mask(ids)) if is_ok]
            if not allowed:raise RuntimeError('Feasibility sampler returned empty domain')
            ids.append(rng.choice(allowed))
        add({s:dict(cats[s][ids[i]]) for i,s in enumerate(SERVICES)})
    if len(pool)<3:
        raise ValueError('Fewer than 3 distinct feasible placements; cannot perform proposed experiment')
    n=sum(reps.values())
    expected_bal={'edge':8*n/21,'fog':10*n/21,'cloud':3*n/21}
    all_items=list(pool.values())
    # Edge- and cloud-oriented anchors maximize their respective domain counts.
    edge=max(all_items,key=lambda a:(totals(a,SERVICES,DOMAINS)['edge'],
                                     -totals(a,SERVICES,DOMAINS)['cloud'],
                                     key_allocation(a,SERVICES,DOMAINS)))
    cloud=max((a for a in all_items if key_allocation(a,SERVICES,DOMAINS)!=key_allocation(edge,SERVICES,DOMAINS)),
              key=lambda a:(totals(a,SERVICES,DOMAINS)['cloud'],
                            -totals(a,SERVICES,DOMAINS)['edge'],
                            key_allocation(a,SERVICES,DOMAINS)))
    excluded={key_allocation(edge,SERVICES,DOMAINS),key_allocation(cloud,SERVICES,DOMAINS)}
    middle=min((a for a in all_items if key_allocation(a,SERVICES,DOMAINS) not in excluded),
               key=lambda a:(sum(abs(totals(a,SERVICES,DOMAINS)[d]-expected_bal[d]) for d in ('edge','fog','cloud')),
                             key_allocation(a,SERVICES,DOMAINS)))
    result={'edge_heavy':edge,'balanced':middle,'cloud_heavy':cloud}
    # Verify all three distinct feasible, and that labels are descriptive, not assumptions.
    assert len({key_allocation(x,SERVICES,DOMAINS) for x in result.values()})==3
    for a in result.values():validate_allocation(a,reps,req,caps)
    return result,len(pool)


def inspect(args):
    source=args.source_dir.expanduser().absolute()
    _,_,req,reps,caps,templates,selected,fp=selected_source(source,args.only_block,args.blocks)
    print(f'Source: {source}\nEligible distinct TRAIN blocks: {selected}')
    print(f'Services and replica counts: {reps}')
    print(f'Two-arm full design: {len(selected)} blocks x 3 initial placements x 3 preferences x '
          f'{args.replicas} behavior seeds x 2 exploration arms = {len(selected)*18*args.replicas} trajectories')
    for block in selected:
        a,n=choose_allocations(reps,req,caps,seed_for(args.seed,block),samples=args.samples)
        print(f'  block {block}, feasible candidates={n}, workload={fp[selected.index(block)][:12]}')
        for style,alloc in a.items():print(f'    {style:12s}: {totals(alloc,SERVICES,DOMAINS)}')


def seed_for(master,block):
    return int(hashlib.sha256(f'stage510a|{master}|{block}'.encode()).hexdigest()[:8],16)


def prepare(args):
    source=args.source_dir.expanduser().absolute();out=args.output_dir.expanduser().absolute()
    if under(out, source) or under(source, out) or out == ROOT:
        raise ValueError('Output must be separate from source profile and repository root')
    if out.exists() and any(out.iterdir()):raise FileExistsError(f'Output already populated: {out}')
    if args.replicas<1 or args.samples<10:raise ValueError('replicas >=1 and samples >=10 required')
    manifest,conf,req,reps,caps,templates,blocks,fps=selected_source(source,args.only_block,args.blocks)
    sources=[]
    # PREPARE before writing: build and check all allocations first.
    for block,fp in zip(blocks,fps):
        variants,found=choose_allocations(reps,req,caps,seed_for(args.seed,block),args.samples)
        for style,alloc in variants.items():
            validate_allocation(alloc,reps,req,caps)
            sources.append((block,style,alloc,found,fp))
    out.mkdir(parents=True,exist_ok=False)
    tasks_csv=[]
    for block,style,alloc,found,fp in sources:
        label=f'b{block:04d}_{style}'
        cloned=out/'sources'/label
        cloned.mkdir(parents=True,exist_ok=False)
        initial=cloned/'initial_allocation.json';dump(initial,alloc)
        (cloned/'alibaba_placement_v2a.conf').write_bytes(conf.read_bytes())
        template=dict(templates[block])
        for field in list(template):
            if field.endswith('_path') and template[field] and field != 'initial_allocation_path':
                # Keep all downstream runner-dependent inputs absolute and unchanged.
                template[field]=str(input_path(template[field],manifest).absolute())
        template['initial_allocation_path']=str(initial.absolute())
        # The original placement metadata would describe a different placement.
        if 'initial_placement_metadata_path' in template:
            template['initial_placement_metadata_path']=''
        write_csv(cloned/'materialized_manifest_stage4.csv',[template],fields=list(template))
        for arm,setting in ARMS.items():
            suite=out/'suites'/arm/label
            print(f'PREPARE {arm}/{label}', flush=True)
            _collection.prepare(Namespace(
                source_dir=cloned, output_dir=suite, max_blocks=1, min_blocks=1,
                only_block=[block], replicas_per_preference=args.replicas,
                seed=seed_for(args.seed, block)*10 + STYLES.index(style),
                preference=list(PREFS), max_preferences=len(PREFS), **setting,
            ))
            tasks_csv.append({'arm':arm,'block':block,'style':style,'suite':str(suite),
                              'initial_allocation_sha256':sha(initial),
                              'workload_sha256':fp,
                              'eligible_initial_candidates':found,
                              **totals(alloc,SERVICES,DOMAINS),
                              'expected_trajectories':len(PREFS)*args.replicas})
    write_csv(out/'stage510a_suites.csv',tasks_csv)
    dump(out/'stage510a_plan.json',{
        'schema':SCHEMA,'source_profile':str(source),
        'source_manifest_sha256':sha(manifest),'source_conf_sha256':sha(conf),
        'blocks':blocks,'source_workload_fingerprints':dict(zip(map(str,blocks),fps)),
        'styles':list(STYLES),'preferences':PREFS,'replicas_per_preference':args.replicas,
        'master_seed':args.seed,'samples_per_block':args.samples,'arms':ARMS,
        'planned_suites':len(tasks_csv),
        'planned_trajectories':sum(int(r['expected_trajectories']) for r in tasks_csv),
        'warning':'Three initial styles reuse the SAME workload per block; they are not independent blocks. '
                  'Preference fixed for each episode. No validation or test windows used; '
                  'the two arm settings vary epsilon and temperature simultaneously.'})
    verify_paired(out)
    print(f'PREPARED {len(tasks_csv)} suites / {sum(int(r["expected_trajectories"]) for r in tasks_csv)} trajectories: {out}')


def read_plan(out):
    out=Path(out).expanduser().absolute();p=json.loads((out/'stage510a_plan.json').read_text())
    if p.get('schema')!=SCHEMA:raise ValueError('Wrong Stage 5.10a plan schema')
    rows=read_csv(out/'stage510a_suites.csv')
    if len(rows)!=p['planned_suites']:raise ValueError('Suite count changed since prepare')
    return out,p,rows


def verify_paired(out):
    out,p,rows=read_plan(out)
    groups=collections.defaultdict(dict)
    for r in rows:
        suite=Path(r['suite']); meta=json.loads((suite/'suite.json').read_text())
        if meta.get('schema')!='kubetwin-v2b51-preference-coverage':raise ValueError(f'Wrong suite schema: {suite}')
        manifest=read_csv(suite/'materialized_manifest_stage5.csv')
        if len(manifest)!=int(r['expected_trajectories']):raise ValueError(f'Trajectory count mismatch: {suite}')
        for line in manifest:
            if line['split']!='train' or int(line['source_start_window'])<0 or int(line['source_end_window'])>29:
                raise ValueError(f'Non-train window: {suite}')
            if sha(line['initial_allocation_path'])!=r['initial_allocation_sha256'] or sha(line['request_csv_path'])!=r['workload_sha256']:
                raise ValueError(f'Unexpected placement/workload mutation: {suite}')
        configs={x['trajectory_id']:json.loads(Path(meta['config_by_trajectory'][x['trajectory_id']]).read_text()) for x in manifest}
        groups[(r['block'],r['style'])][r['arm']]=(manifest,configs)
    for group,arms in groups.items():
        if set(arms)!=set(ARMS):raise ValueError(f'Missing comparison arm for {group}')
        a={x['trajectory_id']:x for x in arms['baseline'][0]}
        b={x['trajectory_id']:x for x in arms['diversified'][0]}
        if a.keys()!=b.keys():raise ValueError(f'Unpaired trajectory IDs for {group}')
        for tid in a:
            for key in ('behavior_seed','block_id','initial_allocation_path','request_csv_path','split','source_start_window','source_end_window'):
                if a[tid][key]!=b[tid][key]:raise ValueError(f'Paired manifest mismatch {group}/{tid}/{key}')
            ac,bc=arms['baseline'][1][tid],arms['diversified'][1][tid]
            for key in ('preference','preference_label','behavior_seed','replicas','requests','capacities','candidates'):
                if ac[key]!=bc[key]:raise ValueError(f'Paired behavior config mismatch {group}/{tid}/{key}')
            for arm,cfg in (('baseline',ac),('diversified',bc)):
                for key,value in ARMS[arm].items():
                    if not math.isclose(float(cfg[key]),float(value),abs_tol=1e-10):
                        raise ValueError(f'Unexpected exploration setting: {group}/{arm}/{tid}/{key}')
    print(f'VERIFIED paired inputs: {len(groups)} block/style groups; no validation/test leakage')
    return rows


def run(args):
    out,p,rows=read_plan(args.output_dir)
    verify_paired(out)
    root=args.kubetwin_root.expanduser().absolute()
    selected=[r for r in rows if not args.only_arm or r['arm']==args.only_arm]
    if args.max_suites:selected=selected[:args.max_suites]
    if not selected:raise ValueError('No suites selected')
    for i,r in enumerate(selected,1):
        print(f'[{i}/{len(selected)}] {"EXECUTE" if args.execute else "DRY RUN"}: '
              f'{r["arm"]} b{r["block"]} {r["style"]}', flush=True)
        _collection.run(Namespace(
            output_dir=Path(r["suite"]), kubetwin_root=root,
            allocation_runner=args.allocation_runner, pipeline_dir=args.pipeline_dir,
            campaign_runner=args.campaign_runner, worker_python=args.worker_python,
            max_trajectories=args.max_trajectories, execute=args.execute,
            require_preflight=False, preference_label=[],
        ))



def audit(args):
    out,p,rows=read_plan(args.output_dir)
    verify_paired(out)
    selected=[r for r in rows if not args.only_arm or r['arm']==args.only_arm]
    if args.max_suites:selected=selected[:args.max_suites]
    for i,r in enumerate(selected,1):
        print(f'[{i}/{len(selected)}] AUDIT {r["arm"]} b{r["block"]} {r["style"]}',flush=True)
        report_dir = None if args.report_dir is None else args.report_dir / r["arm"] / Path(r["suite"]).name
        _collection.audit(Namespace(output_dir=Path(r["suite"]), report_dir=report_dir))
    print(f'Audited {len(selected)} suites; report after all arms completed: prepare_data.py collect paired report --output-dir {out}')


def report(args):
    out, _, rows = read_plan(args.output_dir)
    verify_paired(out)
    historical = any("policy_worker" not in _collection.read_json(Path(row["suite"]) / "suite.json")
                     for row in rows)
    target = args.report_dir or out
    if historical and under(target, out):
        raise ValueError("Specify --report-dir outside the historical collection")
    all_rows=[];episodes=[];group=collections.defaultdict(list)
    for r in rows:
        audit_path=Path(r['suite'])/'reports'/'stage51_closed_loop_audit.json'
        if not audit_path.is_file():raise FileNotFoundError(f'Audit first: {audit_path}')
        a=json.loads(audit_path.read_text())
        if a['issues'] or int(a['valid_trajectories'])!=int(r['expected_trajectories']):
            raise ValueError(f'Suite not fully audited: {r["suite"]}')
        # Reuse validated Stage 5.1 rows for exact measured rewards and migration counts.
        from noms_2027_scripts._collection import audited_rows
        sums,transitions,issues=audited_rows(Path(r['suite']))
        if issues or len(sums)!=int(r['expected_trajectories']):raise ValueError(f'Bad transitions: {r["suite"]}')
        for summary in sums:
            episodes.append({**r,'preference':summary['preference_label'],
                             'trajectory_id':summary['trajectory_id'],
                             'mean_ttr_ms':summary['mean_ttr_ms'],
                             'cost_total_cu':summary['cost_total_cu'],
                             'total_migrations':summary['total_migrations']})
        for t in transitions:
            step=int(t['timestep']);late=step>=2
            count=max(0,round(-float(t['reward_vector'][2])))
            all_rows.append({'arm':r['arm'],'block':r['block'],'style':r['style'],
                             'trajectory_id':t['trajectory_id'],
                             'preference':next((x['preference_label'] for x in sums if x['trajectory_id']==t['trajectory_id']),''),
                             'step':step,'late':int(late),
                             'migration_count':count,'migrated':int(count>0),
                             'joint_action':':'.join(map(str,t['action_ids']))})
    for t in all_rows:
        group[(t['arm'],t['style'])].append(t)
    summary=[]
    for (arm,style),vv in sorted(group.items()):
        late=[x for x in vv if x['late']]
        summary.append({'arm':arm,'style':style,'decisions':len(vv),
                        'late_decisions':len(late),'late_migrating_decisions':sum(x['migrated'] for x in late),
                        'late_migrations':sum(x['migration_count'] for x in late),
                        'all_joint_actions':len({x['joint_action'] for x in vv}),
                        'late_joint_actions':len({x['joint_action'] for x in late}),
                        'episodes':len({x['trajectory_id']+'|'+str(x['block']) for x in vv})})
    write_csv(target/'stage510a_decisions.csv',all_rows)
    write_csv(target/'stage510a_episodes.csv',episodes)
    write_csv(target/'stage510a_coverage_summary.csv',summary)
    dump(target/'stage510a_coverage_report.json',{'schema':SCHEMA+'-report','summary':summary,
         'suites':len(rows),'total_episodes':len(episodes),'total_decisions':len(all_rows),
         'limitations':'Each source workload reused across initial styles/arms/seeds; only distinct source blocks are independent. '
                       'Measured returns differ under randomized behavior. No claim that explorative migrations improve policy.'})
    for s in summary:
        print(f'{s["arm"]:11s} {s["style"]:12s}: late migrations '
              f'{s["late_migrating_decisions"]}/{s["late_decisions"]}, '
              f'late actions={s["late_joint_actions"]}, episodes={s["episodes"]}')
    print('Saved:',target/'stage510a_coverage_report.json')


def add_commands(sub):
    for op in ('inspect','prepare'):
        a=sub.add_parser(op)
        a.add_argument('--source-dir',type=Path,required=True)
        a.add_argument('--blocks',type=int,default=2)
        a.add_argument('--only-block',action='append',type=int,default=[])
        a.add_argument('--replicas',type=int,default=2)
        a.add_argument('--seed',type=int,default=20271114)
        a.add_argument('--samples',type=int,default=700)
        if op=='prepare':
            a.add_argument('--output-dir',type=Path,required=True)
    v=sub.add_parser('verify');v.add_argument('--output-dir',type=Path,required=True)
    for op in ('run','audit'):
        a=sub.add_parser(op)
        a.add_argument('--output-dir',type=Path,required=True)
        a.add_argument('--only-arm',choices=list(ARMS))
        a.add_argument('--max-suites',type=int,default=0)
        if op == 'audit':
            a.add_argument("--report-dir", type=Path)
        if op=='run':
            a.add_argument('--kubetwin-root', type=Path, required=True)
            a.add_argument('--worker-python',default=sys.executable)
            a.add_argument('--allocation-runner',required=True)
            a.add_argument('--pipeline-dir',type=Path,required=True)
            a.add_argument('--campaign-runner',default='run_scaling_campaign_v1.py')
            a.add_argument('--max-trajectories',type=int,default=0)
            a.add_argument('--execute',action='store_true')
    r = sub.add_parser("report")
    r.add_argument("--output-dir", type=Path, required=True)
    r.add_argument("--report-dir", type=Path)
    handlers = {"inspect": inspect, "prepare": prepare, "verify": lambda args: verify_paired(args.output_dir),
                "run": run, "audit": audit, "report": report}
    for command, handler in handlers.items():
        sub.choices[command].set_defaults(handler=handler)
