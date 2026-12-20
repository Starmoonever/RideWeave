"""站桩叫车离线测试：不访问真实数据库、Redis 或高德，不增加测试依赖。"""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import importlib
import json
import unittest
from unittest.mock import MagicMock, patch

with patch("pymysql.connect", side_effect=OSError("offline")):
    db = importlib.import_module("db_client")
    dispatch = importlib.import_module("station_call_dispatch")
    api = importlib.import_module("api_new")


def point(station_id):
    return [round(117 + station_id / 100, 6), 39.0]


def location(station_id):
    return ",".join(str(n) for n in point(station_id))


def station(station_id=2):
    return dict(id=station_id, fence_id=9, location=location(station_id), name="测试站桩")


def completion_body(**updates):
    """Current HTTP completion contract; no production data access."""
    body = dict(id=201, order_type=1, order_channel=3, boarding_station_id=2,
                get_off_station_id=3, passengers_number=2, destination=location(3),
                fence_id=9, car_id=1, carry_id=7, order_status=1, status=0)
    body.update(updates)
    return body


def car(car_id=1, position=0, capacity=4, standing=0):
    return dict(id=car_id, plate=f"测试{car_id}", location=location(position), seat_num=capacity,
                standing_capacity=standing,  # 原路线边界用零站位；新增测试单独覆盖默认 10 人。
                dispatch_fence_id=9, roster=dict(available=True, locked=False, rosterType=1))


def order(order_id=100, pickup=None, dropoff=3, count=2, onboard=False):
    pickup = (-1 if onboard else 1) if pickup is None else pickup
    return dict(id=order_id, carry_id=7, boarding_station_id=pickup, get_off_station_id=dropoff,
                passengers_number=count, order_status=3 if onboard else 1, status=0,
                order_time=datetime.now(timezone.utc), boarding_time=datetime.now(timezone.utc) if onboard else None,
                pickup_location=location(pickup), dropoff_location=location(dropoff), _ready=0)


def stop(station_id, sort, related="100", current=False):
    return dict(id=10 + sort, carry_id=7, station_id=station_id, sort=sort,
                station_status=int(current), station_enabled_status=0, is_next=int(sort == 1),
                leave_time=None, relate_order=related, location=location(station_id))


def state(orders=None, schedule=None, carry_id=7):
    return dict(carry_id=carry_id, orders=orders or [], schedule=schedule or [], active_wait=None)


def travel(origin, destination):
    """每相邻测试站行驶一分钟，实际测试无地图请求。"""
    return round(abs(destination[0] - origin[0]) * 100, 6)


