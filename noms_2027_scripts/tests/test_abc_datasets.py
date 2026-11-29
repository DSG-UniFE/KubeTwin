"""Self-contained shape/normalization/episode-ID tests for Stage 5.10b data conversion.
Run from the KubeTwin root: python -m unittest noms_2027_scripts.tests.test_abc_datasets
"""
import unittest
import numpy as np
from noms_2027_scripts._datasets import records_to_arrays
from noms_2027_scripts._datasets import check_dataset, concat_datasets


class Stage510bTest(unittest.TestCase):
    def setUp(self):
        self.records=[]
        self.by_id={}
        self.cfg={}
        for replica in range(2):
            tid=f'example_r{replica}'
            self.by_id[tid]={'source_start_window':'11','source_end_window':'17'}
            self.cfg[tid]={'preference_label':'latency'}
            for i in range(5):
                self.records.append(dict(trajectory_id=tid,timestep=i,terminal=(i==4),
                    state=[float(i)]*28,action_ids=[0,0,0,0],
                    preference_latency=.9,preference_cost=.05,preference_migrations=.05,
                    reward_vector=[-.01,-.02,-1.],
                    rtg_vector=[-.01*(5-i),-.02*(5-i),-float(5-i)]))

    def norm(self,s,g):return s.copy(),g.copy()

    def test_packing_unique_episode_ids_and_rtg(self):
        d=records_to_arrays(self.records,self.by_id,self.cfg,'baseline',0,'balanced',self.norm,'somehash')
        self.assertEqual(check_dataset(d,'test')['trajectories'],2)
        self.assertEqual(d['states'].shape,(10,28))
        self.assertEqual(d['returns_to_go'].shape,(10,3))
        self.assertTrue(np.all(d['terminals'][[4,9]]))
        self.assertEqual(len(set(d['block_ids'].astype(str))),1)
        self.assertEqual(len(set(d['trajectory_ids'].astype(str))),2)

    def test_paired_arms_do_not_collide(self):
        b=records_to_arrays(self.records,self.by_id,self.cfg,'baseline',0,'balanced',self.norm,'somehash')
        c=records_to_arrays(self.records,self.by_id,self.cfg,'diversified',0,'balanced',self.norm,'somehash')
        self.assertEqual(check_dataset(concat_datasets(b,c),'combined')['trajectories'],4)

    def test_nontrivial_reward_rtg_mismatch_fails(self):
        d=records_to_arrays(self.records,self.by_id,self.cfg,'baseline',0,'balanced',self.norm,'somehash')
        d['returns_to_go'][0,2] += 1
        with self.assertRaisesRegex(ValueError,'RTG'):
            check_dataset(d,'invalid')


if __name__=='__main__':unittest.main()
