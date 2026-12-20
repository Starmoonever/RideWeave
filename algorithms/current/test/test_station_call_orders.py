"""站杆订单新字段与两阶段任务流程；所有外部数据源均使用替身。"""
import asyncio
import json
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock
from pydantic import ValidationError

from test_station_call_dispatch import api, db, dispatch, car, order, stop, state, station, travel, http_post, completion_body
from test_express_dispatch import candidate, express
import optimizer


def pole_order(**updates):
    row = dict(id=201, order_type='1', order_channel='3', boarding_station_id=2,
               get_off_station_id=None, passengers_number=None, departure='117.02,39.0',
               destination='', fence_id=9, car_id=None, carry_id=None, dispatch_id=None,
               order_status=0, status=0, car_arrival_time=None, boarding_time=datetime.now(timezone.utc),
               order_time=datetime.now(timezone.utc))
    row.update(updates)
    return row


class StationOrderContractTests(unittest.TestCase):
    def test_completion_body_is_validated_and_schedule_is_camel_case(self):
        body = completion_body(id='201', order_type='1', order_channel='3')
        with patch.object(api, 'complete_station_call_order',
                return_value={'schedule_line_list': [{'station_id': 3}]}) as service:
            code, result = asyncio.run(http_post(body))
        self.assertEqual(200, code)
        self.assertEqual({'code': 0, 'msg': '操作成功', 'data': [{'stationId': 3}]}, result)
        service.assert_called_once_with(api.StationCallInput.model_validate(body).model_dump())

    def test_no_id_wrong_channel_legacy_type_and_mixed_mode_fail(self):
        for body in ({'boarding_station_id': 2}, {'id': 201, 'order_channel': 1},
                     {'id': 201, 'order_type': 3}, {'id': 201, 'stationId': 2},
                     {'id': True}, {'id': 2.5}, {'id': 201, 'passengers_number': 0}):
            with self.subTest(body=body), patch.object(api, 'complete_station_call_order') as service:
                self.assertEqual(422, asyncio.run(http_post(body))[0])
                service.assert_not_called()

    def test_complete_endpoint_passes_body_not_just_order_id(self):
        body = api.StationCallInput.model_validate(completion_body())
        with patch.object(api, 'complete_station_call_order',
                return_value={'schedule_line_list': []}) as service:
            result = api.station_call_complete_info(body)
        self.assertEqual(0, json.loads(result.body)['code'])
        service.assert_called_once_with(body.model_dump())