class StationCallRoutingTests(unittest.TestCase):
    def evaluate(self, vehicle=None, snapshot=None, target=None, **options):
        return dispatch.evaluate_station_call_vehicle(
            vehicle or car(), snapshot or state(), target or station(), travel, **options)

    def test_idle_bus_direct_eta_without_fake_order(self):
        result = self.evaluate(snapshot=state(carry_id=None))[0]
        self.assertEqual(2, result["estimatedArrivalTime"])
        self.assertEqual(4, result["availableSeatsAtArrival"])
        self.assertEqual([], result["routePlan"][0]["existingTasks"])
        self.assertEqual("station_call", result["routePlan"][0]["taskType"])
        self.assertNotIn("passenger_count", result)
        self.assertEqual(0, result["maxExistingTaskDelay"])

    def test_busy_bus_insertion_preserves_old_tasks_and_accounts_for_stops(self):
        snapshot = state([order()], [stop(1, 1), stop(3, 2)])
        saved = deepcopy(snapshot)
        results = self.evaluate(snapshot=snapshot)
        inserted = next(plan for plan in results if plan["callSequence"] == 2)
        self.assertEqual(2.5, inserted["estimatedArrivalTime"])
        self.assertEqual(0.5, inserted["maxExistingTaskDelay"])
        self.assertEqual(0.5, inserted["addedRouteTime"])
        self.assertEqual([1, 2, 3], [item["stationId"] for item in inserted["routePlan"]])
        for result in results:
            self.assertEqual([11, 12], [old["id"] for visit in result["routePlan"] for old in visit["existingTasks"]])
        self.assertEqual(saved, snapshot)

    def test_full_bus_can_serve_after_existing_passengers_get_off(self):
        snapshot = state([order(dropoff=1, onboard=True)], [stop(1, 1)])
        plans = self.evaluate(vehicle=car(capacity=2), snapshot=snapshot)
        self.assertEqual(1, len(plans))
        self.assertEqual(2.5, plans[0]["estimatedArrivalTime"])
        self.assertEqual(2, plans[0]["availableSeatsAtArrival"])
        self.assertEqual(2, plans[0]["callSequence"])

    def test_pending_passengers_count_at_call_not_just_current_load(self):
        plans = self.evaluate(vehicle=car(capacity=2), snapshot=state([order()], [stop(1, 1), stop(3, 2)]))
        self.assertTrue(plans)
        self.assertNotIn(2, [plan["callSequence"] for plan in plans])

    def test_delay_limit_rejects_early_insertion_but_can_visit_after_old_route(self):
        plans = self.evaluate(snapshot=state([order()], [stop(1, 1), stop(3, 2)]), max_delay=0.49)
        self.assertEqual([3], [plan["callSequence"] for plan in plans])
        self.assertEqual(0, plans[0]["maxExistingTaskDelay"])

    def test_exact_delay_boundary_allowed(self):
        plans = self.evaluate(snapshot=state([order()], [stop(1, 1), stop(3, 2)]), max_delay=0.5)
        self.assertIn(2, [plan["callSequence"] for plan in plans])

    def test_shared_stop_uses_existing_visit_and_includes_call_service_time(self):
        plans = self.evaluate(snapshot=state([order()], [stop(1, 1), stop(3, 2)]), target=station(1))
        shared = next(plan for plan in plans if plan["callSequence"] == 1)
        self.assertEqual(2, len(shared["routePlan"]))
        self.assertTrue(shared["routePlan"][0]["stationCall"])
        self.assertEqual("existing", shared["routePlan"][0]["taskType"])
        self.assertEqual(0.5, shared["maxExistingTaskDelay"])

    def test_arrived_stop_must_remain_first(self):
        snapshot = state([order()], [stop(1, 1, current=True), stop(3, 2)])
        plans = self.evaluate(vehicle=car(position=1), snapshot=snapshot)
        self.assertTrue(plans)
        self.assertTrue(all(plan["routePlan"][0]["stationId"] == 1 for plan in plans))
        shared = self.evaluate(vehicle=car(position=1), snapshot=snapshot, target=station(1))
        self.assertEqual(0, dispatch.select_station_call_plan(shared)["estimatedArrivalTime"])

    def test_same_stop_dropoff_before_pickup(self):
        snapshot = state([order(onboard=True, dropoff=1), order(101, pickup=1, count=1)],
                         [stop(1, 1, "100,101"), stop(3, 2, "101")])
        plans = self.evaluate(vehicle=car(capacity=2), snapshot=snapshot, target=station(1))
        shared = next(plan for plan in plans if plan["callSequence"] == 1)
        self.assertEqual(1, shared["availableSeatsAtArrival"])

    def test_duplicate_boarding_rows_are_rejected_even_at_same_station(self):
        snapshot = state([order(count=3)], [stop(1, 1), stop(1, 2), stop(3, 3)])
        with self.assertRaisesRegex(ValueError, '重复上车'):
            dispatch.build_existing_stops(car(), snapshot)

    def test_distinct_orders_at_same_station_preserve_original_row_ids(self):
        snapshot = state([order(count=1), order(101, count=1)],
                         [stop(1, 1, '100'), dict(stop(1, 1, '101'), id=12),
                          dict(stop(3, 2, '100,101'), id=13)])
        stops, _, _ = dispatch.build_existing_stops(car(), snapshot)
        self.assertEqual([11, 12], [row['id'] for row in stops[0]['rows']])
        self.assertEqual(2, stops[0]['load_after'])

    def test_cancelled_order_does_not_consume_seats(self):
        cancelled = order(count=99)
        cancelled["order_status"] = 102
        stops, initial, _ = dispatch.build_existing_stops(car(), state([cancelled], [stop(1, 1)]))
        self.assertEqual(0, initial)
        self.assertEqual(0, stops[0]["load_after"])

    def test_roster_lock_fixed_roster_and_other_fence_rejected(self):
        for changes in (dict(available=False), dict(locked=True), dict(rosterType=2)):
            vehicle = car()
            vehicle["roster"].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.evaluate(vehicle=vehicle)
        vehicle = car()
        vehicle["dispatch_fence_id"] = 10
        with self.assertRaises(ValueError):
            self.evaluate(vehicle=vehicle)

    def test_corrupt_or_incomplete_existing_route_rejected(self):
        snapshots = [
            state([order()], []),
            state([order()], [stop(3, 1), stop(1, 2)]),
            state([order()], [stop(1, 1), stop(3, 2), stop(4, 3, ""), stop(3, 4)]),
            state([], [stop(1, 1, "missing")]),
            state([order(count=5)], [stop(1, 1), stop(3, 2)]),
            state([order(onboard=True, count=5)], [stop(3, 1)]),
            state([order()], [stop(1, 1), stop(3, 1)]),
            state([order()], [stop(1, 1), stop(3, 2, current=True)]),
        ]
        for snapshot in snapshots:
            with self.subTest(snapshot=snapshot), self.assertRaises(ValueError):
                self.evaluate(snapshot=snapshot)

    def test_unknown_current_wait_is_not_treated_as_zero(self):
        snapshot = state()
        snapshot["active_wait"] = {"id": 1, "station_id": 1}
        with self.assertRaisesRegex(ValueError, "候客"):
            self.evaluate(snapshot=snapshot)

    def test_bad_coordinates_and_missing_capacity_rejected(self):
        for change in ({"location": "invalid"}, {"seat_num": None}, {"seat_num": -1}):
            vehicle = dict(car(), **change)
            with self.subTest(change=change), self.assertRaises((ValueError, TypeError)):
                self.evaluate(vehicle=vehicle)

    def test_map_failure_on_one_insertion_can_use_another(self):
        snapshot = state([order()], [stop(1, 1), stop(3, 2)])
        def partial(origin, destination):
            if origin == point(0) and destination == point(2):
                raise dispatch.RouteTimeUnavailable("offline")
            return travel(origin, destination)
        plans = dispatch.evaluate_station_call_vehicle(car(), snapshot, station(), partial)
        self.assertTrue(plans)
        self.assertNotIn(1, [plan["callSequence"] for plan in plans])


