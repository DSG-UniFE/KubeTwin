"""Stage 5.10d.1 pure regression tests (no KubeTwin runtime or checkpoints)."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from noms_2027_scripts._fixed_state import (
    PREFS,add_stage510a_contexts,summarize,source_npz_lookup,
)


class Stage510d1Test(unittest.TestCase):
    def test_source_npz_episode_rows(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'train.npz'
            np.savez_compressed(p,trajectory_ids=np.asarray(['ep']*5),timesteps=np.arange(5),
                states=np.zeros((5,28),np.float32),returns_to_go=-np.ones((5,3)),
                preferences=np.repeat(PREFS['cost'][None,:],5,axis=0),actions=np.zeros((5,4),int),rewards=np.zeros((5,3)))
            lookup=source_npz_lookup(p)
            self.assertEqual([r[0] for r in lookup['ep']],list(range(5)))

    def test_real_recorded_episode_contract_and_goal_prefix(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);campaign=root/'campaign';data=root/'dataset';
            (campaign/'suites'/'baseline'/'b0000_cloud_heavy'/'runs'/'v2b51_pref_cost_r0_b0000'/'v2b51_pref_cost_r0_b0000'/'placement_controller').mkdir(parents=True)
            (data/'B_scaled').mkdir(parents=True);(data/'C_diversified').mkdir(parents=True)
            (campaign/'stage510a_plan.json').write_text(json.dumps({'schema':'stage510a-initial-state-diversification-v1','blocks':[0,1]}))
            rows=[]
            for label in ('cost','latency'):
                tid=f'v2b51_pref_{label}_r0_b0000'
                events=[]
                for step in range(5):
                    events.append({'request':{'step':step,'allocation_before':{},'state':{}},
                                   'response':{'ok':True,'step':step,'allocation':{},
                                      'diagnostics':{'preference':PREFS[label].tolist(),
                                                     'joint_action_ids':[0,0,0,0]}}})
                log=campaign/'suites'/'baseline'/'b0000_cloud_heavy'/'runs'/tid/tid/'placement_controller'/'policy_inference.jsonl'
                log.parent.mkdir(parents=True,exist_ok=True)
                log.write_text('\n'.join(json.dumps(x) for x in events))
                key=f'stage510a_baseline:block0000:cloud_heavy:{tid}'
                rows.append((label,key))
            def save_training(path):
                np.savez_compressed(path,trajectory_ids=np.asarray([key for label,key in rows for step in range(5)]),
                    timesteps=np.tile(np.arange(5),2),states=np.zeros((10,28),np.float32),
                    returns_to_go=np.asarray([[-i-1.,-i-2.,-i-3.] for label,key in rows for i in range(5)]),
                    preferences=np.asarray([PREFS[label] for label,key in rows for i in range(5)]),
                    actions=np.zeros((10,4),int),rewards=np.zeros((10,3),float))
            save_training(data/'B_scaled'/'train.npz')
            save_training(data/'C_diversified'/'train.npz')
            (data/'A_original').mkdir()
            save_training(data/'A_original'/'train.npz')
            stub=types.ModuleType('noms_2027_scripts._learned_policy')
            stub.build_state_v1=lambda req,replicas:np.zeros(28,np.float32)
            with patch.dict(sys.modules,{'noms_2027_scripts._learned_policy':stub}):
                ctx=add_stage510a_contexts(campaign,data,['baseline'],['cloud_heavy'],[0],0)
            self.assertEqual(len(ctx),2)
            self.assertEqual(ctx[0]['scenario'],'cost_to_latency')
            self.assertEqual(ctx[0]['events'][0]['response']['diagnostics']['remaining_goal_rtg_before_action'],[-1.,-2.,-3.])
            self.assertEqual(ctx[0]['events'][1]['response']['diagnostics']['remaining_goal_rtg_before_action'],[-1.,-2.,-3.])

    def test_seed_summaries_and_paired_BC(self):
        data=[]
        for seed in [42,123,777]:
            for d in ['B_scaled','C_diversified']:
                for condition in ['hold','switch','preference_only','goal_only']:
                    change=condition=='switch' and d=='C_diversified' and seed!=42
                    data.append(dict(seed=seed,dataset=d,model='dt_context1',context_id='x',
                        source_group='stage56_historical',source_arm='historical',
                        initial_style='historical',scenario='cost_to_latency',
                        condition=condition,action_ids='[1, 2, 3, 4]' if change else '[0, 0, 0, 0]',
                        predicted_migrations=4 if change else 0,cloud=0 if change else 21))
        pairs,by_seed,aggregate,bc=summarize(data)
        c=[r for r in aggregate if r['dataset']=='C_diversified'][0]
        self.assertEqual(c['seeds_with_any_switch_change'],2)
        self.assertEqual(c['mean_changed_fraction'],2/3)
        self.assertEqual(sum(r['C_only_change'] for r in bc),2)
        self.assertEqual(len(pairs),6)
        self.assertEqual(len(by_seed),6)


if __name__=='__main__':
    unittest.main()
