"""快线派单：验证正在执行的固定站序，选预计最早到达的合格车辆，不重排线路。"""
import logging
import math
import re
from copy import deepcopy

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

    schedule = sorted(deepcopy(candidate["schedule"]), key=lambda row: (int(row["sort"]), int(row["id"])))
    if not schedule or len({int(row["sort"]) for row in schedule}) != len(schedule):
        return None
    if any(row.get("station_enabled_status") != 0 or row.get("station_status") not in (0, 1)
           for row in schedule):
        return None
    station_ids = [int(row["station_id"]) for row in schedule]
    pickup_station_id = int(pickup_station_id)
    if not station_call_only:
        dropoff_station_id = int(dropoff_station_id)
    # 同一站重复出现时需要额外的站点访问标识；当前请求只有 stationId，拒绝歧义。
    if station_ids.count(pickup_station_id) != 1:
        return None
    pickup_index = station_ids.index(pickup_station_id)
    if station_call_only:
        dropoff_index = None
        if pickup_index == len(schedule) - 1:
            return None  # 已无后续运行站点的车不能承接新的乘车需求。
    elif station_ids.count(dropoff_station_id) != 1:
        return None
    else:
        dropoff_index = station_ids.index(dropoff_station_id)
    if dropoff_index is not None and pickup_index >= dropoff_index:
        return None

    # 用本次实际出车的完整站序核对方向；不能只依赖排班的初始发车方向。
    # 要求是线路某方向的连续片段，避免遗漏中间固定站造成错误 ETA。
    directions = []
    origin_station_ids = {}
    for direction in (1, 2):
        rows = sorted([row for row in candidate["line_stations"] if row["direction"] == direction],
                      key=lambda row: int(row["sort"]))
        if any(row.get("station_enabled_status") != 0 for row in rows):
            continue
        ids = [int(row["station_id"]) for row in rows]
        if any(ids[start:start + len(station_ids)] == station_ids for start in range(len(ids))):
            directions.append(direction)
            origin_station_ids[direction] = ids[0]
    if len(directions) != 1:
        return None

    pickup = schedule[pickup_index]
    if _has_departed(pickup):
        return None
    # 只有本次行驶方向的线路始发站适用：不能将剩余站序的首站当作始发站。
    # 发车前可能尚未初始化 is_next，或已指向第二站，以本次出车的离站时间为准。
    origin_pickup = pickup_index == 0 and pickup_station_id == origin_station_ids[directions[0]]
    visited = [idx for idx, row in enumerate(schedule)
               if row["station_status"] == 1 or _has_departed(row)]
    next_indices = [idx for idx, row in enumerate(schedule) if row.get("is_next") == 1]
    if len(next_indices) > 1 or (not origin_pickup and not (visited or next_indices)):
        return None  # 出车进度不明确，不将整条线路默认为尚未经过。
    latest = max(visited, default=-1)
    if latest > pickup_index:
        return None
    start_index = latest
    if latest < 0 or _has_departed(schedule[latest]):
        start_index = latest + 1
    if next_indices and not origin_pickup:
        next_index = next_indices[0]
        if next_index < latest or (latest >= 0 and next_index > latest + 1):
            return None  # 相互矛盾的进度，等待后台同步。
        if latest < 0:
            start_index = next_index
        if pickup_index < next_index and pickup["station_status"] == 0:
            return None
    if pickup_index < start_index:
        return None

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
        times[row["id"]] = elapsed
        previous = point
    return {
        **candidate, "schedule": schedule[start_index:], "direction": directions[0],
        "pickup_id": pickup["id"], "dropoff_id": None if dropoff_index is None else schedule[dropoff_index]["id"],
        "pickup_eta": times[pickup["id"]], "times": times, "position": position,
    }


def match_express_vehicle(pickup_station_id, dropoff_station_id, passenger_count,
                          required_fence_id, order_id=None):
    """输出预计最早到达的快线候选车辆；无车返回 None，数据源失败向上抛出。"""
    candidates = get_express_dispatch_candidates(
        pickup_station_id, dropoff_station_id, required_fence_id, exclude_order_id=order_id,
    )
    feasible = []
    for candidate in candidates:
        try:
            result = evaluate_express_candidate(
                candidate, pickup_station_id, dropoff_station_id, passenger_count,
            )
            if result is not None:
                feasible.append(result)
        except (KeyError, TypeError, ValueError, OverflowError, IndexError) as exc:
            logger.warning("快线车辆 %s 的站序/容量/坐标数据无效，跳过：%s", candidate.get("car_id"), exc)
    return min(feasible, key=lambda row: (row["pickup_eta"], int(row["car_id"]), int(row["dispatch_id"]))) if feasible else None


def build_express_schedule(match, order_id):
    """输出派单站点列表：保留固定顺序和原任务 ID，仅在上下车站关联新订单。"""
    result = []
    for row in match["schedule"]:
        action = "pickup" if row["id"] == match["pickup_id"] else (
            "dropoff" if row["id"] == match["dropoff_id"] else "current")
        orders = [value.strip() for value in str(row.get("relate_order") or "").split(",") if value.strip()]
        if action in ("pickup", "dropoff") and str(order_id) not in orders:
            orders.append(str(order_id))
        leave_time = row.get("leave_time")
        result.append({
            "id": row["id"], "carryId": row.get("carry_id"), "carId": match["car_id"],
            "dispatchId": match["dispatch_id"], "lineId": match["line_id"],
            "direction": match["direction"], "rosterId": match["roster"].get("rosterId"),
            "stationId": int(row["station_id"]), "sort": row["sort"],
            "stationStatus": row["station_status"], "isNext": row["is_next"],
            "status": row["status"], "relateOrder": ",".join(orders) or None,
            "location": row["location"], "type": action,
            "time": round(match["times"][row["id"]], 2),
            "leave_time": leave_time.isoformat() if hasattr(leave_time, "isoformat") else leave_time,
        })
    return result


def build_express_estimate(match, pickup_station_id):
    """输出与预估接口兼容的车辆、分钟数及沿固定站序到上车站的路径。"""
    steps = []
    for row in match["schedule"]:
        is_pickup = row["id"] == match["pickup_id"]
        steps.append({"type": "pickup" if is_pickup else "current",
                      "station_id": int(row["station_id"]), "location": parse_position(row["location"]),
                      "time": round(match["times"][row["id"]], 2)})
        if is_pickup:
            break
    return {
        "carId": match["car_id"], "stationId": pickup_station_id, "onTheWay": True,
        "dispatchId": match["dispatch_id"], "lineId": match["line_id"], "direction": match["direction"],
        "estimatedArrivalTime": round(match["pickup_eta"], 2),
        "routes": {match["car_id"]: {"start_pos": match["position"], "steps": steps}},
    }
