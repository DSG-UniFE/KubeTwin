"""Synthetic preflight tests for Stage 5.10d.2; no KubeTwin runs."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import torch

from noms_2027_scripts import evaluate as c


class MockFeasibility:
    def __init__(self, path):
        self.spec = json.loads(Path(path).read_text())

class Fixture(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory(); self.addCleanup(self.t.cleanup)
        r = Path(self.t.name)
        self.repo = r/'repo'; self.ev = self.repo/'environment_v2b'; self.ev.mkdir(parents=True)
        self.parent = self.ev/'stage56_switch_worker.py'; self.parent.write_text('parent stub')
        self.data = r/'dataset'; self.ck = r/'checkpoints'; self.source = r/'stage56'; self.source.mkdir()
        self.feas = r/'feas.json'; self.feas.write_text(json.dumps({'replicas': {'S': 1}, 'capacities': {}, 'requests':{}}))
        self.base = r/'base.conf'; self.base.write_text('frozen simulator configuration')
        self.req = r/'request.csv'; self.req.write_text('arrival\n1\n')
        self.meta = r/'metadata.json'; self.meta.write_text('{}')
        self.initial = r/'initial.json'; self.initial.write_text('{}')
        self.out = r/'output'
        self.scaler = {'state_mean':[0.]*28,'state_scale':[1.]*28,'rtg_mean':[0.]*3,'rtg_scale':[1.]*3}
        for arm in c.ARMS:
            d=self.data/arm; d.mkdir(parents=True)
            np.savez_compressed(d/'train.npz',x=np.arange(10))
            (d/'validation.npz').write_bytes(b'same frozen validation')
            (d/'train_fitted_scaler.json').write_text(json.dumps(self.scaler))
            (d/'summary.json').write_text(json.dumps({'source_blocks':[
                {'split':'train','start':0,'end':6},
                {'split':'validation','start':30,'end':36}]}))
        c.write_json(self.data/'stage510b_report.json', {
            'schema':'stage510b-abc-strengthened-v1',
            'new_episode_counts': {'baseline':36,'diversified':36},
            'datasets': {'A_original':{'trajectories':42,'transitions':210},
                         'B_scaled':{'trajectories':78,'transitions':390},
                         'C_diversified':{'trajectories':78,'transitions':390}},
            'original_train_sha256':c.digest(self.data/'A_original'/'train.npz'),
            'original_validation_sha256':c.digest(self.data/'A_original'/'validation.npz'),
            'original_scaler_sha256':c.digest(self.data/'A_original'/'train_fitted_scaler.json')})
        for seed in c.SEEDS:
            for arm,model in c.CASES:
                target=self.ck/f'seed_{seed}'/arm/model; target.mkdir(parents=True)
                family='preference_dt_stage52' if model.startswith('dt_') else 'preference_bc_stage52'
                data=self.data/arm
                ckpt=dict(algorithm=family, hyperparameters={'context_len':1 if model=='dt_context1' else 5,
                           'bc_use_rtg':model=='goal_bc'},feasibility_spec=json.loads(self.feas.read_text()),
                           train_fitted_scaler=self.scaler, dataset_sha256={'train':c.digest(data/'train.npz'),
                           'validation':c.digest(data/'validation.npz'),'feasibility_config':c.digest(self.feas)})
                torch.save(ckpt,target/'best.pt')
                job={'schema':'stage510c-job-v1','seed':seed,'arm':arm,'model':model,
                    'train_sha256':c.digest(data/'train.npz'),
                    'validation_sha256':c.digest(data/'validation.npz'),
                    'scaler_sha256':c.digest(data/'train_fitted_scaler.json'),
                    'feasibility_sha256':c.digest(self.feas)}
                c.write_json(target/'stage510c_job.json',job)
                c.write_json(target/'stage510c_completion.json',
                             {'sha256':{'best.pt':c.digest(target/'best.pt')}})
        self.pair = {'request_seed':'3','initial_seed':'4','initial_global_action_id':'9',
                     'workload_instance_id':'test_w40_w46','request_csv_path':str(self.req),
                     'workload_metadata_path':str(self.meta),'first_decision_s':'122.0',
                     'decision_interval_s':'60.0'}
        plan={'schema':'stage56-exploratory-switch-v1','evaluation_switch_step':2,
              'worker_sha256':c.digest(self.parent),'base_conf':str(self.base),
              'pairing':self.pair,'trajectories':[],'generated_hashes':{}}
        for source_model in sorted(set(c.SOURCE_MODEL.values())):
            for scenario in c.SCENARIOS:
                sid=f'v2b56_{source_model}_{scenario}_b0000'
                pref,sw=self.scenario_prefs(scenario)
                cfg={'algorithm':{'bc':'bc','goal_bc':'goal_bc','dt':'dt','dt_context1':'dt'}[source_model],
                     'goal_protocol':'support_reanchor_v1',
                     'feasibility_spec':json.loads(self.feas.read_text()),
                     'preference_switch_schedule':[] if sw is None else [{'step':2,'preference_label':sw}]}
                conf=self.source/'configs'/f'{sid}.json'; c.write_json(conf,cfg)
                sched=self.source/'schedules'/f'{sid}.json'
                c.write_json(sched, {'metadata':{'behavior':sid},'actions':[{'name':f'placeholder_{i}'} for i in range(5)]})
                row={'trajectory_id':sid,'behavior':sid,'split':'test',
                     'source_start_window':'40','source_end_window':'46','horizon':'5',
                     'schedule_path':str(sched),'initial_allocation_path':str(self.initial),**self.pair}
                man=self.source/'manifests'/f'{sid}.csv'; c.write_csv(man,[row],list(row))
                for p in (conf,sched,man):plan['generated_hashes'][str(p.relative_to(self.source))]=c.digest(p)
                plan['trajectories'].append({'trajectory_id':sid})
        c.write_json(self.source/'stage56_plan.json',plan)
        self.archived_worker_path = patch.object(c, "historical_source", lambda path: self.parent)
        self.archived_worker_path.start()
        self.addCleanup(self.archived_worker_path.stop)
        self.mockmods={
            'preference_learning':types.ModuleType('preference_learning'),
            'preference_learning.feasibility':types.ModuleType('preference_learning.feasibility')}
        self.mockmods['preference_learning.feasibility'].ExactFeasibility=MockFeasibility
        self.args=types.SimpleNamespace(stage56_dir=self.source,dataset_root=self.data,
            checkpoints_root=self.ck,feasibility_config=self.feas,output_dir=self.out,
            device='cpu',seeds=list(c.SEEDS))

    @staticmethod
    def scenario_prefs(s):
        return {'cost_to_latency':('cost','latency'),'latency_to_cost':('latency','cost'),
                'constant_cost':('cost',None),'constant_latency':('latency',None)}[s]

    def do_prepare(self):
        with patch.dict(sys.modules,self.mockmods):
            c.prepare_development(self.args)

    def test_plan_and_seals(self):
        self.do_prepare()
        plan = c.validate_plan(self.out)
        self.assertEqual(len(plan['trajectories']),72)
        self.assertEqual(len(plan['cases']),18)
        self.assertEqual(len({x['trajectory_id'] for x in plan['trajectories']}),72)
        self.assertEqual({x['seed'] for x in plan['trajectories']},set(c.SEEDS))
        for x in plan['trajectories']:
            conf=c.read_json(self.out/'configs'/f'{x["trajectory_id"]}.json')
            self.assertEqual(conf['stage59b_case'],x['case'])
            self.assertEqual(conf['stage510d2_seed'],x['seed'])
            self.assertEqual(Path(conf['train_npz']),self.data/x['arm']/'train.npz')
            self.assertEqual(Path(conf['checkpoint']),self.ck/f'seed_{x["seed"]}'/x['arm']/x['model']/'best.pt')
        self.assertEqual(len({x['source_stage56_id'] for x in plan['trajectories']}),16)
        # Tamper detection after the preparation has frozen its inputs.
        tamper=self.ck/'seed_42'/'C_diversified'/'dt_context1'/'stage510c_job.json'
        tamper.write_text('modified')
        with self.assertRaisesRegex(ValueError,'External prepared input changed'):
            c.validate_plan(self.out)

    def test_no_test_leakage(self):
        self.data.joinpath('C_diversified/summary.json').write_text(json.dumps({'source_blocks':[
            {'split':'train','start':35,'end':42}]}))
        with patch.dict(sys.modules,self.mockmods):
            with self.assertRaisesRegex(ValueError,'training source overlaps'):
                c.prepare_development(self.args)
        self.assertFalse(self.out.exists())

    def test_reject_bad_source_and_wrong_checkpoint_job(self):
        bad=self.ck/'seed_777'/'C_diversified'/'goal_bc'/'stage510c_job.json'
        obj=c.read_json(bad);obj['seed']=1;c.write_json(bad,obj)
        with patch.dict(sys.modules,self.mockmods):
            with self.assertRaisesRegex(ValueError,'provenance mismatch'):
                c.prepare_development(self.args)
        self.assertFalse(self.out.exists())

    def test_ids_and_dimensions(self):
        ids=[c.run_id(seed,arm,model,s) for seed in c.SEEDS for arm,model in c.CASES for s in c.SCENARIOS]
        self.assertEqual(len(ids),72)
        self.assertEqual(len(set(ids)),72)
        self.assertTrue(all(len(x)<120 for x in ids))

if __name__=='__main__':unittest.main()
