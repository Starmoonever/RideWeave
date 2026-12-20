"""首次站杆选车的最坏旧乘客延误评分、假定服务时间及司机确认后的真实重排。"""
import asyncio
from copy import deepcopy
import unittest
from datetime import datetime, timedelta, timezone
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from test_station_call_dispatch import api, dispatch, car, order, stop, state, station, travel, http_post
from test_station_call_orders import pole_order
import station_call_selection as selection
from cruise_planner import CallPlan


def plan(car_id, increment, distance, eta):
    result = CallPlan(car_id=car_id, estimated_arrival_duration=eta)
    result.increment, result.tie_distance = increment, distance
    return result


def metrics(start, end):
    minutes = travel(start, end)
    return dict(minutes=minutes, meters=minutes * 1000)


class SelectionScoringTests(unittest.TestCase):
    def evaluate(self, snapshot=None, target=None, vehicle=None, estimate=10):
        return selection.evaluate_reordered_station_call(vehicle or car(), snapshot or state(),
                                                         target or station(), 201, estimate, metrics)

    def test_reasonable_call_detour_is_allowed_before_unloading_old_passenger(self):
        result = self.evaluate(state([order(dropoff=3, onboard=True)], [stop(3, 1)]))
        # The 1.5 minute confirmation/stop delay is within scoring and admission
        # limits. Passenger waiting also counts, so a needless return trip loses.
        self.assertEqual(2, result['estimated_arrival_duration'])
        self.assertEqual(3, result['estimated_order_completion_duration'])
        self.assertEqual(1.5, result['max_existing_passenger_delay_minutes'])
        delay = result['existing_passenger_delays'][0]
        self.assertEqual(3, delay['original_dropoff_minutes'])
        self.assertEqual(4.5, delay['reordered_dropoff_minutes'])
        self.assertEqual(4.5, delay['scoring_dropoff_minutes'])
        self.assertEqual([2, 3], [row['station_id'] for row in result['schedule_line_list']])
        self.assertEqual([2, 4.5], [row['estimated_arrival_duration'] for row in result['schedule_line_list']])

    def test_old_passenger_near_admission_limit_is_unloaded_before_call(self):
        row = order(dropoff=3, onboard=True)
        # Direct=4; baseline total ride=9.5. Serving the call first would make
        # total ride=11, violating the unchanged 2.5x admission threshold of 10.
        row['boarding_time'] = datetime.now(timezone.utc) - timedelta(minutes=6.5)
        result = self.evaluate(state([row], [stop(3, 1)]))
        self.assertEqual([3, 2], [r['station_id'] for r in result['schedule_line_list']])
        self.assertEqual(4.5, result['estimated_arrival_duration'])
        self.assertEqual(0, result['max_existing_passenger_delay_minutes'])

    def test_old_passenger_dropped_at_call_station_is_not_delayed_by_estimate(self):
        result = self.evaluate(state([order(dropoff=2, onboard=True)], [stop(2, 1)]))
        self.assertEqual(0, result['max_existing_passenger_delay_minutes'])
        self.assertEqual(1, len(result['schedule_line_list']))
        self.assertEqual('100,201', result['schedule_line_list'][0]['relate_order'])

    def test_old_passenger_dropped_before_call_is_not_delayed(self):
        result = self.evaluate(state([order(dropoff=1, onboard=True)], [stop(1, 1)]))
        self.assertEqual(0, result['max_existing_passenger_delay_minutes'])
        self.assertEqual(2.5, result['estimated_arrival_duration'])
        self.assertEqual(3.5, result['estimated_order_completion_duration'])

    def test_empty_bus_has_zero_old_passenger_delay(self):
        result = self.evaluate()
        self.assertEqual([], result['existing_passenger_delays'])
        self.assertEqual(0, result['max_existing_passenger_delay_minutes'])
        self.assertEqual(1, len(result['schedule_line_list']))

    def test_legacy_estimate_does_not_change_route_or_score(self):
        snapshot = state([order(dropoff=3, onboard=True)], [stop(3, 1)])
        zero = self.evaluate(snapshot, estimate=0)
        twenty = self.evaluate(snapshot, estimate=20)
        self.assertEqual(zero['schedule_line_list'], twenty['schedule_line_list'])
        # Each request samples a new clock; subtracting passenger-time costs can
        # differ by machine precision even when the marginal route is identical.
        self.assertAlmostEqual(zero.increment, twenty.increment, places=9)
        self.assertEqual(20, twenty['estimated_service_minutes'])

    def test_old_stop_order_is_optimized_not_preserved_as_insertion(self):
        snapshot = state([order(100, dropoff=4, onboard=True), order(101, dropoff=2, count=1, onboard=True)],
                         [stop(4, 1, '100'), stop(2, 2, '101')])
        original = deepcopy(snapshot)
        result = self.evaluate(snapshot, target=station(1))
        self.assertEqual([1, 2, 4], [row['station_id'] for row in result['schedule_line_list']])
        self.assertEqual({11, 12}, {row['id'] for row in result['schedule_line_list'] if row['id'] is not None})
        self.assertEqual(original, snapshot)
        # Baseline is the actual 4 -> 2 route, not an optimized 2 -> 4 route.
        self.assertEqual(2, result['max_existing_passenger_delay_minutes'])
        delays = {r['id']: r for r in result['existing_passenger_delays']}
        self.assertEqual(4, delays[100]['original_dropoff_minutes'])
        self.assertEqual(6.5, delays[101]['original_dropoff_minutes'])

    def test_completion_increment_takes_priority_over_eta(self):
        a, b = plan(1, 2, 9000, 15), plan(2, 4, 1, 6)
        self.assertEqual(1, selection.choose_weighted_vehicle([a, b])['car_id'])
        self.assertEqual(2, a['weighted_cost'])
        self.assertEqual(0, a['delay_weight'])
        self.assertIsNone(a['estimated_total_wait_minutes'])

    def test_tied_increment_prefers_task_station_distance_then_id(self):
        a, b = plan(1, 2, 9000, 1), plan(2, 2, 1000, 9)
        self.assertEqual(2, selection.choose_weighted_vehicle([a, b])['car_id'])
        c = plan(3, 2, 1000, 0)
        self.assertEqual(2, selection.choose_weighted_vehicle([c, b])['car_id'])

    def test_elapsed_wait_is_shared_and_does_not_change_ranking(self):
        a, b = plan(1, 4, 1, 15), plan(2, 2, 9000, 6)
        self.assertEqual(2, selection.choose_weighted_vehicle([a, b], 5)['car_id'])
        self.assertEqual(11, b['estimated_total_wait_minutes'])
        self.assertEqual(2, b['weighted_cost'])
        self.assertEqual('order_time', b['waiting_time_basis'])

    def test_legacy_weights_do_not_override_completion_priority(self):
        a, b = plan(1, 4, 1, 1), plan(2, 2, 9000, 10)
        with patch.object(selection.config, 'STATION_CALL_DELAY_WEIGHT', 1), \
             patch.object(selection.config, 'STATION_CALL_WAIT_WEIGHT', 0):
            self.assertEqual(2, selection.choose_weighted_vehicle([a, b])['car_id'])

    def test_order_time_uses_china_timezone_and_missing_time_is_explicit(self):
        now = datetime(2026, 10, 14, 2, 5, tzinfo=timezone.utc)
        for created in (datetime(2026, 10, 14, 10), '2026-10-14 10:00:00', '2026-10-14T02:00:00+00:00'):
            self.assertEqual(5, selection.request_wait_minutes({'order_time': created}, now))
        for created in (None, '', 'bad'):
            self.assertIsNone(selection.request_wait_minutes({'order_time': created}, now))
        self.assertEqual(0, selection.request_wait_minutes({'order_time': now + timedelta(minutes=1)}, now))

    def test_locked_rejected_and_full_bus_unloads_before_call(self):
        locked = car()
        locked['roster']['locked'] = True
        with self.assertRaises(ValueError):
            self.evaluate(vehicle=locked)
        result = self.evaluate(state([order(dropoff=3, count=4, onboard=True)], [stop(3, 1)]),
                               vehicle=dict(car(), maximum_num=4))
        self.assertEqual([3, 2], [r['station_id'] for r in result['schedule_line_list']])
        self.assertEqual(4, result['available_seats_at_arrival'])

    def test_known_orders_must_remain_capacity_feasible_after_reordering(self):
        snapshot = state([order(100, dropoff=4, count=3, onboard=True),
                          order(101, pickup=1, dropoff=5, count=2)],
                         [stop(4, 1, '100'), stop(1, 2, '101'), stop(5, 3, '101')])
        result = self.evaluate(snapshot, vehicle=dict(car(), maximum_num=4))
        ids = [r['station_id'] for r in result['schedule_line_list']]
        self.assertLess(ids.index(4), ids.index(1))

    def test_pickup_still_precedes_dropoff_and_old_unknown_station_call_is_kept(self):
        snapshot = state([order(100, pickup=3, dropoff=1, count=1),
                          pole_order(id=202, boarding_station_id=4, car_id=1, carry_id=7)],
                         [stop(3, 1, '100'), stop(1, 2, '100'), stop(4, 3, '202')])
        result = self.evaluate(snapshot)
        rows = result['schedule_line_list']
        stations = [row['station_id'] for row in rows]
        self.assertLess(stations.index(3), stations.index(1))
        self.assertTrue(any('202' in str(row['relate_order']) for row in rows))
        self.assertEqual([202], result['unscored_station_call_order_ids'])

    def test_current_station_stays_first_and_historical_sort_is_preserved(self):
        result = self.evaluate(state([order(dropoff=4, onboard=True)], [stop(4, 7, current=True)]), vehicle=car(position=4))
        self.assertEqual([4, 2], [row['station_id'] for row in result['schedule_line_list']])
        self.assertEqual([7, 8], [row['sort'] for row in result['schedule_line_list']])
        self.assertEqual([0, 1], [row['is_next'] for row in result['schedule_line_list']])

    def test_missing_map_distance_cannot_fall_back_to_straight_line(self):
        for result in ({'paths': [{'duration': '60'}]}, {'paths': [{'duration': '60', 'distance': 'nan'}]}):
            with patch.object(selection, 'amap_driving_route', return_value=result):
                with self.assertRaises(dispatch.RouteTimeUnavailable):
                    selection.make_metrics_reader()([117, 39], [117.1, 39])

    def test_shared_task_split_into_two_visits_survives_database_roundtrip(self):
        snapshot = state([order(100, pickup=1, dropoff=5, count=2),
                          order(101, pickup=3, dropoff=1, count=2)],
                         [stop(3, 1, '101'), stop(1, 2, '100,101'), stop(5, 3, '100')])
        result = self.evaluate(snapshot, target=station(4), vehicle=car(capacity=5))
        rows = deepcopy(result['schedule_line_list'])
        self.assertEqual({11, 12, 13}, {r['id'] for r in rows if r['id'] is not None})
        for index, row in enumerate(rows):
            if row['id'] is None:
                row['id'] = 1000 + index
            row['location'] = station(row['station_id'])['location']
            row['station_enabled_status'] = 0
        saved = state(snapshot['orders'] + [pole_order(car_id=1, carry_id=7, boarding_station_id=4)], rows)
        stops, _, _ = dispatch.build_existing_stops(car(capacity=5), saved)
        self.assertEqual(1, sum('201' in stop['pickup'] for stop in stops))
        self.assertEqual(2, sum(len(stop['dropoff']) for stop in stops))


