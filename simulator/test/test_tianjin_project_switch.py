"""Project selection pins worker imports, source metadata and the actual solver."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from tianjin_sim import algorithm_source as source, server
from test_tianjin_sim import tiny_scene, order


class ProjectSwitchTests(unittest.TestCase):
    def test_catalog_identifies_actual_engines_and_hashes_new_solver(self):
        catalog = {item['project']: item for item in source.project_catalog()['projects']}
        self.assertEqual({'xiaotang', 'xiaotang2'}, set(catalog))
        self.assertEqual('optimizer', catalog['xiaotang']['engine'])
        self.assertEqual('cruise_solver', catalog['xiaotang2']['engine'])
        self.assertIn('cruise_solver.py', catalog['xiaotang2']['files'])
        self.assertTrue(all(item['available'] for item in catalog.values()))

    def test_missing_project_does_not_fall_back_to_default(self):
        with TemporaryDirectory() as tmp, patch.dict(source.PROJECTS, xiaotang=Path(tmp)):
            with self.assertRaisesRegex(ValueError, '算法目录不可用'):
                source.source_directory('xiaotang')
            row = next(r for r in source.project_catalog()['projects'] if r['project'] == 'xiaotang')
            self.assertFalse(row['available'])

    def test_run_selection_overrides_default_and_is_saved_per_worker(self):
        with TemporaryDirectory() as tmp, patch.object(server, 'RUNTIME', Path(tmp)), \
             patch.object(server, 'processes', {}), patch.object(server.subprocess, 'Popen') as spawn:
            spawn.return_value = Mock(poll=Mock(return_value=0))
            scene = server.save_scene(tiny_scene([order()]))
            before = (Path(tmp) / ('scene_' + scene['id']) / 'scenario.json').read_bytes()
            sources = []
            for project in ('xiaotang', 'xiaotang2'):
                body = server.run(server.RunRequest(scene_id=scene['id'], speed=0, algorithm_project=project))
                metadata = json.loads((Path(tmp) / ('run_' + body['id']) / 'algorithm.json').read_text(encoding='utf-8'))
                self.assertEqual(project, metadata['project'])
                self.assertEqual(str(source.source_directory(project)), spawn.call_args.kwargs['env']['TIANJIN_ALGORITHM_DIR'])
                self.assertEqual(metadata, body['algorithm_source'])
                sources.append(body)
            saved = server.run_state(sources[0]['id'], motion_offset=0)
            self.assertEqual('xiaotang', saved['algorithm_source']['project'])
            self.assertEqual(before, (Path(tmp) / ('scene_' + scene['id']) / 'scenario.json').read_bytes())
            with self.assertRaises(ValidationError):
                server.RunRequest(scene_id=scene['id'], algorithm_project='../master')
            self.assertEqual(2, spawn.call_count)

    def test_active_run_cannot_be_replaced_by_another_project(self):
        with patch.object(server, 'processes', {'active': Mock(poll=Mock(return_value=None))}):
            with self.assertRaises(HTTPException) as error:
                server.run(server.RunRequest(scene_id='a'*32, algorithm_project='xiaotang'))
            self.assertEqual(409, error.exception.status_code)

    def test_real_workers_run_both_projects_without_mixing_modules(self):
        # Import each checkout in a fresh process, using the real CBC solver.
        for project in ('xiaotang', 'xiaotang2'):
            with self.subTest(project=project), TemporaryDirectory() as tmp:
                target = Path(tmp) / 'result.json'
                script = '''import json,sys
sys.path.insert(0,'test')
from test_tianjin_sim import tiny_scene,order
from tianjin_sim.engine import run_scenario
from pathlib import Path
scene=tiny_scene([order()],end='08:05')
result=run_scenario(scene)
Path(sys.argv[1]).write_text(json.dumps(result),encoding='utf-8')
'''
                result = subprocess.run([sys.executable, '-X', 'utf8', '-c', script, str(target)],
                                        cwd=Path(__file__).resolve().parents[1],
                                        env=dict(os.environ, TIANJIN_ALGORITHM_DIR=str(source.source_directory(project))),
                                        capture_output=True, encoding='utf-8', timeout=40)
                self.assertEqual(0, result.returncode, result.stderr[-3000:])
                data = json.loads(target.read_text(encoding='utf-8'))
                self.assertEqual(project, data['algorithm_source']['project'])
                self.assertEqual(1, data['summary']['final_completed'])
                if project == 'xiaotang2':
                    self.assertIn('cruise_solver.solve_route', data['method'])
                    self.assertIn('cruise_solver.py', data['algorithm_sources'])

    def test_new_solver_preserves_soft_threshold_and_historical_clocks(self):
        script = '''import sys
sys.path.insert(0,'test')
from test_tianjin_sim import tiny_scene,order
from tianjin_sim.engine import Simulator
scene=tiny_scene([order(passengers=31,walk=5)],capacity=35,end='08:15')
e=Simulator(scene,scene['days'][0]);o=e.orders[1];v=e.buses[1]
e.algorithm.refresh_positions()
plan=e.algorithm.cruise.solve(v,o)
assert plan['penalties']['overload']==1,plan
e.now=510;o['ready_at']=480
plan=e.algorithm.cruise.solve(v,o)
assert plan['penalties']['passenger_wait']==310,plan
v['capacity']=30
try:e.algorithm.cruise.solve(v,o)
except e.algorithm.cruise.solver.RouteUnavailable:pass
else:raise AssertionError('physical capacity must remain hard')
# Same pickup stop visited twice: do not board the later visit prematurely.
scene=tiny_scene([order(1,pickup=2,dropoff=3,passengers=2),
                  order(2,pickup=2,dropoff=3,passengers=2)],capacity=2,stop=30,end='08:15')
e=Simulator(scene,scene['days'][0]);result=e.run()
assert result['final']['completed']==2,result['orders']
a,b=sorted(result['orders'],key=lambda o:o['pickup_at'])
assert a['dropoff_at']<=b['pickup_at'],result['orders']
print('soft limits, history and repeated visits verified')
'''
        result = subprocess.run([sys.executable, '-X', 'utf8', '-c', script],
                                cwd=Path(__file__).resolve().parents[1],
                                env=dict(os.environ, TIANJIN_ALGORITHM_DIR=str(source.source_directory('xiaotang2'))),
                                capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(0, result.returncode, result.stderr[-3000:])


if __name__ == '__main__':
    unittest.main()
