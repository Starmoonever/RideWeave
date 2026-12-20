"""快线派单：验证正在执行的固定站序，选预计最早到达的合格车辆，不重排线路。"""
import logging
import math
import re
from collections import defaultdict
from copy import deepcopy
from schedule_visits import group_schedule_visits

from db_client import get_express_dispatch_candidates
from distance_calculator import calc_tau
from vehicle_capacity import get_vehicle_capacity

logger = logging.getLogger(__name__)


def _has_departed(station):
    """离站时间为 NULL、空字符串或空白时，视为尚未离站。"""
    leave_time = station.get("leave_time")
    return leave_time is not None and bool(str(leave_time).strip())


def parse_position(value):
    """输出 [经度, 纬度]；兼容 Redis 坐标的整数/小数后缀，无效坐标抛 ValueError。"""
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if isinstance(value, str):
        value = value.strip().strip('\"\'')
        # Redis 后缀可为小数（例如 -198.8800048828125），不属于经纬度。
        match = re.fullmatch(r'([+-]?\d+(?:\.\d+)?),\s*([+-]?\d+(?:\.\d+)?)(?:-\d+(?:\.\d+)?)?', value)
        if not match:
            raise ValueError("车辆/站点坐标格式无效")
        point = [float(match[1]), float(match[2])]
    else:
        point = [float(value[0]), float(value[1])]
    if not all(math.isfinite(n) for n in point) or not (-180 <= point[0] <= 180 and -90 <= point[1] <= 90):
        raise ValueError("车辆/站点坐标超出范围")
    return point


def _loop_cycle(template, station_ids):
    """Return the next cycle and the offset of its terminus in the original template."""
    by_direction = defaultdict(list)
    for row in template:
        by_direction[row["direction"]].append(row)
    continuations = {}
    for rows in by_direction.values():
        rows.sort(key=lambda row: int(row["sort"]))
        ids = [int(row["station_id"]) for row in rows]
        if len(ids) > 1 and ids[0] == ids[-1]:
            rows = rows[:-1]
            ids = ids[:-1]
        if len(set(ids)) < 2:
            continue
        for offset, station_id in enumerate(ids):
            if station_id != station_ids[0]:
                continue
            if any(actual != ids[(offset + index) % len(ids)] for index, actual in enumerate(station_ids)):
                continue
            phase = (offset + len(station_ids)) % len(ids)
            cycle = rows[phase:] + rows[:phase]
            terminal_offset = (-phase) % len(ids)
            signature = (tuple(int(row["station_id"]) for row in cycle), terminal_offset)
            continuations[signature] = (cycle, terminal_offset)
    return next(iter(continuations.values())) if len(continuations) == 1 else ([], None)


def _append_loop_visits(schedule, cycle, target_length, first_remaining):
    """Append proposed station visits, using temporary IDs only inside the solver."""
    original_length = len(schedule)
    last_sort = int(schedule[-1]["sort"])
    temporary_id = min(0, *(int(row["id"]) for visit in schedule for row in visit["source_rows"]))
    for index in range(original_length, target_length):
        step = index - original_length
        stop = cycle[step % len(cycle)]
        row = dict(id=temporary_id - step - 1, sort=last_sort + step + 1, station_id=stop["station_id"],
                   location=stop["location"], status=0, station_status=0, leave_time=None,
                   is_next=int(index == first_remaining), _loop_extension=True)
        schedule.append(dict(row, source_rows=[row]))


