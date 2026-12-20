"""Fixed-route dispatch eligibility, with no live database writes or requests."""
import asyncio
from datetime import date, datetime, time, timedelta
import importlib
import json
import unittest
from unittest.mock import MagicMock, patch


with patch('pymysql.connect', side_effect=OSError('offline test')):
    db = importlib.import_module('db_client')


DAY = date(2026, 9, 16)


def roster(roster_id=1, kind=1, start='08:00:00', end='19:00:00', **changes):
    row = {
        'id': roster_id, 'driver_id': 'A', 'roster_date': DAY,
        'roster_start_time': start, 'roster_end_time': end,
        'roster_type': kind, 'status': 0,
        'line_id': 8 if kind == 2 else None,
        'line_status': 0 if kind == 2 else None,
        'advance_lock_duration': 30 if kind == 2 else None,
    }
    row.update(changes)
    return row


def fixed(**changes):
    return roster(2, 2, '11:00:00', '12:00:00', **changes)


def evaluate(rows, clock='10:30:00'):
    return db._driver_roster_availability(
        rows, datetime.combine(DAY, time.fromisoformat(clock))
    )


class FixedRouteEligibilityTests(unittest.TestCase):
    def test_lock_boundary_and_fixed_shift_start(self):
        rows = [roster(), fixed()]
        for clock, allowed, reason in [
            ('10:29:59', True, 'active'),
            ('10:30:00', False, 'fixed_route_locked'),
            ('10:59:59', False, 'fixed_route_locked'),
            ('11:00:00', False, 'fixed_route_active'),
            ('11:30:00', False, 'fixed_route_active'),
            ('12:00:00', True, 'active'),
        ]:
            with self.subTest(clock=clock):
                result = evaluate(rows, clock)
                self.assertEqual(allowed, result['available'])
                self.assertEqual(reason, result['reason'])
        self.assertEqual('2026-09-16 10:30:00', evaluate(rows)['lockStartAt'])

    def test_no_fixed_shift_allows_active_cruise(self):
        self.assertTrue(evaluate([roster()])['available'])

    def test_fixed_shift_without_active_cruise_does_not_allow_orders(self):
        self.assertFalse(evaluate([fixed()])['available'])
        self.assertEqual('no_roster', evaluate([])['reason'])

    def test_shift_end_is_exclusive_and_not_hardcoded_to_19(self):
        self.assertFalse(evaluate([roster()], '19:00:00')['available'])
        self.assertTrue(evaluate([roster(end='20:00:00')], '19:00:00')['available'])

    def test_active_fixed_shift_wins_over_later_overlapping_cruise(self):
        rows = [fixed(), roster(start='11:10:00')]
        self.assertEqual('fixed_route_active', evaluate(rows, '11:20:00')['reason'])

    def test_deleted_roster_and_disabled_line_do_not_lock(self):
        for row in [fixed(status=1), fixed(line_status=1)]:
            with self.subTest(row=row):
                self.assertTrue(evaluate([roster(), row])['available'])

    def test_only_today_is_considered(self):
        for day in [DAY - timedelta(days=1), DAY + timedelta(days=1)]:
            self.assertTrue(evaluate([roster(), fixed(roster_date=day)])['available'])

    def test_nearest_future_valid_fixed_shift_is_selected(self):
        far = roster(3, 2, '15:00:00', '16:00:00', advance_lock_duration=300)
        result = evaluate([far, roster(), fixed()], '10:00:00')
        self.assertTrue(result['available'])
        self.assertEqual(2, result['fixedRosterId'])
        result = evaluate([far, roster(), fixed(status=1)], '10:00:00')
        self.assertFalse(result['available'])
        self.assertEqual(3, result['fixedRosterId'])

    def test_zero_lock_duration_still_blocks_during_fixed_shift(self):
        rows = [roster(), fixed(advance_lock_duration=0)]
        self.assertTrue(evaluate(rows, '10:59:59')['available'])
        self.assertEqual('fixed_route_active', evaluate(rows, '11:00:00')['reason'])

    def test_invalid_line_or_lock_configuration_does_not_silently_allow(self):
        for changes in [
            {'line_id': None}, {'line_status': None},
            {'advance_lock_duration': None}, {'advance_lock_duration': -1},
        ]:
            with self.subTest(changes=changes):
                result = evaluate([roster(), fixed(**changes)])
                self.assertFalse(result['available'])
                self.assertEqual('roster_config_invalid', result['reason'])

    def test_mysql_time_values_are_supported(self):
        rows = [roster(), fixed(
            roster_start_time=timedelta(hours=11),
            roster_end_time=timedelta(hours=12),
        )]
        self.assertEqual('fixed_route_locked', evaluate(rows)['reason'])

    def test_overnight_or_missing_times_are_unavailable(self):
        for row in [roster(start='19:00:00', end='08:00:00'), roster(roster_end_time=None)]:
            self.assertEqual('roster_config_invalid', evaluate([row])['reason'])


