"""Public terminal comparison must run both real modes on one importable scene."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class RidePenaltyCommandTests(unittest.TestCase):
    def test_offline_demo_runs_both_curves_and_is_importable_by_web(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'comparison'
            run = subprocess.run([sys.executable, str(ROOT / 'scripts/compare_ride_penalties.py'),
                                  '--output', str(output)], cwd=ROOT, capture_output=True,
                                 encoding='utf-8', timeout=40)
            self.assertEqual(0, run.returncode, run.stderr+run.stdout)
            summary = json.loads((output / 'comparison.json').read_text(encoding='utf-8'))
            self.assertEqual({'linear', 'quadratic'}, set(summary))
            fingerprints = set()
            for mode, weight in (('linear', 2), ('quadratic', 1)):
                result = json.loads((output / (mode+'.json')).read_text(encoding='utf-8'))
                self.assertEqual(mode, result['algorithm_parameters']['values']['ride_penalty_mode'])
                self.assertEqual(weight, result['algorithm_parameters']['values']['ride_weight'])
                self.assertEqual(24, summary[mode]['total'])
                self.assertTrue((output / (mode+'.html')).is_file())
                fingerprints.add(result['fingerprint'])
            self.assertEqual(1, len(fingerprints))
            sys.path.insert(0, str(ROOT / 'simulator'))
            from tianjin_sim.scenario import validate_import
            validate_import(json.loads((output / 'scenario.json').read_text(encoding='utf-8')))
