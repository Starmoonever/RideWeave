"""站杆订单：按 bus_order 读取、安排到站任务，订单和任务由后端保存。"""
import logging
import math
from copy import deepcopy
from schedule_visits import group_schedule_visits

from amap_client import amap_driving_route
from config import (
    STATION_CALL_MAX_TASK_DELAY,
    STATION_CALL_STOP_MINUTES,
    STATION_CALL_ETA_TIE_MINUTES,
)
from db_client import (
    get_near_buses, get_station_call_station, get_station_call_vehicle_state,
    get_station_call_order, is_pending_station_call,
    get_express_dispatch_candidates, get_station_call_fixed_tasks,
    get_station_call_car,
)
from express_dispatch import parse_position, evaluate_express_candidate, build_express_schedule
from vehicle_capacity import get_vehicle_capacity

logger = logging.getLogger(__name__)


class StationCallUnavailable(ValueError):
    """可向调用方展示的业务拒绝原因，diagnostics 为已检查车辆的排除原因。"""

    def __init__(self, message, diagnostics=None):
        super().__init__(message)
        self.diagnostics = diagnostics or []


class StationCallNoEligibleVehicle(StationCallUnavailable):
    """有效站杆订单本轮未匹配，可在后续调度轮次重试。"""


class RouteTimeUnavailable(RuntimeError):
    """真实驾车时间不可用，不能据此保证旧任务延后不超过阈值。"""


def make_travel_time_reader():
    """输出本次请求专用的驾车时间函数（分钟）；缓存有向路段及查询失败结果。"""
    cache = {}

    def travel_time(origin, destination):
        key = (tuple(origin), tuple(destination))
        if key[0] == key[1]:
            return 0.0
        if key not in cache:
            cache[key] = None
            try:
                route = amap_driving_route(origin=list(origin), destination=list(destination), strategy=0)
                paths = route.get("paths", []) if route else []
                minutes = float(paths[0]["duration"]) / 60.0
                if math.isfinite(minutes) and minutes >= 0:
                    cache[key] = minutes
            except Exception:
                logger.warning("站桩叫车驾车时间查询失败", exc_info=True)
        if cache[key] is None:
            raise RouteTimeUnavailable("驾车时间不可用")
        return cache[key]

    return travel_time


def _positive_int(value):
    number = int(value)
    if isinstance(value, bool) or number <= 0 or str(value).strip() != str(number):
        raise ValueError("编号或人数不是正整数")
    return number


