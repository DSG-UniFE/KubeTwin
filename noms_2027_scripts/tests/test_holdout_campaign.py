#!/usr/bin/env python3
"""Tests: two-block, 72-case manifest replacement without touching originals."""
import csv
import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from noms_2027_scripts import evaluate as stage
from noms_2027_scripts import evaluate as legacy

ARCHIVE = Path(__file__).resolve().parents[2] / 'experiment_archive/environment_v2b/stage510d2_template_fixture.zip'

@unittest.skipUnless(ARCHIVE.is_file(), 'Local historical template fixture is unavailable')
class Stage511cPreparationTests(unittest.TestCase):
    def test_real_template_shapes(self):
        with zipfile.ZipFile(ARCHIVE) as z:
            base='stage510d2_closed_loop_multiseed_20261115/'
            p=json.loads(z.read(base+'stage510d2_plan.json'))
            self.assertEqual(72,len(p['trajectories']))
            self.assertEqual(18,len(p['cases']))
            self.assertEqual([42,123,777],p['seeds'])
    def test_full_synthetic_preparation(self):
      with tempfile.TemporaryDirectory() as temp:
        root=Path(temp);src=root/'source';src.mkdir();hroot=root/'holdouts';hroot.mkdir();out=root/'prepared';
        dummy=root/'frozen_inputs';dummy.mkdir()
        for f in ('initial_allocation.json','initial_placement_metadata.json','best.pt','train.npz','feasibility.json','A_train.npz','base.conf'):
            (dummy/f).write_text(f)
        with zipfile.ZipFile(ARCHIVE) as z:
          prefix='stage510d2_closed_loop_multiseed_20261115/'
          original=json.loads(z.read(prefix+'stage510d2_plan.json'))
          old=dict(original)
          old['base_conf']=str(dummy/'base.conf')
          old['source_stage56_pairing']=dict(old['source_stage56_pairing'])
          old['source_stage56_pairing']['initial_seed']='2030466822'
          for item in old['trajectories']:
            tid=item['trajectory_id']
            for k,folder,ext in [('config','configs','json'),('schedule','schedules','json'),('manifest','manifests','csv')]:
              data=z.read(prefix+f'{folder}/{tid}.{ext}')
              dest=src/folder/f'{tid}.{ext}';dest.parent.mkdir(parents=True,exist_ok=True)
              if k=='config':
                obj=json.loads(data)
                for key,fn in [('checkpoint','best.pt'),('train_npz','train.npz'),('feasibility_config','feasibility.json'),('stage59b_common_train_npz','A_train.npz')]: obj[key]=str(dummy/fn)
                dest.write_text(json.dumps(obj))
              elif k=='schedule': dest.write_bytes(data)
              else:
                rows=list(csv.DictReader(io.StringIO(data.decode())))
                cols=list(rows[0]); rows[0]['initial_allocation_path']=str(dummy/'initial_allocation.json')
                rows[0]['initial_placement_metadata_path']=str(dummy/'initial_placement_metadata.json')
                legacy.write_csv(dest,rows,cols)
        legacy.write_json(src/'stage510d2_plan.json',old)
        blocks=[]
        for blk,indices in stage.EXPECTED.items():
            d=hroot/blk;d.mkdir()
            req=d/'requests.csv';req.write_text('generation_time,workflow_type_id,customer_id\n2.010000,5,1\n')
            op=d/'operating_profile.csv';op.write_text('window_index,source_window_index\n' + '\n'.join(f'{i},{v}' for i,v in enumerate(indices))+'\n')
            plan=d/'segment_window_plan.csv';plan.write_text('window_index,source_window_index\n' + '\n'.join(f'{i},{v}' for i,v in enumerate(indices))+'\n')
            wm={'schema':'stage511b-workload-metadata-v1','split':'test_temporal_holdout','source_windows':indices,'horizon':5,
                'decision_times_s':[122.,182.,242.,302.,362.],'warmup_s':62,'cooldown_s':5,'simulation_end_s':427,
                'predecision_windows':2,'window_seconds':60,'segment_id':f'raw_mcr_{indices[0]}_{indices[-1]}',
                'generated_requests':1,'request_seed':20271173 if blk=='H1' else 20271409,
                'phase_modulation':{'type':'synthetic_mix_shift_calibration','reassigned_requests':0},
                'files':{'request_csv':str(req),'operating_profile':str(op),'segment_window_plan':str(plan)}}
            legacy.write_json(d/'workload_metadata.json',wm)
            legacy.write_json(d/'generation_summary.json',{'generated_requests':1,'reassigned_requests':0,
                'per_window':[{'raw_requests':1 if i==0 else 0,'window_index':i} for i in range(7)]})
            blocks.append(dict(id=blk,source_window_indices=indices,generated_requests=1,
                               outside_old_MDN_rate_range_count_of_28=19 if blk=='H1' else 14,
                               request_csv_relpath=f'{blk}/requests.csv',request_csv_sha256=legacy.digest(req),
                               operating_profile_relpath=f'{blk}/operating_profile.csv',operating_profile_sha256=legacy.digest(op),
                               segment_window_plan_relpath=f'{blk}/segment_window_plan.csv',segment_window_plan_sha256=legacy.digest(plan)))
        legacy.write_json(hroot/'stage511b_materialization_report.json',{
            'schema':'stage511b-materialized-holdout-workloads-v1','status':'requests_generated_not_yet_kubetwin_audited',
            'model_checkpoint_status':'NOT_READ_OR_MODIFIED','blocks':blocks})
        report_file,report,valid=stage.validate_materialization(hroot)
        def fake_validate(path):
            if path==src:return old
            p=legacy.read_json(path/'stage510d2_plan.json')
            self.assertEqual(72,len(p['trajectories']))
            for rel,sha in p['sealed_generated'].items():self.assertEqual(legacy.digest(path/rel),sha)
            for rel,sha in p['sealed_external'].items():self.assertEqual(legacy.digest(rel),sha)
            return p
        with patch.object(legacy,'validate_plan',side_effect=fake_validate):
          self.assertEqual(old,stage.verify_original_template(src))
          for blk in stage.BLOCKS:
            b=stage.create_block_plan(block=blk,info=valid[blk],source=src,old_plan=old,
                            output=out,report_file=report_file,report=report)
            self.assertEqual(72,b['prepared_rollouts'])
            p=legacy.read_json(out/blk/'stage510d2_plan.json')
            self.assertEqual('test_temporal_holdout',p['workload_role'])
            self.assertEqual(stage.EXPECTED[blk],p['stage511c_provenance']['source_windows'])
            self.assertTrue(all(blk in x['trajectory_id'] for x in p['trajectories']))
            self.assertEqual(1,len({legacy.read_json(out/blk/'configs'/(x['trajectory_id']+'.json'))['stage59b_common_train_npz'] for x in p['trajectories']}))
            for x in p['trajectories']:
              row=stage.read_csv(out/blk/'manifests'/(x['trajectory_id']+'.csv'))[0]
              self.assertEqual(str((hroot/blk/'requests.csv').resolve()),row['request_csv_path'])
              self.assertEqual(str(stage.EXPECTED[blk][0]),row['source_start_window'])
              self.assertEqual(str(stage.EXPECTED[blk][-1]),row['source_end_window'])
              self.assertEqual('test',row['split'])
        self.assertFalse((out/'H1'/'runs').exists())
        self.assertFalse((out/'H2'/'runs').exists())

if __name__=='__main__':unittest.main()
