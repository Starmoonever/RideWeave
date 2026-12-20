"""快线匹配和两个 API 的订单分流；数据库、Redis、高德全部使用离线替身。"""
import asyncio
from copy import deepcopy
from datetime import date, datetime
import importlib
import json
import unittest
from unittest.mock import MagicMock, patch

with patch('pymysql.connect', side_effect=OSError('offline')):
    db = importlib.import_module('db_client')
    express = importlib.import_module('express_dispatch')
    api = importlib.import_module('api_new')


def candidate(car_id=1):
    schedule = [
        dict(id=100 + i, dispatch_id=80 + car_id, line_id=2, station_id=str(i), sort=i, station_status=0,
             is_next=int(i == 1), leave_time=None, relate_order=None, status=0,
             station_enabled_status=0, location=f'117.{20+i},39.1')
        for i in (1, 2, 3, 4)
    ]
    return dict(
        car_id=car_id, dispatch_id=80 + car_id, line_id=2, driver_id='A',
        seat_num=6, maximum_num=8, standing_capacity=0, reserved_count=2, location='117.2,39.1-0',
        roster=dict(available=True, locked=False, lineId=2, driverId='A', rosterId=9),
        schedule=schedule,
    )


def loop_candidate():
    row = candidate(5)
    row['is_loop'] = 0
    row['loop_template'] = [dict(stop, direction=1) for stop in row['schedule']]
    row['schedule'][0].update(station_status=1, is_next=0, leave_time='2026-11-24 09:18:50')
    row['schedule'][1]['is_next'] = 1
    return row


def roster(roster_id, start, end):
    return dict(id=roster_id, driver_id='A', roster_date=date(2026, 9, 18),
                roster_start_time=start, roster_end_time=end, roster_type=2,
                line_id=2, line_status=0, status=0, advance_lock_duration=30,
                departure_direction=1)