def build_existing_stops(vehicle, state, *, enforce_capacity=True):
    """输出旧站点序列、每站服务后的在车人数和容量；数据矛盾时拒绝该车。

    同站且同站序视作一次访问，保留全部原任务 ID。只计算既有订单的上下车人数，
    不为本站桩呼叫虚构人数或下车事件。
    """
    if state.get("active_wait"):
        raise ValueError("车辆正在候客，剩余等待时间未知")
    capacity = (_positive_int(get_vehicle_capacity(vehicle)) if enforce_capacity
                else get_vehicle_capacity(vehicle))
    carry_id = state["carry_id"]
    rows = [row for row in deepcopy(state["schedule"])
            if carry_id is not None and row.get("carry_id") == carry_id]
    rows = [row for visit in group_schedule_visits(rows) for row in visit]
    stops = []
    for row in rows:
        if carry_id is None or row.get("carry_id") != carry_id:
            raise ValueError("存在不属于当前运载的未完成任务")
        if row.get("station_enabled_status") != 0 or row.get("station_status") not in (0, 1):
            raise ValueError("旧任务站点或任务状态无效")
        if row.get("leave_time") is not None and str(row["leave_time"]).strip():
            raise ValueError("未完成任务已有离站时间")
        station_id = _positive_int(row["station_id"])
        point = parse_position(row["location"])
        if stops and int(stops[-1]["rows"][0]["sort"]) == int(row["sort"]):
            if stops[-1]["point"] != point:
                raise ValueError("同一站点坐标不一致")
            stops[-1]["rows"].append(row)
            stops[-1]["current"] |= row["station_status"] == 1
        else:
            stops.append(dict(station_id=station_id, point=point, rows=[row],
                              current=row["station_status"] == 1, pickup=set(), dropoff=set()))
    if any(stop["current"] for stop in stops[1:]):
        arrived = [row for stop in stops if stop["current"] for row in stop["rows"]
                   if row["station_status"] == 1]
        details = '、'.join(f"任务{row['id']}/站点{row['station_id']}/站序{row['sort']}" for row in arrived)
        from dispatch_diagnostics import DataIssue
        raise DataIssue(f"运载{carry_id}站点状态异常：已到未离站点不在任务序列开头（{details}）；"
                        "请核对运载是否已结束，以及任务到站、离站状态",
                        [dict(table='bus_schedule_line', id=row['id'], stationId=row['station_id'],
                              sort=row['sort'], stationStatus=row['station_status'], leaveTime=row.get('leave_time'))
                         for row in arrived])

    order_rows = [row for row in state["orders"]
                  if carry_id is not None and row.get("carry_id") == carry_id]
    orders = {str(row["id"]): row for row in order_rows}
    if len(orders) != len(order_rows):
        raise ValueError("订单编号重复")
    active = {}
    for order_id, row in orders.items():
        if row["status"] == 0 and int(row["order_status"]) in (0, 1, 2, 3):
            if carry_id is None or row.get("carry_id") != carry_id:
                raise ValueError("活跃订单与当前运载不一致")
            pending_call = is_pending_station_call(row)
            if pending_call and int(row['order_status']) == 3:
                raise ValueError('已上车站杆订单缺少人数或下车站')
            active[order_id] = dict(row, pending_call=pending_call, count=None if pending_call else _positive_int(
                1 if row["passengers_number"] is None else row["passengers_number"]))
    # relate_order 决定本次站点访问执行哪个订单，不能只按站点 ID 猜测访问轮次。
    for stop in stops:
        related = {part.strip() for row in stop["rows"]
                   for part in str(row.get("relate_order") or "").split(",") if part.strip()}
        for order_id in related:
            if order_id not in orders:
                raise ValueError("旧任务关联的订单资料缺失")
            order = active.get(order_id)
            if order is None:
                continue
            if int(order["order_status"]) != 3 and stop["station_id"] == _positive_int(order["boarding_station_id"]):
                stop["pickup"].add(order_id)
            if not order['pending_call'] and stop["station_id"] == _positive_int(order["get_off_station_id"]):
                stop["dropoff"].add(order_id)

    onboard = {key for key, order in active.items() if int(order["order_status"]) == 3}
    picked, dropped = set(), set()
    load = sum(active[key]["count"] for key in onboard)
    initial_load = load
    if enforce_capacity and load > capacity:
        raise ValueError("车辆当前已超载")
    for stop in stops:
        # 同站先下后上，但未上车的订单不能在同一访问中提前下车。
        for key in stop["dropoff"]:
            if key not in onboard or key in dropped:
                raise ValueError("旧任务存在先下后上或重复下车")
            onboard.remove(key)
            dropped.add(key)
            load -= active[key]["count"]
        for key in stop["pickup"]:
            if key in picked or key in dropped or key in onboard:
                raise ValueError("旧任务存在重复上车")
            picked.add(key)
            if not active[key]['pending_call']:
                onboard.add(key)
                load += active[key]["count"]
        if load < 0 or (enforce_capacity and load > capacity):
            raise ValueError("既有任务沿途容量不满足")
        stop["load_after"] = load
    pending = {key for key, order in active.items() if int(order["order_status"]) != 3}
    expected_dropoffs = {key for key, row in active.items() if not row['pending_call']}
    if picked != pending or dropped != expected_dropoffs or onboard:
        raise ValueError("活跃订单缺少必要的上下车任务")
    return stops, initial_load, capacity


