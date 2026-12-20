"""Offline regressions for data preparation and config initialization."""
import contextlib
import importlib
import io
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def import_offline(name):
    with patch('pymysql.connect', side_effect=OSError('offline test')):
        return importlib.import_module(name)


class DataPreparationTests(unittest.TestCase):
    def test_multiple_users_preserve_each_request_time(self):
        module = import_offline('data_generator')
        base = {
            'lon': 117.2, 'lat': 39.1,
            'pickup_lon': 117.2, 'pickup_lat': 39.1,
            'dest_lon': 117.21, 'dest_lat': 39.11,
        }
        users = [dict(base, id=101, request_time=2.5), dict(base, id=102)]
        with (
            patch.object(module, 'calc_tau', return_value=3.0),
            patch.object(module, 'get_near_buses', return_value=[]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            orders, vehicles = module.generate_multiple_user_orders(users, 3.0)
        self.assertEqual([101, 102], [order['id'] for order in orders])
        self.assertEqual([2.5, 0.0], [order['r'] for order in orders])
        self.assertEqual([], vehicles)

    def test_nearest_station_uses_valid_api_records(self):
        module = import_offline('amap_client')
        response = {'code': 0, 'data': {'records': [
            {'id': 1, 'name': 'Far', 'location': '117.3,39.2'},
            {'id': 2, 'name': 'Near', 'location': '117.201,39.101'},
        ]}}
        with (
            patch.object(module, 'api_post', return_value=response),
            patch.object(module, 'amap_driving_route', return_value={
                'paths': [{'duration': '60'}],
            }) as route,
        ):
            station = module.find_nearest_station([117.2, 39.1])
        self.assertEqual(2, station['id'])
        self.assertEqual('Near', station['name'])
        self.assertEqual([117.201, 39.101], station['coordinates'])
        route.assert_called_once()


class RequestModelTests(unittest.TestCase):
    def test_order_accepts_both_fence_aliases_and_rejects_zero_passengers(self):
        module = import_offline('api_new')
        from pydantic import ValidationError
        data = {
            'order_id': 101, 'passenger_count': 2, 'order_type': 1,
            'current_position': '117.2,39.1',
            'pickup_station': {'stationId': 1, 'location': '117.2,39.1'},
            'dropoff_station': {'stationId': 2, 'location': '117.21,39.11'},
        }
        for name in ('fenceId', 'fence_id'):
            self.assertEqual(8, module.UserItem(**dict(data, **{name: 8})).fence_id)
        with self.assertRaises(ValidationError):
            module.UserItem(**dict(data, passenger_count=0))

    def test_scan_order_preserves_extra_fields_and_passenger_validation(self):
        module = import_offline('api_new')
        from pydantic import ValidationError
        order = module.NewOrderItem(id=1, externalReference='keep')
        self.assertEqual('keep', order.model_dump()['externalReference'])
        self.assertIsNone(order.passengersNumber)
        with self.assertRaises(ValidationError):
            module.NewOrderItem(id=1, passengersNumber=0)
        with self.assertRaises(ValidationError):
            module.AddStationRequest(
                newStation={}, carLocation='117.2,39.1', passengersNumber=0,
            )

    def test_cancel_station_accepts_both_leave_time_aliases(self):
        module = import_offline('api_new')
        for name in ('leaveTime', 'leave_time'):
            station = module.CancelScheduleLineItem(**{name: '12:30:00'})
            self.assertEqual('12:30:00', station.leave_time)


class ConfigInitializationTests(unittest.TestCase):
    def run_isolated(self, body):
        # A fresh process is necessary to verify both import orders.
        setup = '''
import socket
from unittest.mock import MagicMock, patch
def forbid_network(*args, **kwargs):
    raise AssertionError('test attempted a real network connection')
socket.socket.connect = forbid_network
socket.create_connection = forbid_network
connection = MagicMock()
connection.__enter__.return_value = connection
cursor = connection.cursor.return_value.__enter__.return_value
'''
        result = subprocess.run(
            [sys.executable, '-c', setup + body], cwd=ROOT,
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=15,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def check_import_order(self, first):
        self.run_isolated(f'''
cursor.fetchall.return_value = [
    {{'config_key': 'C', 'config_value': '36'}},
    {{'config_key': 'lambda_p', 'config_value': '0.75'}},
    {{'config_key': 'ENABLE_DETOUR_CHECK', 'config_value': 'false'}},
]
with patch('pymysql.connect', return_value=connection) as connect:
    import {first}
    import config, db_client, optimizer
assert config.C == 36
assert optimizer.C == 36
assert config.lambda_p == 0.75
assert config.ENABLE_DETOUR_CHECK is False
assert config.DIRECTION_PENALTY_WEIGHT == 5.0
connect.assert_called_once()
cursor.execute.assert_called_once()
assert set(cursor.execute.call_args.args[1]) == set(config.DEFAULT_CONFIG)
connection.__exit__.assert_called_once()
assert connect.call_args.kwargs['connect_timeout'] == 3
''')

    def test_config_imported_first(self):
        self.check_import_order('config')

    def test_db_client_imported_first(self):
        self.check_import_order('db_client')

    def test_connection_failure_uses_defaults(self):
        self.run_isolated('''
with patch('pymysql.connect', side_effect=OSError('offline')) as connect:
    import config
assert config._config == config.DEFAULT_CONFIG
connect.assert_called_once()
''')

    def test_query_failure_closes_connection_and_uses_defaults(self):
        self.run_isolated('''
cursor.execute.side_effect = RuntimeError('query failure')
with patch('pymysql.connect', return_value=connection):
    import config
assert config._config == config.DEFAULT_CONFIG
connection.__exit__.assert_called_once()
''')

    def test_invalid_values_keep_defaults_without_losing_valid_rows(self):
        self.run_isolated('''
cursor.fetchall.return_value = [
    {'config_key': 'C', 'config_value': 'not a number'},
    {'config_key': 'ENABLE_DETOUR_CHECK', 'config_value': 'invalid'},
    {'config_key': 'lambda_p', 'config_value': '0.9'},
    {'config_key': 'mu', 'config_value': None},
    {'config_key': 'unknown', 'config_value': '1'},
]
with patch('pymysql.connect', return_value=connection):
    import config
assert config.C == 28
assert config.ENABLE_DETOUR_CHECK is True
assert config.lambda_p == 0.9
assert config.mu == config.DEFAULT_CONFIG['mu']
assert 'unknown' not in config._config
''')


if __name__ == '__main__':
    unittest.main()
