"""首次站杆选车的最坏旧乘客延误评分、假定服务时间及司机确认后的真实重排。"""
import asyncio
from copy import deepcopy
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from test_station_call_dispatch import api, dispatch, car, order, stop, state, station, travel, http_post
from test_station_call_orders import pole_order
from station_call_fixtures import selection_body
import station_call_selection as selection


def metrics(start, end):
    minutes = travel(start, end)
    return dict(minutes=minutes, meters=minutes * 1000)


class SelectionScoringTests(unittest.TestCase):
    def evaluate(self, snapshot=None, target=None, vehicle=None, estimate=10):
        return selection.evaluate_reordered_station_call(vehicle or car(), snapshot or state(),
                                                         target or station(), 201, estimate, metrics)

    def test_ten_minutes_delay_later_dropoff_but_never_enter_execution_timeline(self):
        snapshot = state([order(dropoff=3, onboard=True)], [stop(3, 1)])
        result = self.evaluate(snapshot)
        self.assertEqual(2, result['estimated_arrival_duration'])
        self.assertEqual(12, result['estimated_order_completion_duration'])
        self.assertEqual(10.5, result['max_existing_passenger_delay_minutes'])
        delay = result['existing_passenger_delays'][0]
        self.assertEqual(3, delay['original_dropoff_minutes'])
        self.assertEqual(3.5, delay['reordered_dropoff_minutes'])
        self.assertEqual(13.5, delay['scoring_dropoff_minutes'])
        rows = result['schedule_line_list']
        self.assertEqual([2, 3], [row['station_id'] for row in rows])
        self.assertEqual([2, 3.5], [row['estimated_arrival_duration'] for row in rows])
        self.assertTrue(all(row['leave_time'] is None for row in rows))

    def test_old_passenger_dropped_at_call_station_is_not_delayed_by_estimate(self):
        result = self.evaluate(state([order(dropoff=2, onboard=True)], [stop(2, 1)]))
        self.assertEqual(0, result['max_existing_passenger_delay_minutes'])
        self.assertEqual(1, len(result['schedule_line_list']))
        self.assertEqual('100,201', result['schedule_line_list'][0]['relate_order'])

    def test_old_passenger_dropped_before_call_is_not_delayed(self):
        result = self.evaluate(state([order(dropoff=1, onboard=True)], [stop(1, 1)]))
        self.assertEqual(0, result['max_existing_passenger_delay_minutes'])
        self.assertEqual(2.5, result['estimated_arrival_duration'])
        self.assertEqual(12.5, result['estimated_order_completion_duration'])

    def test_empty_bus_has_zero_old_passenger_delay(self):
        result = self.evaluate()
        self.assertEqual([], result['existing_passenger_delays'])
        self.assertEqual(0, result['max_existing_passenger_delay_minutes'])
        self.assertEqual(1, len(result['schedule_line_list']))

    def test_manual_estimate_changes_scoring_only(self):
        snapshot = state([order(dropoff=3, onboard=True)], [stop(3, 1)])
        zero = self.evaluate(snapshot, estimate=0)
        twenty = self.evaluate(snapshot, estimate=20)
        self.assertEqual(zero['schedule_line_list'], twenty['schedule_line_list'])
        self.assertEqual(20, twenty['max_existing_passenger_delay_minutes'] - zero['max_existing_passenger_delay_minutes'])

    def test_old_stop_order_is_greedily_recomputed_not_preserved_as_insertion(self):
        snapshot = state([order(100, dropoff=4, onboard=True), order(101, dropoff=2, count=1, onboard=True)],
                         [stop(4, 1, '100'), stop(2, 2, '101')])
        original = deepcopy(snapshot)
        result = self.evaluate(snapshot, target=station(1))
        self.assertEqual([1, 2, 4], [row['station_id'] for row in result['schedule_line_list']])
        self.assertEqual({11, 12}, {row['id'] for row in result['schedule_line_list'] if row['id'] is not None})
        self.assertEqual(original, snapshot)
        self.assertEqual(11, result['max_existing_passenger_delay_minutes'])

    def test_weighted_score_trades_small_old_delay_for_faster_pickup(self):
        a = dict(car_id=1, max_existing_passenger_delay_minutes=2, direct_distance_m=1, estimated_arrival_duration=15)
        b = dict(car_id=2, max_existing_passenger_delay_minutes=4, direct_distance_m=9000, estimated_arrival_duration=6)
        self.assertEqual(2, selection.choose_weighted_vehicle([a, b])['car_id'])
        self.assertAlmostEqual(7.2, a['weighted_cost'])
        self.assertAlmostEqual(4.8, b['weighted_cost'])
        self.assertIsNone(a['estimated_total_wait_minutes'])
        self.assertEqual('remaining_only', a['waiting_time_basis'])

    def test_tied_cost_prefers_earlier_routed_eta_then_stable_id(self):
        a = dict(car_id=1, max_existing_passenger_delay_minutes=2, estimated_arrival_duration=6)
        b = dict(car_id=2, max_existing_passenger_delay_minutes=4, estimated_arrival_duration=3)
        self.assertEqual(2, selection.choose_weighted_vehicle([a, b])['car_id'])
        c = dict(b, car_id=3)
        self.assertEqual(2, selection.choose_weighted_vehicle([c, b])['car_id'])

    def test_elapsed_wait_is_shared_and_does_not_change_ranking(self):
        a = dict(car_id=1, max_existing_passenger_delay_minutes=2, estimated_arrival_duration=15)
        b = dict(car_id=2, max_existing_passenger_delay_minutes=4, estimated_arrival_duration=6)
        self.assertEqual(2, selection.choose_weighted_vehicle([a, b], 5)['car_id'])
        self.assertEqual(11, b['estimated_total_wait_minutes'])
        self.assertAlmostEqual(6.8, b['weighted_cost'])
        self.assertEqual('order_time', b['waiting_time_basis'])

    def test_weights_are_configurable_and_invalid_values_rejected(self):
        a = dict(car_id=1, max_existing_passenger_delay_minutes=2, estimated_arrival_duration=15)
        b = dict(car_id=2, max_existing_passenger_delay_minutes=4, estimated_arrival_duration=6)
        with patch.object(selection.config, 'STATION_CALL_DELAY_WEIGHT', 1), \
             patch.object(selection.config, 'STATION_CALL_WAIT_WEIGHT', 0):
            self.assertEqual(1, selection.choose_weighted_vehicle([a, b])['car_id'])
        for bad in (-1, float('nan'), 2, True):
            with patch.object(selection.config, 'STATION_CALL_DELAY_WEIGHT', bad):
                with self.assertRaises(dispatch.StationCallUnavailable):
                    selection.choose_weighted_vehicle([a, b])

    def test_order_time_uses_china_timezone_and_missing_time_is_explicit(self):
        now = datetime(2026, 10, 14, 2, 5, tzinfo=timezone.utc)
        for created in (datetime(2026, 10, 14, 10), '2026-10-14 10:00:00', '2026-10-14T02:00:00+00:00'):
            self.assertEqual(5, selection.request_wait_minutes({'order_time': created}, now))
        for created in (None, '', 'bad'):
            self.assertIsNone(selection.request_wait_minutes({'order_time': created}, now))
        self.assertEqual(0, selection.request_wait_minutes({'order_time': now + timedelta(minutes=1)}, now))

    def test_lock_and_full_at_call_are_rejected(self):
        locked = car()
        locked['roster']['locked'] = True
        with self.assertRaises(ValueError):
            self.evaluate(vehicle=locked)
        with self.assertRaisesRegex(ValueError, '空位'):
            self.evaluate(state([order(dropoff=3, count=4, onboard=True)], [stop(3, 1)]))

    def test_known_orders_must_remain_capacity_feasible_after_reordering(self):
        snapshot = state([order(100, dropoff=4, count=3, onboard=True),
                          order(101, pickup=1, dropoff=5, count=2)],
                         [stop(4, 1, '100'), stop(1, 2, '101'), stop(5, 3, '101')])
        with self.assertRaisesRegex(ValueError, '超载'):
            self.evaluate(snapshot)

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
        self.assertEqual(2, sum(row['station_id'] == 1 for row in rows))
        for index, row in enumerate(rows):
            if row['id'] is None:
                row['id'] = 1000 + index
            row['location'] = station(row['station_id'])['location']
            row['station_enabled_status'] = 0
        saved = state(snapshot['orders'] + [pole_order(car_id=1, carry_id=7, boarding_station_id=4)], rows)
        stops, _, _ = dispatch.build_existing_stops(car(capacity=5), saved)
        self.assertEqual(1, sum('201' in stop['pickup'] for stop in stops))
        self.assertEqual(2, sum(len(stop['dropoff']) for stop in stops))


