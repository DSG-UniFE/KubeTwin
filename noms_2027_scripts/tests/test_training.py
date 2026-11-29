"""Stage 5.10c regression tests using synthetic NPZs; no model training/KubeTwin."""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

from noms_2027_scripts.train import build_protocol, jobs, parse_args


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def arrays(episodes, kind='original'):
    n=episodes*5
    states=np.zeros((n,28),np.float32)
    states[:,0]=np.repeat(np.arange(episodes),5)
    limit={'original':23,'baseline':34,'diversified':77,'validation':10}[kind]
    idx=np.arange(n)
    # 4 categorical action heads, all within catalog limits.
    ai=idx%limit
    actions=np.stack([ai%10, ai%15, ai%45, ai%28],axis=1).astype(np.int32)
    prefs=np.tile(np.array([[.9,.05,.05]],np.float32),(n,1))
    reward=np.tile(np.array([[-.1,-.02,-1.]],np.float32),(n,1))
    rtg=np.repeat(np.arange(5,0,-1),episodes)[:,None]*reward
    ts=np.tile(np.arange(5),episodes).astype(np.int32)
    term=ts==4
    ids=np.repeat(np.array([f'{kind}_{i:03d}' for i in range(episodes)]),5)
    return dict(states=states,states_normalized=states.copy(), actions=actions,
                preferences=prefs,rewards=reward, returns_to_go=rtg,
                returns_to_go_normalized=rtg.copy(),timesteps=ts,
                terminals=term,trajectory_ids=ids,block_ids=ids.copy(),
                preference_labels=np.repeat(np.array(['latency']),n))


def make_fixture(root, mock_trainer=False):
    root=Path(root)
    src=root/'dataset'
    src.mkdir()
    original=arrays(42,'original')
    valid=arrays(14,'validation')
    counts={}
    for arm in ('A_original','B_scaled','C_diversified'):
        directory=src/arm
        directory.mkdir()
        if arm=='A_original':
            tr=original
        else:
            added=arrays(36,'baseline' if arm=='B_scaled' else 'diversified')
            tr={k:np.concatenate((original[k],added[k]),axis=0) for k in original}
        np.savez_compressed(directory/'train.npz',**tr)
        np.savez_compressed(directory/'validation.npz',**valid)
        (directory/'train_fitted_scaler.json').write_text('{"scale": "unchanged"}')
        (directory/'schema.json').write_text('{"state_dim":28}')
        (directory/'summary.json').write_text('{"status":"valid"}')
        counts[arm]={'trajectories':len(set(tr['trajectory_ids'].tolist())),
                     'transitions':len(tr['actions']),
                     'joint_actions_distinct':len(set(map(tuple,tr['actions'].tolist())))}
    rep={'schema':'stage510b-abc-strengthened-v1',
         'new_episode_counts':{'baseline':36,'diversified':36},
         'datasets':counts,
         'original_train_sha256':digest(src/'A_original/train.npz'),
         'original_validation_sha256':digest(src/'A_original/validation.npz'),
         'original_scaler_sha256':digest(src/'A_original/train_fitted_scaler.json')}
    (src/'stage510b_report.json').write_text(json.dumps(rep))
    trainer_dir=root/'preference_learning'
    trainer_dir.mkdir()
    for name in ('train.py','dataset.py','models.py',
                 'feasibility.py','multihead_bc_v1.py','multihead_dt_v1.py'):
        (trainer_dir/name).write_text('')
    if mock_trainer:
        code='''
import argparse,hashlib,json
from pathlib import Path
import numpy as np
p=argparse.ArgumentParser()
for name in ('algorithm','train-npz','validation-npz','feasibility-config','output-dir',
'epochs','batch-size','lr','patience','seed','hidden','n-layer','n-head','dropout','device','context-len'):
 p.add_argument('--'+name)
p.add_argument('--bc-use-rtg',action='store_true')
a=p.parse_args()
def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
with np.load(a.train_npz) as x:
 n=len(set(x['trajectory_ids'].tolist()))
 samples=len(x['actions'])
with np.load(a.validation_npz) as x:
 vn=len(set(x['trajectory_ids'].tolist()))
 vs=len(x['actions'])
folder=Path(a.output_dir)
summary={'algorithm':a.algorithm,'bc_use_rtg':a.bc_use_rtg,'mode':'validation_selection',
 'train_episodes':n,'validation_episodes':vn,'train_samples':samples,'validation_samples':vs,
 'train_fitted_scaler_loaded':True,'best_epoch':1,'best_monitor_nll':2.0,
 'last_epoch':1,'parameters':8,
 'dataset_sha256':{'train':sha(a.train_npz),'validation':sha(a.validation_npz),
 'feasibility_config':sha(a.feasibility_config)}}
(folder/'summary.json').write_text(json.dumps(summary))
(folder/'best.pt').write_bytes(b'fake-best')
(folder/'last.pt').write_bytes(b'fake-last')
(folder/'training_history.csv').write_text('epoch,val_nll\\n1,2.0\\n')
'''
        (trainer_dir/'train.py').write_text(code)
    config=root/'feasibility.json'
    config.write_text('{"fixture":true}')
    argv=['--dataset-root',str(src),'--output-dir',str(root/'training'),
          '--feasibility-config',str(config),'--trainer',str(trainer_dir/'train.py')]
    return argv


class MultiSeedTest(unittest.TestCase):
    def test_plan_and_frozen_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv=make_fixture(tmp)
            plan=build_protocol(parse_args(argv))
            self.assertEqual(len(jobs(plan)),36)
            self.assertEqual(plan['seeds'],[42,123,777])
            self.assertEqual(plan['datasets']['C_diversified']['trajectories'],78)
            self.assertEqual(len({plan['dataset_hashes'][arm]['validation.npz'] for arm in plan['arms']}),1)
            self.assertEqual(len({plan['dataset_hashes'][arm]['train_fitted_scaler.json'] for arm in plan['arms']}),1)

    def test_duplicate_seeds_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv=make_fixture(tmp)+['--seeds','42','42']
            with self.assertRaisesRegex(ValueError,'Seeds must be distinct'):
                build_protocol(parse_args(argv))

    def test_resume_and_protocol_drift_with_mock(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv=make_fixture(tmp,mock_trainer=True)
            cli=[sys.executable,str(Path(__file__).parents[1] / 'train.py')]
            p=subprocess.run(cli+argv,capture_output=True,text=True)
            self.assertEqual(p.returncode,0,p.stderr)
            self.assertFalse((Path(tmp)/'training').exists())
            for expected_count in (1,2):
                p=subprocess.run(cli+argv+['--execute','--max-runs','1'],capture_output=True,text=True)
                self.assertEqual(p.returncode,0,p.stderr)
                self.assertIn(f'validated {expected_count} / 36',p.stdout)
            p=subprocess.run(cli+argv+['--execute','--max-runs','1','--lr','0.0002'],
                             capture_output=True,text=True)
            self.assertNotEqual(p.returncode,0)
            self.assertIn('DIFFERENT protocol',p.stderr)


if __name__=='__main__':
    unittest.main()
