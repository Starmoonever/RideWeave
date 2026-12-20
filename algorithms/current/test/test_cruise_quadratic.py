"""Convex detour costs, original-route comparison, and independent replay."""
import itertools
import random
import unittest

from cruise_solver import RouteProblem, RouteUnavailable, solve_route
from test_cruise_solver import task, order, travel


class QuadraticDetourTests(unittest.TestCase):
    def test_small_detour_is_gentle_and_cost_grows_quadratically(self):
        p = RouteProblem([], {}, [0, 0], 6, travel)
        # direct=5: the existing grace ends at 8, normalization is 5 minutes.
        self.assertEqual(0, p.ride_penalty(8, 5))
        self.assertAlmostEqual(.2, p.ride_penalty(9, 5))
        self.assertAlmostEqual(.8, p.ride_penalty(10, 5))
        self.assertAlmostEqual(4.05, p.ride_penalty(12.5, 5))
        self.assertAlmostEqual(4 * p.ride_penalty(9, 5), p.ride_penalty(10, 5))

    def test_short_trip_has_normalization_floor_and_long_trip_uses_direct_time(self):
        p = RouteProblem([], {}, [0, 0], 6, travel)
        self.assertAlmostEqual(.2, p.ride_penalty(5, 1))  # 1 minute beyond 4
        self.assertAlmostEqual(.1, p.ride_penalty(16, 10))  # 1 minute beyond 15

    def test_legacy_linear_mode_remains_available_for_controlled_comparison(self):
        p = RouteProblem([], {}, [0, 0], 6, travel, ride_penalty_mode='linear', ride_weight=2)
        self.assertEqual(2, p.ride_penalty(9, 5))
        self.assertEqual(412, p.ride_penalty(14, 5))  # 2*(14-8) + 100*(14-10)

    def test_invalid_curve_and_normalization_are_rejected(self):
        for kw in (dict(ride_penalty_mode='exponential'), dict(ride_normalization_minutes=0),
                   dict(ride_normalization_minutes=-1), dict(ride_normalization_minutes=float('nan'))):
            with self.subTest(kw=kw), self.assertRaises(RouteUnavailable):
                RouteProblem([], {}, [0, 0], 6, travel, **kw)

    def test_yitong_pickup_first_wins_without_changing_base_costs(self):
        arcs = {(14, 4): 215/60, (14, 20): 1.2, (20, 4): 352/60, (4, 20): 439/60,
                (20, 6): 409/60, (4, 6): 385/60, (6, 4): 394/60}
        tasks = [task(1, 'pickup', 14, current=True, sequence=0), task(1, 'dropoff', 4, sequence=1),
                 task(2, 'pickup', 20, sequence=2), task(2, 'dropoff', 6, sequence=3)]
        rows = {'1': order(direct=arcs[14, 4], ready=-1.334061267),
                '2': order(direct=arcs[20, 6], ready=-.184061267, new=True)}
        def road(a, b):
            return 0 if a == b else arcs[a[0], b[0]]
        new = solve_route(tasks, rows, [14, 0], 6, road, time_limit=2)
        old = solve_route(tasks, rows, [14, 0], 6, road, time_limit=2,
                          ride_penalty_mode='linear', ride_weight=2)
        self.assertEqual([14, 20, 4, 6], [s['station_id'] for s in new['steps']])
        self.assertEqual([14, 4, 20, 6], [s['station_id'] for s in old['steps']])
        self.assertAlmostEqual(39.8636487497, new['objective'])
        self.assertAlmostEqual(1.8121928824, new['ride_penalty_cost'])
        self.assertEqual('quadratic', new['ride_penalty_mode'])
        self.assertLess(new['driving_time'], old['driving_time'])
        self.assertLess(new['steps'][-1]['time'], old['steps'][-1]['time'])

    def test_three_order_scores_match_independent_exhaustive_arithmetic(self):
        rng = random.Random(781)
        for case in range(12):
            tasks, rows = [], {}
            for i in range(3):
                pickup, dropoff = rng.randint(1, 3), rng.randint(4, 8)
                tasks.extend([task(i, 'pickup', pickup), task(i, 'dropoff', dropoff)])
                rows[str(i)] = order(count=rng.randint(1, 2), direct=dropoff-pickup,
                                     ready=-rng.uniform(0, 8), new=i == 2)
            costs = {}
            for route in itertools.permutations(range(6)):
                position, clock, driving, load = [0, 0], 0., 0., 0
                boarded = {}; base_wait = base_ride = wait_excess = quadratic = 0.
                for index, i in enumerate(route):
                    t = tasks[i]; o = rows[t['order_id']]
                    if index and position != t['location']:
                        clock += .5
                    leg = travel(position, t['location']); clock += leg; driving += leg
                    if t['type'] == 'pickup':
                        clock = max(clock, o['ready'])
                        boarded[t['order_id']] = clock
                        base_wait += o['count'] * (clock-o['ready'])
                        wait_excess += o['count'] * max(clock-o['ready']-20, 0)
                        load += o['count']
                    elif t['order_id'] not in boarded:
                        break
                    else:
                        duration = clock-boarded.pop(t['order_id'])
                        base_ride += o['count'] * duration
                        excess = max(duration-max(o['direct']+3, 1.5*o['direct']), 0)
                        quadratic += o['count'] * excess**2/max(o['direct'], 5)
                        load -= o['count']
                    if load > 4 or load < 0:
                        break
                    position = t['location']
                else:
                    costs[route] = driving+base_wait+base_ride+20*wait_excess+quadratic
            result = solve_route(tasks, rows, [0, 0], 4, travel, time_limit=2)
            chosen = tuple(next(i for i, t in enumerate(tasks)
                                if (t['order_id'], t['type']) == (s['order_id'], s['type']))
                           for s in result['steps'])
            with self.subTest(case=case):
                self.assertAlmostEqual(costs[chosen], result['objective'])
                self.assertGreaterEqual(result['objective']+1e-7, min(costs.values()))


if __name__ == '__main__':
    unittest.main()