def evaluate_station_call_vehicle(vehicle, state, station, travel_time, *,
                                  max_delay=STATION_CALL_MAX_TASK_DELAY,
                                  stop_minutes=STATION_CALL_STOP_MINUTES,
                                  committed=False, require_free_seat=True):
    """枚举单个站桩访问的插入位置，输出全部可行方案；不改变旧任务相对顺序。"""
    roster = vehicle.get("roster") or {}
    if not committed and (not roster.get("available") or roster.get("locked") or roster.get("rosterType") != 1):
        raise ValueError("车辆未处于可接单的巡游排班")
    if vehicle.get("dispatch_fence_id") != station["fence_id"]:
        raise ValueError("车辆与站桩不在同一运营区")
    if not all(math.isfinite(value) and value >= 0 for value in (max_delay, stop_minutes)):
        raise ValueError("站桩叫车时间参数无效")
    origin = parse_position(vehicle["location"])
    target = parse_position(station["location"])
    stops, initial_load, capacity = build_existing_stops(vehicle, state)

    def timeline(sequence, call_index):
        now, point, call_eta = 0.0, origin, None
        arrivals = {}
        for index, (old_index, stop) in enumerate(sequence):
            if not (index == 0 and stop.get("current")):
                duration = float(travel_time(point, stop["point"]))
                if not math.isfinite(duration) or duration < 0:
                    raise RouteTimeUnavailable("驾车时间无效")
                now += duration
            if old_index is not None:
                arrivals[old_index] = now
            if index == call_index:
                call_eta = now
            # 老站点与站桩共站时，仍为站桩服务单独留出一段停站时间。
            now += stop_minutes * (int(old_index is not None) + int(index == call_index))
            point = stop["point"]
        return arrivals, now, call_eta

    base_sequence = list(enumerate(stops))
    base_arrivals, base_finish, _ = timeline(base_sequence, None)
    options = []
    # 当前已到站任务须先完成，不能在它前面插入其他站点。
    first_slot = 1 if stops and stops[0]["current"] else 0
    for slot in range(first_slot, len(stops) + 1):
        # 紧邻同站的插入由共站方案处理，避免人为重复访问同一站。
        if any(0 <= adjacent < len(stops) and stops[adjacent]["station_id"] == station["id"]
               for adjacent in (slot - 1, slot)):
            continue
        load = initial_load if slot == 0 else stops[slot - 1]["load_after"]
        call_stop = dict(station_id=station["id"], point=target, rows=[], current=False)
        options.append((base_sequence[:slot] + [(None, call_stop)] + base_sequence[slot:], slot, load))
    for index, stop in enumerate(stops):
        if stop["station_id"] == station["id"]:
            if stop["point"] != target:
                raise ValueError("站桩与旧任务中的同一站点坐标不一致")
            options.append((base_sequence, index, stop["load_after"]))

    plans = []
    for sequence, call_index, load in options:
        if require_free_seat and load >= capacity:
            continue
        try:
            arrivals, finish, eta = timeline(sequence, call_index)
        except RouteTimeUnavailable:
            continue  # 某条插入路段不可用，不影响其他已知路段的方案。
        delay = max([0.0] + [arrivals[i] - base_arrivals[i] for i in base_arrivals])
        if delay > max_delay + 1e-9:
            continue
        route = []
        for index, (old_index, stop) in enumerate(sequence):
            route.append({
                "sequence": index + 1, "stationId": stop["station_id"],
                "location": ",".join(str(n) for n in stop["point"]),
                "taskType": "station_call" if old_index is None else "existing",
                "stationCall": index == call_index,
                "estimatedArrivalTime": eta if old_index is None else arrivals[old_index],
                "existingTasks": [
                    {"id": row["id"], "sort": row["sort"], "relateOrder": row.get("relate_order"),
                     "stationStatus": row["station_status"], "isNext": row.get("is_next")}
                    for row in stop["rows"]
                ],
            })
        plans.append({
            "carId": int(vehicle["id"]), "plate": vehicle.get("plate"),
            "stationId": station["id"], "fenceId": station["fence_id"],
            "carryId": state["carry_id"], "estimatedArrivalTime": eta,
            "availableSeatsAtArrival": capacity - load,
            "maxExistingTaskDelay": delay, "addedRouteTime": max(finish - base_finish, 0.0),
            "callSequence": call_index + 1, "routePlan": route,
            "firstSort": min((int(row['sort']) for row in state['schedule']), default=state.get('next_sort', 1)),
        })
    return plans


def select_station_call_plan(plans, eta_tie_minutes=STATION_CALL_ETA_TIE_MINUTES):
    """输出最佳方案或 None；最早 ETA 附近先比新增用时，再比空座和旧任务延后。"""
    if not plans:
        return None
    fastest = min(plan["estimatedArrivalTime"] for plan in plans)
    shortlist = [plan for plan in plans if plan["estimatedArrivalTime"] <= fastest + eta_tie_minutes]
    return min(shortlist, key=lambda plan: (
        plan["addedRouteTime"], -plan["availableSeatsAtArrival"], plan["maxExistingTaskDelay"],
        plan["estimatedArrivalTime"], plan["carId"], plan["callSequence"],
    ))


