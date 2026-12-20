"""Deterministic offline regression tests for the single-order cruise model."""
import itertools
import unittest

from cruise_solver import solve_route, RouteUnavailable


def task(oid, kind, x, **extra):
    return dict(order_id=str(oid), type=kind, station_id=x, location=[x, 0], **extra)


def order(*, count=1, onboard=False, ready=0, boarded=None, direct=10, **extra):
    return dict(count=count, onboard=onboard, ready=ready, boarded=boarded, direct=direct, **extra)


def travel(a, b):
    return abs(a[0] - b[0])


class CruiseSolverTests(unittest.TestCase):
    def solve(self, tasks, orders, **kw):
        return solve_route(tasks, orders, [0, 0], kw.pop('capacity', 4), travel,
                           time_limit=3, **kw)

    def test_wait_boundaries_are_soft_and_only_excess_is_penalized(self):
        tasks = [task(1, 'pickup', 2), task(1, 'dropoff', 4)]
        result = self.solve(tasks, {'1': order(ready=3, direct=2)})
        self.assertEqual(2, result['steps'][0]['arrival'])
        self.assertEqual(3, result['steps'][0]['time'])
        result = self.solve(tasks, {'1': order(ready=3.01, direct=2)})
        result = self.solve(tasks, {'1': order(ready=-18, direct=2)})
        self.assertEqual(0, result['penalties']['passenger_wait'])
        result = self.solve(tasks, {'1': order(ready=-18.01, direct=2)})
        self.assertAlmostEqual(.01, result['penalties']['passenger_wait'])

    def test_two_times_means_total_ride_not_three_times(self):
        tasks = [task(1, 'dropoff', 5)]
        result = self.solve(tasks, {'1': order(onboard=True, boarded=-5, direct=5)})
        self.assertEqual(0, result['penalties']['ride_double'])
        result = self.solve(tasks, {'1': order(onboard=True, boarded=-5.01, direct=5)})
        self.assertAlmostEqual(.01, result['penalties']['ride_double'])

    def test_current_onboard_history_is_never_reset(self):
        result = self.solve([task(1, 'dropoff', 8)],
                            {'1': order(onboard=True, boarded=-18, direct=10)}, relaxed=True)
        self.assertAlmostEqual(11, result['violations'][0]['ride'])
        self.assertAlmostEqual(6, result['violations'][0]['ride_double'])
        self.assertEqual(26, result['penalties']['passenger_ride_time'])
        self.assertEqual(1, len(result['steps']))

    def test_full_bus_can_drop_before_boarding(self):
        tasks = [task(1, 'dropoff', 1), task(2, 'pickup', 1), task(2, 'dropoff', 3)]
        rows = {'1': order(count=4, onboard=True, boarded=0), '2': order(count=4, direct=2)}
        result = self.solve(tasks, rows)
        self.assertEqual(['dropoff', 'pickup', 'dropoff'], [t['type'] for t in result['steps']])
        self.assertEqual([0, 4, 0], [t['load'] for t in result['steps']])
        self.assertAlmostEqual(4, result['completion'])

    def test_capacity_never_softened_after_driver_acceptance(self):
        with self.assertRaises(RouteUnavailable):
            self.solve([task(1, 'dropoff', 2)],
                       {'1': order(count=5, onboard=True, boarded=0)}, relaxed=True)

    def test_station_call_does_not_board_fake_passenger(self):
        result = self.solve([task(1, 'station_call', 2)],
                            {'1': order(count=0, direct=None, pending_call=True)})
        self.assertEqual(0, result['steps'][0]['load'])
        self.assertEqual(3.5, result['completion'])

    def test_revisit_same_physical_station_after_pickup(self):
        tasks = [task(1, 'dropoff', 1), task(1, 'pickup', 3), task(2, 'dropoff', 1)]
        rows = {'1': order(direct=2), '2': order(count=4, onboard=True, boarded=0)}
        result = self.solve(tasks, rows)
        self.assertEqual([1, 3, 1], [t['station_id'] for t in result['steps']])

    def test_frozen_current_visit_and_manual_next_station(self):
        tasks = [task(1, 'dropoff', 1, current=True), task(2, 'dropoff', 2), task(3, 'dropoff', 4)]
        rows = {str(i): order(onboard=True, boarded=0) for i in range(1, 4)}
        result = self.solve(tasks, rows, current_station=1, first_station=4)
        self.assertEqual([1, 4, 2], [t['station_id'] for t in result['steps']])
        self.assertEqual(0, result['steps'][0]['arrival'])

    def test_no_hidden_wait_by_changing_arrival_timestamp(self):
        result = self.solve([task(1, 'pickup', 1), task(1, 'dropoff', 3)], {'1': order(ready=10)})
        self.assertEqual(1, result['steps'][0]['arrival'])
        self.assertEqual(10, result['steps'][0]['time'])
        self.assertEqual(0, result['penalties']['passenger_wait_time'])
        self.assertEqual(2.5, result['penalties']['passenger_ride_time'])
        self.assertEqual(result['driving_time'] + 2.5, result['objective'])

    def test_missing_task_and_duplicate_task_are_errors(self):
        with self.assertRaises(RouteUnavailable):
            self.solve([task(1, 'dropoff', 3)], {'1': order()})
        with self.assertRaises(RouteUnavailable):
            self.solve([task(1, 'pickup', 1), task(1, 'pickup', 1), task(1, 'dropoff', 3)], {'1': order()})

    def test_weighted_objective_replays_with_exhaustive_bounds(self):
        tasks = [task(1, 'pickup', 2), task(1, 'dropoff', 6),
                 task(2, 'pickup', 1), task(2, 'dropoff', 4)]
        rows = {'1': order(direct=4), '2': order(direct=3)}
        best = float('inf')
        costs = {}
        for perm in itertools.permutations(tasks):
            picked, clock, driving, position, valid = {}, 0, 0, [0, 0], True
            ride, doubled, wait_time, ride_time = 0, 0, 0, 0
            for i, event in enumerate(perm):
                # Service is charged between distinct physical visits.
                if i and perm[i-1]['station_id'] != event['station_id']:
                    clock += 0.5
                leg = travel(position, event['location'])
                driving += leg
                clock += leg
                oid = event['order_id']
                if event['type'] == 'pickup':
                    picked[oid] = clock
                    wait_time += max(clock - rows[oid]['ready'], 0)
                elif oid not in picked:
                    valid = False
                    break
                else:
                    duration = clock - picked[oid]
                    direct = rows[oid]['direct']
                    ride_time += duration
                    ride += max(duration - max(direct + 3, 1.5 * direct), 0) ** 2 / max(direct, 5)
                    del picked[oid]
                position = event['location']
            if valid and not picked:
                value = driving + wait_time + ride_time + ride
                costs[tuple((event["order_id"], event["type"]) for event in perm)] = value
                best = min(best, value)
        result = self.solve(tasks, rows)
        self.assertFalse(result['optimal'])
        # Heuristic output is feasible and independently replayable, not a global proof.
        chosen = tuple((event['order_id'], event['type']) for event in result['steps'])
        original = tuple((event['order_id'], event['type']) for event in tasks)
        self.assertAlmostEqual(costs[chosen], result['objective'])
        self.assertGreaterEqual(result['objective'], best)
        self.assertLessEqual(result['objective'], costs[original])

    def test_all_orders_use_weighted_cost_without_old_new_priority(self):
        tasks = [task(1, 'dropoff', 5), task(2, 'dropoff', -1)]
        rows = {'1': order(onboard=True, boarded=-8, direct=5),
                '2': order(onboard=True, boarded=0, direct=1, new=True)}
        result = self.solve(tasks, rows, relaxed=True)
        self.assertEqual('2', result['steps'][0]['order_id'])
        self.assertAlmostEqual(5.5, result['penalties']['ride_double'])
        strict_flag = self.solve(tasks, rows, relaxed=False)
        self.assertAlmostEqual(result['objective'], strict_flag['objective'])

    def test_preserve_order_uses_sequence_even_if_input_is_shuffled(self):
        tasks = [task(1, 'dropoff', 1, sequence=2), task(2, 'dropoff', 3, sequence=1)]
        rows = {str(i): order(onboard=True, boarded=0) for i in (1, 2)}
        result = self.solve(tasks, rows, preserve_order=True)
        self.assertEqual([3, 1], [t['station_id'] for t in result['steps']])

    def test_equal_completion_keeps_existing_task_order(self):
        tasks = [task(1, 'dropoff', 1, sequence=2), task(2, 'dropoff', -1, sequence=1)]
        rows = {str(i): order(onboard=True, boarded=0) for i in (1, 2)}
        result = self.solve(tasks, rows)
        self.assertEqual([-1, 1], [t['station_id'] for t in result['steps']])

    def test_missing_and_future_boarding_time_are_not_silently_reset(self):
        for boarded in (None, float('nan'), float('inf'), 1):
            with self.subTest(boarded=boarded), self.assertRaises(RouteUnavailable):
                self.solve([task(1, 'dropoff', 2)], {'1': order(onboard=True, boarded=boarded)})


if __name__ == '__main__':
    unittest.main()