class SelectionServiceTests(unittest.TestCase):
    def setUp(self):
        self.patchers = [patch.object(dispatch, 'get_station_call_order', return_value=pole_order()),
                         patch.object(dispatch, 'get_station_call_station', return_value=station()),
                         patch.object(selection, 'get_near_buses', return_value=[car(1, position=1), car(2)]),
                         patch.object(selection, 'get_station_call_vehicle_state', side_effect=[
                             state([order(dropoff=4, onboard=True)], [stop(4, 1)]),
                             state([order(dropoff=1, onboard=True)], [stop(1, 1)])]),
                         patch('cruise_planner.RoadMetrics', return_value=metrics)]
        self.read, self.station, self.near, self.snapshot, self.reader = [p.start() for p in self.patchers]
        for p in self.patchers:
            self.addCleanup(p.stop)

    def test_all_candidates_are_compared_by_completion_increment(self):
        result = selection.select_station_call_vehicle(201)
        self.assertEqual(2, len(result['candidate_scores']))
        self.assertTrue(result['requires_driver_confirmation'])
        self.assertIsNone(result['passengers_number'])
        self.assertIsNone(result['get_off_station_id'])
        scores = result['candidate_scores']
        winner = next(r for r in scores if r['car_id'] == result['car_id'])
        self.assertEqual(min(r['weighted_cost'] for r in scores), winner['weighted_cost'])

    def test_one_snapshot_failure_does_not_hide_healthy_candidates(self):
        self.snapshot.side_effect = [RuntimeError('private details'), state()]
        result = selection.select_station_call_vehicle(201)
        self.assertEqual(2, result['car_id'])
        self.assertEqual('车辆任务数据不可用', result['rejected_vehicles'][0]['reason'])

    def test_no_candidate_reports_internal_reasons(self):
        locked = car()
        locked['roster']['locked'] = True
        self.near.return_value = [locked]
        with self.assertRaises(dispatch.StationCallNoEligibleVehicle) as caught:
            selection.select_station_call_vehicle(201)
        self.assertIn('锁定', caught.exception.diagnostics[0]['reason'])

    def test_unmatched_order_waits_and_can_be_matched_on_the_next_call(self):
        def no_vehicle(*args, rejected_vehicles, **kwargs):
            rejected_vehicles.append({'carId': 2, 'reasonCode': 'LOCATION_MISSING'})
            return []

        body = {'id': 201}
        path = '/station-call/select-vehicle'
        self.near.side_effect = no_vehicle
        status, waiting = asyncio.run(http_post(body, path))
        self.assertEqual(200, status)
        self.assertEqual({'code': 0, 'msg': '暂无符合条件的车辆，等待下次匹配', 'data': []}, waiting)
        self.snapshot.assert_not_called()
        self.assertIsNone(self.read.return_value['car_id'])

        self.near.side_effect = None
        self.near.return_value = [car(1)]
        self.snapshot.side_effect = None
        self.snapshot.return_value = state(carry_id=None)
        status, matched = asyncio.run(http_post(body, path))
        self.assertEqual(200, status)
        self.assertEqual(0, matched['code'])
        self.assertEqual(1, matched['data'][0]['carId'])
        self.assertEqual('201', matched['data'][0]['relateOrder'])

    def test_invalid_order_and_vehicle_query_failure_remain_errors(self):
        body, path = {'id': 201}, '/station-call/select-vehicle'
        valid_order = self.read.return_value
        self.read.return_value = None
        status, result = asyncio.run(http_post(body, path))
        self.assertEqual((200, 1), (status, result['code']))
        self.assertIn('不存在', result['msg'])

        self.read.return_value = valid_order
        self.near.side_effect = RuntimeError('offline')
        status, result = asyncio.run(http_post(body, path))
        self.assertEqual((200, 1), (status, result['code']))
        self.assertIn('暂不可用', result['msg'])

    def test_existing_assignment_is_returned_without_new_selection(self):
        self.read.return_value = pole_order(car_id=1, carry_id=7)
        with patch.object(dispatch, 'get_station_call_vehicle_state', return_value=state(
            [self.read.return_value], [stop(2, 1, '201')])):
            self.assertTrue(selection.select_station_call_vehicle(201)['already_assigned'])
        self.near.assert_not_called()

    def test_fixed_route_is_not_silently_reordered(self):
        self.read.return_value = pole_order(order_type='2')
        with self.assertRaisesRegex(dispatch.StationCallUnavailable, '固定线路'):
            selection.select_station_call_vehicle(201)
        self.near.assert_not_called()