def recommend_station_call(station_id):
    """读取真实站点、候选车辆和旧任务，输出只读推荐；无可行方案抛业务异常。"""
    station = get_station_call_station(station_id)
    if not station:
        raise StationCallUnavailable("站点不存在或已停用")
    try:
        station["id"] = _positive_int(station["id"])
        station["fence_id"] = _positive_int(station["fence_id"])
        position = parse_position(station["location"])
    except (TypeError, ValueError, KeyError, IndexError):
        raise StationCallUnavailable("站点缺少有效坐标或运营区") from None
    vehicles = get_near_buses(
        ",".join(str(n) for n in position), require_active_roster=True,
        required_fence_id=station["fence_id"],
    )
    if not vehicles:
        raise StationCallUnavailable("未获取到同运营区、未锁定且巡游排班有效的附近车辆")
    travel_time = make_travel_time_reader()
    plans, diagnostics = [], []
    for vehicle in vehicles:
        car_id = vehicle["id"]
        try:
            state = get_station_call_vehicle_state(car_id)
        except Exception:
            logger.exception("站桩叫车读取车辆 %s 任务失败", car_id)
            diagnostics.append({"carId": car_id, "reason": "车辆任务数据不可用"})
            continue
        try:
            options = evaluate_station_call_vehicle(vehicle, state, station, travel_time)
            plans.extend(options)
            if not options:
                diagnostics.append({"carId": car_id, "reason": "无到站后有空座、旧任务延后合规且驾车时间可用的插入方案"})
        except (ValueError, TypeError, KeyError, IndexError, OverflowError, RouteTimeUnavailable) as exc:
            logger.warning("站桩叫车排除车辆 %s: %s", car_id, exc)
            # 只展示明确的业务原因，避免把数据库字段/底层异常暴露给调用方。
            reason = str(exc) if isinstance(exc, (ValueError, RouteTimeUnavailable)) else "车辆任务数据不完整"
            diagnostics.append({"carId": car_id, "reason": reason})
    result = select_station_call_plan(plans)
    if result is None:
        raise StationCallUnavailable("未找到可前往站桩的合适车辆", diagnostics)
    logger.info("站桩 %s 推荐车辆 %s，ETA %.2f 分钟，旧任务最大延后 %.2f 分钟",
                station_id, result["carId"], result["estimatedArrivalTime"], result["maxExistingTaskDelay"])
    return result


def station_call_schedule_rows(plan, order_id):
    """把插入方案转为 bus_schedule_line 字段；原记录 ID、订单关联均保留。

    estimated_arrival_duration 为从本次计算起的分钟数，不是订单表的日期时间。
    只给站杆服务的那次访问追加订单关联，避免同站多次访问重复挂单。
    """
    rows = []
    old_sorts = [task['sort'] for stop in plan['routePlan'] for task in stop['existingTasks']]
    first_sort = min(old_sorts, default=plan.get('firstSort', 1))
    linked = False
    for stop in plan['routePlan']:
        tasks = stop['existingTasks'] or [dict(id=None, stationStatus=0, relateOrder=None)]
        for task in tasks:
            related = [part.strip() for part in str(task.get('relateOrder') or '').split(',') if part.strip()]
            if stop['stationCall'] and not linked:
                if str(order_id) not in related:
                    related.append(str(order_id))
                linked = True
            rows.append(dict(
                id=task['id'], car_id=plan['carId'], carry_id=plan['carryId'],
                station_id=stop['stationId'], relate_order=','.join(related) or None,
                sort=first_sort + len(rows), station_status=task['stationStatus'],
                is_next=0, status=0, leave_time=None,
                estimated_arrival_duration=stop['estimatedArrivalTime'],
            ))
    next_row = next((row for row in rows if row['station_status'] == 0), None)
    if next_row is not None:
        next_row['is_next'] = 1
    return rows


