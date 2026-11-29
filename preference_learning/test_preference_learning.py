"""Smoke tests for preference-conditioned models. Run in the KubeTwin repository root.

Tests use a tiny synthetic NPZ for shape/logic only, NOT scientific performance.
The Hugging Face DT runtime is tested only when transformers is installed.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
import numpy as np
import torch

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from preference_learning.dataset import load_dataset, PreferenceBCDataset, PreferenceDTDataset
from preference_learning.feasibility import ExactFeasibility
from preference_learning.models import PreferenceBC, PreferenceDT


class PreferenceLearningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m=ExactFeasibility(Path(__file__).with_name('test_feasibility_config.json'))
        cls.tmp=tempfile.TemporaryDirectory()
        cls.path=Path(cls.tmp.name)/'train.npz'
        a=[cls.m.padding_action]
        for j in range(2):
            ids=[]
            for h in range(4):
                valid=[k for k,v in enumerate(cls.m.helper.mask(ids)) if v]
                ids.append(valid[min(j+1,len(valid)-1)])
            a.append(tuple(ids))
        n=15
        rewards=np.tile(np.array([[-.02,-.01,-1.]],np.float32),(n,1))
        rtgs=np.tile(np.array([[-.10,-.05,-5],[-.08,-.04,-4],[-.06,-.03,-3],
                               [-.04,-.02,-2],[-.02,-.01,-1]],np.float32),(3,1))
        np.savez_compressed(cls.path,
            states_normalized=np.random.default_rng(17).normal(size=(n,28)).astype(np.float32),
            actions=np.asarray([a[i%3] for i in range(n)],np.int32),
            preferences=np.repeat(np.asarray([[.9,.05,.05],[.05,.9,.05],[.05,.05,.9]],np.float32),5,axis=0),
            rewards=rewards,returns_to_go=rtgs,returns_to_go_normalized=rtgs,
            trajectory_ids=np.repeat(np.array(['a','b','c']),5),
            timesteps=np.tile(np.arange(5),3),
            terminals=np.tile([False]*4+[True],3))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_data_shape_and_episode_groups(self):
        d=load_dataset(self.path)
        self.assertEqual(len(d['episodes']),3)
        self.assertEqual(len(PreferenceDTDataset(self.path,5,self.m.padding_action)),3)
        self.assertEqual(len(PreferenceBCDataset(self.path)),15)
        self.assertEqual(PreferenceDTDataset(self.path,5,self.m.padding_action)[0][0].shape,(5,28))

    def test_masks_validate_actions(self):
        d=load_dataset(self.path)
        a=torch.tensor(d['actions'])
        m=self.m.masks_for_targets(a)
        self.assertEqual([v.shape[-1] for v in m],[10,15,45,28])
        self.assertTrue(all(self.m.helper.check_joint([int(v) for v in x]) for x in d['actions']))
        invalid=torch.tensor([[9,14,44,27]],dtype=torch.long)
        if not self.m.helper.check_joint(invalid[0].tolist()):
            with self.assertRaises(ValueError):self.m.masks_for_targets(invalid)

    def test_bc_forward_and_greedy_feasible(self):
        ds=PreferenceBCDataset(self.path)
        model=PreferenceBC(self.m,hidden=32,dropout=0.)
        s,p,a=tuple(torch.stack([ds[i][j] for i in range(6)]) for j in range(3))
        logits=model(s,p,a)
        self.assertEqual([tuple(x.shape) for x in logits],[(6,10),(6,15),(6,45),(6,28)])
        loss=sum(torch.nn.functional.cross_entropy(logits[i],a[:,i]) for i in range(4))
        loss.backward()
        self.assertTrue(torch.isfinite(loss))
        self.assertGreater(sum(float(x.grad.abs().sum()) for x in model.parameters() if x.grad is not None),0.)
        pred=model.act(s,p)
        self.assertEqual(tuple(pred.shape),(6,4))
        self.assertTrue(all(self.m.helper.check_joint(x) for x in pred.tolist()))

    def test_dt_causal_and_greedy_when_hf_available(self):
        try:
            import transformers  # noqa: F401
        except ImportError:
            self.skipTest('Hugging Face Transformers not installed: DT runtime unverified')
        ds=PreferenceDTDataset(self.path,5,self.m.padding_action)
        model=PreferenceDT(self.m,context_len=5,hidden=32,n_layer=1,n_head=4,dropout=0.)
        model.eval()
        b=tuple(x.unsqueeze(0) for x in ds[0])
        s,p,a,g,t,attn=b
        with torch.no_grad():
            logits=model(s,p,a,g,t,attn)
            self.assertEqual([x.shape for x in logits],[(5,10),(5,15),(5,45),(5,28)])
            old=model._encode_pref(s,p,a,g,t,attn)[:,-1,:]
            aa=a.clone();aa[:,-1,0]=(aa[:,-1,0]+1)%10
            new=model._encode_pref(s,p,aa,g,t,attn)[:,-1,:]
            self.assertTrue(torch.allclose(old,new,rtol=1e-5,atol=1e-5),
                            'Current action leaked into same-timestep prediction')
            pred=model.act(s,p,a,g,t,attn)
            self.assertTrue(self.m.helper.check_joint(pred[0].tolist()))


if __name__=='__main__':unittest.main(verbosity=2)