class StationCallSelectionTests(unittest.TestCase):
    def plan(self, car_id, eta, added, seats):
        return dict(carId=car_id, estimatedArrivalTime=eta, addedRouteTime=added,
                    availableSeatsAtArrival=seats, maxExistingTaskDelay=0, callSequence=1)

    def test_earliest_arrival_has_priority_outside_tie_window(self):
        chosen = dispatch.select_station_call_plan([self.plan(1, 2, 5, 1), self.plan(2, 3, 0, 20)])
        self.assertEqual(1, chosen["carId"])

    def test_near_tie_prefers_less_detour_then_more_free_seats(self):
        plans = [self.plan(1, 2, 2, 4), self.plan(2, 2.5, 1, 2), self.plan(3, 2.4, 1, 3)]
        self.assertEqual(3, dispatch.select_station_call_plan(plans)["carId"])

    def test_no_feasible_plan(self):
        self.assertIsNone(dispatch.select_station_call_plan([]))


class StationCallMapTests(unittest.TestCase):
    def test_seconds_to_minutes_and_request_local_directional_cache(self):
        with patch.object(dispatch, "amap_driving_route", return_value={"paths": [{"duration": "120"}]}) as amap:
            reader = dispatch.make_travel_time_reader()
            self.assertEqual(2, reader(point(1), point(2)))
            self.assertEqual(2, reader(point(1), point(2)))
            self.assertEqual(2, reader(point(2), point(1)))
            self.assertEqual(0, reader(point(1), point(1)))
            self.assertEqual(2, amap.call_count)
            dispatch.make_travel_time_reader()(point(1), point(2))
            self.assertEqual(3, amap.call_count)

    def test_unavailable_map_never_falls_back_to_straight_line_time(self):
        for response in (None, {"paths": []}, {"paths": [{"distance": "100"}]},
                         {"paths": [{"duration": "nan"}]}, {"paths": [{"duration": -1}]}):
            with self.subTest(response=response), patch.object(dispatch, "amap_driving_route", return_value=response) as amap:
                reader = dispatch.make_travel_time_reader()
                for _ in range(2):
                    with self.assertRaises(dispatch.RouteTimeUnavailable):
                        reader(point(0), point(1))
                self.assertEqual(1, amap.call_count)