def dispatch_station_call_order(order_id, supplied=None, *, cruise_selector=None):
    """只读派车入口：数据库为准，重复调用已绑定订单不会换车或重复插入。"""
    order = get_station_call_order(order_id)
    if not order or order.get('status') != 0:
        raise StationCallUnavailable('站杆订单不存在或已删除')
    if str(order.get('order_channel')) != '3':
        raise StationCallUnavailable('该订单不是站杆渠道（order_channel=3）')
    if str(order.get('order_type')) not in ('1', '2'):
        raise StationCallUnavailable('order_type 必须为1（巡游）或2（固定线路）')
    if cruise_selector is not None and str(order['order_type']) != '1':
        raise StationCallUnavailable('路线重排选车接口仅支持巡游站杆订单；固定线路不能重排站序')
    if order.get('order_status') in (100, 101, 102):
        raise StationCallUnavailable('订单已取消')
    if order.get('order_status') not in (0, 1, 2):
        raise StationCallUnavailable('订单已上车、已结束或状态不明确，不能重新派车')
    for key, value in (supplied or {}).items():
        stored = order.get(key)
        if (value is None) != (stored is None) or (value is not None and str(value) != str(stored)):
            raise StationCallUnavailable(f'请求字段 {key} 与 bus_order 不一致，请刷新订单')
    try:
        station_id = _positive_int(order.get('boarding_station_id'))
        if order.get('passengers_number') is not None:
            _positive_int(order['passengers_number'])
        if order.get('get_off_station_id') is not None:
            _positive_int(order['get_off_station_id'])
    except (TypeError, ValueError, OverflowError):
        raise StationCallUnavailable('站杆订单的上车站、已填写人数或下车站无效') from None
    if not is_pending_station_call(order):
        raise StationCallUnavailable('该站杆订单已补全人数和终点，应按已绑定车辆补充乘车任务，不再派车')
    station = get_station_call_station(station_id)
    if not station or (order.get('fence_id') is not None and order['fence_id'] != station['fence_id']):
        raise StationCallUnavailable('上车站不可用或与订单运营区不一致')
    if order.get('car_id') is not None:
        if str(order['order_type']) == '2':
            if order.get('dispatch_id') is None:
                raise StationCallUnavailable('固定线路站杆订单缺少已绑定出车编号')
            schedule = get_station_call_fixed_tasks(order['dispatch_id'])
            if any(row['car_id'] != order['car_id'] for row in schedule):
                raise StationCallUnavailable('固定线路出车与订单车辆不一致')
        else:
            state = get_station_call_vehicle_state(order['car_id'])
            if order.get('carry_id') is None or state['carry_id'] != order['carry_id']:
                raise StationCallUnavailable('站杆订单绑定车辆的当前运载已变化，请后端核对')
            schedule = state['schedule']
        visits = [row for row in schedule
                  if str(order_id) in {part.strip() for part in str(row.get('relate_order') or '').split(',')}]
        if len(visits) != 1 or int(visits[0]['station_id']) != station_id:
            raise StationCallUnavailable('站杆订单已绑定车辆，但未找到唯一的未完成到站任务，请后端核对')
        return dict(id=order_id, order_type=int(order['order_type']), order_channel=3,
                    car_id=order['car_id'], carry_id=order['carry_id'], boarding_station_id=station_id,
                    passengers_number=order['passengers_number'], get_off_station_id=order['get_off_station_id'],
                    dispatch_id=order.get('dispatch_id'),
                    already_assigned=True, needs_completion=True, schedule_line_list=[])
    if order.get('carry_id') is not None or order.get('dispatch_id') is not None:
        raise StationCallUnavailable('订单已有运载或出车关联但缺少车辆，请后端核对')
    if str(order['order_type']) == '2':
        return dispatch_fixed_station_call(order, station)
    if cruise_selector is not None:
        return cruise_selector(order, station)
    plan = recommend_station_call(station_id)
    return dict(
        id=order_id, order_type=1, order_channel=3, car_id=plan['carId'], carry_id=plan['carryId'],
        boarding_station_id=station_id, passengers_number=order['passengers_number'],
        get_off_station_id=order['get_off_station_id'], fence_id=plan['fenceId'],
        estimated_arrival_duration=plan['estimatedArrivalTime'],
        available_seats_at_arrival=plan['availableSeatsAtArrival'],
        max_existing_task_delay=plan['maxExistingTaskDelay'], added_route_time=plan['addedRouteTime'],
        already_assigned=False, needs_completion=True,
        schedule_line_list=station_call_schedule_rows(plan, order_id),
    )


