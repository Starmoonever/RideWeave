"""Same-stop pooling with a frozen asymmetric road snapshot; no live services."""
import itertools
import unittest

import cruise_planner as planner
from cruise_execution import solve_pair
from cruise_solver import RouteProblem, coalesced_pickups, evaluate_current, solve_route
from test_cruise_solver import order, task, travel
import test_cruise_integration as integration
from test_station_call_dispatch import api, order as db_order, point, state, stop


# Minutes from one diagnostic map snapshot. Station coordinates and customer
# identifiers are synthetic; both driving directions are deliberately retained.
ARCS = {(0, 14): 4.1, (0, 4): 4.9, (0, 54): 3.,
        (14, 54): 3.6, (54, 14): 2.85, (14, 4): 187 / 60,
        (54, 4): 167 / 60, (4, 54): 4.9, (4, 14): 458 / 60}


def road(a, b):
    return 0. if a == b else ARCS[a[0], b[0]]


def snapshot():
    tasks = [task('old', 'pickup', 14, sequence=0), task('old', 'dropoff', 4, sequence=1),
             task('new', 'pickup', 14, sequence=2), task('new', 'dropoff', 54, sequence=3)]
    rows = {'old': order(ready=-9.566 / 60, direct=ARCS[14, 4]),
            'new': order(ready=-7.566 / 60, direct=ARCS[14, 54], new=True)}
    return tasks, rows