class StationCallServiceTests(unittest.TestCase):
    def setUp(self):
        self.patchers = [
            patch.object(dispatch, "get_station_call_station", return_value=station()),
            patch.object(dispatch, "get_near_buses", return_value=[car()]),
            patch.object(dispatch, "get_station_call_vehicle_state", return_value=state()),
            patch.object(dispatch, "make_travel_time_reader", return_value=travel),
        ]
        self.station_db, self.near, self.snapshot, self.reader = [p.start() for p in self.patchers]
        for p in self.patchers:
            self.addCleanup(p.stop)

    def test_uses_authoritative_station_and_cruise_filter(self):
        result = dispatch.recommend_station_call(2)
        self.assertEqual(1, result["carId"])
        self.station_db.assert_called_once_with(2)
        self.near.assert_called_once_with(location(2), require_active_roster=True, required_fence_id=9)

    def test_bad_station_never_queries_vehicles(self):
        for value in (None, dict(station(), fence_id=None), dict(station(), location="bad")):
            self.station_db.return_value = value
            with self.assertRaises(dispatch.StationCallUnavailable):
                dispatch.recommend_station_call(2)
        self.near.assert_not_called()

    def test_no_eligible_candidates(self):
        self.near.return_value = []
        with self.assertRaises(dispatch.StationCallUnavailable):
            dispatch.recommend_station_call(2)
        self.snapshot.assert_not_called()

    def test_state_read_failure_never_becomes_empty_vehicle(self):
        self.snapshot.side_effect = RuntimeError("offline")
        with self.assertRaises(dispatch.StationCallUnavailable) as error:
            dispatch.recommend_station_call(2)
        self.assertEqual("车辆任务数据不可用", error.exception.diagnostics[0]["reason"])

    def test_bad_vehicle_does_not_exclude_other_healthy_candidates(self):
        self.near.return_value = [car(), car(2, position=1)]
        self.snapshot.side_effect = [RuntimeError("offline"), state()]
        self.assertEqual(2, dispatch.recommend_station_call(2)["carId"])


