#!/usr/bin/env python3
"""Offline deterministic regression tests for Stage 5.11b; no Alibaba files required."""
import csv
import tempfile
import unittest
from pathlib import Path

from noms_2027_scripts import _holdout as s


class HoldoutMaterializationTests(unittest.TestCase):
    def test_original_holdout_selection_and_shas(self):
        root = Path(__file__).resolve().parents[2]
        selection_path = root / "experiment_archive/environment_v2b/stage511_holdout_selection.json"
        probe_path = root / "experiment_archive/results/environment_v2b/stage511_raw_mcr_probe_20261116/stage511_raw_mcr_candidates.json"
        if not selection_path.is_file() or not probe_path.is_file():
            self.skipTest("Local historical selection or probe is unavailable")
        sel=s.json_read(selection_path)
        probe=s.json_read(probe_path)
        ts=s.validate_frozen_selection(sel,probe,
             selection_path=selection_path,
             probe_path=probe_path)
        self.assertEqual((min(ts),max(ts)),(3420000,17940000))
        self.assertEqual(len(ts),14)

    def test_reconstruct_fake_rates(self):
        ts1=[57*s.STEP_MS+i*s.STEP_MS for i in range(7)]
        ts2=[293*s.STEP_MS+i*s.STEP_MS for i in range(7)]
        selection={'blocks':[{'id':'H1','window_timestamps_ms':ts1,
                    'out_of_original_profile_rps_values_count_out_of_28':0},
                    {'id':'H2','window_timestamps_ms':ts2,
                    'out_of_original_profile_rps_values_count_out_of_28':0}]}
        avail={t: {'S0':10., 'S1':50., 'S3':100., 'S4':50.} for t in ts1+ts2}
        ranges={k:(0.,200.) for k in s.SERVICES}
        profile=s.reconstruct_profiles(selection,avail,set(range(50)),ranges,
                                       probs={'S1':.8,'S3':.15,'S4':.05})
        for block in profile.values():
            self.assertEqual(len(block['profile']),7)
            self.assertEqual(len(block['plan']),7)
            self.assertAlmostEqual(block['plan'][0]['W_S1_rps'],24.)
            self.assertAlmostEqual(block['plan'][0]['B_S1_rps'],176.)

    def test_requests_and_strong_mix_shift(self):
        plan=[{'window_index':i,'window_timestamp':i*s.STEP_MS,
               **{v: (12. if k==5 else .08) for k,v in s.STREAMS.items()}}
              for i in range(7)]
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'requests.csv'
            result=s.generate_requests(plan,path,base_seed=123,mix_seed=456)
            self.assertTrue(result['generated_requests']>4000)
            self.assertTrue(result['reassigned_requests']>0)
            self.assertLess(result['reassigned_requests'],result['generated_requests'])
            with path.open(newline='') as f:
                rows=list(csv.DictReader(f))
            self.assertEqual(len(rows),result['generated_requests'])
            times=[float(r['generation_time']) for r in rows]
            self.assertTrue(all(2<=v<422 for v in times))
            self.assertEqual(times,sorted(times))
            self.assertTrue(any(r['workflow_type_id']=='4' and float(r['generation_time'])>=182
                                for r in rows))
            self.assertTrue(any(r['workflow_type_id']=='6' and float(r['generation_time'])>=302
                                for r in rows))
            self.assertTrue(all(r['customer_id']=='1' for r in rows))

if __name__=='__main__': unittest.main()