class StationOrderDispatchTests(unittest.TestCase):
    def setUp(self):
        self.plan = dispatch.evaluate_station_call_vehicle(car(), state(), station(), travel)[0]
        self.patchers = [patch.object(dispatch, 'get_station_call_order', return_value=pole_order()),
                         patch.object(dispatch, 'get_station_call_station', return_value=station()),
                         patch.object(dispatch, 'recommend_station_call', return_value=self.plan)]
        self.read, self.station, self.recommend = [p.start() for p in self.patchers]
        for p in self.patchers:
            self.addCleanup(p.stop)

    def test_real_order_id_is_linked_and_nulls_remain_unknown(self):
        result = dispatch.dispatch_station_call_order(201, {'id': 201})
        self.assertEqual(201, result['id'])
        self.assertIsNone(result['passengers_number'])
        self.assertIsNone(result['get_off_station_id'])
        rows = result['schedule_line_list']
        self.assertEqual(1, len(rows))
        self.assertEqual('201', rows[0]['relate_order'])
        self.assertEqual(2, rows[0]['station_id'])
        self.assertEqual(2, rows[0]['estimated_arrival_duration'])
        self.assertEqual(1, rows[0]['is_next'])

    def test_stale_body_wrong_channel_finished_and_uncommitted_fail(self):
        for row, supplied in [(None, {}), (pole_order(order_channel='1'), {}),
                              (pole_order(order_status=3), {}), (pole_order(order_status=102), {}),
                              (pole_order(), {'boarding_station_id': 3}),
                              (pole_order(passengers_number=0), {})]:
            self.read.return_value = row
            with self.subTest(row=row), self.assertRaises(dispatch.StationCallUnavailable):
                dispatch.dispatch_station_call_order(201, supplied)
        self.recommend.assert_not_called()

    def test_retry_returns_existing_assignment_without_insertion(self):
        self.read.return_value = pole_order(car_id=1, carry_id=7)
        with patch.object(dispatch, 'get_station_call_vehicle_state', return_value=state(
            [self.read.return_value], [stop(2, 1, '201')]
        )):
            result = dispatch.dispatch_station_call_order(201)
        self.assertTrue(result['already_assigned'])
        self.assertEqual([], result['schedule_line_list'])
        self.recommend.assert_not_called()

    def test_assigned_order_missing_task_is_not_redispatched(self):
        self.read.return_value = pole_order(car_id=1, carry_id=7)
        with patch.object(dispatch, 'get_station_call_vehicle_state', return_value=state()), \
                self.assertRaises(dispatch.StationCallUnavailable):
            dispatch.dispatch_station_call_order(201)
        self.recommend.assert_not_called()

    def test_shared_stop_preserves_ids_and_links_order_once(self):
        snapshot = state([order()], [stop(1, 1), stop(3, 2)])
        plan = next(p for p in dispatch.evaluate_station_call_vehicle(car(), snapshot, station(1), travel)
                    if p['callSequence'] == 1)
        rows = dispatch.station_call_schedule_rows(plan, 201)
        self.assertEqual([11, 12], [r['id'] for r in rows])
        self.assertEqual(['100,201', '100'], [r['relate_order'] for r in rows])

    def test_empty_pending_route_continues_after_historical_stops(self):
        snapshot = dict(state(), next_sort=8)
        plan = dispatch.evaluate_station_call_vehicle(car(), snapshot, station(), travel)[0]
        rows = dispatch.station_call_schedule_rows(plan, 201)
        self.assertEqual(8, rows[0]['sort'])

    def test_fixed_type_never_uses_cruise_recommendation(self):
        self.read.return_value = pole_order(order_type='2')
        with patch.object(dispatch, 'get_express_dispatch_candidates', return_value=[candidate()]), \
                patch.object(express, 'calc_tau', return_value=1):
            result = dispatch.dispatch_station_call_order(201)
        self.assertEqual(2, result['order_type'])
        self.assertEqual([1, 2, 3, 4], [r['station_id'] for r in result['schedule_line_list']])
        self.assertEqual(['201'], [r['relate_order'] for r in result['schedule_line_list'] if r['relate_order']])
        self.recommend.assert_not_called()

    def test_fixed_call_rejects_locked_passed_full_and_terminal(self):
        for change in ('locked', 'passed', 'full', 'terminal'):
            row = candidate()
            pickup = 2
            if change == 'locked': row['roster']['locked'] = True
            if change == 'passed': row['schedule'][1]['leave_time'] = '2026-10-13 10:00:00'
            if change == 'full': row['reserved_count'] = 6
            if change == 'terminal': pickup = 4
            with self.subTest(change=change), patch.object(express, 'calc_tau', return_value=1):
                self.assertIsNone(express.evaluate_express_candidate(row, pickup, None, None, station_call_only=True))


