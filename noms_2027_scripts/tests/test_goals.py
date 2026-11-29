"""Run via python -m unittest noms_2027_scripts.tests.test_goals -v.
This does not run KubeTwin. DT runtime remains dependent on transformers in kt_env.
"""
from __future__ import annotations
import copy
import json
import tempfile
import unittest
from pathlib import Path
import numpy as np
import torch

from noms_2027_scripts._placement import DOMAINS,SERVICES
from noms_2027_scripts._learned_policy import LearnedOnlinePolicy, TrainingGoalSupport,sha256
from preference_learning.feasibility import ExactFeasibility
from preference_learning.models import PreferenceBC


class GoalSupportTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        original=Path(__file__).resolve().parents[2]/'preference_learning'/'test_feasibility_config.json'
        self.feas=self.root/'feasible.json';self.feas.write_text(original.read_text())
        self.mask=ExactFeasibility(self.feas)
        self.spec=self.mask.spec
        self.train=self.root/'train.npz'
        ids=np.repeat(np.array(['latency_expert','migration_expert']),5)
        pref=np.repeat(np.array([[.9,.05,.05],[.05,.05,.9]]),5,axis=0)
        t=np.tile(np.arange(5),2)
        goals=np.vstack([
            np.array([[-.050,-.020,-3],[-.040,-.016,0],[-.030,-.012,0],[-.020,-.008,0],[-.010,-.004,0]]),
            np.array([[-.140,-.016,0],[-.110,-.012,0],[-.080,-.009,0],[-.050,-.006,0],[-.020,-.003,0]])])
        np.savez_compressed(self.train,trajectory_ids=ids,timesteps=t,preferences=pref,returns_to_go=goals)
        self.support=TrainingGoalSupport(self.train)
        self.ck={}
        for kind in ('bc','goal_bc'):
            use_rtg=kind=='goal_bc'
            torch.manual_seed(13)
            m=PreferenceBC(self.mask,hidden=16,dropout=0.,condition_rtg=use_rtg)
            path=self.root/f'{kind}.pt'
            torch.save({'algorithm':'preference_bc_stage52','state_dict':m.state_dict(),
                'validation_metrics':{'nll':1.},
                'hyperparameters':{'hidden':16,'dropout':0.,'n_layer':2,'n_head':4,
                                    'context_len':5,'bc_use_rtg':use_rtg},
                'train_fitted_scaler':{'state_mean':[0.]*28,'state_scale':[1.]*28,
                                       'rtg_mean':[0.]*3,'rtg_scale':[1.]*3},
                'feasibility_spec':self.spec,'dataset_sha256':{'train':sha256(self.train)}},path)
            self.ck[kind]=path

    def tearDown(self):
        self.temp.cleanup()

    def config(self,kind='goal_bc',mode='support_reanchor_v1'):
        rates={d:{'cpu':v,'memory':v} for d,v in zip(DOMAINS,(.20,.12,.08))}
        return {'algorithm':kind,'train_npz':str(self.train),'checkpoint':str(self.ck[kind]),
                'preference':[.9,.05,.05],'feasibility_spec':self.spec,
                'feasibility_config':str(self.feas),'cost_spec':{**self.spec,'rates':rates},
                'device':'cpu','goal_protocol':mode}

    def request(self,allocation=None,step=0):
        if allocation is None:
            ids=self.mask.padding_action
            allocation={s:dict(self.mask.helper.catalogs[s][ids[i]]) for i,s in enumerate(SERVICES)}
        state={s:{'replicas':self.spec['replicas'][s],
            'current_rps_mean':100.,'current_rps_max':100.,'current_rps_min':100.,
            'utilization_mean':.1,'queue_length_total':0} for s in SERVICES}
        return {'step':step,'simulation_time_s':122+60*step,'state':state,
            'allocation_before':allocation,
            'previous_interval':{'mean_ttr_s':.023,'p95_ttr_s':.03,'p99_ttr_s':.04,'mean_queue_time_s':0.}}

    def test_training_suffix_is_observed_joint_vector(self):
        target,meta=self.support.choose_suffix(1,np.array([.9,.05,.05]),[+.2,+.3,+14])
        self.assertTrue(np.array_equal(target,[-.04,-.016,0]))
        self.assertEqual(meta['source_trajectory'],'latency_expert')
        self.assertEqual(meta['source_timestep'],1)

    def test_goal_source_validation_rejects_synthetic_goal(self):
        self.support.recorded_initial_goal('latency_expert',[-.05,-.02,-3])
        with self.assertRaises(ValueError):
            self.support.recorded_initial_goal('latency_expert',[-.001,-.002,-3])
        with self.assertRaises(ValueError):
            self.support.choose_suffix(7,np.array([.9,.05,.05]),[0,0,0])

    def test_reanchor_only_after_observed_previous_reward(self):
        policy=LearnedOnlinePolicy(self.config())
        first=policy.infer(self.request())
        self.assertIsNone(first['diagnostics']['goal_reanchor'])
        self.assertTrue(policy.masker.helper.check_joint(first['diagnostics']['joint_action_ids']))
        # Simulate a strong *observed* migration penalty. No future reward used.
        policy._previous_reward=lambda request,time:np.array([-.020,-.008,-12.],dtype=np.float64)
        second=policy.infer(self.request(first['allocation'],step=1))
        d=second['diagnostics']
        self.assertEqual(d['goal_protocol'],'support_reanchor_v1')
        self.assertGreater(d['raw_remaining_goal_rtg_before_reanchor'][2],0)
        self.assertIsNotNone(d['goal_reanchor'])
        self.assertEqual(d['goal_reanchor']['source_timestep'],1)
        self.assertLessEqual(max(d['remaining_goal_rtg_before_action']),0)
        self.assertEqual(d['goal_reanchor_event_count'],1)
        self.assertEqual(d['cumulative_observed_reward'],[-.020,-.008,-12.])
        self.assertFalse(d['goal_current_state_reachability_guaranteed'])
        self.assertTrue(policy.masker.helper.check_joint(d['joint_action_ids']))

    def test_legacy_mode_preserves_overshot_raw_target(self):
        policy=LearnedOnlinePolicy(self.config(mode='legacy'))
        first=policy.infer(self.request())
        policy._previous_reward=lambda request,time:np.array([-.020,-.008,-12.],dtype=np.float64)
        second=policy.infer(self.request(first['allocation'],step=1))
        self.assertIsNone(second['diagnostics']['goal_reanchor'])
        self.assertGreater(second['diagnostics']['remaining_goal_rtg_before_action'][2],0)

    def test_goal_override_must_be_complete_training_episode(self):
        cfg=self.config()
        cfg['goal_vector_override']=[-.14,-.016,0]
        cfg['goal_vector_override_source_training_trajectory']='migration_expert'
        policy=LearnedOnlinePolicy(cfg)
        self.assertEqual(policy.goal_metadata['source_trajectory'],'migration_expert')
        cfg['goal_vector_override']=[-.14,-.015,0]
        with self.assertRaises(ValueError):LearnedOnlinePolicy(cfg)

    def test_bc_uses_same_protocol_but_does_not_condition_on_goal(self):
        policy=LearnedOnlinePolicy(self.config(kind='bc'))
        first=policy.infer(self.request())
        self.assertTrue(first['ok'])
        self.assertEqual(first['diagnostics']['goal_protocol'],'support_reanchor_v1')

    def test_train_goal_support_malformed_positive_reward_rejected(self):
        path=self.root/'invalid.npz'
        np.savez(path,trajectory_ids=['x'],timesteps=[0],preferences=[[1,0,0]],
                 returns_to_go=[[.1,-.2,-2.]])
        with self.assertRaises(ValueError):TrainingGoalSupport(path)

if __name__=='__main__':unittest.main()
