"""Regression tests for portable paper inputs and the final holdout scope."""

from pathlib import Path
import tempfile
import unittest

from noms_2027_scripts import evaluate as ev
from noms_2027_scripts._common import digest, write_json
from noms_2027_scripts._paper import BUNDLE_SCHEMA, check_relative, check_temporal_matrix, verify_bundle


class PaperBundleTests(unittest.TestCase):
    def test_bundle_validates_after_move_and_rejects_modified_input(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "old"
            root.mkdir()
            data = root / "input.csv"
            data.write_text("response_ms\n42\n")
            sha = digest(data)
            write_json(root / "manifest.json", {"schema": BUNDLE_SCHEMA, "sha256": {"input.csv": sha}})
            target = root.rename(root.with_name("new checkout"))
            self.assertEqual(verify_bundle(target), {"input.csv": sha})
            (target / "input.csv").write_text("response_ms\n43\n")
            with self.assertRaisesRegex(ValueError, "altered bundle input"):
                verify_bundle(target)

    def test_bundle_rejects_paths_outside_the_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "bundle"
            root.mkdir()
            outside = (root.parent / "outside.txt")
            outside.touch()
            for name in (str(outside), "../outside.txt"):
                self.assertRaises(ValueError, check_relative, root, name)
            (root / "linked.txt").symlink_to(outside)
            self.assertRaises(ValueError, check_relative, root, "linked.txt")

    def test_matrix_rejects_missing_case_and_wrong_windows(self):
        cases = [ev.case_key(seed, arm, model) for seed in ev.SEEDS for arm, model in ev.CASES]
        records = [
            dict(seed=seed, arm=arm, model=model, scenario=scenario, holdout_block="H1",
                 trajectory_id=ev.run_id(seed, arm, model, scenario))
            for seed in ev.SEEDS for arm, model in ev.CASES for scenario in ev.SCENARIOS
        ]
        plan = dict(seeds=list(ev.SEEDS), cases=cases, trajectories=records, expected_rollouts=72,
                    switch_step=2, source_windows=ev.EXPECTED["H1"])

        def verify(candidate):
            check_temporal_matrix(candidate, "H1", seeds=ev.SEEDS, cases=ev.CASES,
                                  scenarios=ev.SCENARIOS, windows=ev.EXPECTED)

        verify(plan)
        for altered in (dict(plan, trajectories=records[:-1] + [records[0]]),
                        dict(plan, source_windows=ev.EXPECTED["H2"])):
            self.assertRaisesRegex(ValueError, "unexpected paper holdout matrix", verify, altered)