class PoolingObjectiveTests(unittest.TestCase):
    def test_frozen_example_pools_and_beats_both_single_order_tours(self):
        tasks, rows = snapshot()
        p = RouteProblem(tasks, rows, [0, 0], 6, road, time_limit=3)
        result = solve_route(tasks, rows, [0, 0], 6, road, time_limit=3)
        self.assertEqual([14, 14, 54, 4], [s['station_id'] for s in result['steps']])
        self.assertEqual([1, 2, 1, 0], [s['load'] for s in result['steps']])
        self.assertAlmostEqual(10.4833333333, result['driving_time'])
        self.assertAlmostEqual(11.4833333333, result['steps'][-1]['time'])
        self.assertLess(result['objective'], p.evaluate((2, 3, 0, 1)))
        self.assertLess(result['objective'], p.evaluate((0, 1, 2, 3)))
        legal = [v for r in itertools.permutations(range(4)) if (v := p.evaluate(r)) is not None]
        self.assertEqual(6, len(legal))
        self.assertAlmostEqual(min(legal), result['objective'])

    def test_original_formula_reproduces_split_on_the_identical_snapshot(self):
        tasks, rows = snapshot()
        result = solve_route(tasks, rows, [0, 0], 6, road, time_limit=3,
                             base_wait_weight=0, base_ride_weight=0, ride_weight=20,
                             ride_penalty_mode='linear',
                             ride_tolerance_minutes=0, ride_tolerance_factor=1,
                             ride_double_extra_minutes=0)
        self.assertEqual([14, 54, 14, 4], [s['station_id'] for s in result['steps']])
        self.assertAlmostEqual(33.6666666667, result['objective'])

    def test_base_cost_is_total_passenger_time_until_delivery(self):
        tasks, rows = snapshot()
        p = RouteProblem(tasks, rows, [0, 0], 6, road, time_limit=3)
        for route in ((0, 2, 3, 1), (2, 3, 0, 1)):
            result = p.evaluate(route, details=True)
            expected = sum(rows[s['order_id']]['count'] * (s['time'] - rows[s['order_id']]['ready'])
                           for s in result['steps'] if s['type'] == 'dropoff')
            penalties = result['penalties']
            self.assertAlmostEqual(expected, penalties['passenger_wait_time'] + penalties['passenger_ride_time'])

    def test_short_and_long_trip_tolerance_boundaries(self):
        for direct, soft, severe in ((1, 4, 6), (10, 15, 20)):
            for duration, soft_excess, severe_excess in (
                    (soft, 0, 0), (soft + .01, .01, 0),
                    (severe, severe - soft, 0), (severe + .01, severe + .01 - soft, .01)):
                with self.subTest(direct=direct, duration=duration):
                    p = RouteProblem([task(1, 'dropoff', 0)],
                                     {'1': order(onboard=True, boarded=-duration, direct=direct)},
                                     [0, 0], 6, travel)
                    result = p.evaluate((0,), details=True)
                    self.assertAlmostEqual(soft_excess, result['penalties']['ride'])
                    self.assertAlmostEqual(severe_excess, result['penalties']['ride_double'])

    def test_ride_over_previous_limit_remains_feasible_and_adds_cost(self):
        # The passenger has already ridden 3 minutes on a 1-minute direct trip.
        rows = {'1': order(onboard=True, boarded=-3, direct=1)}
        dropoff = task(1, 'dropoff', 1)
        tasks = [dropoff, task(2, 'pickup', 2), task(2, 'dropoff', 3)]
        before, after = solve_pair(
            lambda: evaluate_current([dropoff], rows, [0, 0], 6, travel),
            lambda: solve_route(tasks, {**rows, '2': order(new=True, direct=1)},
                                [0, 0], 6, travel, first_station=2))
        old_dropoff = next(step for step in after['steps'] if step['order_id'] == '1')
        self.assertEqual(4, before['penalties']['passenger_ride_time'])
        self.assertGreater(old_dropoff['time'] + 3, 4)
        self.assertEqual(0, before['ride_penalty_cost'])
        self.assertGreater(after['ride_penalty_cost'], 0)
        self.assertGreater(after['objective'], before['objective'])

    def test_wait_over_twenty_minutes_is_scored_but_allowed(self):
        for ready, expected_penalty in ((-20, 0), (-20.01, .01)):
            p = RouteProblem([task(1, 'pickup', 0), task(1, 'dropoff', 1)],
                             {'1': order(ready=ready, direct=1)}, [0, 0], 6, travel)
            result = p.evaluate((0, 1), details=True)
            self.assertAlmostEqual(expected_penalty, result['penalties']['passenger_wait'])

    def test_new_admission_uses_same_objective_for_original_and_pooled_routes(self):
        tasks, rows = snapshot()
        before, after = solve_pair(
            lambda: evaluate_current(tasks[:2], {'old': rows['old']}, [0, 0], 6, road),
            lambda: solve_route(tasks, rows, [0, 0], 6, road))
        self.assertEqual([14, 14, 54, 4], [s['station_id'] for s in after['steps']])
        self.assertGreater(after['objective'] - before['objective'], 0)

    def test_one_seat_still_allows_split_pickups(self):
        tasks, rows = snapshot()
        result = solve_route(tasks, rows, [0, 0], 1, road)
        self.assertEqual([14, 54, 14, 4], [s['station_id'] for s in result['steps']])
        self.assertEqual(1, max(s['load'] for s in result['steps']))

    def test_onboard_rider_and_manual_next_stop_remain_protected(self):
        tasks, rows = snapshot()
        tasks.append(task('rider', 'dropoff', 4, sequence=-1))
        rows['rider'] = order(onboard=True, boarded=-1, direct=5)
        result = solve_route(tasks, rows, [0, 0], 6, road, first_station=4)
        self.assertEqual('rider', result['steps'][0]['order_id'])
        self.assertEqual(4, result['steps'][0]['station_id'])
        self.assertGreaterEqual(result['penalties']['passenger_ride_time'], 5.9)

    def test_coalescing_checks_physical_station_and_validates_capacity_and_sequence(self):
        tasks, rows = snapshot()
        for capacity, preserve in ((6, False), (1, False), (6, True)):
            p = RouteProblem(tasks, rows, [0, 0], capacity, road, preserve_order=preserve)
            routes = list(coalesced_pickups(p, (0, 1, 2, 3)))
            self.assertEqual([(0, 2, 1, 3), (0, 2, 3, 1)], routes)
            for route in routes:
                self.assertEqual(capacity == 6 and not preserve, p.evaluate(route) is not None)
        tasks[2]['station_id'] = 15  # Opposite-side stop: same point is insufficient.
        p = RouteProblem(tasks, rows, [0, 0], 6, road)
        self.assertEqual([], list(coalesced_pickups(p, (0, 1, 2, 3))))
        tasks[2]['station_id'] = 14
        tasks[2]['location'] = [14, 1]  # Same label but different coordinates is also insufficient.
        p = RouteProblem(tasks, rows, [0, 0], 6, road)
        self.assertEqual([], list(coalesced_pickups(p, (0, 1, 2, 3))))

    def test_same_stop_candidate_is_scored_before_general_search(self):
        tasks, rows = snapshot()
        # The existing route is split. Even a search without randomized starts
        # or new-order insertion must explicitly consider pooling it.
        rows['new']['new'] = False
        result = solve_route(tasks, rows, [0, 0], 6, road, random_starts=0)
        self.assertIn('same_station_pickup', result['operator_evaluations'])
        self.assertEqual([14, 14, 54, 4], [s['station_id'] for s in result['steps']])