class SelectionApiTests(unittest.TestCase):
    def test_id_only_contract(self):
        for body in (selection_body(), {'id':'201'}):
            with patch.object(api, 'select_station_call_vehicle', return_value={
                'id':201, 'schedule_line_list':[dict(id=None,car_id=1,carry_id=None,
                station_id=2,relate_order='201',sort=1,station_status=0,is_next=1,
                status=0,leave_time=None,estimated_arrival_duration=0.5)],
                'candidate_scores':[{'weighted_cost':1}], 'estimated_service_minutes':10,
            }) as service:
                code, result = asyncio.run(http_post(body, '/station-call/select-vehicle'))
                self.assertEqual(200, code)
                self.assertEqual(0, result['code'])
                self.assertEqual([dict(id=None,carId=1,carryId=None,stationId=2,
                    relateOrder='201',sort=1,stationStatus=0,isNext=1,status=0,
                    leave_time=None,time=0.5)],result['data'])
                service.assert_called_once_with(201)

    def test_business_failure_preserves_rejection_reason(self):
        rejected=[{'car_id':1,'reason':'存在不属于当前运载的未完成任务'}]
        with patch.object(api,'select_station_call_vehicle',side_effect=
                          dispatch.StationCallUnavailable('没有合适车辆',rejected)):
            code,result=asyncio.run(http_post(selection_body(), '/station-call/select-vehicle'))
        self.assertEqual(200,code)
        self.assertEqual(1,result['code'])
        self.assertEqual({'rejected_vehicles':rejected},result['data'])

    def test_invalid_ids_and_extra_parameters_rejected(self):
        bodies = [{}, {'id':True}, {'id':1.5}, {'id':0}, {'id':None},
                  {'id':201,'estimated_service_minutes':10}, {'id':201,'candidates':[]},
                  {'id':201,'order_type':1}]
        for body in bodies:
            with patch.object(api, 'select_station_call_vehicle') as service:
                code, _ = asyncio.run(http_post(body, '/station-call/select-vehicle'))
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
