"""补全订单字段来自 Body，车辆及旧任务来自数据读取函数；使用替身，不连接真实服务。"""
import asyncio
from copy import deepcopy
import unittest
from unittest.mock import patch

from test_station_call_dispatch import api, db, dispatch, car, order, stop, state, station, travel, http_post
from test_station_call_orders import pole_order
from test_express_dispatch import candidate, express
from station_call_fixtures import completion_body


class StationCompletionTests(unittest.TestCase):
    def setUp(self):
        self.body = completion_body()
        self.row = pole_order(car_id=1, carry_id=7, dispatch_id=81, order_status=1)
        self.snapshot = state([self.row], [stop(2, 1, '201', current=True)])
        self.vehicle = car(position=2)
        self.vehicle.pop('standing_capacity')
        self.fixed = candidate()
        for row in self.fixed['schedule']:
            row['location'] = station(int(row['station_id']))['location']
        self.fixed['schedule'][0].update(station_status=1, is_next=0, leave_time='2026-10-15 10:00:00')
        self.fixed['schedule'][1].update(station_status=1, is_next=0, relate_order='201')
        self.fixed['schedule'][2]['is_next'] = 1
        patches = [
            patch.object(dispatch, 'get_station_call_car', side_effect=lambda _: deepcopy(self.vehicle)),
            patch.object(dispatch, 'get_station_call_vehicle_state', side_effect=lambda _: deepcopy(self.snapshot)),
            patch.object(dispatch, 'get_station_call_station', side_effect=station),
            patch.object(dispatch, 'get_express_dispatch_candidates', side_effect=lambda *a, **kw: [deepcopy(self.fixed)]),
            patch.object(dispatch, 'make_travel_time_reader', return_value=travel),
            patch.object(express, 'calc_tau', return_value=1),
        ]
        self.read_car, self.read_state, self.read_station, self.read_fixed, _, _ = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.guards = []
        for module, name in ((db,'get_mysql_connection'), (db,'get_redis_connection'),
                             (dispatch,'get_station_call_order')):
            p = patch.object(module, name, side_effect=AssertionError('不得连接真实服务或用订单查询覆盖 Body'))
            self.guards.append(p.start())
            self.addCleanup(p.stop)

    def tearDown(self):
        for guard in self.guards:
            guard.assert_not_called()

    def invoke(self, body=None):
        return asyncio.run(http_post(self.body if body is None else body))

    def assert_rejected(self, phrase=None):
        code, result = self.invoke()
        self.assertEqual(200, code)
        self.assertEqual(1, result['code'], result)
        if phrase:
            self.assertIn(phrase, result['msg'])

    def test_body_details_override_uncompleted_database_order_without_mutation(self):
        original_body, original_state = deepcopy(self.body), deepcopy(self.snapshot)
        code, result = self.invoke()
        self.assertEqual(200, code)
        self.assertEqual(0, result['code'], result)
        rows = result['data']['schedule_line_list']
        self.assertEqual([2,3], [r['station_id'] for r in rows])
        self.assertEqual([11,None], [r['id'] for r in rows])
        self.assertEqual(['201','201'], [r['relate_order'] for r in rows])
        self.assertEqual(2, result['data']['passengers_number'])
        self.assertEqual(original_body, self.body)
        self.assertEqual(original_state, self.snapshot)
        self.read_car.assert_called_once_with(1)
        self.read_state.assert_called_once_with(1)
        self.assertEqual([2,3], [call.args[0] for call in self.read_station.call_args_list])

    def test_boarded_order_has_no_fake_pickup_and_preserves_sort(self):
        self.body['order_status'] = 3
        self.snapshot.update(schedule=[], next_sort=8)
        result = self.invoke()[1]
        self.assertEqual(0, result['code'], result)
        self.assertEqual([3], [r['station_id'] for r in result['data']['schedule_line_list']])
        self.assertEqual(8, result['data']['schedule_line_list'][0]['sort'])

    def test_before_arrival_rejected(self):
        self.snapshot['schedule'][0]['station_status'] = 0
        self.assert_rejected('尚未到达')

    def test_capacity_uses_database_vehicle(self):
        for count, success in ((14, True), (15, False)):
            self.body['passengers_number'] = count
            self.assertEqual(0 if success else 1, self.invoke()[1]['code'])

    def test_future_load_and_old_tasks_preserved(self):
        self.body.update(get_off_station_id=6, destination=station(6)['location'])
        old = order(pickup=4, dropoff=5, count=13)
        self.snapshot['orders'].append(old)
        self.snapshot['schedule'] += [stop(4,2), stop(5,3)]
        self.assert_rejected('超载')
        old['passengers_number'] = 12
        result = self.invoke()[1]
        self.assertEqual(0, result['code'], result)
        rows = result['data']['schedule_line_list']
        self.assertEqual([2,4,5,6], [r['station_id'] for r in rows])
        self.assertEqual([11,12,13,None], [r['id'] for r in rows])

    def test_retry_validates_capacity_without_duplicating_tasks(self):
        self.snapshot['schedule'].append(stop(3,2,'201'))
        result = self.invoke()[1]
        self.assertEqual(0, result['code'], result)
        self.assertTrue(result['data']['already_completed'])
        self.assertEqual([], result['data']['schedule_line_list'])
        self.body['passengers_number'] = 15
        self.assert_rejected()

    def test_only_order_fields_allowed(self):
        cases = []
        for key in ('id','order_type','passengers_number','get_off_station_id','destination','car_id','carry_id'):
            body = dict(self.body)
            body.pop(key)
            cases.append(body)
        for key, value in (('id',True), ('passengers_number',2.5), ('order_channel',1),
                           ('get_off_station_id',2), ('destination','nan,39'),
                           ('location','117,39'), ('bus_car',{}), ('bus_order_list',[]), ('candidates',[])):
            cases.append(dict(self.body, **{key:value}))
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(422, self.invoke(body)[0])
        self.read_car.assert_not_called()
        self.read_state.assert_not_called()

    def test_database_binding_and_order_status_checked(self):
        original_row, original_state, original_car = deepcopy(self.row), deepcopy(self.snapshot), deepcopy(self.vehicle)
        mutations = [lambda: self.row.update(order_status=3), lambda: self.row.update(status=1),
                     lambda: self.row.update(order_channel=1), lambda: self.row.update(boarding_station_id=9),
                     lambda: self.row.update(carry_id=8), lambda: self.snapshot.update(carry_id=8),
                     lambda: self.snapshot.update(orders=[]), lambda: self.vehicle.update(dispatch_fence_id=8),
                     lambda: self.vehicle.update(id=2)]
        for mutate in mutations:
            self.row = deepcopy(original_row)
            self.snapshot = deepcopy(original_state)
            self.snapshot['orders'] = [self.row]
            self.vehicle = deepcopy(original_car)
            mutate()
            self.assert_rejected()

    def test_destination_must_match_database_station(self):
        self.body['destination'] = '117.99,39.0'
        self.assert_rejected('不一致')
        self.body['destination'] = station(3)['location']
        self.read_station.side_effect = lambda sid: None if sid == 3 else station(sid)
        self.assert_rejected('无效')

    def test_database_failure_does_not_become_empty_vehicle(self):
        self.read_state.side_effect = RuntimeError('private database details')
        self.assert_rejected()
        self.assertNotIn('private', str(self.invoke()[1]))

    def test_wait_at_pickup_allowed_but_elsewhere_rejected(self):
        self.snapshot['active_wait'] = dict(id=1, station_id=2)
        self.assertEqual(0, self.invoke()[1]['code'])
        self.snapshot['active_wait']['station_id'] = 3
        self.assert_rejected('其他站点候客')

    def test_fixed_reads_original_dispatch_and_preserves_order(self):
        self.body = completion_body(fixed=True)
        result = self.invoke()[1]
        self.assertEqual(0, result['code'], result)
        rows = result['data']['schedule_line_list']
        self.assertEqual([2,3,4], [r['station_id'] for r in rows])
        self.assertEqual([102,103,104], [r['id'] for r in rows])
        self.read_fixed.assert_called_once_with(2,4,9,exclude_order_id=201,check_roster=False)
        self.read_state.assert_not_called()
        self.fixed['schedule'][-1]['relate_order'] = '201'
        self.assertEqual(rows, self.invoke()[1]['data']['schedule_line_list'])

    def test_fixed_rejects_direction_wrong_dispatch_and_capacity(self):
        self.body = completion_body(fixed=True)
        self.body.update(get_off_station_id=1, destination=station(1)['location'])
        self.assert_rejected()
        self.body = completion_body(fixed=True)
        self.fixed['dispatch_id'] = 82
        self.assert_rejected()
        self.fixed['dispatch_id'] = 81
        self.body['passengers_number'] = 5
        self.assert_rejected('容量')


if __name__ == '__main__':
    unittest.main()
