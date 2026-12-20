"""Weighted promises: independent enumeration and production selection coverage."""
import itertools
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import config
import cruise_planner as planner
import station_call_selection as selection
from cruise_solver import solve_route, RouteUnavailable
from vehicle_capacity import get_cruise_hard_capacity
from test_cruise_solver import task, order, travel
import test_cruise_integration as integration
from test_cruise_integration import Metrics
from test_station_call_dispatch import car, state, stop, point
from test_station_call_orders import pole_order


class WeightedObjectiveTests(unittest.TestCase):
    def solve(self, tasks, rows, **kwargs):
        return solve_route(tasks, rows, [0, 0], kwargs.pop('capacity', None), travel, **kwargs)

    def test_over_thirty_is_allowed_and_initial_leg_is_counted(self):
        result = self.solve([task(1, 'dropoff', 1), task(2, 'dropoff', 2)],
                            {'1': order(count=1, onboard=True, boarded=0),
                             '2': order(count=31, onboard=True, boarded=0)}, preserve_order=True)
        self.assertEqual(3, result['penalties']['overload'])  # 32 then 31 then 0
        self.assertEqual([2, 1], [s['excess'] for s in result['overload_segments']])
        self.assertEqual(result['driving_time'] + result['penalties']['passenger_ride_time']
                         + 10 * 3 + result['penalties']['ride_quadratic'], result['objective'])

    def test_same_station_actions_do_not_duplicate_occupancy_penalty(self):
        tasks = [task(1, 'dropoff', 1), task(2, 'dropoff', 2),
                 task(3, 'pickup', 1), task(3, 'dropoff', 2)]
        rows = {'1': order(count=2, onboard=True, boarded=0),
                '2': order(count=30, onboard=True, boarded=0), '3': order(count=2, direct=1)}
        for event in tasks:
            event['sequence'] = event['station_id']
        result = self.solve(tasks, rows, preserve_order=True)
        self.assertEqual(4, result['penalties']['overload'])
        self.assertEqual(2, len(result['overload_segments']))

    def test_explicit_physical_limit_remains_separate_from_soft_threshold(self):
        self.assertIsNone(get_cruise_hard_capacity(dict(seat_num=20, capacity=30)))
        self.assertEqual(35, get_cruise_hard_capacity(dict(seat_num=20, maximum_num=35)))
        events, rows = [task(1, 'dropoff', 2)], {'1': order(count=31, onboard=True, boarded=0)}
        self.assertEqual(1, self.solve(events, rows, capacity=35)['penalties']['overload'])
        with self.assertRaises(RouteUnavailable):
            self.solve(events, rows, capacity=30)

    def test_known_passenger_penalties_are_weighted_by_count(self):
        result = self.solve([task(1, 'pickup', 1), task(1, 'dropoff', 8)],
                            {'1': order(count=3, ready=-20, direct=1)})
        self.assertEqual(3, result['penalties']['passenger_wait'])
        self.assertEqual(10.5, result['penalties']['ride'])
        self.assertEqual(4.5, result['penalties']['ride_double'])
        self.assertEqual(63, result['penalties']['passenger_wait_time'])
        self.assertEqual(22.5, result['penalties']['passenger_ride_time'])
        self.assertEqual(7.35, result['penalties']['ride_quadratic'])
        self.assertEqual(result['driving_time'] + 63 + 22.5 + 20 * 3 + 7.35, result['objective'])

    def test_unknown_station_call_has_one_waiting_promise_but_no_load(self):
        result = self.solve([task(1, 'station_call', 1)],
                            {'1': order(count=0, ready=-25, pending_call=True, direct=None)})
        self.assertEqual(6, result['penalties']['passenger_wait'])
        self.assertEqual(26, result['penalties']['passenger_wait_time'])
        self.assertEqual(0, result['penalties']['passenger_ride_time'])
        self.assertEqual(0, result['steps'][0]['load'])
        self.assertEqual(0, result['penalties']['overload'])

    def test_configurable_weights_change_the_route(self):
        tasks = [task(1, 'dropoff', 5), task(2, 'dropoff', -1)]
        rows = {'1': order(count=20, onboard=True, boarded=-8, direct=5),
                '2': order(onboard=True, boarded=0, direct=1)}
        short = self.solve(tasks, rows, base_wait_weight=0, base_ride_weight=0,
                           ride_weight=0, ride_double_weight=0)
        protected = self.solve(tasks, rows, ride_weight=20)
        self.assertEqual('2', short['steps'][0]['order_id'])
        self.assertEqual('1', protected['steps'][0]['order_id'])

    def test_invalid_weights_are_rejected(self):
        for name in ('wait_weight', 'ride_weight', 'ride_double_weight', 'overload_weight',
                     'base_wait_weight', 'base_ride_weight', 'ride_tolerance_minutes',
                     'ride_tolerance_factor', 'ride_double_extra_minutes', 'ride_normalization_minutes'):
            for value in (-1, float('nan'), float('inf')):
                with self.subTest(name=name, value=value), self.assertRaises(RouteUnavailable):
                    self.solve([task(1, 'station_call', 1)],
                               {'1': order(count=0, pending_call=True)}, **{name: value})

    def test_weighted_optimum_matches_independent_exhaustive_replay(self):
        tasks = [task(1, 'pickup', 1), task(1, 'dropoff', 4),
                 task(2, 'pickup', 2), task(2, 'dropoff', 3)]
        rows = {'1': order(count=2, ready=4, direct=1), '2': order(count=2, ready=-20, direct=1)}
        best = float('inf')
        # This reference uses only permutations and arithmetic, independent of MILP variables.
        for route in itertools.permutations(tasks):
            clock, driving_minutes, position, load = 0, 0, [0, 0], 0
            picked, wait_cost, ride_cost, ride_double_cost, occupancy_cost = {}, 0, 0, 0, 0
            wait_time = ride_time = 0
            valid = True
            for index, event in enumerate(route):
                if index and position != event['location']:
                    occupancy_cost += max(load - 1, 0)
                    clock += .5
                leg_minutes = travel(position, event['location'])
                clock += leg_minutes
                driving_minutes += leg_minutes
                oid, row = event['order_id'], rows[event['order_id']]
                if event['type'] == 'pickup':
                    extra_wait = max(row['ready'] - clock, 0)
                    clock += extra_wait
                    picked[oid] = clock
                    wait_time += row['count'] * max(clock - row['ready'], 0)
                    wait_cost += row['count'] * max(clock - row['ready'] - 20, 0)
                    load += row['count']
                elif oid not in picked:
                    valid = False
                    break
                else:
                    duration = clock - picked[oid]
                    ride_time += row['count'] * duration
                    ride_cost += row['count'] * max(duration - max(row['direct'] + 3, 1.5 * row['direct']), 0) ** 2 / max(row['direct'],5)
                    load -= row['count']
                position = event['location']
            if valid:
                best = min(best, driving_minutes + wait_time + ride_time
                           + 2 * wait_cost + 4 * ride_cost + 5 * occupancy_cost)
        result = self.solve(tasks, rows, occupancy_threshold=1, wait_weight=2, ride_weight=4, overload_weight=5)
        self.assertFalse(result['optimal'])  # Heuristic never claims a global proof.
        self.assertAlmostEqual(best, result['objective'])


