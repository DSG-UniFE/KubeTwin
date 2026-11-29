#!/usr/bin/env python3
"""Regression tests for the *opt-in* historical Stage 5.2 source-code seal exception."""
import json
import tempfile
import unittest
from pathlib import Path

from noms_2027_scripts._common import digest as _hash
from noms_2027_scripts._collection import (
    seal as verify_sealed_stage51_suite,
    _V2A_INITIAL_SHA256,
    _V2A_AUTO_FIX_SHA256,
)


class TestKnownInitialAllocationCodeTransition(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name)
        self.out=root/'suite'
        self.out.mkdir()
        self.code=root/'environment_v2a'/'environment_v2a.py'
        self.code.parent.mkdir()
        self.workload=root/'requests.csv'
        self.workload.write_text('request,rate\nA,2\n')
        self.code.write_text('old code placeholder\n')
        self.seals={str(self.code):_hash(self.code), str(self.workload):_hash(self.workload)}
        self.write_suite()

    def write_suite(self):
        (self.out/'suite.json').write_text(json.dumps({
            'schema':'kubetwin-v2b51-preference-coverage',
            'sealed_files':self.seals
        }))

    def test_unmodified_seal_remains_strict_and_works(self):
        events=[]
        verify_sealed_stage51_suite(self.out,accepted=events)
        self.assertEqual(events,[])

    def test_other_sealed_input_changes_are_rejected(self):
        self.workload.write_text('request,rate\nA,3\n')
        with self.assertRaisesRegex(RuntimeError,'prepared input changed'):
            verify_sealed_stage51_suite(self.out,accept_known_v2a_transition=True)

    def test_unknown_code_changes_are_rejected(self):
        self.code.write_text('unexpected edited code\n')
        with self.assertRaisesRegex(RuntimeError,'prepared input changed'):
            verify_sealed_stage51_suite(self.out,accept_known_v2a_transition=True)

    def test_known_historical_transition_requires_opt_in(self):
        # Simulate the recorded old digest. Current code is the exact known patch.
        patch=Path(__file__).resolve().parents[2]/'experiment_archive'/'environment_v2a'/'environment_v2a.py'
        if not patch.exists() or _hash(patch)!=_V2A_AUTO_FIX_SHA256:
            self.skipTest('Verified v2a patch not installed in this test checkout')
        self.code.write_bytes(patch.read_bytes())
        self.seals[str(self.code)]=_V2A_INITIAL_SHA256
        self.write_suite()
        with self.assertRaisesRegex(RuntimeError,'prepared input changed'):
            verify_sealed_stage51_suite(self.out)
        events=[]
        verify_sealed_stage51_suite(self.out,accept_known_v2a_transition=True,accepted=events)
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]['sealed_sha256'],_V2A_INITIAL_SHA256)
        self.assertEqual(events[0]['current_sha256'],_V2A_AUTO_FIX_SHA256)
        # Even when permitting the known code delta, payload changes still fail.
        self.workload.write_text('modified payload\n')
        with self.assertRaisesRegex(RuntimeError,'prepared input changed'):
            verify_sealed_stage51_suite(self.out,accept_known_v2a_transition=True)


if __name__=='__main__':
    unittest.main()