def dispatch_fixed_station_call(order, station):
    """固定线路只关联未来会停靠的上车站，不改站序、不推断未知终点方向。"""
    candidates = get_express_dispatch_candidates(station['id'], None, station['fence_id'],
                                                 exclude_order_id=order['id'])
    feasible = []
    for candidate in candidates:
        try:
            result = evaluate_express_candidate(candidate, station['id'], None, None, station_call_only=True)
            if result:
                feasible.append(result)
        except (KeyError, TypeError, ValueError, OverflowError, IndexError):
            logger.warning('固定线路站杆候选车辆资料无效：%s', candidate.get('car_id'))
    if not feasible:
        raise StationCallUnavailable('未找到未锁定、已出车、尚未经过站杆且有空位的固定线路车辆')
    match = min(feasible, key=lambda item: (item['pickup_eta'], item['car_id'], item['dispatch_id']))
    rows = []
    for row in build_express_schedule(match, order['id']):
        rows.append(dict(id=row['id'], car_id=row['carId'], carry_id=row['carryId'],
                         dispatch_id=row['dispatchId'], line_id=row['lineId'], station_id=row['stationId'],
                         sort=row['sort'], station_status=row['stationStatus'], is_next=row['isNext'],
                         status=row['status'], relate_order=row['relateOrder'], leave_time=row['leave_time'],
                         estimated_arrival_duration=row['time']))
    pickup = next(row for row in rows if row['id'] == match['pickup_id'])
    return dict(id=order['id'], order_type=2, order_channel=3, car_id=match['car_id'],
                carry_id=pickup['carry_id'], dispatch_id=match['dispatch_id'], line_id=match['line_id'],
                boarding_station_id=station['id'], passengers_number=order['passengers_number'],
                get_off_station_id=order['get_off_station_id'], fence_id=station['fence_id'],
                estimated_arrival_duration=match['pickup_eta'], already_assigned=False, needs_completion=True,
                schedule_line_list=rows)