class StationCallDatabaseTests(unittest.TestCase):
    def connection(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        return connection, cursor

    def test_station_lookup_is_parameterized_read_only(self):
        connection, cursor = self.connection()
        cursor.fetchone.return_value = station()
        with patch.object(db, "get_mysql_connection", return_value=connection):
            self.assertEqual(2, db.get_station_call_station(2)["id"])
        sql, params = cursor.execute.call_args.args
        self.assertTrue(sql.lstrip().startswith("SELECT"))
        self.assertEqual((2,), params)
        connection.close.assert_called_once()
        connection.commit.assert_not_called()

    def test_snapshot_preserves_pending_and_onboard_orders_and_old_task_ids(self):
        connection, cursor = self.connection()
        cursor.fetchone.side_effect = [{"id": 7}, None]
        cursor.fetchall.side_effect = [[order()], [stop(1, 1), stop(3, 2)]]
        with patch.object(db, "get_mysql_connection", return_value=connection):
            result = db.get_station_call_vehicle_state(1)
        self.assertEqual(7, result["carry_id"])
        self.assertEqual(100, result["orders"][0]["id"])
        self.assertEqual([11, 12], [row["id"] for row in result["schedule"]])
        self.assertTrue(all(call.args[0].lstrip().startswith("SELECT") for call in cursor.execute.call_args_list))
        connection.rollback.assert_called_once()
        connection.close.assert_called_once()
        connection.commit.assert_not_called()

    def test_missing_connection_and_query_failure_raise(self):
        with patch.object(db, "get_mysql_connection", return_value=None):
            for func in (db.get_station_call_station, db.get_station_call_vehicle_state):
                with self.assertRaises(RuntimeError):
                    func(1)
        connection, cursor = self.connection()
        cursor.execute.side_effect = RuntimeError("offline")
        with patch.object(db, "get_mysql_connection", return_value=connection), self.assertRaises(RuntimeError):
            db.get_station_call_vehicle_state(1)
        connection.rollback.assert_called_once()
        connection.close.assert_called_once()


async def http_post(body, path="/station-call/complete-info"):
    """直接驱动 ASGI 应用，覆盖真实 JSON 校验与响应，无需 httpx 或监听端口。"""
    received = False
    messages = []
    async def receive():
        nonlocal received
        if received:
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}
    async def send(message):
        messages.append(message)
    await api.app(dict(type="http", asgi={"version": "3.0"}, http_version="1.1", method="POST",
                       scheme="http", path=path, raw_path=path.encode(), query_string=b"",
                       root_path="", headers=[(b"content-type", b"application/json")],
                       client=("127.0.0.1", 10000), server=("test", 80)), receive, send)
    status_code = next(m["status"] for m in messages if m["type"] == "http.response.start")
    result = json.loads(b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body"))
    return status_code, result


class StationCallApiTests(unittest.TestCase):
    def test_complete_body_success_and_camel_case_schedule(self):
        for body in (completion_body(id=31), completion_body(id='31')):
            with self.subTest(body=body), patch.object(api, 'complete_station_call_order',
                    return_value={'schedule_line_list': [{'car_id': 8, 'station_id': 3}]}) as match:
                status_code, result = asyncio.run(http_post(body))
                self.assertEqual(200, status_code)
                self.assertEqual({'code': 0, 'msg': '操作成功',
                                  'data': [{'carId': 8, 'stationId': 3}]}, result)
                match.assert_called_once_with(api.StationCallInput.model_validate(body).model_dump())

    def test_removed_endpoint_is_404_and_absent_from_openapi(self):
        for body in ({'stationId': 31}, {'id': 201}):
            self.assertEqual(404, asyncio.run(http_post(body, '/station-call'))[0])
        paths = api.app.openapi()['paths']
        self.assertNotIn('/station-call', paths)
        self.assertIn('/station-call/select-vehicle', paths)
        self.assertIn('/station-call/complete-info', paths)
        self.assertIn('/cancel-order', paths)

    def test_invalid_body_returns_422_before_dispatch(self):
        bodies = [{}, {"stationId": 0}, {"stationId": -1}, {"stationId": True},
                  {"stationId": 1.5}, {"stationId": None}, {"stationId": "unknown"},
                  {"stationId": 31, "order_type": 3}, {"stationId": 31, "passenger_count": 1}]
        with patch.object(api, "complete_station_call_order") as match:
            for body in bodies:
                with self.subTest(body=body):
                    self.assertEqual(422, asyncio.run(http_post(body))[0])
            match.assert_not_called()

    def test_completion_failure_returns_business_reason(self):
        error = dispatch.StationCallUnavailable("补全后容量不足")
        with patch.object(api, "complete_station_call_order", side_effect=error):
            code, result = asyncio.run(http_post(completion_body(id=31)))
        self.assertEqual(200, code)
        self.assertEqual(1, result["code"])
        self.assertEqual("补全后容量不足", result["msg"])

    def test_infrastructure_failure_is_not_exposed_as_success(self):
        with patch.object(api, "complete_station_call_order", side_effect=RuntimeError("private database details")):
            _, result = asyncio.run(http_post(completion_body(id=31)))
        self.assertEqual(1, result["code"])
        self.assertNotIn("private", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
