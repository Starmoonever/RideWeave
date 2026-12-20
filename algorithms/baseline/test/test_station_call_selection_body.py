"""只传订单 ID 的选车服务回归；数据库/Redis 数据读取使用替身。"""
import asyncio
from copy import deepcopy
import unittest
from unittest.mock import patch

from test_station_call_dispatch import api, db, dispatch, car, order, stop, state, station, http_post
from test_station_call_orders import pole_order
from test_station_call_selection import metrics
from station_call_fixtures import selection_body
import station_call_selection as selection


class SelectionServiceTests(unittest.TestCase):
    def setUp(self):
        patches = [patch.object(dispatch, 'get_station_call_order', return_value=pole_order()),
                   patch.object(dispatch, 'get_station_call_station', return_value=station()),
                   patch.object(selection, 'get_near_buses', return_value=[car(1, position=1), car(2)]),
                   patch.object(selection, 'get_station_call_vehicle_state', side_effect=[
                       state([order(dropoff=4, onboard=True)], [stop(4,1)]),
                       state([order(dropoff=1, onboard=True)], [stop(1,1)])]),
                   patch.object(selection, 'make_metrics_reader', return_value=metrics)]
        self.read_order, self.read_station, self.near, self.snapshot, self.reader = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.guards = []
        for name in ('get_mysql_connection','get_redis_connection'):
            p = patch.object(db,name,side_effect=AssertionError('测试不得连接真实数据源'))
            self.guards.append(p.start())
            self.addCleanup(p.stop)

    def tearDown(self):
        for guard in self.guards:
            guard.assert_not_called()

    def test_id_body_returns_selected_route_without_scoring_details(self):
        code, result = asyncio.run(http_post(selection_body(), '/station-call/select-vehicle'))
        self.assertEqual(200,code)
        self.assertEqual(0,result['code'],result)
        result=result['data']
        self.assertIsInstance(result,list)
        self.assertTrue(result)
        self.assertEqual({2},{row['carId'] for row in result})
        self.assertEqual({11},{row['id'] for row in result if row['id'] is not None})
        call = next(row for row in result if row['relateOrder'] == '201')
        self.assertEqual(2,call['stationId'])
        self.assertIsNone(call['id'])
        self.assertEqual(7,call['carryId'])
        self.assertEqual({'id','carId','carryId','stationId','relateOrder','sort',
                          'stationStatus','isNext','status','leave_time','time'},set(call))
        self.read_order.assert_called_once_with(201)
        self.near.assert_called_once_with(station()['location'],require_active_roster=True,required_fence_id=9)

    def test_server_config_controls_estimated_service_time(self):
        self.near.return_value=[car()]
        self.snapshot.side_effect=None
        self.snapshot.return_value=state()
        with patch.object(selection.config,'STATION_CALL_ESTIMATED_SERVICE_MINUTES',7.5):
            self.assertEqual(7.5,selection.select_station_call_vehicle(201)['estimated_service_minutes'])
        for bad in (-1,True,float('nan')):
            with patch.object(selection.config,'STATION_CALL_ESTIMATED_SERVICE_MINUTES',bad):
                with self.assertRaises(dispatch.StationCallUnavailable):
                    selection.select_station_call_vehicle(201)

    def test_failed_snapshot_does_not_hide_healthy_car(self):
        self.snapshot.side_effect=[RuntimeError('private'),state()]
        result=selection.select_station_call_vehicle(201)
        self.assertEqual(2,result['car_id'])
        self.assertEqual('车辆任务数据不可用',result['rejected_vehicles'][0]['reason'])

    def test_locked_and_no_candidates_return_business_failure(self):
        locked=car()
        locked['roster']['locked']=True
        self.near.return_value=[locked]
        with self.assertRaises(dispatch.StationCallUnavailable) as caught:
            selection.select_station_call_vehicle(201)
        self.assertIn('锁定',caught.exception.diagnostics[0]['reason'])
        self.near.return_value=[]
        with self.assertRaises(dispatch.StationCallUnavailable):
            selection.select_station_call_vehicle(201)

    def test_existing_assignment_is_read_without_reselection(self):
        row=pole_order(car_id=1,carry_id=7)
        self.read_order.return_value=row
        with patch.object(dispatch,'get_station_call_vehicle_state',return_value=state([row],[stop(2,1,'201')])):
            result=selection.select_station_call_vehicle(201)
        self.assertTrue(result['already_assigned'])
        self.assertEqual([],result['schedule_line_list'])
        self.near.assert_not_called()

    def test_existing_assignment_api_keeps_success_message_and_empty_tasks(self):
        row=pole_order(car_id=1,carry_id=7)
        self.read_order.return_value=row
        with patch.object(dispatch,'get_station_call_vehicle_state',return_value=state([row],[stop(2,1,'201')])):
            code,result=asyncio.run(http_post(selection_body(), '/station-call/select-vehicle'))
        self.assertEqual(200,code)
        self.assertEqual(0,result['code'])
        self.assertEqual([],result['data'])
        self.assertEqual('操作成功',result['msg'])
        self.near.assert_not_called()

    def test_missing_order_fixed_type_and_completed_order_rejected(self):
        for row in (None,pole_order(order_type='2'),pole_order(passengers_number=2,get_off_station_id=3),
                    pole_order(order_status=3),pole_order(order_channel='1')):
            self.read_order.return_value=row
            with self.assertRaises(dispatch.StationCallUnavailable):
                selection.select_station_call_vehicle(201)
        self.near.assert_not_called()


if __name__ == '__main__':
    unittest.main()
