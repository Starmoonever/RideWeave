"""Exercise the production adapters with offline DB/map snapshots and real CBC."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import json
import unittest
from unittest.mock import MagicMock, patch

import cruise_planner as planner
import cruise_schedule as schedule
from cruise_solver import RouteUnavailable
from test_station_call_dispatch import api, car, order, stop, state, station, location, point, travel
from test_station_call_orders import pole_order


class Metrics:
    def prepare(self, points):
        pass

    def __call__(self, a, b):
        minutes = travel(a, b)
        return dict(minutes=minutes, meters=minutes * 1000)


class CruiseDispatchTests(unittest.TestCase):
    def setUp(self):
        self.cars = [car()]
        self.states = {1: state()}
        self.patchers = [
            patch.object(planner, 'RoadMetrics', Metrics),
            patch.object(planner, 'get_near_buses', side_effect=lambda *a, **k: self.cars),
            patch.object(planner, 'get_station_call_vehicle_state', side_effect=lambda cid, **kw: deepcopy(self.states[cid])),
            patch.object(planner, 'get_station_call_order',
                         side_effect=lambda _: dict(order_time=datetime.now(planner.LOCAL))),
            patch.object(api, 'resolve_dispatch_fence_id', return_value=9),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)

    def request(self, estimate=False, pickup=2, dropoff=4):
        data = dict(current_position=location(pickup), passenger_count=1, order_type=1,
                    pickup_station=dict(stationId=pickup, location=location(pickup)),
                    dropoff_station=dict(stationId=dropoff, location=location(dropoff)))
        return api.EstimateInput(**data) if estimate else api.UserItem(order_id=201, **data)

    def test_repeated_dispatch_can_serve_an_order_past_the_wait_threshold(self):
        started = datetime(2026, 11, 20, 9, 56, 30, tzinfo=planner.LOCAL)
        first_attempt = datetime(2026, 11, 20, 12, 22, tzinfo=planner.LOCAL)
        persisted_times = {57023: started, 57024: first_attempt + timedelta(seconds=45)}
        old_request = self.request().model_copy(update={'order_id': 57023})
        new_request = self.request().model_copy(update={'order_id': 57024})
        self.cars = [car(3)]
        self.states = {3: state(carry_id=None)}
        now = first_attempt

        class ReplayClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

        def dispatch(request):
            return json.loads(asyncio.run(api.plan_route(request)).body)

        with patch.object(planner, 'datetime', ReplayClock), patch.object(
            planner, 'get_station_call_order',
            side_effect=lambda order_id: {'order_time': persisted_times[order_id].isoformat()}
        ):
            for seconds in (0, 15, 30, 45):
                with self.subTest(seconds=seconds):
                    now = first_attempt + timedelta(seconds=seconds)
                    dispatched = dispatch(old_request)
                    self.assertEqual(0, dispatched['code'])
                    pickup, dropoff = dispatched['data']
                    self.assertEqual((3, '57023', 'pickup'), (pickup['carId'], pickup['relateOrder'], pickup['type']))
                    self.assertAlmostEqual(2, pickup['time'])
                    self.assertEqual('dropoff', dropoff['type'])

            accepted = dispatch(new_request)
            self.assertEqual(0, accepted['code'])
            pickup, dropoff = accepted['data']
            self.assertEqual((3, '57024', 'pickup'), (pickup['carId'], pickup['relateOrder'], pickup['type']))
            self.assertAlmostEqual(2, pickup['time'])
            self.assertEqual('dropoff', dropoff['type'])

    def test_estimate_and_dispatch_use_same_routed_eta_and_original_json_keys(self):
        self.cars = [car(position=3)]
        self.states[1] = state([order(dropoff=3, onboard=True)], [stop(3, 1, current=True)])
        estimate = json.loads(asyncio.run(api.estimate_arrival(self.request(True))).body)
        dispatched = json.loads(asyncio.run(api.plan_route(self.request())).body)
        self.assertEqual({'code', 'msg', 'data', 'rejectedVehicles'}, set(dispatched))
        self.assertEqual([], dispatched['rejectedVehicles'])
        self.assertEqual(0, estimate['code'])
        self.assertEqual({'carId', 'onTheWay', 'stationId', 'estimatedArrivalTime', 'routes'}, set(estimate['data']))
        pickup = next(r for r in dispatched['data'] if r['stationId'] == 2)
        self.assertEqual(estimate['data']['estimatedArrivalTime'], pickup['time'])
        self.assertEqual(1.5, pickup['time'])  # includes the current stop's service
        self.assertEqual(11, dispatched['data'][0]['id'])

    def test_every_candidate_including_eleventh_is_evaluated(self):
        self.cars = [car(i, position=0 if i < 11 else 2) for i in range(1, 12)]
        self.states = {i: state() for i in range(1, 12)}
        result = planner.dispatch_cruise_order(self.request(True), 9, estimate=True)
        self.assertEqual(11, result['carId'])

    def test_one_failed_snapshot_does_not_hide_healthy_vehicle(self):
        self.cars.append(car(2, position=2))
        with patch.object(planner, 'get_station_call_vehicle_state', side_effect=[RuntimeError('offline'), state()]):
            result = planner.dispatch_cruise_order(self.request(True), 9, estimate=True)
        self.assertEqual(2, result['carId'])

    def test_tie_uses_current_target_station_not_vehicle_position(self):
        self.cars = [car(1, position=0), car(2, position=3)]
        self.states = {1: state([order(dropoff=2, onboard=True)], [stop(2, 1)]),
                       2: state([order(dropoff=4, onboard=True)], [stop(4, 1)])}
        # Isolate ranking from solver details: equal marginal completion, distinct task stations.
        def solved(tasks, rows, vehicle, now, metrics, **kw):
            return dict(objective=10 if kw.get('new_id') else 5,
                        completion=10 if kw.get('new_id') else 5,
                        steps=[dict(order_id='__preview__', type='pickup', arrival=2)], optimal=True)
        with patch.object(planner, 'solve_tasks', side_effect=solved):
            result = planner.dispatch_cruise_order(self.request(True), 9, estimate=True)
        self.assertEqual(1, result['carId'])

    def test_pending_call_survives_normal_dispatch_without_fake_passenger(self):
        pending = pole_order(car_id=1, carry_id=7, boarding_station_id=1)
        self.states[1] = state([pending], [stop(1, 1, '201')])
        request = self.request()
        request.order_id = 202
        result, _, _ = planner.dispatch_cruise_order(request, 9)
        call = next(r for r in result if r['stationId'] == 1)
        self.assertEqual('station_call', call['type'])
        self.assertEqual('201', call['relateOrder'])
        self.assertEqual(1, sum('201' in r['relateOrder'].split(',') for r in result))

    def test_waiting_station_direct_boarding_contract_is_retained(self):
        self.cars = [car(position=2)]
        self.states[1] = state([], [stop(2, 1, '', current=True)])
        self.states[1]['active_wait'] = dict(station_id=2)
        result = json.loads(asyncio.run(api.plan_route(self.request())).body)
        self.assertEqual(0, result['code'])
        self.assertTrue(result['directBoarding'])
        self.assertEqual(3, result['orderStatus'])
        self.assertEqual(2, result['waitStationId'])
        self.assertEqual('201', result['data'][0]['relateOrder'])

    def test_bad_map_data_returns_business_failure(self):
        with patch.object(planner, 'RoadMetrics') as factory:
            factory.return_value.side_effect = RouteUnavailable('道路时间不可用')
            result = json.loads(asyncio.run(api.plan_route(self.request())).body)
        self.assertEqual(1, result['code'])


class CruiseScheduleTests(unittest.TestCase):
    def setUp(self):
        self.patchers = [patch.object(schedule, 'RoadMetrics', Metrics),
                         patch.object(api, 'get_vehicle_capacity_info', return_value=dict(capacity=4, hard_capacity=4))]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)

    def item(self, sid, seq, related, current=False):
        return api.ScheduleLineItem(id=seq + 10, carId='1', carryId=7, stationId=sid,
                                    location=location(sid), sort=seq, relateOrder=related,
                                    stationStatus=int(current), status=0, isNext=0)

    def actions(self, items, rows, **kw):
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value.fetchall.return_value = rows
        with patch.object(api, 'get_mysql_connection', return_value=conn):
            result = api.get_schedule_order_actions(items, **kw)
        self.assertIsInstance(result, schedule.ScheduleActions)
        return result

    def test_driver_next_station_and_current_visit_remain_frozen(self):
        items = [self.item(1, 1, '100', True), self.item(2, 2, '101'), self.item(4, 3, '102')]
        rows = [order(100, dropoff=1, count=1, onboard=True), order(101, pickup=-2, dropoff=2, count=1, onboard=True),
                order(102, dropoff=4, count=1, onboard=True)]
        actions = self.actions(items, rows)
        result, errors, _ = api.sequence_schedule_stations(items, actions, point(1), forced_first=items[2])
        self.assertEqual([], errors)
        self.assertEqual([1, 4, 2], [s.stationId for s in result])
        self.assertEqual(11, result[0].id)
        self.assertEqual(1, result[0].stationStatus)

    def test_cancellation_drops_only_cancelled_relations_and_keeps_order(self):
        items = [self.item(4, 2, '100,101'), self.item(2, 3, '102')]
        rows = [order(100, dropoff=4, count=1, onboard=True), order(101, dropoff=4, count=1, onboard=True),
                order(102, pickup=-2, dropoff=2, count=1, onboard=True)]
        actions = self.actions(items, rows, forced_inactive_order_ids={'100'})
        result, errors, _ = api.sequence_schedule_stations(items, actions, point(0), preserve_existing_order=True)
        self.assertEqual([], errors)
        self.assertEqual([4, 2], [s.stationId for s in result])
        self.assertEqual(['101', '102'], [s.relateOrder for s in result])

    def test_scan_dropoff_releases_space_before_reserved_pickup(self):
        items = [self.item(1, 1, '101'), self.item(4, 2, '101'), self.item(2, 3, '201')]
        rows = [order(101, pickup=1, dropoff=4, count=4),
                order(201, pickup=0, dropoff=2, count=4, onboard=True)]
        actions = self.actions(items, rows)
        result, errors, _ = api.sequence_schedule_stations(items, actions, point(0))
        self.assertEqual([], errors)
        self.assertEqual([2, 1, 4], [s.stationId for s in result])
        self.assertEqual(1, sum('201' in (s.relateOrder or '').split(',') for s in result))

    def test_accepted_call_relaxes_time_but_not_capacity(self):
        row = order(201, pickup=0, dropoff=2, count=1, onboard=True)
        row.update(order_channel=3, boarding_time=datetime.now(planner.LOCAL) - timedelta(minutes=15))
        items = [self.item(2, 1, '201')]
        actions = self.actions(items, [row])
        result, errors, _ = api.sequence_schedule_stations(items, actions, point(0))
        self.assertEqual([], errors)
        self.assertEqual(2, result[0].stationId)
        row['passengers_number'] = 5
        actions = self.actions(items, [row])
        result, _, _ = api.sequence_schedule_stations(items, actions, point(0))
        self.assertIsNone(result)
        self.assertIn('容量', actions.error)

    def test_missing_time_baseline_fails_instead_of_resetting_clock(self):
        row = order(100, dropoff=2, onboard=True)
        row.update(boarding_time=None, order_time=None)
        items = [self.item(2, 1, '100')]
        actions = self.actions(items, [row])
        result, _, _ = api.sequence_schedule_stations(items, actions, point(0))
        self.assertIsNone(result)
        self.assertIn('时间基准', actions.error)


class ReferenceAndCacheTests(unittest.TestCase):
    def test_road_matrix_cache_is_shared_between_baseline_and_augmented_routes(self):
        metrics = planner.RoadMetrics()
        def matrix_rows(origins, destinations):
            return {(i, j): dict(duration=120 if origin == point(0) else 180,
                                 distance=1000 if origin == point(0) else 1100)
                    for i, origin in enumerate(origins)
                    for j, _ in enumerate(destinations)}
        with patch.object(planner, 'amap_distance_matrix', side_effect=matrix_rows) as matrix:
            metrics.prepare([point(0), point(1)])
            first_calls = matrix.call_count
            self.assertEqual(2, first_calls)  # one missing-origin group per destination
            metrics.prepare([point(0), point(1)])
            self.assertEqual(first_calls, matrix.call_count)
        self.assertEqual(2, metrics(point(0), point(1))['minutes'])
        self.assertEqual(3, metrics(point(1), point(0))['minutes'])


if __name__ == '__main__':
    unittest.main()