class ExpressEligibilityTests(unittest.TestCase):
    def evaluate(self, row, pickup=2, dropoff=4, count=3):
        with patch.object(express, 'calc_tau', return_value=2):
            return express.evaluate_express_candidate(row, pickup, dropoff, count)

    def test_redis_position_supports_decimal_suffix_and_existing_formats(self):
        for value in (
            '117.197911,39.156978',
            '117.197911,39.156978-0',
            '117.197911,39.156978-198.8800048828125',
            '"117.197911,39.156978-198.8800048828125"',
            b'"117.197911,39.156978-198.8800048828125"',
            [117.197911, 39.156978],
        ):
            with self.subTest(value=value):
                self.assertEqual([117.197911, 39.156978], express.parse_position(value))
        self.assertEqual([-117.2, -39.1], express.parse_position('-117.2,-39.1-198.88'))

    def test_redis_position_still_rejects_invalid_suffixes_and_coordinates(self):
        for value in (
            '117.197911,39.156978-198.88extra',
            '117.197911,39.156978-198.88.1',
            '117.197911,39.156978-NaN',
            '117.197911,39.156978-',
            '181,39.156978-198.88',
            '117.197911,91-198.88',
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    express.parse_position(value)

    def test_current_fixed_roster_allows_express_but_not_cruise(self):
        rows = [roster(1, '08:00:00', '12:00:00')]
        now = datetime(2026, 9, 18, 10)
        self.assertTrue(db._driver_roster_availability(rows, now, 2)['available'])
        for kind in (1, 3):
            self.assertFalse(db._driver_roster_availability(rows, now, kind)['available'])

    def test_future_lock_boundary_blocks_all_order_types(self):
        rows = [roster(1, '08:00:00', '11:00:00'), roster(2, '11:00:00', '13:00:00')]
        before = datetime(2026, 9, 18, 10, 29, 59)
        self.assertTrue(db._driver_roster_availability(rows, before, 2)['available'])
        for kind in (1, 2):
            result = db._driver_roster_availability(rows, datetime(2026, 9, 18, 10, 30), kind)
            self.assertFalse(result['available'])
            self.assertEqual('fixed_route_locked', result['reason'])
        self.assertTrue(db._driver_roster_availability(rows, datetime(2026, 9, 18, 11), 2)['available'])

    def test_no_active_fixed_roster_or_ambiguous_roster_rejected(self):
        now = datetime(2026, 9, 18, 10)
        for rows in ([], [roster(1, '08:00:00', '12:00:00'), roster(2, '09:00:00', '13:00:00')]):
            self.assertFalse(db._driver_roster_availability(rows, now, 2)['available'])

    def test_eta_follows_all_intermediate_stations(self):
        row = candidate()
        result = self.evaluate(row)
        self.assertEqual(4, result['pickup_eta'])
        self.assertEqual(8, result['times'][104])
        self.assertNotIn('direction', result)

    def test_reverse_order_or_other_line_rejected(self):
        self.assertIsNone(self.evaluate(candidate(), pickup=4, dropoff=2))
        other_line = candidate()
        other_line['roster']['lineId'] = 3
        self.assertIsNone(self.evaluate(other_line))

    def test_loop_requires_a_real_return_stop_and_leaves_passed_stops_untouched(self):
        row = candidate(5)
        row['is_loop'] = 0
        first, second = row['schedule'][:2]
        first.update(station_status=1, is_next=0, leave_time='2026-11-24 09:18:50')
        second['is_next'] = 1
        self.assertIsNone(self.evaluate(row, pickup=4, dropoff=1))

        row['schedule'].append(dict(first, id=105, sort=5, station_status=0, leave_time=None))
        match = self.evaluate(row, pickup=4, dropoff=1)
        self.assertEqual((104, 105, 6), (match['pickup_id'], match['dropoff_id'], match['pickup_eta']))
        result = express.build_express_schedule(match, 57036)
        self.assertEqual([102, 103, 104, 105], [stop['id'] for stop in result])
        self.assertEqual(['current', 'current', 'pickup', 'dropoff'], [stop['type'] for stop in result])
        self.assertEqual([None, None, '57036', '57036'], [stop['relateOrder'] for stop in result])
        self.assertIsNone(first['relate_order'])

        row['is_loop'] = 1
        self.assertIsNone(self.evaluate(row, pickup=4, dropoff=1))

    def test_loop_picks_the_next_lap_when_original_pickup_has_departed(self):
        row = candidate(5)
        row['is_loop'] = 0
        first, second, third, fourth = row['schedule']
        first.update(station_status=1, is_next=0, leave_time='2026-11-24 09:18:50')
        second['is_next'] = 1
        self.assertIsNone(self.evaluate(row, pickup=1, dropoff=4))
        row['schedule'].extend([
            dict(first, id=105, sort=5, station_status=0, leave_time=None),
            dict(fourth, id=106, sort=6),
        ])
        match = self.evaluate(row, pickup=1, dropoff=4)
        self.assertEqual((105, 106), (match['pickup_id'], match['dropoff_id']))

    def test_loop_completes_added_laps_for_every_station_pair(self):
        row = loop_candidate()
        positions = [2, 3, 4, 1]
        for pickup in positions:
            for dropoff in positions:
                if dropoff == pickup:
                    continue
                with self.subTest(pickup=pickup, dropoff=dropoff):
                    result = self.evaluate(row, pickup=pickup, dropoff=dropoff)
                    plan = express.build_express_schedule(result, 57036)
                    start, end = positions.index(pickup), positions.index(dropoff)
                    self.assertEqual([2, 3, 4][:3], [step['stationId'] for step in plan[:3]])
                    self.assertEqual(2 * (start + 1), result['pickup_eta'])
                    take_on = next(step for step in plan if step['type'] == 'pickup')
                    take_off = next(step for step in plan if step['type'] == 'dropoff')
                    self.assertEqual((pickup, dropoff), (take_on['stationId'], take_off['stationId']))
                    self.assertEqual(end + 2 + (4 if end < start else 0), take_off['sort'])
                    self.assertEqual('57036', take_off['relateOrder'])
                    created = [step for step in plan if 'id' not in step]
                    if take_off['sort'] <= 4:
                        self.assertEqual([], created)
                    else:
                        end_sort = 5 if take_off['sort'] == 5 else 9
                        self.assertEqual(list(range(5, end_sort + 1)), [step['sort'] for step in created])
                        self.assertEqual(1, created[-1]['stationId'])

    def test_pickup_after_wrap_keeps_terminal_after_dropoff(self):
        row = loop_candidate()
        result = self.evaluate(row, pickup=1, dropoff=3)
        plan = express.build_express_schedule(result, 57036)
        self.assertEqual([2, 3, 4, 1, 2, 3, 4, 1], [step['stationId'] for step in plan])
        self.assertEqual([2, 3, 4, 5, 6, 7, 8, 9], [step['sort'] for step in plan])
        self.assertEqual([(1, 'pickup'), (3, 'dropoff')],
                         [(step['stationId'], step['type']) for step in plan if step['relateOrder'] == '57036'])
        self.assertEqual(['current', 'current'], [step['type'] for step in plan[-2:]])
        self.assertNotIn('id', plan[-1])
        self.assertIsNone(plan[-1]['relateOrder'])
        self.assertIsNone(self.evaluate(row, pickup=9, dropoff=1))
        self.assertIsNone(self.evaluate(row, pickup=4, dropoff=1, count=7))

    def test_loop_resolves_partial_schedule_from_direction_and_keeps_existing_task_id(self):
        row = loop_candidate()
        row['loop_template'] += [
            dict(stop, direction=2, sort=index)
            for index, stop in enumerate(reversed(row['loop_template']), 1)
        ]
        row['schedule'] = row['schedule'][:2]
        result = self.evaluate(row, pickup=2, dropoff=1)
        plan = express.build_express_schedule(result, 57036)
        self.assertEqual([2, 3, 4, 1], [step['stationId'] for step in plan])
        self.assertEqual(102, plan[0]['id'])
        self.assertTrue(all('id' not in step for step in plan[1:]))

    def test_left_pickup_or_later_arrival_rejected(self):
        left = candidate()
        left['schedule'][1]['leave_time'] = datetime(2026, 9, 18, 10)
        self.assertIsNone(self.evaluate(left))
        passed = candidate()
        passed['schedule'][2]['station_status'] = 1
        self.assertIsNone(self.evaluate(passed))

    def test_arrived_at_pickup_without_leaving_is_allowed(self):
        row = candidate()
        row['schedule'][0].update(is_next=0, station_status=1, leave_time='2026-09-18 10:00:00')
        row['schedule'][1]['station_status'] = 1
        row['schedule'][2]['is_next'] = 1
        self.assertEqual(0, self.evaluate(row)['pickup_eta'])

    def test_origin_without_departure_accepts_before_progress_is_initialized(self):
        for leave_time in (None, '', '   '):
            for status in (0, 1):
                for next_index in (None, 0, 1):
                    with self.subTest(leave_time=leave_time, status=status, next_index=next_index):
                        row = candidate()
                        row['schedule'][0].update(station_status=status, leave_time=leave_time)
                        for index, stop in enumerate(row['schedule']):
                            stop['is_next'] = int(index == next_index)
                        original = deepcopy(row)
                        result = self.evaluate(row, pickup=1)
                        self.assertIsNotNone(result)
                        self.assertEqual(101, result['pickup_id'])
                        self.assertEqual([101, 102, 103, 104], [s['id'] for s in result['schedule']])
                        self.assertEqual(original, row)

    def test_origin_with_departure_rejected_before_eta_calculation(self):
        for leave_time in ('2026-09-18 10:00:00', datetime(2026, 9, 18, 10)):
            row = candidate()
            row['schedule'][0]['leave_time'] = leave_time
            with patch.object(express, 'calc_tau') as travel:
                self.assertIsNone(express.evaluate_express_candidate(row, 1, 4, 3))
            travel.assert_not_called()

    def test_reversed_dispatch_uses_its_first_stop(self):
        row = candidate()
        row['schedule'].reverse()
        for index, stop in enumerate(row['schedule'], 1):
            stop.update(sort=index, is_next=0)
        result = self.evaluate(row, pickup=4, dropoff=1)
        self.assertIsNotNone(result)
        self.assertNotIn('direction', result)
        row['schedule'][0]['leave_time'] = '2026-09-18 10:00:00'
        self.assertIsNone(self.evaluate(row, pickup=4, dropoff=1))

    def test_dispatch_first_stop_does_not_require_template_origin(self):
        row = candidate()
        row['schedule'] = row['schedule'][1:]
        self.assertIsNotNone(self.evaluate(row, pickup=2))

    def test_origin_with_later_actual_arrival_still_rejected(self):
        row = candidate()
        row['schedule'][1]['station_status'] = 1
        self.assertIsNone(self.evaluate(row, pickup=1))

    def test_origin_departure_is_checked_per_vehicle_dispatch(self):
        departed, waiting = candidate(1), candidate(2)
        departed['schedule'][0]['leave_time'] = '2026-09-18 10:00:00'
        waiting['schedule'][0]['is_next'] = 0
        with patch.object(express, 'get_express_dispatch_candidates', return_value=[departed, waiting]), \
             patch.object(express, 'calc_tau', return_value=2):
            result = express.match_express_vehicle(1, 4, 3, 8)
        self.assertIsNotNone(result)
        self.assertEqual(waiting['dispatch_id'], result['dispatch_id'])

    def test_next_station_beyond_unvisited_pickup_rejected(self):
        row = candidate()
        row['schedule'][0]['is_next'] = 0
        row['schedule'][2]['is_next'] = 1
        self.assertIsNone(self.evaluate(row))

    def test_capacity_lock_and_missing_progress_rejected(self):
        for key, value in [('reserved_count', 4), ('seat_num', 1)]:
            row = candidate()
            row[key] = value
            self.assertIsNone(self.evaluate(row))
        row = candidate()
        row['roster']['locked'] = True
        self.assertIsNone(self.evaluate(row))
        row = candidate()
        row['schedule'][0]['is_next'] = 0
        self.assertIsNone(self.evaluate(row))

    def test_exact_capacity_and_seat_fallback(self):
        self.assertIsNotNone(self.evaluate(candidate(), count=4))
        row = candidate()
        row['seat_num'] = None
        self.assertIsNotNone(self.evaluate(row, count=6))

    def test_actual_schedule_is_used_and_ambiguous_visits_rejected(self):
        skipped = candidate()
        del skipped['schedule'][2]
        self.assertIsNotNone(self.evaluate(skipped))
        ambiguous = candidate()
        ambiguous['schedule'][2]['station_id'] = '2'
        self.assertIsNone(self.evaluate(ambiguous))

    def test_selects_earliest_and_skips_bad_coordinates(self):
        first, second, bad = candidate(1), candidate(2), candidate(3)
        second['location'] = '117.21,39.1'
        bad['location'] = 'invalid'
        with patch.object(express, 'get_express_dispatch_candidates', return_value=[first, second, bad]), \
             patch.object(express, 'calc_tau', return_value=2):
            result = express.match_express_vehicle(2, 4, 3, 8)
        self.assertEqual(2, result['car_id'])

    def test_plan_preserves_tasks_order_and_existing_order_ids(self):
        row = candidate()
        row['schedule'][1]['relate_order'] = '700,701'
        original = deepcopy(row)
        match = self.evaluate(row)
        result = express.build_express_schedule(match, 900)
        self.assertEqual([101, 102, 103, 104], [s['id'] for s in result])
        self.assertEqual([1, 2, 3, 4], [s['sort'] for s in result])
        self.assertEqual('700,701,900', result[1]['relateOrder'])
        self.assertEqual('900', result[3]['relateOrder'])
        self.assertIsNone(result[2]['relateOrder'])
        self.assertEqual(81, result[0]['dispatchId'])
        self.assertTrue(all('direction' not in stop for stop in result))
        self.assertEqual(original, row)
        estimate = express.build_express_estimate(match, 2)
        self.assertEqual(4, estimate['estimatedArrivalTime'])
        self.assertNotIn('direction', estimate)
        self.assertEqual([1, 2], [s['station_id'] for s in estimate['routes'][1]['steps']])


class ExpressDatabaseTests(unittest.TestCase):
    def test_locked_vehicle_never_reaches_position_or_eta_stage(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        row = candidate()
        cursor.fetchall.side_effect = [[row], row['schedule']]
        cursor.fetchone.return_value = {'reserved_count': 2}
        with patch.object(db, 'get_mysql_connection', return_value=conn), \
             patch.object(db, 'get_car_roster_availability', return_value={1: {'available': False, 'locked': True}}), \
             patch.object(db, 'get_redis_connection') as redis:
            self.assertEqual([], db.get_express_dispatch_candidates(2, 4, 8))
        redis.assert_not_called()

    def test_dispatch_linkage_lock_filter_and_redis_position(self):
        conn, redis = MagicMock(), MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        row = candidate()
        cursor.fetchall.side_effect = [[{k: row[k] for k in ('dispatch_id', 'car_id', 'driver_id', 'line_id', 'seat_num', 'maximum_num')}],
                                      row['schedule']]
        cursor.fetchone.return_value = {'reserved_count': 2}
        redis.hmget.return_value = ['117.2,39.1-0']
        with patch.object(db, 'get_mysql_connection', return_value=conn), \
             patch.object(db, 'get_redis_connection', return_value=redis), \
             patch.object(db, 'get_car_roster_availability', return_value={1: row['roster']}) as availability:
            result = db.get_express_dispatch_candidates(2, 4, 8, exclude_order_id=900)
        self.assertEqual(1, len(result))
        availability.assert_called_once_with([1], order_type=2)
        calls = cursor.execute.call_args_list
        self.assertIn('p.dispatch_id = d.id', calls[0].args[0])
        self.assertEqual((8, 8, 4, 2, 4, 4), calls[0].args[1])
        self.assertEqual((81, 2), calls[1].args[1])
        self.assertEqual((81, 900, 900), calls[2].args[1])
        self.assertEqual('117.2,39.1-0', result[0]['location'])
        conn.close.assert_called_once()

    def test_no_connection_is_not_treated_as_empty_seats(self):
        with patch.object(db, 'get_mysql_connection', return_value=None):
            with self.assertRaises(RuntimeError):
                db.get_express_dispatch_candidates(2, 4, 8)


BODY = dict(passenger_count=3, current_position='117.2,39.1',
            pickup_station=dict(stationId=2, location='117.22,39.1'),
            dropoff_station=dict(stationId=4, location='117.24,39.1'))


class DispatchApiTests(unittest.TestCase):
    def test_selected_loop_estimate_and_dispatch_cross_the_start_station(self):
        loop = loop_candidate()
        body = dict(current_position='117.2,39.1', passenger_count=1, order_type=2, lineId=2,
                    pickup_station=dict(stationId=4, location='117.24,39.1'),
                    dropoff_station=dict(stationId=1, location='117.21,39.1'))
        other_line = deepcopy(loop)
        other_line['car_id'] = 1
        other_line['line_id'] = other_line['roster']['lineId'] = 3
        for stop in other_line['schedule']:
            stop['line_id'] = 3
        with patch.object(api, 'resolve_dispatch_fence_id', return_value=8), \
             patch.object(express, 'get_express_dispatch_candidates', return_value=[other_line, loop]), \
             patch.object(express, 'calc_tau', return_value=2):
            estimate = json.loads(asyncio.run(api.estimate_arrival(api.EstimateInput(**body))).body)
            plan = json.loads(asyncio.run(api.plan_route(api.UserItem(**body, order_id=57036))).body)
        self.assertEqual(0, estimate['code'])
        self.assertEqual(0, plan['code'])
        self.assertEqual((5, 2, 6), (estimate['data']['carId'], estimate['data']['lineId'],
                                     estimate['data']['estimatedArrivalTime']))
        pickup, dropoff = plan['data'][-2:]
        self.assertEqual((104, 'pickup'), (pickup['id'], pickup['type']))
        self.assertEqual((1, 5, 'dropoff', '57036'), (dropoff['stationId'], dropoff['sort'],
                         dropoff['type'], dropoff['relateOrder']))
        self.assertNotIn('id', dropoff)

    def test_decimal_redis_suffix_does_not_reject_station_31_to_29(self):
        row = candidate()
        row.update(line_id=4, dispatch_id=124, reserved_count=0,
                   location='"117.197911,39.156978-198.8800048828125"')
        row['roster']['lineId'] = 4
        for index, station_id in enumerate((28, 31, 29, 4)):
            row['schedule'][index].update(station_id=str(station_id), is_next=int(index == 1),
                                            dispatch_id=row['dispatch_id'], line_id=row['line_id'])
        row['schedule'][0]['station_status'] = 1
        body = dict(order_type='2', passenger_count=1,
                    current_position='117.199959,39.161504',
                    pickup_station=dict(location='117.20144,39.158934', stationId=31),
                    dropoff_station=dict(location='117.20464,39.162594', stationId=29))
        with patch.object(api, 'resolve_dispatch_fence_id', return_value=1), \
             patch.object(express, 'get_express_dispatch_candidates', return_value=[row]), \
             patch.object(express, 'calc_tau', return_value=2):
            estimate = asyncio.run(api.estimate_arrival(api.EstimateInput(**body)))
            plan = asyncio.run(api.plan_route(api.UserItem(**body, order_id=900)))
        estimated = json.loads(estimate.body)
        planned = json.loads(plan.body)
        self.assertEqual(0, estimated['code'])
        self.assertEqual(1, estimated['data']['carId'])
        self.assertEqual(124, estimated['data']['dispatchId'])
        self.assertEqual(4, estimated['data']['lineId'])
        self.assertEqual(31, estimated['data']['stationId'])
        self.assertEqual(0, planned['code'])
        self.assertEqual([28, 31, 29, 4], [stop['stationId'] for stop in planned['data']])

    def test_http_request_validation_and_dispatch(self):
        async def post(path, body):
            messages = []
            async def receive():
                return {'type': 'http.request', 'body': json.dumps(body).encode(), 'more_body': False}
            async def send(message):
                messages.append(message)
            await api.app({
                'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                'method': 'POST', 'scheme': 'http', 'path': path, 'raw_path': path.encode(),
                'query_string': b'', 'root_path': '', 'headers': [(b'content-type', b'application/json')],
                'client': ('127.0.0.1', 1), 'server': ('test', 80),
            }, receive, send)
            return next(m['status'] for m in messages if m['type'] == 'http.response.start')
        with patch.object(api, 'resolve_dispatch_fence_id', return_value=8), \
             patch.object(api, 'match_express_vehicle', return_value=None) as match:
            for path, extra in [('/estimate-arrival', {}), ('/plan-route', {'order_id': 900})]:
                body = {**BODY, **extra}
                self.assertEqual(422, asyncio.run(post(path, body)))
                self.assertEqual(422, asyncio.run(post(path, {**body, 'orderType': '3'})))
                self.assertEqual(422, asyncio.run(post(path, {**body, 'order_type': 2, 'order_Type': 1})))
                self.assertEqual(200, asyncio.run(post(path, {**body, 'order_type': '2'})))
                self.assertEqual(200, asyncio.run(post(path, {**body, 'order_Type': '2'})))
                self.assertEqual(200, asyncio.run(post(path, {**body, 'order_type': 2, 'order_Type': '2'})))
        self.assertEqual(6, match.call_count)

    def test_required_order_type_accepts_integer_and_string_only(self):
        from pydantic import ValidationError
        for model, extra in [(api.EstimateInput, {}), (api.UserItem, {'order_id': 900})]:
            for name in ('order_type', 'order_Type'):
                for value in (1, 2, '1', '2'):
                    self.assertEqual(int(value), model(**BODY, **extra, **{name: value}).order_type)
                for value in (0, 3, '3', 4, True, False, 2.0, None, 'x', '2.0', [], {}):
                    with self.subTest(model=model.__name__, name=name, value=value):
                        with self.assertRaises(ValidationError):
                            model(**BODY, **extra, **{name: value})
            for values in ({}, {'orderType': '3'}):
                with self.assertRaises(ValidationError):
                    model(**BODY, **extra, **values)

    def test_both_order_type_names_must_agree_and_validate_each_value(self):
        from pydantic import ValidationError
        for model, extra in [(api.EstimateInput, {}), (api.UserItem, {'order_id': 900})]:
            for value in (1, 2):
                request = model(**BODY, **extra, order_type=value, order_Type=str(value))
                self.assertEqual(value, request.order_type)
                self.assertNotIn('order_Type', request.model_dump())
            for current, legacy in ((1, 2), (2, 1), (1, True), (2, 'x'), (None, 2), (2, 2.0), (3, 3)):
                with self.subTest(model=model.__name__, current=current, legacy=legacy):
                    with self.assertRaises(ValidationError):
                        model(**BODY, **extra, order_type=current, order_Type=legacy)

    def test_openapi_documents_canonical_order_type(self):
        schemas = api.app.openapi()['components']['schemas']
        for name in ('EstimateInput', 'UserItem'):
            self.assertIn('order_type', schemas[name]['required'])
            self.assertIn('order_type', schemas[name]['properties'])
            self.assertNotIn('order_Type', schemas[name]['properties'])

    def test_estimate_requires_positive_passenger_count(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            api.EstimateInput(**dict(BODY, passenger_count=0), order_type=2)

    def test_both_express_endpoints_bypass_cruise_and_preserve_response_shapes(self):
        with patch.object(express, 'calc_tau', return_value=2):
            match = express.evaluate_express_candidate(candidate(), 2, 4, 3)
        with patch.object(api, 'resolve_dispatch_fence_id', return_value=8), \
             patch.object(api, 'match_express_vehicle', return_value=match) as select, \
             patch.object(api, 'generate_single_user_order_with_id') as cruise, \
             patch.object(api, 'optimize_batch') as optimize:
            estimate = asyncio.run(api.estimate_arrival(api.EstimateInput(**BODY, order_type='2')))
            plan = asyncio.run(api.plan_route(api.UserItem(**BODY, order_type=2, order_id=900)))
        self.assertEqual(0, json.loads(estimate.body)['code'])
        self.assertEqual(4, json.loads(estimate.body)['data']['estimatedArrivalTime'])
        self.assertIsInstance(json.loads(plan.body)['data'], list)
        self.assertEqual(2, select.call_count)  # 正式派单重新查资格和进度，不复用预估结果。
        self.assertEqual(900, select.call_args.kwargs['order_id'])
        cruise.assert_not_called()
        optimize.assert_not_called()

    def test_origin_departure_rechecked_between_estimate_and_dispatch(self):
        row = candidate()
        row['schedule'][0]['is_next'] = 0
        body = {**BODY, 'pickup_station': {'stationId': 1, 'location': '117.21,39.1'}}
        with patch.object(api, 'resolve_dispatch_fence_id', return_value=8), \
             patch.object(express, 'get_express_dispatch_candidates', return_value=[row]) as query, \
             patch.object(express, 'calc_tau', return_value=2):
            estimate = asyncio.run(api.estimate_arrival(api.EstimateInput(**body, order_type=2)))
            plan = asyncio.run(api.plan_route(api.UserItem(**body, order_type=2, order_id=900)))
            self.assertEqual(0, json.loads(estimate.body)['code'])
            self.assertEqual(0, json.loads(plan.body)['code'])
            row['schedule'][0]['leave_time'] = '2026-09-18 10:00:00'
            plan = asyncio.run(api.plan_route(api.UserItem(**body, order_type=2, order_id=901)))
            estimate = asyncio.run(api.estimate_arrival(api.EstimateInput(**body, order_type=2)))
        self.assertEqual(1, json.loads(plan.body)['code'])
        self.assertEqual(1, json.loads(estimate.body)['code'])
        self.assertEqual(4, query.call_count)

    def test_order_type_one_keeps_cruise_path(self):
        with patch.object(api, 'resolve_dispatch_fence_id', return_value=8), \
             patch.object(api, 'calc_tau', return_value=2), \
             patch.object(api, 'dispatch_cruise_order', side_effect=api.RouteUnavailable('offline')) as cruise, \
             patch.object(api, 'match_express_vehicle') as express_match:
            for name in ('order_type', 'order_Type'):
                for value in (1, '1'):
                    asyncio.run(api.estimate_arrival(api.EstimateInput(**BODY, **{name: value})))
                    asyncio.run(api.plan_route(api.UserItem(**BODY, **{name: value}, order_id=900)))
        self.assertEqual(8, cruise.call_count)
        self.assertTrue(all(call.args[1] == 8 for call in cruise.call_args_list))
        express_match.assert_not_called()

    def test_no_express_car_does_not_fall_back_to_cruise(self):
        with patch.object(api, 'resolve_dispatch_fence_id', return_value=8), \
             patch.object(api, 'match_express_vehicle', return_value=None), \
             patch.object(api, 'generate_single_user_order_with_id') as cruise:
            response = asyncio.run(api.estimate_arrival(api.EstimateInput(**BODY, order_type=2)))
        self.assertEqual(1, json.loads(response.body)['code'])
        cruise.assert_not_called()

    def test_data_source_failure_returns_business_failure(self):
        with patch.object(api, 'match_express_vehicle', side_effect=RuntimeError('offline')):
            response = api.express_dispatch_response(api.EstimateInput(**BODY, order_type=2), 8)
        self.assertEqual(1, json.loads(response.body)['code'])


if __name__ == '__main__':
    unittest.main()
