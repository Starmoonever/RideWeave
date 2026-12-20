"""Parameter edits must affect only the chosen algorithm and survive reporting."""
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from tianjin_sim import server
from tianjin_sim.algorithm_source import source_directory
from tianjin_sim.parameters import resolve_parameters, parameter_spec
from test_tianjin_sim import tiny_scene, order


class ParameterTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node is needed for browser parameter checks')
    def test_browser_preserves_curve_enum_in_custom_parameters(self):
        subprocess.run([shutil.which('node'), str(Path(__file__).with_name('tianjin_parameter_checks.cjs'))],
                       check=True, capture_output=True)

    def test_cross_model_fields_and_invalid_values_are_rejected(self):
        for engine, values in [('optimizer', {'occupancy_threshold': 30}),
                               ('cruise_solver', {'direction_weight': 2}),
                               ('cruise_solver', {'time_limit': 0}),
                               ('cruise_solver', {'dispatch_time_limit': 0}),
                               ('cruise_solver', {'dispatch_time_limit': float('inf')}),
                               ('cruise_solver', {'occupancy_threshold': 1.5}),
                               ('cruise_solver', {'ride_weight': -1}),
                               ('cruise_solver', {'ride_penalty_mode': 'exponential'}),
                               ('cruise_solver', {'ride_normalization_minutes': 0}),
                               ('cruise_solver', {'base_wait_weight': -1}),
                               ('cruise_solver', {'base_ride_weight': float('inf')}),
                               ('cruise_solver', {'ride_tolerance_factor': 2.1}),
                               ('cruise_solver', {'ride_tolerance_minutes': 6, 'ride_double_extra_minutes': 5}),
                               ('cruise_solver', {'wait_limit': float('nan')})]:
            with self.subTest(engine=engine, values=values), self.assertRaises(ValidationError):
                resolve_parameters(engine, values)

    def test_total_budget_can_exceed_ten_seconds(self):
        self.assertEqual(11, resolve_parameters('cruise_solver', {'dispatch_time_limit': 11})['dispatch_time_limit'])

    def test_pooling_defaults_match_production_config_without_executing_it(self):
        values = parameter_spec('cruise_solver', source_directory('xiaotang2'))['defaults']
        expected = dict(base_wait_weight=1, base_ride_weight=1, ride_weight=1,
                        ride_penalty_mode='quadratic', ride_normalization_minutes=5,
                        ride_tolerance_minutes=3, ride_tolerance_factor=1.5,
                        ride_double_extra_minutes=5)
        for key, value in expected.items():
            self.assertEqual(value, values[key])

    def test_legacy_scene_parameters_migrate_without_overriding_common_settings(self):
        settings = dict(direction_weight=3, load_weight=2, vehicle_wait=8, detour_limit=9)
        result = resolve_parameters('optimizer', dict(vehicle_wait=1), settings=settings)
        self.assertEqual(1, result['vehicle_wait'])
        self.assertEqual(8, settings['vehicle_wait'])  # Express still uses scene value.
        self.assertEqual(3, result['direction_weight'])

    def test_defaults_are_read_without_executing_project_config(self):
        with TemporaryDirectory() as tmp:
            Path(tmp, 'config.py').write_text('raise RuntimeError("must not execute")\nCRUISE_OCCUPANCY_THRESHOLD=25\n', encoding='utf-8')
            self.assertEqual(25, parameter_spec('cruise_solver', tmp)['defaults']['occupancy_threshold'])

    def test_run_saves_validated_snapshot_and_keeps_scenario_identical(self):
        with TemporaryDirectory() as tmp, patch.object(server, 'RUNTIME', Path(tmp)), \
             patch.object(server, 'processes', {}), patch.object(server.subprocess, 'Popen') as spawn:
            spawn.return_value = Mock(poll=Mock(return_value=0))
            scene = server.save_scene(tiny_scene([order()]))
            source = Path(tmp, 'scene_' + scene['id'], 'scenario.json')
            original = source.read_bytes()
            response = server.run(server.RunRequest(scene_id=scene['id'], algorithm_project='xiaotang2',
                                                    algorithm_parameters=dict(overload_weight=123, occupancy_threshold=2)))
            snapshot = json.loads(Path(tmp, 'run_' + response['id'], 'parameters.json').read_text(encoding='utf-8'))
            self.assertEqual(123, snapshot['values']['overload_weight'])
            self.assertEqual(2, snapshot['values']['occupancy_threshold'])
            self.assertEqual(snapshot, server.run_state(response['id'], motion_offset=0)['algorithm_parameters'])
            self.assertEqual(original, source.read_bytes())
            with self.assertRaises(HTTPException) as error:
                server.run(server.RunRequest(scene_id=scene['id'], algorithm_project='xiaotang',
                                             algorithm_parameters=dict(overload_weight=123)))
            self.assertEqual(400, error.exception.status_code)
            self.assertEqual(1, spawn.call_count)

    def run_worker_check(self, project, script):
        result = subprocess.run([sys.executable, '-X', 'utf8', '-c', script],
                                cwd=Path(__file__).resolve().parents[1],
                                env=dict(os.environ, TIANJIN_ALGORITHM_DIR=str(source_directory(project))),
                                capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(0, result.returncode, result.stderr[-3000:])

    def test_cruise_custom_weights_change_actual_objective_and_report(self):
        self.run_worker_check('xiaotang2', '''import sys
sys.path.insert(0,'test')
from test_tianjin_sim import tiny_scene,order
from tianjin_sim.engine import Simulator,run_scenario
from tianjin_sim.report import build_report
scene=tiny_scene([order(passengers=2,walk=5)],capacity=4,end='08:15')
params=dict(occupancy_threshold=1,overload_weight=13)
e=Simulator(scene,scene['days'][0],algorithm_parameters=params)
e.algorithm.refresh_positions()
plan=e.algorithm.cruise.solve(e.buses[1],e.orders[1])
base=plan['penalties']['passenger_wait_time']+plan['penalties']['passenger_ride_time']
assert abs(plan['objective']-plan['driving_time']-base-13)<1e-5,plan
e.algorithm.cruise.parameters.update(overload_weight=0)
free=e.algorithm.cruise.solve(e.buses[1],e.orders[1])
assert abs(free['objective']-free['driving_time']-base)<1e-5,free
result=run_scenario(scene,algorithm_parameters=params)
assert result['algorithm_parameters']['values']['overload_weight']==13,result
assert result['summary']['final_completed']==1,result['summary']
html=build_report(scene,result)
assert '本轮算法参数' in html and '运营人数超限权重: 13' in html
''')

    def test_cruise_dispatch_runs_all_cars_concurrently_with_shared_budget(self):
        self.run_worker_check('xiaotang2', '''import sys, threading
from copy import deepcopy
from unittest.mock import patch
sys.path.insert(0,'test')
from test_tianjin_sim import tiny_scene,order
from tianjin_sim.engine import Simulator
scene=tiny_scene([order()],capacity=4,end='08:15')
bus=scene['days'][0]['buses'][0]
scene['days'][0]['buses']=[dict(deepcopy(bus),id=i) for i in range(1,5)]
e=Simulator(scene,scene['days'][0],algorithm_parameters={'dispatch_time_limit':3})
adapter=e.algorithm.cruise
original=adapter.solver.solve_route
barrier=threading.Barrier(4)
def synchronized(**kwargs):
    if kwargs['tasks']:barrier.wait(timeout=2)
    return original(**kwargs)
with patch.object(adapter.solver,'solve_route',side_effect=synchronized):
    vid,reason=adapter.choose(e.orders[1])
assert vid==1,(vid,reason)
assert e.solve_calls==8,e.solve_calls
assert adapter.parameters['dispatch_time_limit']==3
assert adapter.reorder(e.buses[1])
with patch.object(adapter.solver,'evaluate_current',side_effect=adapter.solver.RouteUnavailable('baseline failed')):
    assert adapter.choose(e.orders[1])[0] is None
assert e.solve_calls==12,e.solve_calls  # Four failed baselines, no augmented calls.
''')

    def test_legacy_custom_controls_reach_optimizer_and_remain_separate_from_express(self):
        self.run_worker_check('xiaotang', '''import sys
sys.path.insert(0,'test')
from test_tianjin_sim import tiny_scene,order
from tianjin_sim.engine import Simulator
scene=tiny_scene([order(walk=3)])
params=dict(direction_weight=17,load_weight=3,vehicle_wait=0,enable_detour_check=False,detour_limit=4)
e=Simulator(scene,scene['days'][0],algorithm_parameters=params)
a=e.algorithm
assert a.opt.DIRECTION_PENALTY_WEIGHT==17
assert a.opt.LOAD_BALANCE_WEIGHT==3
assert a.opt.ENABLE_DETOUR_CHECK is False
assert a.opt.VEHICLE_WAIT_TOLERANCE==0
assert e.settings['vehicle_wait']==10
assert a.choose(e.orders[1])[0] is None
''')


if __name__ == '__main__':
    unittest.main()
