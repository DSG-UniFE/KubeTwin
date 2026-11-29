#!/usr/bin/env python3
"""Plan and run the v2b A/B/C multiseed training and validation selection."""
from __future__ import annotations

import argparse
import collections
import csv
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from noms_2027_scripts._common import ROOT, digest as file_sha

ARMS = ('A_original', 'B_scaled', 'C_diversified')
MODELS = {
    'preference_bc': ('bc', False, None),
    'goal_bc': ('bc', True, None),
    'dt_context5': ('dt', False, 5),
    'dt_context1': ('dt', False, 1),
}
DATASET_EXPECTED = {
    'A_original': (42, 210),
    'B_scaled': (78, 390),
    'C_diversified': (78, 390),
}
REQUIRED_TRAINER_FILES = (
    'dataset.py', 'models.py', 'feasibility.py', 'multihead_bc_v1.py', 'multihead_dt_v1.py',
)



def json_read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def json_write(path, obj):
    Path(path).write_text(json.dumps(obj, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def npz_inspect(path: Path):
    required = {'states', 'states_normalized', 'actions', 'preferences',
                'returns_to_go', 'returns_to_go_normalized', 'rewards',
                'timesteps', 'terminals', 'trajectory_ids'}
    with np.load(path, allow_pickle=False) as z:
        missing = required - set(z.files)
        if missing:
            raise ValueError(f'{path}: missing NPZ fields {sorted(missing)}')
        n = len(z['actions'])
        if z['actions'].shape != (n, 4) or z['states_normalized'].shape != (n, 28):
            raise ValueError(f'{path}: unexpected action/state shapes')
        if z['preferences'].shape != (n, 3) or z['returns_to_go'].shape != (n, 3):
            raise ValueError(f'{path}: unexpected preference/RTG shapes')
        acts = z['actions'].tolist()
        ids = z['trajectory_ids'].tolist()
        traj = len(set(ids))
        distinct = len(set(map(tuple, acts)))
        return {'transitions':n, 'trajectories':traj, 'joint_actions_distinct':distinct}


def prefix_integrity(dataset_root):
    """The original Stage 5.2 transitions must remain identical in B/C."""
    with np.load(dataset_root/'A_original'/'train.npz', allow_pickle=False) as baseline:
        for arm in ARMS[1:]:
            with np.load(dataset_root/arm/'train.npz', allow_pickle=False) as added:
                if set(added.files) != set(baseline.files):
                    raise ValueError(f'{arm}: NPZ fields differ from A')
                for key in baseline.files:
                    a = baseline[key]
                    b = added[key]
                    if not np.array_equal(a, b[:len(a)]):
                        raise ValueError(f'{arm}: modified original data in {key}')


def build_protocol(args):
    data_root = args.dataset_root.absolute()
    trainer = args.trainer.absolute()
    feas = args.feasibility_config.absolute()
    report_path = data_root/'stage510b_report.json'
    for p in [report_path, trainer, feas]:
        if not p.is_file():
            raise FileNotFoundError(p)
    report = json_read(report_path)
    if report.get('schema') != 'stage510b-abc-strengthened-v1':
        raise ValueError('Expected the audited Stage 5.10b dataset report')
    if report.get('new_episode_counts') != {'baseline':36, 'diversified':36}:
        raise ValueError('Unexpected number of new episodes in Stage 5.10b')
    if len(set(args.seeds)) != len(args.seeds) or any(seed < 0 for seed in args.seeds):
        raise ValueError('Seeds must be distinct non-negative integers')
    if not args.seeds:
        raise ValueError('At least one seed is required')
    if not (args.epochs >= 1 and args.batch_size >= 1 and args.patience >= 0 and
            args.lr > 0 and args.hidden >= 1 and args.n_layer >= 1 and args.n_head >= 1 and
            0 <= args.dropout < 1 and args.max_runs >= 0):
        raise ValueError('Invalid hyperparameters')
    if args.device not in ('auto','cpu','cuda'):
        raise ValueError('Device must be auto, cpu or cuda')
    if len(set(args.models)) != len(args.models) or not args.models:
        raise ValueError('Specify distinct, nonempty model names')
    for model in args.models:
        if model not in MODELS:
            raise ValueError(f'Unknown model {model}')

    module_hashes = {}
    for name in (trainer.name, *REQUIRED_TRAINER_FILES):
        path = trainer.parent/name
        if not path.is_file():
            raise FileNotFoundError(f'Missing trainer source {path}')
        module_hashes[name] = file_sha(path)

    placement = Path(__file__).resolve().with_name("_placement.py")
    module_hashes[placement.relative_to(ROOT).as_posix()] = file_sha(placement)

    hashes, stats = {}, {}
    for arm in ARMS:
        base = data_root/arm
        names = ('train.npz','validation.npz','train_fitted_scaler.json','schema.json','summary.json')
        paths = {name:base/name for name in names}
        for p in paths.values():
            if not p.is_file():
                raise FileNotFoundError(p)
        hashes[arm] = {name:file_sha(p) for name,p in paths.items()}
        stats[arm] = npz_inspect(paths['train.npz'])
        expected_episodes, expected_transitions = DATASET_EXPECTED[arm]
        if (stats[arm]['trajectories'],stats[arm]['transitions']) != (expected_episodes,expected_transitions):
            raise ValueError(f'{arm}: expected {expected_episodes}/{expected_transitions}, got {stats[arm]}')
        rep_stats = report['datasets'][arm]
        for key in ('trajectories','transitions','joint_actions_distinct'):
            if stats[arm][key] != rep_stats[key]:
                raise ValueError(f'{arm}: report mismatch on {key}')
        if npz_inspect(paths['validation.npz'])['trajectories'] != 14:
            raise ValueError(f'{arm}: expected 14 validation trajectories')
        if hashes[arm]['validation.npz'] != report['original_validation_sha256']:
            raise ValueError(f'{arm}: validation dataset differs from frozen original')
        if hashes[arm]['train_fitted_scaler.json'] != report['original_scaler_sha256']:
            raise ValueError(f'{arm}: scaler differs from frozen original')
    if hashes['A_original']['train.npz'] != report['original_train_sha256']:
        raise ValueError('Original A training dataset changed')
    prefix_integrity(data_root)

    # Save absolute paths without resolving symbolic links to the system Python.
    protocol = {
        'schema':'stage510c-frozen-abc-multiseed-v1',
        'dataset_root':str(data_root),
        'stage510b_report_sha256':file_sha(report_path),
        'trainer':str(trainer),
        'trainer_module_hashes':module_hashes,
        'feasibility_config':str(feas),
        'feasibility_sha256':file_sha(feas),
        'dataset_hashes':hashes,
        'datasets':stats,
        'python_executable':str(Path(sys.executable).absolute()),
        'seeds':list(args.seeds), 'models':list(args.models), 'arms':list(ARMS),
        'hyperparameters':{'epochs':args.epochs, 'batch_size':args.batch_size,
                           'lr':args.lr, 'patience':args.patience, 'hidden':args.hidden,
                           'n_layer':args.n_layer,'n_head':args.n_head,
                           'dropout':args.dropout, 'device':args.device},
        'comparison_caveat':(
            'All three datasets share original validation and scaler. B/C match in '
            'episode counts and paired generation inputs but not target quality. '
            'Three optimizer seeds do not provide independent workload replicates.')
    }
    return protocol


def jobs(protocol):
    return [(seed,arm,model)
            for seed in protocol['seeds']
            for arm in ARMS
            for model in protocol['models']]


def target_dir(output, seed, arm, model):
    return output/f'seed_{seed}'/arm/model


def train_command(protocol, seed, arm, model, target):
    algo, bc_use_rtg, context_len = MODELS[model]
    hp = protocol['hyperparameters']
    dataset = Path(protocol['dataset_root'])/arm
    command = [protocol['python_executable'], protocol['trainer'],
               '--algorithm',algo,
               '--train-npz',str(dataset/'train.npz'),
               '--validation-npz',str(dataset/'validation.npz'),
               '--feasibility-config',protocol['feasibility_config'],
               '--output-dir',str(target),
               '--epochs',str(hp['epochs']), '--batch-size',str(hp['batch_size']),
               '--lr',str(hp['lr']), '--patience',str(hp['patience']),
               '--seed',str(seed), '--hidden',str(hp['hidden']),
               '--n-layer',str(hp['n_layer']), '--n-head',str(hp['n_head']),
               '--dropout',str(hp['dropout']), '--device',hp['device']]
    if bc_use_rtg:
        command.append('--bc-use-rtg')
    if context_len is not None:
        command.extend(['--context-len',str(context_len)])
    return command


def run_manifest(protocol, seed, arm, model, command):
    dsha = protocol['dataset_hashes'][arm]
    return {
        'schema':'stage510c-job-v1', 'seed':seed, 'arm':arm, 'model':model,
        'train_sha256':dsha['train.npz'],
        'validation_sha256':dsha['validation.npz'],
        'scaler_sha256':dsha['train_fitted_scaler.json'],
        'feasibility_sha256':protocol['feasibility_sha256'],
        'trainer_module_hashes':protocol['trainer_module_hashes'],
        'command':command
    }


def completed(target, manifest, protocol):
    """Return summary only when ALL completion artifacts match recorded hashes."""
    if not target.is_dir():
        return None
    files = {name:target/name for name in ('stage510c_job.json','stage510c_completion.json',
                       'best.pt','last.pt','summary.json','training_history.csv')}
    if any(not p.is_file() for p in files.values()):
        return None
    if json_read(files['stage510c_job.json']) != manifest:
        raise RuntimeError(f'{target}: job manifest differs from frozen protocol')
    completion = json_read(files['stage510c_completion.json'])
    for name in ('best.pt','last.pt','summary.json','training_history.csv'):
        if completion.get('sha256',{}).get(name) != file_sha(files[name]):
            raise RuntimeError(f'{target}: completed artifact changed: {name}')
    summary = json_read(files['summary.json'])
    arm,model = manifest['arm'],manifest['model']
    algo,bc_use_rtg,_ = MODELS[model]
    if (summary.get('mode')!='validation_selection' or
        summary.get('algorithm')!=algo or bool(summary.get('bc_use_rtg'))!=bc_use_rtg or
        summary.get('train_episodes')!=DATASET_EXPECTED[arm][0] or
        summary.get('validation_episodes')!=14 or
        summary.get('train_fitted_scaler_loaded') is not True):
        raise RuntimeError(f'{target}: summary not compatible with Stage 5.10c')
    src = summary.get('dataset_sha256',{})
    if (src.get('train') != manifest['train_sha256'] or
        src.get('validation') != manifest['validation_sha256'] or
        src.get('feasibility_config') != manifest['feasibility_sha256']):
        raise RuntimeError(f'{target}: checkpoint summary dataset hashes differ')
    if not math.isfinite(float(summary.get('best_monitor_nll',float('nan')))):
        raise RuntimeError(f'{target}: nonfinite validation NLL')
    return summary


def check_unsealed_result(target, manifest):
    """After successful training, verify provenance BEFORE writing completion seal."""
    summary_path = target/'summary.json'
    for filename in ('summary.json','best.pt','last.pt','training_history.csv'):
        if not (target/filename).is_file() or (target/filename).stat().st_size == 0:
            raise RuntimeError(f'{target}: missing/empty {filename}')
    summary = json_read(summary_path)
    algo,bc_use_rtg,_ = MODELS[manifest['model']]
    if (summary.get('algorithm')!=algo or summary.get('mode')!='validation_selection' or
        bool(summary.get('bc_use_rtg')) != bc_use_rtg or
        summary.get('train_episodes') != DATASET_EXPECTED[manifest['arm']][0] or
        summary.get('validation_episodes') != 14 or
        summary.get('train_fitted_scaler_loaded') is not True):
        raise RuntimeError(f'{target}: trainer summary has unexpected model/episode metadata')
    if (summary.get('dataset_sha256') != {
        'train':manifest['train_sha256'], 'validation':manifest['validation_sha256'],
        'feasibility_config':manifest['feasibility_sha256']}):
        raise RuntimeError(f'{target}: wrong source hashes in summary')
    if not math.isfinite(float(summary.get('best_monitor_nll',float('nan')))):
        raise RuntimeError(f'{target}: nonfinite best validation NLL')
    with (target/'training_history.csv').open(newline='',encoding='utf8') as f:
        rows = list(csv.DictReader(f))
    if not rows or not any(math.isclose(float(row['val_nll']),summary['best_monitor_nll'],
                                         abs_tol=1e-5) for row in rows):
        raise RuntimeError(f'{target}: validation NLL not present in training history')
    return summary


def seal_completed(target,manifest):
    if json_read(target/'stage510c_job.json') != manifest:
        raise RuntimeError(f'{target}: job manifest changed')
    check_unsealed_result(target, manifest)
    json_write(target/'stage510c_completion.json', {
        'schema':'stage510c-job-completed-v1',
        'sha256':{name:file_sha(target/name) for name in
                  ('best.pt','last.pt','summary.json','training_history.csv')}
    })


def summarise(root, protocol, write):
    rows=[]
    for seed,arm,model in jobs(protocol):
        target=target_dir(root,seed,arm,model)
        manifest=run_manifest(protocol,seed,arm,model,train_command(protocol,seed,arm,model,target))
        result=completed(target,manifest,protocol)
        if result is None:
            continue
        rows.append({'seed':seed,'arm':arm,'model':model,
                     'train_episodes':result['train_episodes'],
                     'validation_episodes':result['validation_episodes'],
                     'train_samples':result['train_samples'],
                     'validation_samples':result['validation_samples'],
                     'best_epoch':result['best_epoch'],
                     'best_validation_nll':result['best_monitor_nll'],
                     'last_epoch':result['last_epoch'],
                     'parameters':result['parameters'],
                     'checkpoint_sha256':file_sha(target/'best.pt')})
    if write:
        cols=['seed','arm','model','train_episodes','validation_episodes','train_samples',
              'validation_samples','best_epoch','best_validation_nll','last_epoch',
              'parameters','checkpoint_sha256']
        with (root/'stage510c_validation_by_seed.csv').open('w',newline='',encoding='utf8') as f:
            w=csv.DictWriter(f,fieldnames=cols)
            w.writeheader();w.writerows(rows)
        agg=[]
        for model in protocol['models']:
            for arm in ARMS:
                vals=[float(row['best_validation_nll']) for row in rows
                      if row['model']==model and row['arm']==arm]
                if vals:
                    mu=sum(vals)/len(vals)
                    sd=math.sqrt(sum((v-mu)**2 for v in vals)/(len(vals)-1)) if len(vals)>1 else float('nan')
                    agg.append({'model':model,'arm':arm,'n_seeds':len(vals),
                                'mean_validation_nll':mu,'sd_validation_nll':sd})
        with (root/'stage510c_validation_aggregate.csv').open('w',newline='',encoding='utf8') as f:
            w=csv.DictWriter(f,fieldnames=['model','arm','n_seeds','mean_validation_nll','sd_validation_nll'])
            w.writeheader();w.writerows(agg)
        # Matched-seed B-C contrasts are more informative than an unpaired ranking.
        contrasts=[]
        bykey={(r['seed'],r['arm'],r['model']):r for r in rows}
        for seed in protocol['seeds']:
            for model in protocol['models']:
                b=bykey.get((seed,'B_scaled',model))
                c=bykey.get((seed,'C_diversified',model))
                if b and c:
                    contrasts.append({'seed':seed,'model':model,
                        'B_validation_nll':b['best_validation_nll'],
                        'C_validation_nll':c['best_validation_nll'],
                        'C_minus_B':float(c['best_validation_nll'])-float(b['best_validation_nll'])})
        with (root/'stage510c_paired_BC.csv').open('w',newline='',encoding='utf8') as f:
            w=csv.DictWriter(f,fieldnames=['seed','model','B_validation_nll','C_validation_nll','C_minus_B'])
            w.writeheader();w.writerows(contrasts)
    return rows


def parse_args(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--dataset-root',type=Path,required=True)
    p.add_argument('--output-dir',type=Path,required=True)
    p.add_argument('--feasibility-config',type=Path,required=True)
    p.add_argument('--trainer', type=Path, default=ROOT / 'preference_learning' / 'train.py')
    p.add_argument('--seeds',type=int,nargs='+',default=[42,123,777])
    p.add_argument('--models',nargs='+',default=list(MODELS),choices=list(MODELS))
    p.add_argument('--epochs',type=int,default=120)
    p.add_argument('--batch-size',type=int,default=32)
    p.add_argument('--lr',type=float,default=3e-4)
    p.add_argument('--patience',type=int,default=20)
    p.add_argument('--hidden',type=int,default=128)
    p.add_argument('--n-layer',type=int,default=2)
    p.add_argument('--n-head',type=int,default=4)
    p.add_argument('--dropout',type=float,default=0.1)
    p.add_argument('--device',choices=['auto','cpu','cuda'],default='auto')
    p.add_argument('--execute',action='store_true',help='Launch training; otherwise show only the plan')
    p.add_argument('--max-runs',type=int,default=0,
                   help='Maximum new runs to execute this invocation (0=all); completed runs are skipped')
    return p.parse_args(argv)


def main(argv=None):
    args=parse_args(argv)
    proto=build_protocol(args)
    planned=jobs(proto)
    root=args.output_dir.absolute()
    if root == Path(proto['dataset_root']) or root.is_relative_to(Path(proto['dataset_root'])):
        raise ValueError('Do not put checkpoint outputs inside the dataset directory')
    print('STAGE 5.10c MULTI-SEED PLAN:',len(planned),'training runs; datasets 42/78/78')
    print('  seeds:',proto['seeds'],'models:',proto['models'],'device:',proto['hyperparameters']['device'])
    print('  frozen validation SHA256:',proto['dataset_hashes']['A_original']['validation.npz'])
    print('  frozen scaler SHA256:',proto['dataset_hashes']['A_original']['train_fitted_scaler.json'])
    for seed,arm,model in planned:
        print(' ',seed,arm,model,'->',target_dir(root,seed,arm,model))
    if not args.execute:
        print('PLAN ONLY: add --execute to train; --max-runs 1 to smoke-test one model.')
        return
    root.mkdir(parents=True,exist_ok=True)
    proto_path=root/'stage510c_training_protocol.json'
    if proto_path.is_file():
        if json_read(proto_path) != proto:
            raise RuntimeError('Output already contains a DIFFERENT protocol; use a new output directory')
    elif any(root.iterdir()):
        raise RuntimeError('Nonempty output directory without protocol; choose new output path')
    else:
        json_write(proto_path,proto)
    ran=0
    for seed,arm,model in planned:
        target=target_dir(root,seed,arm,model)
        command=train_command(proto,seed,arm,model,target)
        manifest=run_manifest(proto,seed,arm,model,command)
        previous=completed(target,manifest,proto)
        if previous is not None:
            print('SKIP completed:',seed,arm,model,flush=True)
            continue
        if args.max_runs and ran >= args.max_runs:
            print('Reached --max-runs; same command can be resumed.')
            break
        if target.is_dir() and any(target.iterdir()):
            raise RuntimeError(f'PARTIAL RUN in {target}; inspect its log, then choose a new '
                               'output directory or explicitly archive the failed job directory')
        target.mkdir(parents=True,exist_ok=True)
        json_write(target/'stage510c_job.json',manifest)
        print('START:',seed,arm,model,flush=True)
        with (target/'stage510c_stdout.log').open('w',encoding='utf8') as log:
            process=subprocess.Popen(command,stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT,text=True,bufsize=1)
            for line in process.stdout:
                log.write(line);log.flush()
                print('   ',line.rstrip(),flush=True)
            code=process.wait()
        if code:
            raise RuntimeError(f'Trainer exited {code} for {seed}/{arm}/{model}. See '
                               f'{target}/stage510c_stdout.log')
        seal_completed(target,manifest)
        if completed(target,manifest,proto) is None:
            raise RuntimeError(f'Incomplete output after training: {target}')
        ran+=1
    rows=summarise(root,proto,write=True)
    print('STAGE 5.10c: validated',len(rows),'/',len(planned),'trained checkpoints')
    print('  Reports:',root/'stage510c_validation_by_seed.csv',
          root/'stage510c_validation_aggregate.csv',root/'stage510c_paired_BC.csv')
    print('  Validation NLL is teacher-forced; verify switching in closed-loop before claiming adaptability.')


if __name__=='__main__':
    main()