class PendingStationRouteTests(unittest.TestCase):
    def test_arrived_pending_call_is_merged_without_duplicate_visit(self):
        current = [dict(id=11, stationId=2, stationStatus=1, relateOrder='201', status=0, leave_time=None)]
        pending = [dict(stationId=2, stationStatus=0, relateOrder='201', status=0,
                        type='station_call', leave_time=None)]
        self.assertEqual([], api.absorb_current_station_pickups(current, pending))
        self.assertEqual('201', current[0]['relateOrder'])

    def test_pending_call_requires_only_pickup_and_does_not_invent_occupancy(self):
        for count, destination in ((None, None), (2, None), (None, 3)):
            row = pole_order(car_id=1, carry_id=7, passengers_number=count, get_off_station_id=destination)
            stops, load, capacity = dispatch.build_existing_stops(car(), state([row], [stop(2, 1, '201')]))
            self.assertEqual(0, load)
            self.assertEqual(0, stops[0]['load_after'])
            self.assertEqual(set(), stops[0]['dropoff'])
        with self.assertRaises(ValueError):
            dispatch.build_existing_stops(car(), state([pole_order(car_id=1, carry_id=7)], []))

    def test_boarded_without_details_is_rejected(self):
        with self.assertRaises(ValueError):
            dispatch.build_existing_stops(car(), state([pole_order(car_id=1, carry_id=7, order_status=3)],
                                                       [stop(2, 1, '201')]))

    def test_normal_order_reordering_preserves_required_call(self):
        vehicle = dict(id=1, pos=[117, 39], capacity=2, reserved_passenger_count=0,
                       onboard=[dict(order_id=201, is_onboard=False, is_pickup=True, is_station_call=True,
                                     passenger_count=None, d=[117.02, 39], dropoff_station_id=2)])
        new = dict(id=300, passenger_count=2, o=[117.01, 39], d=[117.03, 39])
        events = optimizer.build_vehicle_events({300: new}, vehicle, [(300, 0, 0)])
        steps = optimizer.order_route_events(events, vehicle['pos'], use_distance_matrix=False)
        self.assertEqual(1, sum(step['type'] == 'station_call' for step in steps))
        self.assertEqual(2, optimizer.check_route_capacity(vehicle, steps, [new]))
        with self.assertRaises(ValueError):
            optimizer.check_route_capacity(vehicle, [s for s in steps if s['type'] != 'station_call'], [new])

    def test_driver_reorder_accepts_missing_dropoff_only_for_station_channel(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        row = pole_order(car_id=1, carry_id=7)
        cursor.fetchall.return_value = [row]
        task = api.ScheduleLineItem(id=11, stationId=2, relateOrder='201', stationStatus=0, sort=1)
        with patch.object(api, 'get_mysql_connection', return_value=conn):
            actions = api.get_schedule_order_actions([task])
        self.assertEqual({'201'}, actions[id(task)]['pickup'])
        self.assertEqual(set(), actions[id(task)]['dropoff'])
        cursor.fetchall.return_value = [dict(row, order_channel='1')]
        with patch.object(api, 'get_mysql_connection', return_value=conn):
            self.assertIsNone(api.get_schedule_order_actions([task]))


class StationCompletionTests(unittest.TestCase):
    def setUp(self):
        self.row = pole_order(car_id=1, carry_id=7, passengers_number=2, get_off_station_id=3)
        self.snapshot = state([self.row], [stop(2, 1, '201', current=True)])
        self.patchers = [patch.object(dispatch, 'get_station_call_order', side_effect=lambda _: self.row),
                         patch.object(dispatch, 'get_station_call_vehicle_state', side_effect=lambda _, **kw: deepcopy(self.snapshot)),
                         patch.object(dispatch, 'get_station_call_car', return_value=dict(car(position=2), maximum_num=4)),
                         patch.object(dispatch, 'get_station_call_station', side_effect=station),
                         patch.object(dispatch, 'make_travel_time_reader', return_value=travel)]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)

    def complete(self):
        fields = api.StationCallInput.model_fields
        values = {key: value for key, value in self.row.items() if key in fields}
        values['destination'] = station(self.row['get_off_station_id'])['location']
        return dispatch.complete_station_call_order(values)

    def test_completion_rejects_a_different_bound_carry(self):
        self.snapshot['carry_id'] = 8
        with self.assertRaisesRegex(dispatch.StationCallUnavailable, '运载已变化'):
            self.complete()

    def test_complete_retains_vehicle_and_adds_destination(self):
        result = self.complete()
        self.assertEqual(1, result['car_id'])
        self.assertFalse(result['needs_completion'])
        self.assertEqual([2, 3], [r['station_id'] for r in result['schedule_line_list']])
        self.assertEqual(['201', '201'], [r['relate_order'] for r in result['schedule_line_list']])

    def test_complete_after_boarding_no_fake_pickup(self):
        self.row['order_status'] = 3
        self.snapshot['schedule'] = []
        result = self.complete()
        self.assertEqual([3], [r['station_id'] for r in result['schedule_line_list']])

    def test_complete_too_many_passengers_rejected(self):
        self.row['passengers_number'] = 5
        with self.assertRaises(dispatch.StationCallUnavailable):
            self.complete()

    def test_complete_before_arrival_or_missing_details_rejected(self):
        self.snapshot['schedule'][0]['station_status'] = 0
        with self.assertRaises(dispatch.StationCallUnavailable):
            self.complete()
        self.row['passengers_number'] = None
        with self.assertRaises(ValidationError):
            self.complete()

    def test_complete_checks_future_load_not_only_current(self):
        self.snapshot['orders'].append(order(order_id=100, pickup=4, dropoff=5, count=3))
        self.snapshot['schedule'] += [stop(4, 2), stop(5, 3)]
        self.row['get_off_station_id'] = 6
        # 必须先送站杆乘客到站6，再接站4旧乘客；允许求解器绕路保护容量。
        result = self.complete()
        ids = [r['station_id'] for r in result['schedule_line_list']]
        self.assertLess(ids.index(6), ids.index(4))

    def test_completed_retry_does_not_duplicate_task(self):
        self.snapshot['schedule'].append(stop(3, 2, '201'))
        result = self.complete()
        self.assertTrue(result['already_completed'])
        self.assertEqual([], result['schedule_line_list'])

    def test_fixed_completion_checks_destination_and_stays_on_original_dispatch(self):
        self.row.update(order_type='2', dispatch_id=81, boarding_station_id=2, get_off_station_id=4)
        row = candidate()
        row['schedule'][0].update(station_status=1, is_next=0, leave_time='2026-10-13 10:00:00')
        row['schedule'][1].update(station_status=1, is_next=0, relate_order='201')
        row['schedule'][2]['is_next'] = 1
        with patch.object(dispatch, 'get_express_dispatch_candidates', return_value=[row]), \
                patch.object(express, 'calc_tau', return_value=1):
            result = self.complete()
            self.assertEqual(81, result['dispatch_id'])
            self.row['get_off_station_id'] = 1
            with self.assertRaises(dispatch.StationCallUnavailable):
                self.complete()


class OrderDatabaseTests(unittest.TestCase):
    def test_order_read_uses_real_columns_and_is_read_only(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = pole_order(order_time='2026-10-14 10:00:00')
        with patch.object(db, 'get_mysql_connection', return_value=conn):
            result = db.get_station_call_order(201)
            self.assertEqual(201, result['id'])
            self.assertEqual('2026-10-14 10:00:00', result['order_time'])
        sql, values = cursor.execute.call_args_list[0].args
        self.assertEqual((201,), values)
        self.assertIn('order_channel', sql)
        self.assertIn('passengers_number', sql)
        self.assertIn('order_time', sql)
        self.assertTrue(sql.lstrip().startswith('SELECT'))
        conn.commit.assert_not_called()
        conn.close.assert_called_once()

    def test_null_order_time_still_reads_order(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = pole_order(order_time=None)
        with patch.object(db, 'get_mysql_connection', return_value=conn):
            self.assertIsNone(db.get_station_call_order(201)['order_time'])
        self.assertEqual(1, cursor.execute.call_count)


if __name__ == '__main__':
    unittest.main()