class SoftDispatchTests(unittest.TestCase):
    setUp = integration.CruiseDispatchTests.setUp
    request = integration.CruiseDispatchTests.request

    def test_ordinary_first_dispatch_allows_new_wait_excess(self):
        row = dict(order_time=datetime.now(planner.LOCAL) - timedelta(minutes=30))
        with patch.object(planner, 'get_station_call_order', return_value=row):
            plan, _, _ = planner.dispatch_cruise_order(self.request(), 9)
        self.assertEqual(['pickup', 'dropoff'], [step['type'] for step in plan])

    def test_vehicle_ranking_uses_delta_objective_not_delta_completion(self):
        self.cars = [car(1), car(2)]
        self.states[2] = state()
        def solved(tasks, rows, vehicle, now, metrics, **kw):
            new = bool(kw.get('new_id'))
            cid = vehicle['id']
            return dict(objective=({1: 105, 2: 102}[cid] if new else {1: 100, 2: 90}[cid]),
                        completion=({1: 10, 2: 2}[cid] if new else 0),
                        steps=[dict(order_id='__preview__', type='pickup', arrival=2)], optimal=True)
        with patch.object(planner, 'solve_tasks', side_effect=solved):
            self.assertEqual(1, planner.dispatch_cruise_order(self.request(True), 9, estimate=True)['carId'])

    def test_first_station_call_is_allowed_after_twenty_minutes(self):
        for elapsed in (18, 18.01):
            snapshot = state()
            snapshot['_elapsed_wait'] = elapsed
            target = dict(id=2, fence_id=9, location=self.request().pickup_station.location)
            with self.subTest(elapsed=elapsed):
                plan = planner.evaluate_station_call(car(), snapshot, target, 201, 10, Metrics())
                self.assertTrue(plan['schedule_line_list'])

    def test_old_inferred_capacity_does_not_reject_over_thirty(self):
        request = self.request()
        request.passenger_count = 31
        result, _, _ = planner.dispatch_cruise_order(request, 9)
        self.assertTrue(result)


class SoftScheduleTests(unittest.TestCase):
    setUp = integration.CruiseScheduleTests.setUp
    item = integration.CruiseScheduleTests.item
    actions = integration.CruiseScheduleTests.actions

    def test_reorder_accepts_over_thirty_without_an_explicit_hard_capacity(self):
        from test_station_call_dispatch import order as db_order, api
        row = db_order(100, dropoff=2, count=31, onboard=True)
        items = [self.item(2, 1, '100')]
        actions = self.actions(items, [row])
        with patch.object(api, 'get_vehicle_capacity_info', return_value=dict(capacity=4, hard_capacity=None)):
            result, errors, _ = api.sequence_schedule_stations(items, actions, point(0))
        self.assertEqual([], errors)
        self.assertTrue(result)

    def test_ordinary_reorder_uses_soft_times_without_a_station_call(self):
        from test_station_call_dispatch import order as db_order, api
        row = db_order(100, dropoff=2, count=1, onboard=True)
        row['boarding_time'] = datetime.now(planner.LOCAL) - timedelta(minutes=30)
        items = [self.item(2, 1, '100')]
        actions = self.actions(items, [row])
        result, errors, _ = api.sequence_schedule_stations(items, actions, point(0))
        self.assertEqual([], errors)
        self.assertTrue(result)


class SoftStationCompletionTests(unittest.TestCase):
    def test_completion_accepts_over_thirty_and_keeps_the_assigned_vehicle(self):
        row = pole_order(car_id=1, carry_id=7, passengers_number=31, get_off_station_id=3)
        snapshot = state([row], [stop(2, 1, '201', current=True)])
        from test_station_call_dispatch import station
        result = selection.complete_cruise_station_route(car(position=2), snapshot, row, station(3), travel)
        self.assertEqual(1, result['car_id'])
        self.assertEqual(31, result['passengers_number'])
        self.assertEqual([2, 3], [s['station_id'] for s in result['schedule_line_list']])


if __name__ == '__main__':
    unittest.main()