class SelectionApiTests(unittest.TestCase):
    def test_id_request_returns_camel_case_schedule(self):
        row = dict(id=11, car_id=1, carry_id=7, station_id=2, relate_order='201',
                   sort=1, station_status=0, is_next=1, status=0, leave_time=None,
                   estimated_arrival_duration=2)
        for body in ({'id': 201}, {'id': '201'}):
            with patch.object(api, 'select_station_call_vehicle',
                    return_value={'schedule_line_list': [row], 'rejected_vehicles': []}) as service:
                code, result = asyncio.run(http_post(body, '/station-call/select-vehicle'))
                self.assertEqual(200, code)
                self.assertEqual(0, result['code'])
                self.assertEqual(1, result['data'][0]['carId'])
                self.assertEqual(2, result['data'][0]['stationId'])
                self.assertEqual(2, result['data'][0]['time'])
                self.assertEqual([], result['rejectedVehicles'])
                service.assert_called_once_with(201)

    def test_invalid_estimate_rejected_before_data_sources(self):
        for value in (-1, True, 'nan', 'inf', None, 7.5):
            with patch.object(api, 'select_station_call_vehicle') as service:
                code, _ = asyncio.run(http_post({'id': 201, 'estimated_service_minutes': value},
                                               '/station-call/select-vehicle'))
                self.assertEqual(422, code)
                service.assert_not_called()


class GreedyCompletionTests(unittest.TestCase):
    def test_real_destination_reorders_old_tasks_and_has_no_ten_minute_placeholder(self):
        current_order = pole_order(car_id=1, carry_id=7, passengers_number=1, get_off_station_id=3)
        snapshot = state([current_order, order(100, dropoff=5, count=1, onboard=True),
                          order(101, dropoff=4, count=1, onboard=True)],
                         [stop(2, 1, '201', current=True), stop(5, 2, '100'), stop(4, 3, '101')])
        result = selection.complete_cruise_station_route(car(position=2), snapshot, current_order, station(3), travel)
        self.assertEqual([2, 3, 4, 5], [row['station_id'] for row in result['schedule_line_list']])
        self.assertEqual([0, 1.5, 3, 4.5], [row['estimated_arrival_duration'] for row in result['schedule_line_list']])
        self.assertEqual({11, 12, 13}, {row['id'] for row in result['schedule_line_list'] if row['id'] is not None})
        self.assertFalse(result['needs_completion'])


if __name__ == '__main__':
    unittest.main()