def evaluate_express_candidate(candidate, pickup_station_id, dropoff_station_id, passenger_count,
                               *, station_call_only=False, committed=False):
    """输出带预计时间的可行车辆，或 None。站点 ID 和站序以数据库为准。"""
    roster = candidate.get("roster", {})
    if not committed and (not roster.get("available") or roster.get("locked")):
        return None
    if not committed and int(roster.get("lineId", -1)) != int(candidate["line_id"]):
        return None
    capacity = get_vehicle_capacity(candidate)
    reserved = int(candidate["reserved_count"])
    if candidate.get('invalid_onboard') or reserved < 0:
        return None
    if station_call_only:
        if reserved >= capacity:
            return None
    elif passenger_count < 1 or reserved + passenger_count > capacity:
        return None

    rows = [row for row in deepcopy(candidate["schedule"])
            if row.get("dispatch_id") == candidate["dispatch_id"]
            and row.get("line_id") == candidate["line_id"]]
    schedule = []
    for visit in group_schedule_visits(rows):
        first = visit[0]
        if any(row.get("station_enabled_status") != 0
               or row["station_status"] != first["station_status"]
               or row.get("leave_time") != first.get("leave_time")
               or parse_position(row["location"]) != parse_position(first["location"])
               for row in visit):
            return None
        schedule.append(dict(first, is_next=int(any(row.get("is_next") == 1 for row in visit)),
                             source_rows=visit))
    if not schedule:
        return None
    if any(row.get("station_enabled_status") != 0 or row.get("station_status") not in (0, 1)
           for row in schedule):
        return None
    visited = [idx for idx, row in enumerate(schedule)
               if row["station_status"] == 1 or _has_departed(row)]
    next_indices = [idx for idx, row in enumerate(schedule) if row.get("is_next") == 1]
    if len(next_indices) > 1:
        return None
    next_index = next_indices[0] if next_indices else None
    latest = max(visited, default=-1)
    first_remaining = latest + 1 if latest < 0 or _has_departed(schedule[latest]) else latest
    original_length = len(schedule)
    # bus_line.is_loop 的字典中 0 表示环线、1 表示非环线。
    is_loop = candidate.get("is_loop") in (0, "0")
    pickup_station_id = int(pickup_station_id)
    dropoff_station_id = None if station_call_only else int(dropoff_station_id)
    if pickup_station_id == dropoff_station_id:
        return None
    pickup_end = None
    if is_loop and not station_call_only and not committed:
        cycle, terminal_offset = _loop_cycle(candidate.get("loop_template", ()), [int(row["station_id"]) for row in schedule])
        if cycle:
            cycle_ids = {int(row["station_id"]) for row in cycle}
            if not {pickup_station_id, dropoff_station_id} <= cycle_ids:
                return None
            first_ahead = next_index if latest < 0 and next_index is not None else first_remaining
            pickup_end = first_ahead + len(cycle)
            # In the longest case both the dropoff and the following terminus are
            # almost a full cycle past their preceding visit.
            _append_loop_visits(schedule, cycle, pickup_end + 2 * (len(cycle) - 1), first_remaining)
    station_ids = [int(row["station_id"]) for row in schedule]
    pickup_indices = [index for index, station_id in enumerate(station_ids[:pickup_end]) if station_id == pickup_station_id]
    dropoff_indices = [index for index, station_id in enumerate(station_ids) if station_id == dropoff_station_id]
    if not pickup_indices or (not is_loop and (len(pickup_indices) > 1 or len(dropoff_indices) > 1)):
        return None
    for pickup_index in pickup_indices:
        pickup = schedule[pickup_index]
        if pickup_index < first_remaining or _has_departed(pickup):
            continue
        start_index = first_remaining
        # 首站尚未离站时，允许 is_next 未初始化或指向第二站。
        if pickup_index != 0:
            if latest < 0 and next_index is None:
                continue  # 出车进度不明确，不将整条线路默认为尚未经过。
            if next_index is not None:
                if latest >= 0 and not latest <= next_index <= latest + 1:
                    continue
                if pickup_index < next_index and pickup["station_status"] == 0:
                    continue
                if latest < 0:
                    start_index = next_index
        if station_call_only:
            if pickup_index == len(schedule) - 1:
                continue
            dropoff_index = None
        else:
            dropoff_index = next((index for index in dropoff_indices if index > pickup_index), None)
            if dropoff_index is None:
                continue
        break
    else:
        return None
    if len(schedule) > original_length:
        end = original_length
        if dropoff_index >= original_length:
            # Finish the added lap even after this passenger leaves. The terminus
            # is the template's first visit, not the first row of the rotated cycle.
            to_terminal = (terminal_offset - (dropoff_index - original_length)) % len(cycle)
            end = dropoff_index + to_terminal + 1
        schedule = schedule[:end]

    position = parse_position(candidate["location"])
    previous = position
    elapsed = 0.0
    times = {}
    for index in range(start_index, len(schedule)):
        row = schedule[index]
        point = parse_position(row["location"])
        at_station = index == latest and row["station_status"] == 1 and not _has_departed(row)
        duration = 0.0 if at_station or point == previous else float(calc_tau(previous, point))
        if not math.isfinite(duration) or duration < 0:
            return None
        elapsed += duration
        for source in row["source_rows"]:
            times[source["id"]] = elapsed
        previous = point
    return {
        **candidate, "schedule": [source for row in schedule[start_index:] for source in row["source_rows"]],
        "pickup_id": pickup["id"], "dropoff_id": None if dropoff_index is None else schedule[dropoff_index]["id"],
        "pickup_eta": times[pickup["id"]], "times": times, "position": position,
    }


