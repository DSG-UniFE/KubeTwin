"""Stage 5.2 regression tests; no KubeTwin simulation required."""
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from noms_2027_scripts._datasets import (collect, checked_plan, export_dataset,
                                               inspect_manifest, OOD_PROBES)


def block(split, start, end, label, digest):
    return dict(split=split,start=start,end=end,source_key=label,
                workload_sha256=digest,block_id=0,workload_instance_id=label)


def record(episode,split,step,terminal,workload,action=(1,2,3,4),pref=(.9,.05,.05)):
    reward=[-.01, -.001, -float(step)]
    # For three steps with gamma=1, RTG computed exactly from current to final.
    rtg=[-.01*(3-step), -.001*(3-step), -float(sum(range(step,3)))]
    return {'episode_id':episode,'trajectory_id':episode,'split':split,
            'source_key':workload,'state':[float(step)]*28,
            'action_ids':list(action),'preference_latency':pref[0],
            'preference_cost':pref[1],'preference_migrations':pref[2],
            'reward_vector':reward,'rtg_vector':rtg,
            'timestep':step,'terminal':terminal,'preference_label':'latency'}


class Stage52Test(unittest.TestCase):
    def test_strict_split_and_duplicate_workload(self):
        a=block('train',11,17,'train0','hash0')
        b=block('train',18,24,'train1','hash1')
        c=block('validation',30,35,'val','hash2')
        self.assertEqual(checked_plan([a,b,c],2,1,False),{'train':2,'validation':1})
        with self.assertRaisesRegex(ValueError,'Duplicate workload'):
            checked_plan([a,b,block('validation',30,35,'val','hash0')],2,1,False)
        with self.assertRaisesRegex(ValueError,'Training block includes validation'):
            checked_plan([a,block('train',28,31,'bad','hash1'),c],2,1,False)
        with self.assertRaisesRegex(ValueError,'Validation block includes training'):
            checked_plan([a,b,block('validation',29,35,'bad','hash3')],2,1,False)
        with self.assertRaisesRegex(ValueError,'validation blocks'):
            checked_plan([a,b],2,1,False)
        self.assertEqual(checked_plan([a,b],2,1,True),{'train':2,'validation':0})
        with self.assertRaisesRegex(ValueError,'Test or invalid'):
            checked_plan([a,b,block('validation',38,41,'test','hash3')],2,1,False)

    def test_inspect_manifest_shows_train_and_val(self):
        import csv
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'manifest.csv'
            fields=['block_id','split','source_start_window','source_end_window','behavior','behavior_replica','request_csv_path','initial_allocation_path']
            with path.open('w',newline='') as fh:
                w=csv.DictWriter(fh,fieldnames=fields);w.writeheader()
                w.writerow(dict(block_id=0,split='train',source_start_window=11,source_end_window=17,behavior='latency_greedy',behavior_replica=0,request_csv_path='x',initial_allocation_path='y'))
                w.writerow(dict(block_id=1,split='validation',source_start_window=30,source_end_window=35,behavior='latency_greedy',behavior_replica=0,request_csv_path='z',initial_allocation_path='q'))
            result=inspect_manifest(path)
            self.assertEqual(len(result),2)
            self.assertTrue(all(r['allowed_for_stage52'] for r in result))

    def test_export_scaler_only_train_and_new_output(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp)/'dataset'
            tr=[record('train0','train',i,i==2,'source0') for i in range(3)]
            tr += [record('train1','train',i,i==2,'source1') for i in range(3)]
            val=[record('val0','validation',i,i==2,'source2',pref=(.6,.3,.1)) for i in range(3)]
            for r in val:r['state']=[999.]*28
            summ=[dict(episode_id='train0',split='train',source_key='source0',steps=3),
                  dict(episode_id='train1',split='train',source_key='source1',steps=3),
                  dict(episode_id='val0',split='validation',source_key='source2',steps=3)]
            obj={'records':tr+val,'summaries':summ,'blocks':[], 'counts':{'train':2,'validation':1},
                 'feature_order':[f'state_{i}' for i in range(28)],
                 'action_catalog_sizes':[10,15,45,28],'source_fingerprints':{}}
            export_dataset(obj,target,False)
            a=np.load(target/'train.npz');b=np.load(target/'validation.npz')
            self.assertEqual(a['states'].shape,(6,28))
            self.assertEqual(b['states'].shape,(3,28))
            self.assertAlmostEqual(float(a['states_normalized'].mean()),0.,places=6)
            self.assertGreater(float(b['states_normalized'].mean()),100.)
            self.assertEqual(len(set(a['trajectory_ids'].tolist())),2)
            self.assertEqual(len(set(b['trajectory_ids'].tolist())),1)
            meta=json.loads((target/'schema.json').read_text())
            self.assertEqual(len(meta['preference_probes_held_out']),3)
            with self.assertRaises(FileExistsError):export_dataset(obj,target,False)


    def test_collect_two_suites_complete_and_separate(self):
        from noms_2027_scripts._placement import SERVICES
        import csv
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)
            cases=[('train_suite',[('t0',0,'train',11,17),('t1',1,'train',18,24)]),
                   ('validation_suite',[('v0',0,'validation',30,35)])]
            fixtures={}
            config_text='v2a BASELINE TEST CONFIG\n'
            for suite_name, episodes in cases:
                suite=base/suite_name;suite.mkdir()
                base_conf=suite/'alibaba_placement_v2a.conf'
                base_conf.write_text(config_text)
                output_rows=[];records=[];summaries=[];configs={}
                for name,bid,split,start,end in episodes:
                    request=suite/f'requests_{name}.csv'
                    request.write_text(f'generation_time,workflow_type_id,customer_id\n1,5,{name}\n')
                    cfg=suite/f'{name}.json'
                    cfg.write_text(json.dumps({'preference_label':'latency',
                               'replicas':dict(zip(SERVICES,[3,4,8,6]))}))
                    configs[name]=str(cfg)
                    output_rows.append(dict(trajectory_id=name,behavior=name,block_id=str(bid),
                         split=split,source_start_window=str(start),source_end_window=str(end),
                         request_csv_path=str(request),workload_instance_id=name,
                         request_seed=str(bid),initial_seed='100'))
                    state_path=suite/'runs'/name/name/'dataset/transition_v1/transition_v1.csv'
                    state_path.parent.mkdir(parents=True)
                    with state_path.open('w',newline='') as fh:
                        writer=csv.DictWriter(fh,fieldnames=['state_time_s']+[f'state_{i}' for i in range(28)])
                        writer.writeheader();writer.writerow({'state_time_s':'122',**{f'state_{i}':'0' for i in range(28)}})
                    for step in range(3):
                        records.append(record(name,split,step,step==2,name))
                    summaries.append(dict(trajectory_id=name,behavior=name,block_id=bid,
                                         preference_label='latency',steps=3))
                manifest=suite/'materialized_manifest_stage5.csv'
                with manifest.open('w',newline='') as fh:
                    writer=csv.DictWriter(fh,fieldnames=list(output_rows[0]));writer.writeheader();writer.writerows(output_rows)
                fixtures[str(suite)]=(dict(base_conf=str(base_conf),config_by_trajectory=configs,
                                 preferences=[dict(label='latency',weights=[.9,.05,.05])]),
                                 summaries,records,[])
            def fake_seal(p, **kwargs):return fixtures[str(p)][0]
            def fake_audit(p, **kwargs):return fixtures[str(p)][1:]
            with patch('noms_2027_scripts._collection.seal',side_effect=fake_seal), \
                 patch('noms_2027_scripts._collection.audited_rows',side_effect=fake_audit):
                gathered=collect([base/'train_suite',base/'validation_suite'],2,1,False)
            self.assertEqual(gathered['counts'],{'train':2,'validation':1})
            self.assertEqual(len(gathered['summaries']),3)
            self.assertEqual(len(gathered['records']),9)
            export_dataset(gathered,base/'merged',False)
            self.assertTrue((base/'merged'/'validation.npz').is_file())

    def test_train_only_explicitly_unready(self):
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp)/'trainonly'
            obj={'records':[record('train0','train',i,i==2,'source0') for i in range(3)],
                 'summaries':[{'episode_id':'train0','split':'train','source_key':'source0'}],
                 'blocks':[], 'counts':{'train':1},
                 'feature_order':[f'state_{i}' for i in range(28)],
                 'action_catalog_sizes':[10,15,45,28],'source_fingerprints':{}}
            export_dataset(obj,target,True)
            summary=json.loads((target/'summary.json').read_text())
            self.assertFalse(summary['ready_for_model_selection'])
            self.assertFalse((target/'validation.npz').exists())

if __name__=='__main__':unittest.main()
