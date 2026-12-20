"""Algorithm selection must affect imports and report provenance together."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tianjin_sim.algorithm_source import MODULES, source_directory, source_info


class AlgorithmSourceTests(unittest.TestCase):
    def make_checkout(self, root, marker):
        for name in MODULES:
            (root / (name + '.py')).write_text('MARKER = ' + repr(marker) + '\n', encoding='utf-8')
        (root / 'optimizer.py').write_text(
            'import config\nfrom detour_calculator import MARKER\n'
            'def screen_V_prime(): pass\ndef optimize_batch(): pass\n'
            'def order_route_events(): pass\n', encoding='utf-8')

    def test_worker_loads_selected_checkout_and_all_dependencies(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_checkout(root, 'external-only')
            env = dict(os.environ, TIANJIN_ALGORITHM_DIR=str(root), PYTHONIOENCODING='utf-8')
            script = ('from tianjin_sim.algorithm_source import load_algorithm; '
                      'o,d,s=load_algorithm(); '
                      'assert o.MARKER == "external-only"; '
                      'assert o.config.MARKER == "external-only"; '
                      'print(s["directory"])')
            result = subprocess.run([sys.executable, '-c', script], env=env,
                                    capture_output=True, encoding='utf-8', timeout=15)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn(str(root), result.stdout)

    def test_missing_checkout_fails_instead_of_falling_back(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, TIANJIN_ALGORITHM_DIR=tmp):
            with self.assertRaisesRegex(ValueError, 'optimizer.py'):
                source_directory()

    def test_chinese_branch_and_changed_file_hash_are_recorded(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_checkout(root, 'a')
            branch = '添加固定线路提前锁定运力逻辑'
            refs = root / '.git' / 'refs' / 'heads'
            refs.mkdir(parents=True)
            (root / '.git' / 'HEAD').write_text('ref: refs/heads/' + branch, encoding='utf-8')
            (refs / branch).write_text('a'*40, encoding='utf-8')
            before = source_info(root)
            self.assertEqual(branch, before['branch'])
            self.assertEqual('a'*40, before['commit'])
            (root / 'optimizer.py').write_text('# changed', encoding='utf-8')
            self.assertNotEqual(before['files']['optimizer.py'], source_info(root)['files']['optimizer.py'])

    def test_mixed_already_loaded_checkout_is_rejected(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_checkout(root, 'external')
            script = ('import types,sys; old=types.ModuleType("config"); '
                      'old.__file__="some-other-checkout/config.py"; sys.modules["config"]=old; '
                      'from tianjin_sim.algorithm_source import load_algorithm; load_algorithm()')
            result = subprocess.run([sys.executable, '-c', script],
                                    env=dict(os.environ, TIANJIN_ALGORITHM_DIR=tmp, PYTHONIOENCODING='utf-8'),
                                    capture_output=True, encoding='utf-8', timeout=15)
            self.assertNotEqual(0, result.returncode)
            self.assertIn('已从其他目录加载', result.stderr)