def complete_station_call_order(supplied):
    """补全值以 Body 为准，原任务从数据库/Redis读取；只计算，不写库。"""
    from station_call_input import StationCallInput
    order = StationCallInput.model_validate(supplied).model_dump()
    order_id, car_id = order['id'], order['car_id']
    pickup_id, dropoff_id = order['boarding_station_id'], order['get_off_station_id']
    pickup = get_station_call_station(pickup_id)
    target = get_station_call_station(dropoff_id)
    if not pickup or not target or any(row['fence_id'] != order['fence_id'] for row in (pickup, target)):
        raise StationCallUnavailable('上下车站无效或不属于订单运营区')
    if any(abs(a - b) > 0.000001 for a, b in zip(parse_position(order['destination']), parse_position(target['location']))):
        raise StationCallUnavailable('destination 与下车站 location 不一致')
    if order['order_type'] == 2:
        return complete_fixed_station_call(order)
    vehicle = get_station_call_car(car_id)
    # Sort numbers are local to a carry. Historical carries and fixed-line
    # dispatch tasks must not enter this cruise completion's route validation.
    state = get_station_call_vehicle_state(car_id, current_carry_only=True)
    if not vehicle or vehicle['id'] != car_id or order['carry_id'] != state['carry_id']:
        raise StationCallUnavailable('原车辆或运载已变化，不能将补全订单分给其他车辆')
    if vehicle.get('dispatch_fence_id') != order['fence_id']:
        raise StationCallUnavailable('原车辆与订单不在同一运营区')
    bound = [row for row in state['orders'] if str(row['id']) == str(order_id)]
    if (len(bound) != 1 or bound[0].get('status') != 0 or
            bound[0].get('order_status') not in (0, 1, 2, 3) or
            bound[0].get('carry_id') != order['carry_id'] or
            str(bound[0].get('order_channel')) != '3' or str(bound[0].get('order_type')) != '1' or
            bound[0].get('boarding_station_id') != pickup_id):
        raise StationCallUnavailable('请求订单与原车辆的站杆任务绑定不一致或订单已结束')
    if bound[0].get('order_status') == 3 and order['order_status'] != 3:
        raise StationCallUnavailable('订单已上车，不能退回未上车状态')
    if state.get('active_wait') and int(state['active_wait']['station_id']) != pickup_id:
        raise StationCallUnavailable('车辆正在其他站点候客，暂不能计算补全路线')
    # Preserve persisted timing for the cruise objective, while replacing all
    # supplied completion values and the coordinates of the confirmed stations.
    order = dict(bound[0], **order, pickup_location=pickup['location'], dropoff_location=target['location'])
    state = deepcopy(state)
    state['orders'] = [dict(row, **order) if str(row['id']) == str(order_id) else row for row in state['orders']]
    # 重复调用只返回已完成关联，不重复插入。仍校验已有路线容量。
    related = lambda row: str(order_id) in {v.strip() for v in str(row.get('relate_order') or '').split(',')}
    existing = [row for row in state['schedule'] if related(row) and int(row['station_id']) == dropoff_id]
    if existing:
        validation_state = dict(state, active_wait=None)
        from vehicle_capacity import get_cruise_hard_capacity
        stops, initial, _ = build_existing_stops(vehicle, validation_state, enforce_capacity=False)
        hard_limit = get_cruise_hard_capacity(vehicle)
        if hard_limit is not None and max([initial] + [s['load_after'] for s in stops]) > hard_limit:
            raise StationCallUnavailable('已有路线超过车辆实际载客上限')
        return dict(id=order_id, car_id=car_id, carry_id=order['carry_id'], needs_completion=False,
                    already_completed=True, schedule_line_list=[])
    arrived = [row for row in state['schedule'] if row['station_status'] == 1]
    if order['order_status'] != 3 and not any(
        int(row['station_id']) == pickup_id and related(row) for row in arrived
    ):
        raise StationCallUnavailable('车辆尚未到达该订单上车站，不能补充到站乘车任务')
    from station_call_selection import complete_cruise_station_route
    try:
        return complete_cruise_station_route(vehicle, state, order, target, make_travel_time_reader())
    except ValueError as exc:
        raise StationCallUnavailable(str(exc)) from exc


def complete_fixed_station_call(order):
    """原出车上补充固定线路下车站；到站后才校验完整 OD，不能换车或改站序。"""
    pickup = get_station_call_station(order['boarding_station_id'])
    if not pickup or (order.get('fence_id') is not None and order['fence_id'] != pickup['fence_id']):
        raise StationCallUnavailable('固定线路上车站与订单运营区不一致')
    # 这是已承诺到站订单的补全，不是接新单；不重新应用运力锁定资格筛选。
    candidates = get_express_dispatch_candidates(
        order['boarding_station_id'], order['get_off_station_id'], pickup['fence_id'],
        exclude_order_id=order['id'], check_roster=False,
    )
    for candidate in candidates:
        if candidate['car_id'] != order['car_id'] or candidate['dispatch_id'] != order.get('dispatch_id'):
            continue
        match = evaluate_express_candidate(candidate, order['boarding_station_id'], order['get_off_station_id'],
                                           order['passengers_number'], committed=True)
        if match is None:
            continue
        station = next(row for row in match['schedule'] if row['id'] == match['pickup_id'])
        if station['station_status'] != 1 or str(order['id']) not in {
            part.strip() for part in str(station.get('relate_order') or '').split(',')
        }:
            continue
        rows = build_express_schedule(match, order['id'])
        result = []
        for row in rows:
            result.append(dict(id=row['id'], car_id=row['carId'], carry_id=row['carryId'],
                               dispatch_id=row['dispatchId'], line_id=row['lineId'], station_id=row['stationId'],
                               sort=row['sort'], station_status=row['stationStatus'], is_next=row['isNext'],
                               status=row['status'], relate_order=row['relateOrder'], leave_time=row['leave_time'],
                               estimated_arrival_duration=row['time']))
        return dict(id=order['id'], order_type=2, order_channel=3, car_id=order['car_id'],
                    dispatch_id=order['dispatch_id'], needs_completion=False, schedule_line_list=result)
    raise StationCallUnavailable('原固定线路车辆尚未到站，或补全后目的站方向、站序、容量不满足要求')
