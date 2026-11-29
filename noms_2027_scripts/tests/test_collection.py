"""Stage 5.1 regression tests: no KubeTwin runtime needed."""
import argparse
import csv
import json
import tempfile
import unittest
from pathlib import Path

from noms_2027_scripts._common import read_csv
from noms_2027_scripts.prepare_data import main
from noms_2027_scripts._placement import SERVICES, DOMAINS
from noms_2027_scripts._collection import (
    GRID, _seed, grid, prepare, preflight, audit)


class Stage51Test(unittest.TestCase):
    def _source(self, td, blocks=2, test_window=False):
        src = Path(td)/'source';src.mkdir()
        fixture = Path(__file__).with_name("fixtures")
        (src/'alibaba_placement_v2a.conf').write_text((fixture/'base_v1.conf').read_text())
        allocation = json.loads((fixture/'initial_v1.json').read_text())
        (src/'initial.json').write_text(json.dumps(allocation))
        (src/'workload.csv').write_text('generation_time,workflow_type_id,customer_id\n1,5,1\n')
        (src/'metadata.json').write_text(json.dumps({'horizon':5,'source_windows':list(range(11,18)),
            'warmup_s':122,'cooldown_s':5,'simulation_end_s':427}))
        rows=[]
        for block in range(blocks):
            for behavior in ('v2b4_static_stay','v2b4_static_load_priority'):
                sched = src/f'{behavior}_b{block}.json'
                sched.write_text(json.dumps({'actions':[
                    {'name':f'step{i}', 'time_s':122+i*60,'allocation':allocation} for i in range(5)]}))
                rows.append({
                    'trajectory_id':f'{behavior}_block{block:04d}',
                    'behavior':behavior,'behavior_replica':'0', 'behavior_seed':'11',
                    'block_id':str(block),'split':'train','source_start_window':'11',
                    'source_end_window':'41' if test_window else '17',
                    'horizon':'5','schedule_path':str(sched),
                    'initial_allocation_path':str(src/'initial.json'),
                    'request_csv_path':str(src/'workload.csv'),
                    'workload_metadata_path':str(src/'metadata.json'),
                    'initial_placement_metadata_path':'',
                    'action_plan_path':'', 'soft_beta':'','request_seed':'10',
                    'initial_seed':'7','initial_global_action_id':'12',
                    'segment_id':'fake','workload_instance_id':'test'})
                logdir=src/'runs'/behavior/f'{behavior}_block{block:04d}'/'placement_controller'
                logdir.mkdir(parents=True)
                state={s:{'replicas':n,'current_rps_mean':v,'queue_length_total':0}
                       for s,n,v in zip(SERVICES,[3,4,8,6],[20,141,1006,33])}
                with (logdir/'placement_decisions.csv').open('w',newline='') as f:
                    w=csv.DictWriter(f,fieldnames=['decision_index','state_json','allocation_before_json']); w.writeheader()
                    for i in range(5):
                        w.writerow({'decision_index':i,'state_json':json.dumps(state),
                                    'allocation_before_json':json.dumps(allocation)})
        with (src/'materialized_manifest_stage4.csv').open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
        return src

    def _args(self, source, out, min_blocks=1):
        return argparse.Namespace(source_dir=source, output_dir=out,
          max_blocks=2, min_blocks=min_blocks, only_block=[],
          replicas_per_preference=2,max_preferences=7,preference=[],seed=42,
          candidates=10,exploration_probability=.15,temperature=.03)

    def test_grid_simplex(self):
        self.assertEqual(len(GRID),7)
        self.assertEqual(len({name for name,_ in GRID}),7)
        self.assertTrue(all(abs(sum(w)-1.0)<1e-6 for _,w in GRID))
        self.assertEqual(GRID[-1][0],'balanced')

    def test_seeds_reproducible_and_not_reused(self):
        items={_seed(42,b,p,r) for b in (0,1) for p,_ in GRID for r in (0,1)}
        self.assertEqual(len(items),28)
        self.assertEqual(_seed(42,0,'cost',1),_seed(42,0,'cost',1))

    def test_prepare_two_blocks_two_seeds_and_preflight(self):
        with tempfile.TemporaryDirectory() as td:
            src=self._source(td)
            out=Path(td)/'out'
            prepare(self._args(src,out,min_blocks=2))
            rows=read_csv(out/'materialized_manifest_stage5.csv')
            self.assertEqual(len(rows),28)
            self.assertEqual(len({r['trajectory_id'] for r in rows}),28)
            self.assertEqual(len({r['behavior'] for r in rows}),28)
            self.assertTrue(all(int(r['source_end_window'])<40 for r in rows))
            preflight(argparse.Namespace(output_dir=out,snapshots_per_policy=2))
            report=json.loads((out/'reports/stage51_preflight_coverage.json').read_text())
            self.assertEqual(report['source_snapshots'],8)
            self.assertEqual(report['queries'],112)
            self.assertGreaterEqual(report['joint_actions_distinct'],3)
            original=(out/'reports/stage51_preflight_actions.csv').read_bytes()
            preflight(argparse.Namespace(output_dir=out,snapshots_per_policy=2))
            self.assertEqual((out/'reports/stage51_preflight_actions.csv').read_bytes(),original)
            with self.assertRaises(SystemExit):
                audit(argparse.Namespace(output_dir=out))

    def test_requires_requested_block_count(self):
        with tempfile.TemporaryDirectory() as td:
            src=self._source(td,blocks=1)
            out=Path(td)/'out'
            with self.assertRaisesRegex(ValueError,'Only 1 blocks'):
                prepare(self._args(src,out,min_blocks=2))
            self.assertFalse(out.exists())

    def test_rejects_reserved_test_windows_before_file_creation(self):
        with tempfile.TemporaryDirectory() as td:
            src=self._source(td,blocks=1,test_window=True)
            out=Path(td)/'out'
            with self.assertRaises(ValueError):
                prepare(self._args(src,out))
            self.assertFalse(out.exists())

    def test_paired_cli_prepares_both_arms_without_subprocesses(self):
        with tempfile.TemporaryDirectory() as td:
            source = self._source(td, blocks=1)
            output = Path(td) / "paired"
            main(["collect", "paired", "prepare", "--source-dir", str(source),
                  "--output-dir", str(output), "--blocks", "1", "--samples", "80"])
            plan = json.loads((output / "stage510a_plan.json").read_text())
            self.assertEqual(plan["planned_suites"], 6)
            self.assertEqual(plan["planned_trajectories"], 36)
            self.assertEqual(set(plan["arms"]), {"baseline", "diversified"})

    def test_sealed_inputs_cannot_change(self):
        from noms_2027_scripts._collection import seal as _seal
        with tempfile.TemporaryDirectory() as td:
            src=self._source(td,blocks=1)
            out=Path(td)/'out'
            prepare(self._args(src,out))
            _seal(out)
            (out/'configs'/f'v2b51_pref_cost_r0_b0000.json').write_text('{}')
            with self.assertRaises(RuntimeError):
                _seal(out)

if __name__=='__main__':unittest.main()