class PoolingDispatchTests(unittest.TestCase):
    setUp = integration.CruiseDispatchTests.setUp
    request = integration.CruiseDispatchTests.request

    def test_same_pickup_is_one_output_visit_with_both_order_relations(self):
        self.states[1] = state([db_order(100, pickup=2, dropoff=4, count=1)],
                               [stop(2, 1, '100'), stop(4, 2, '100')])
        rows, _, _ = planner.dispatch_cruise_order(self.request(dropoff=3), 9)
        self.assertEqual([2, 3, 4], [r['stationId'] for r in rows])
        self.assertEqual({'100', '201'}, set(rows[0]['relateOrder'].split(',')))
        self.assertEqual('pickup', rows[0]['type'])
        self.assertEqual(['201', '100'], [r['relateOrder'] for r in rows[1:]])
        # The unchanged HTTP contract derives headcount from these distinct orders.
        counts = {'100': 1, '201': 1}
        self.assertEqual(2, sum(counts[o] for o in rows[0]['relateOrder'].split(',')))


class PoolingScheduleTests(unittest.TestCase):
    setUp = integration.CruiseScheduleTests.setUp
    item = integration.CruiseScheduleTests.item
    actions = integration.CruiseScheduleTests.actions

    def test_reorder_merges_adjacent_pickups_without_losing_source_ids(self):
        items = [self.item(2, 1, '100'), self.item(4, 2, '100'),
                 self.item(2, 3, '101'), self.item(3, 4, '101')]
        rows = [db_order(100, pickup=2, dropoff=4, count=1), db_order(101, pickup=2, dropoff=3, count=1)]
        actions = self.actions(items, rows)
        result, errors, removed = api.sequence_schedule_stations(items, actions, point(0))
        self.assertEqual([], errors)
        merged, deleted = api.group_same_active_stations_with_delete_ids(result)
        self.assertEqual([2, 3, 4], [r.stationId for r in merged])
        self.assertEqual({'100', '101'}, set(merged[0].relateOrder.split(',')))
        self.assertEqual({i.id for i in items}, {i.id for i in merged} | set(deleted) | set(removed))

    def test_cancelling_one_pooled_order_retains_the_other(self):
        items = [self.item(2, 1, '100,101'), self.item(3, 2, '101'), self.item(4, 3, '100')]
        rows = [db_order(100, pickup=2, dropoff=4, count=1), db_order(101, pickup=2, dropoff=3, count=1)]
        actions = self.actions(items, rows, forced_inactive_order_ids={'101'})
        result, errors, removed = api.sequence_schedule_stations(items, actions, point(0), preserve_existing_order=True)
        self.assertEqual([], errors)
        self.assertEqual([2, 4], [r.stationId for r in result])
        self.assertTrue(all(r.relateOrder == '100' for r in result))
        self.assertIn(items[1].id, removed)


if __name__ == '__main__':
    unittest.main()