class RosterDatabaseTests(unittest.TestCase):
    def test_batch_query_uses_database_time_and_keeps_drivers_separate(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        now = datetime(2026, 9, 16, 10, 30)
        cursor.fetchone.return_value = {'checked_at': now}
        cursor.fetchall.side_effect = [
            [{'car_id': 101, 'driver_id': 'A'}, {'car_id': 102, 'driver_id': 'B'}],
            [roster(), fixed(), roster(3, driver_id='B')],
        ]
        with patch.object(db, 'get_mysql_connection', return_value=conn):
            result = db.get_car_roster_availability([101, 102, 103])
        self.assertEqual('fixed_route_locked', result[101]['reason'])
        self.assertTrue(result[102]['available'])
        self.assertEqual('no_current_driver', result[103]['reason'])
        sql, params = cursor.execute.call_args.args
        self.assertIn('LEFT JOIN bus_line', sql)
        self.assertIn('r.status = 0', sql)
        self.assertIn('r.roster_date = DATE(%s)', sql)
        self.assertEqual(('A', 'B', now), params)
        self.assertEqual(3, cursor.execute.call_count)
        conn.close.assert_called_once()

    def test_database_unavailable_does_not_allow_dispatch(self):
        with patch.object(db, 'get_mysql_connection', return_value=None):
            result = db.get_car_roster_availability([101])
        self.assertFalse(result[101]['available'])
        self.assertEqual('roster_query_failed', result[101]['reason'])

    def test_query_failure_closes_connection_and_rejects_dispatch(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.execute.side_effect = OSError('offline query')
        with patch.object(db, 'get_mysql_connection', return_value=conn):
            result = db.get_car_roster_availability([101])
        self.assertEqual('roster_query_failed', result[101]['reason'])
        conn.close.assert_called_once()


class ScanOrderGateTests(unittest.TestCase):
    def test_locked_scan_order_returns_reason_before_capacity_or_route_processing(self):
        with patch('pymysql.connect', side_effect=OSError('offline test')):
            api = importlib.import_module('api_new')
        request = api.AddStationRequest(
            carId=101, carLocation='117.2,39.1',
            newStation={'stationId': 2, 'relateOrder': '1001', 'location': '117.21,39.11'},
        )
        locked = evaluate([roster(), fixed()])
        with (
            patch.object(api, 'resolve_add_station_car_id', return_value=101),
            patch.object(api, 'resolve_dispatch_fence_id', return_value=8),
            patch.object(api, 'get_active_dispatch_fence_ids', return_value={101: 8}),
            patch.object(api, 'get_car_roster_availability', return_value={101: locked}),
            patch.object(api, 'get_vehicle_capacity_info') as capacity,
            patch.object(api, 'get_mysql_connection') as connection,
        ):
            response = asyncio.run(api.add_station_reorder(request))
        payload = json.loads(response.body)
        self.assertEqual(1, payload['code'])
        self.assertIn('提前运力锁定', payload['msg'])
        self.assertEqual('fixed_route_locked', payload['data']['roster']['reason'])
        capacity.assert_not_called()
        connection.assert_not_called()


if __name__ == '__main__':
    unittest.main()