def match_express_vehicle(pickup_station_id, dropoff_station_id, passenger_count,
                          required_fence_id, order_id=None, *, line_id=None):
    """输出预计最早到达的快线候选车辆；无车返回 None，数据源失败向上抛出。"""
    candidates = get_express_dispatch_candidates(
        pickup_station_id, dropoff_station_id, required_fence_id, exclude_order_id=order_id,
    )
    feasible = []
    for candidate in candidates:
        try:
            if line_id is not None and int(candidate["line_id"]) != line_id:
                continue
            result = evaluate_express_candidate(
                candidate, pickup_station_id, dropoff_station_id, passenger_count,
            )
            if result is not None:
                feasible.append(result)
        except (KeyError, TypeError, ValueError, OverflowError, IndexError) as exc:
            logger.warning("快线车辆 %s 的站序/容量/坐标数据无效，跳过：%s", candidate.get("car_id"), exc)
    return min(feasible, key=lambda row: (row["pickup_eta"], int(row["car_id"]), int(row["dispatch_id"]))) if feasible else None


def build_express_schedule(match, order_id):
    """保留固定站序和原任务 ID。尚未落库的回环任务不返回 ID。"""
    result = []
    for row in match["schedule"]:
        action = "pickup" if row["id"] == match["pickup_id"] else (
            "dropoff" if row["id"] == match["dropoff_id"] else "current")
        orders = [value.strip() for value in str(row.get("relate_order") or "").split(",") if value.strip()]
        if action in ("pickup", "dropoff") and str(order_id) not in orders:
            orders.append(str(order_id))
        leave_time = row.get("leave_time")
        item = {
            "carryId": row.get("carry_id"), "carId": match["car_id"],
            "dispatchId": match["dispatch_id"], "lineId": match["line_id"],
            "rosterId": match["roster"].get("rosterId"),
            "stationId": int(row["station_id"]), "sort": row["sort"],
            "stationStatus": row["station_status"], "isNext": row["is_next"],
            "status": row["status"], "relateOrder": ",".join(orders) or None,
            "location": row["location"], "type": action,
            "time": round(match["times"][row["id"]], 2),
            "leave_time": leave_time.isoformat() if hasattr(leave_time, "isoformat") else leave_time,
        }
        if not row.get("_loop_extension"):
            item["id"] = row["id"]
        result.append(item)
    return result


def build_express_estimate(match, pickup_station_id):
    """输出与预估接口兼容的车辆、分钟数及沿固定站序到上车站的路径。"""
    steps = []
    for visit in group_schedule_visits(match["schedule"]):
        row = visit[0]
        is_pickup = row["id"] == match["pickup_id"]
        steps.append({"type": "pickup" if is_pickup else "current",
                      "station_id": int(row["station_id"]), "location": parse_position(row["location"]),
                      "time": round(match["times"][row["id"]], 2)})
        if is_pickup:
            break
    return {
        "carId": match["car_id"], "stationId": pickup_station_id, "onTheWay": True,
        "dispatchId": match["dispatch_id"], "lineId": match["line_id"],
        "estimatedArrivalTime": round(match["pickup_eta"], 2),
        "routes": {match["car_id"]: {"start_pos": match["position"], "steps": steps}},
    }
