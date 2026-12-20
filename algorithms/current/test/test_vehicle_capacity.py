"""默认十个站位在巡游、快线、扫码和站杆补全中的边界回归。"""
import contextlib
import io
import unittest
from unittest.mock import MagicMock, patch

from test_station_call_dispatch import api, dispatch, car, order, stop, state, station, travel
from test_station_call_orders import pole_order
from test_express_dispatch import candidate, express
import data_generator
import optimizer
import station_call_selection as selection
from vehicle_capacity import get_vehicle_capacity


class CapacityTests(unittest.TestCase):
    def vehicle(self):
        row = car()
        row.pop('standing_capacity')
        row['maximum_num'] = 14  # explicit physical limit, separate from soft threshold
        return row

    def test_default_config_override_and_no_double_addition(self):
        self.assertEqual(30, get_vehicle_capacity({'seat_num': 20}))
        self.assertEqual(30, get_vehicle_capacity({'seatNum': 20}))
        self.assertEqual(23, get_vehicle_capacity({'seat_num': 20, 'standing_capacity': 3}))
        self.assertEqual(30, get_vehicle_capacity({'capacity': 30, 'seat_num': 20}))
        self.assertEqual(25, get_vehicle_capacity({'seat_num': None, 'maximum_num': 25}))
        self.assertEqual(0, get_vehicle_capacity({}))
        for row in ({'seat_num': -1}, {'seat_num': 3.5}, {'seat_num': True},
                    {'seat_num': 20, 'standing_capacity': -1}):
            with self.assertRaises(ValueError):
                get_vehicle_capacity(row)

    def test_station_can_use_standing_room_but_rejects_full_total_capacity(self):
        for count in (4, 13):
            snapshot = state([order(dropoff=3, onboard=True, count=count)], [stop(3, 1)])
            plan = selection.evaluate_reordered_station_call(self.vehicle(), snapshot, station(), 201, 10,
                lambda a, b: dict(minutes=travel(a, b), meters=travel(a, b) * 1000))
            ids = [row['station_id'] for row in plan['schedule_line_list']]
            # The weighted route may unload old passengers before visiting the call.
            onboard_at_call = count if ids.index(2) < ids.index(3) else 0
            self.assertEqual(14 - onboard_at_call, plan['available_seats_at_arrival'])
        snapshot = state([order(dropoff=3, onboard=True, count=14)], [stop(3, 1)])
        plan = selection.evaluate_reordered_station_call(self.vehicle(), snapshot, station(), 201, 10,
                lambda a, b: dict(minutes=travel(a, b), meters=travel(a, b) * 1000))
        self.assertEqual(14, plan['available_seats_at_arrival'])
        self.assertEqual(3, plan['schedule_line_list'][0]['station_id'])

    def test_full_total_capacity_can_unload_before_station_call(self):
        snapshot = state([order(dropoff=1, onboard=True, count=14)], [stop(1, 1)])
        plan = selection.evaluate_reordered_station_call(self.vehicle(), snapshot, station(), 201, 10,
            lambda a, b: dict(minutes=travel(a, b), meters=travel(a, b) * 1000))
        self.assertEqual(14, plan['available_seats_at_arrival'])

    def test_completed_station_order_checks_real_count_against_total_capacity(self):
        for count in (14, 15):
            row = pole_order(car_id=1, carry_id=7, passengers_number=count, get_off_station_id=3)
            snapshot = state([row], [stop(2, 1, '201', current=True)])
            vehicle = self.vehicle()
            vehicle['location'] = station()['location']
            if count == 14:
                result = selection.complete_cruise_station_route(vehicle, snapshot, row, station(3), travel)
                self.assertFalse(result['needs_completion'])
            else:
                with self.assertRaisesRegex(ValueError, '容量'):
                    selection.complete_cruise_station_route(vehicle, snapshot, row, station(3), travel)

    def test_express_uses_total_capacity_too(self):
        row = candidate()
        row.pop('standing_capacity')
        with patch.object(express, 'calc_tau', return_value=2):
            self.assertIsNotNone(express.evaluate_express_candidate(row, 2, 4, 14))
            self.assertIsNone(express.evaluate_express_candidate(row, 2, 4, 15))

    def test_scan_capacity_reports_standing_places_without_counting_unknown_as_one(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [{'seat_num': 4}, {'onboard_count': 8, 'reserved_count': 6}]
        with patch.object(api, 'get_mysql_connection', return_value=conn):
            info = api.get_vehicle_capacity_info(1)
        self.assertEqual(14, info['capacity'])
        self.assertEqual(0, info['remaining'])
        self.assertIn("COALESCE(order_channel, '') = '3'", cursor.execute.call_args.args[0])

    def test_cruise_data_preparation_and_route_capacity_share_total_limit(self):
        # 走生产数据转换入口，确保后续模型取得的是总容量而不是原始座位数。
        vehicle = self.vehicle()
        empty_readers = ['get_arrived_unleft_schedule_lines', 'get_onboard_orders_dropoff',
                         'get_vehicle_schedule_lines', 'get_active_order_ids', 'get_pending_station_call_orders']
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(data_generator, 'get_near_buses', return_value=[vehicle]))
            for name in empty_readers:
                stack.enter_context(patch.object(data_generator, name, return_value=[]))
            stack.enter_context(patch.object(data_generator, 'get_reserved_passengers_count', return_value=0))
            stack.enter_context(patch.object(data_generator, 'calc_tau', return_value=1))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            _, vehicles = data_generator.generate_single_user_order_with_id(
                dict(id=201, lon=117, lat=39, pickup_lon=117.01, pickup_lat=39,
                     dest_lon=117.02, dest_lat=39), 1)
        self.assertEqual(14, vehicles[0]['capacity'])
        steps = [dict(order_id=201, type='pickup'), dict(order_id=201, type='dropoff')]
        self.assertEqual(14, optimizer.check_route_capacity(vehicles[0], steps, [dict(id=201, passenger_count=14)]))
        with self.assertRaises(ValueError):
            optimizer.check_route_capacity(vehicles[0], steps, [dict(id=201, passenger_count=15)])


if __name__ == '__main__':
    unittest.main()
