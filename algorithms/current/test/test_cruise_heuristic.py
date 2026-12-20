"""Independent MILP oracle, hard feasibility, operators and deadline coverage."""
from copy import deepcopy
import itertools
import random
import time
import unittest
from unittest.mock import patch

import cruise_solver as heuristic
from milp_reference import solve_route as milp
from cruise_solver import RouteUnavailable, RouteTimeout
from cruise_execution import candidate_deadline
from test_cruise_solver import task, order, travel


class HeuristicTests(unittest.TestCase):
    def problem(self, tasks, rows, **kw):
        return heuristic.RouteProblem(tasks, rows, [0, 0], kw.pop('capacity', 4), travel, **kw)

    def test_fixed_route_cost_and_all_penalties_match_milp(self):
        rng = random.Random(204)
        for case in range(12):
            # Mixed waiting, onboard history, coincident stops, capacity and load
            # penalties; no search ambiguity because every sequence is fixed.
            tasks = [task(1, 'pickup', 1), task(2, 'dropoff', 2),
                     task(3, 'pickup', 2), task(1, 'dropoff', 4), task(3, 'dropoff', 5)]
            for i, t in enumerate(tasks):
                t['sequence'] = i
            rows = {'1': order(count=2, ready=round(rng.uniform(-8, 6), 1), direct=2),
                    '2': order(count=2, onboard=True, boarded=-round(rng.uniform(0, 8), 1), direct=1),
                    '3': order(count=2, ready=round(rng.uniform(-6, 10), 1), direct=2)}
            params = dict(wait_limit=2, occupancy_threshold=2, preserve_order=True, overload_weight=10,
                          base_wait_weight=.5, base_ride_weight=2,
                          ride_tolerance_minutes=case % 3, ride_tolerance_factor=1 + .1 * (case % 5),
                          ride_double_extra_minutes=3 + case % 3)
            with self.subTest(case=case):
                exact = milp(tasks, rows, [0, 0], 4, travel, time_limit=3, **params)
                score = heuristic.evaluate_current(tasks, rows, [0, 0], 4, travel,
                                                   ride_penalty_mode='linear', ride_weight=2, **params)
                for key in ('objective', 'completion'):
                    self.assertAlmostEqual(exact[key], score[key], places=5)
                for key in exact['penalties']:
                    self.assertAlmostEqual(exact['penalties'][key], score['penalties'][key], places=5)
                self.assertEqual(exact['steps'], score['steps'])

    def test_station_call_unknown_load_confirmation_and_space_match_model(self):
        tasks = [task(1, 'dropoff', 1, sequence=0, current=True),
                 task(2, 'station_call', 2, sequence=1)]
        rows = {'1': order(count=3, onboard=True, boarded=-5, direct=1),
                '2': order(count=0, pending_call=True, new=True, require_space=True, ready=5)}
        params = dict(preserve_order=True, occupancy_threshold=2, wait_limit=1)
        a = milp(tasks, rows, [1, 0], 3, travel, time_limit=3, **params)
        b = heuristic.evaluate_current(tasks, rows, [1, 0], 3, travel,
                                       ride_penalty_mode='linear', ride_weight=2, **params)
        self.assertAlmostEqual(a['objective'], b['objective'])
        self.assertEqual(a['penalties'], {k:b['penalties'][k] for k in a['penalties']})
        bad = self.problem([task(2, 'station_call', 0), task(1, 'dropoff', 1)], rows, capacity=3)
        self.assertIsNone(bad.evaluate((0, 1)))

    def test_hard_constraints_cannot_be_bought_with_zero_weights(self):
        tasks = [task(1, 'pickup', 1), task(1, 'dropoff', 2),
                 task(2, 'pickup', 3), task(2, 'dropoff', 4)]
        p = self.problem(tasks, {'1': order(count=2), '2': order(count=2)}, capacity=2,
                         wait_weight=0, ride_weight=0, ride_double_weight=0, overload_weight=0)
        for invalid in ((1, 0, 2, 3), (0, 2, 1, 3), (0, 1, 2), (0, 1, 2, 2)):
            self.assertIsNone(p.evaluate(invalid))
        self.assertIsNotNone(p.evaluate((0, 1, 2, 3)))

    def test_current_and_forced_next_are_frozen(self):
        tasks = [task(1, 'dropoff', 1, current=True), task(2, 'dropoff', 4), task(3, 'dropoff', 2)]
        rows = {str(i): order(onboard=True, boarded=0) for i in range(1, 4)}
        p = self.problem(tasks, rows, first_station=4)
        self.assertIsNone(p.evaluate((1, 0, 2)))
        self.assertIsNone(p.evaluate((0, 2, 1)))
        result = heuristic.solve_route(tasks, rows, [1, 0], 4, travel, first_station=4)
        self.assertEqual([1, 4, 2], [t['station_id'] for t in result['steps']])

    def test_baseline_is_current_execution_order_not_optimized_order(self):
        tasks = [task(1, 'dropoff', 10, sequence=0), task(2, 'dropoff', 1, sequence=1)]
        rows = {str(i): order(onboard=True, boarded=0, direct=100) for i in (1, 2)}
        original = deepcopy(tasks)
        baseline = heuristic.evaluate_current(tasks, rows, [0, 0], 4, travel)
        improved = heuristic.solve_route(tasks, rows, [0, 0], 4, travel)
        self.assertEqual([10, 1], [t['station_id'] for t in baseline['steps']])
        self.assertGreater(baseline['objective'], improved['objective'])
        self.assertFalse(improved['optimal'])
        self.assertEqual(original, tasks)

    def test_insertion_generator_preserves_old_order_and_exhausts_pairs(self):
        old, new = tuple(range(20)), (20, 21)
        routes = list(heuristic.insertions(old, new))
        self.assertEqual(231, len(set(routes)))
        for r in routes:
            self.assertEqual(old, tuple(i for i in r if i < 20))
            self.assertLess(r.index(20), r.index(21))

    def test_full_objective_wins_over_nearest_distance_and_all_operators_run(self):
        tasks = [task(1, 'pickup', 1, sequence=0), task(1, 'dropoff', 2, sequence=1),
                 task(2, 'pickup', 3), task(2, 'dropoff', 4)]
        rows = {'1': order(ready=15, direct=1), '2': order(ready=0, direct=1, new=True)}
        p = self.problem(tasks, rows, time_limit=1)
        greedy = p.evaluate(p.construct())
        result = heuristic.solve_route(tasks, rows, [0, 0], 4, travel, time_limit=1)
        # Construction may already attain the optimum; enumerate independently.
        optimum = min(v for route in itertools.permutations(range(4))
                      if (v := p.evaluate(route)) is not None)
        self.assertAlmostEqual(optimum, result['objective'])
        self.assertLessEqual(result['objective'], greedy)
        self.assertIn('ordered_insertion', result['operator_evaluations'])
        # In this simple route, greedy-old reinsertions can duplicate previous
        # candidates; deduplication is intentional.
        best_insertion = min(v for r in heuristic.insertions((0, 1), (2, 3))
                             if (v := p.evaluate(r)) is not None)
        self.assertLessEqual(result['objective'], best_insertion + 1e-7)

    def test_search_is_seeded_and_does_not_touch_global_random_generator(self):
        tasks = [task(i, 'dropoff', i * (-1 if i % 2 else 1), sequence=i) for i in range(1, 8)]
        rows = {str(i): order(onboard=True, boarded=0, direct=30) for i in range(1, 8)}
        random.seed(72)
        before = random.getstate()
        a = heuristic.solve_route(tasks, rows, [0, 0], 10, travel, random_seed=5, time_limit=1)
        b = heuristic.solve_route(tasks, rows, [0, 0], 10, travel, random_seed=5, time_limit=1)
        self.assertEqual(a, b)
        self.assertEqual(before, random.getstate())

    def test_small_search_is_feasible_and_cannot_beat_exact_optimum(self):
        tasks = [task(1, 'pickup', 1, sequence=0), task(1, 'dropoff', 5, sequence=1),
                 task(2, 'pickup', -2), task(2, 'dropoff', 4)]
        rows = {'1': order(direct=4), '2': order(direct=6, new=True)}
        p = self.problem(tasks, rows, time_limit=1)
        optimum = min(v for route in itertools.permutations(range(4)) if (v := p.evaluate(route)) is not None)
        result = heuristic.solve_route(tasks, rows, [0, 0], 4, travel, time_limit=1)
        self.assertGreaterEqual(result['objective'] + 1e-7, optimum)
        self.assertFalse(result['optimal'])

    def test_no_cbc_is_launched_and_expired_deadline_is_not_ignored(self):
        tasks, rows = [task(1, 'pickup', 1), task(1, 'dropoff', 2)], {'1': order(new=True)}
        with patch('subprocess.Popen', side_effect=AssertionError('heuristic must not launch CBC')):
            self.assertTrue(heuristic.solve_route(tasks, rows, [0, 0], 4, travel)['steps'])
            token = candidate_deadline.set(time.monotonic() - 1)
            try:
                with self.assertRaises(RouteTimeout):
                    heuristic.solve_route(tasks, rows, [0, 0], 4, travel)
            finally:
                candidate_deadline.reset(token)

    def test_bad_inputs_are_rejected(self):
        for fields in (dict(count=0), dict(direct=0), dict(ready=float('nan'))):
            with self.assertRaises(RouteUnavailable):
                self.problem([task(1, 'pickup', 1), task(1, 'dropoff', 2)], {'1': order(**fields)})


if __name__ == '__main__':
    unittest.main()
