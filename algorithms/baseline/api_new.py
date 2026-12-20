"""
FastAPI应用 - 网约公交优化API（统一返回版）
"""
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing import List, Dict, Any, Optional, Tuple, Union
import numpy as np
import logging
import math
from datetime import datetime
from pathlib import Path

from data_generator import generate_single_user_order_with_id
from optimizer import (
    generate_vehicle_routes,
    optimize_batch,
    screen_V_prime,
)
from distance_calculator import calc_tau
from express_dispatch import match_express_vehicle, build_express_estimate, build_express_schedule, parse_position
from station_call_dispatch import (
    complete_station_call_order, StationCallUnavailable,
)
from station_call_selection import select_station_call_vehicle
from station_call_input import StationCallInput, StationCallSelectionInput
from vehicle_capacity import get_vehicle_capacity
from amap_client import amap_distance_matrix
from db_client import (
    get_active_dispatch_fence_ids,
    get_active_order_ids,
    get_active_wait_records,
    get_car_roster_availability,
    get_mysql_connection,
    get_near_buses,
    is_pending_station_call,
    resolve_dispatch_fence_id,
)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)

logger = logging.getLogger(__name__)

LOG_DIR = Path(__file__).resolve().parent / "log"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / f"api{datetime.now():%Y-%m-%d}.log"

file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
file_handler.setLevel(logging.INFO)
file_handler.setFormatter(logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
))
logger.addHandler(file_handler)

app = FastAPI(
    title="网约公交优化API",
    description="车辆订单匹配优化接口",
    version="1.0.0"
)

# ==============================
# 统一返回方法
# ==============================

def success(data=None, msg="操作成功"):
    # 输出：JSONResponse，HTTP 状态码为 200，正文包含 code、msg、data。
    # code=0 表示业务处理成功；msg 是提示文字；data 是调用方传入的结果，未提供时为 []。
    _api_output_result = JSONResponse({
        "code": 0,
        "msg": msg,
        "data": data if data is not None else []
    })
    print('[api_new.success] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def fail(msg="操作失败", data=None):
    # 输出：JSONResponse，HTTP 状态码仍为 200，但正文 code=1 表示业务失败。
    # msg 说明失败原因；data 可携带错误详情，未提供时为 []。不能只凭 HTTP 200 判断业务成功。
    _api_output_result = JSONResponse({
        "code": 1,
        "msg": msg,
        "data": data if data is not None else []
    })
    print('[api_new.fail] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


# ==============================
# 全局异常
# ==============================

@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    # 输出：HTTP 200 的 JSONResponse，正文为 code=1、msg="服务器内部错误"、data=[]。
    # 用于未被其他异常处理器处理的异常；具体异常写入日志，不在响应正文中暴露。
    logger.error(f"全局异常: {str(exc)}", exc_info=True)
    _api_output_result = JSONResponse(
        status_code=200,
        content={
            "code": 1,
            "msg": "服务器内部错误",
            "data": []
        }
    )
    print('[api_new.global_exception_handler] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


# ==============================
# 数据模型
# ==============================

class StationInfo(BaseModel):
    location: str
    stationId: int


class AliasRequestModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class DispatchRequestModel(AliasRequestModel):
    order_type: int = Field(..., ge=1, le=3, description="1线上巡游，2扫码，3快线；兼容旧字段 order_Type")

    @model_validator(mode='before')
    @classmethod
    def normalize_order_type_field(cls, data):
        """统一新旧字段名；同时提供时必须表示同一种订单类型。"""
        if not isinstance(data, dict) or 'order_Type' not in data:
            return data
        values = dict(data)
        legacy_value = values.pop('order_Type')
        if 'order_type' in values:
            if cls.validate_order_type(values['order_type']) != cls.validate_order_type(legacy_value):
                raise ValueError('order_type 与 order_Type 不一致，请仅传 order_type 或保持两者一致')
        else:
            values['order_type'] = legacy_value
        return values

    @field_validator('order_type', mode='before')
    @classmethod
    def validate_order_type(cls, value):
        """输出整数订单类型；仅接受 1/2/3 或对应字符串。"""
        if isinstance(value, bool) or not isinstance(value, (int, str)) or str(value).strip() not in ('1', '2', '3'):
            raise ValueError('order_type 必须为 1、2、3')
        return int(value)


class UserItem(DispatchRequestModel):
    order_id: int
    passenger_count: int
    current_position: str
    pickup_station: StationInfo
    dropoff_station: StationInfo
    fence_id: Optional[int] = Field(default=None, alias='fenceId')

    @field_validator('passenger_count')
    @classmethod
    def validate_passenger_count(cls, v):
        # 输出：通过校验的乘车人数整数 v，数值保持不变。
        # 人数小于 1 时抛出 ValueError，由 Pydantic 转为请求校验错误，不返回正常值。
        if v < 1:
            raise ValueError('乘车人数必须大于0')
        _api_output_result = v
        print('[api_new.UserItem.validate_passenger_count] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result


class EstimateInput(DispatchRequestModel):
    passenger_count: int = Field(..., ge=1)
    current_position: str
    pickup_station: StationInfo
    dropoff_station: StationInfo
    fence_id: Optional[int] = Field(default=None, alias='fenceId')


class ScheduleLineItem(BaseModel):
    id: Optional[int] = None
    carryId: Optional[int] = None
    stationId: Optional[int] = None
    carId: Optional[Union[str, int]] = None
    relateOrder: Optional[str] = None
    sort: Optional[int] = None
    stationStatus: Optional[int] = None
    isNext: Optional[int] = None
    status: Optional[int] = None
    location: Optional[str] = None
    leave_time: Optional[str] = None
    actionType: Optional[str] = None


class ScheduleLineItemSimple(BaseModel):
    id: Optional[int] = None
    isNext: Optional[int] = None
    sort: Optional[int] = None


class ReorderRequest(BaseModel):
    changedScheduleLineId: int
    scheduleLineList: List[ScheduleLineItem]
    carLocation: str


class CancelScheduleLineItem(ScheduleLineItem):
    leave_time: Optional[str] = Field(default=None, alias='leaveTime')

    model_config = ConfigDict(populate_by_name=True)


class CancelOrderRequest(AliasRequestModel):
    scheduleLineList: List[CancelScheduleLineItem] = Field(default_factory=list)
    carLocation: str
    car_id: Optional[Union[int, str]] = Field(default=None, alias='carId')
    carry_id: Optional[Union[int, str]] = Field(default=None, alias='carryId')
    cancel_order_id: Optional[Union[int, str]] = Field(
        default=None,
        alias='cancelOrderId',
    )
    cancel_order_ids: List[Union[int, str]] = Field(
        default_factory=list,
        alias='cancelOrderIds',
    )


class NewOrderItem(BaseModel):
    id: Union[int, str]
    orderType: Optional[int] = None
    carId: Optional[Union[int, str]] = None
    carryId: Optional[Union[int, str]] = None
    boardingStationId: Optional[Union[int, str]] = None
    getOffStationId: Optional[Union[int, str]] = None
    passengersNumber: Optional[int] = None
    orderStatus: Optional[int] = None
    destination: Optional[str] = None
    fenceId: Optional[Union[int, str]] = None

    @field_validator('passengersNumber')
    @classmethod
    def validate_new_order_passengers(cls, value):
        # 输出：原始人数 value；未填写时允许返回 None，填写时必须至少为 1。
        # 人数小于 1 时抛出 ValueError，由 Pydantic 转为请求校验错误。
        if value is not None and value < 1:
            raise ValueError('乘车人数必须大于0')
        _api_output_result = value
        print('[api_new.NewOrderItem.validate_new_order_passengers] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    model_config = ConfigDict(extra='allow')


class AddStationRequest(BaseModel):
    newStation: ScheduleLineItem       # 新乘客上来后新增的站点
    newOrder: Optional[NewOrderItem] = None
    scheduleLineList: List[ScheduleLineItem] = Field(default_factory=list)
    carLocation: str                   # 车辆当前位置 "lng,lat"
    carId: Optional[Union[str, int]] = None
    passengersNumber: int = 1

    @field_validator('passengersNumber')
    @classmethod
    def validate_passengers_number(cls, value):
        # 输出：校验通过的人数整数 value，数值保持不变。
        # 人数小于 1 时抛出 ValueError，由 Pydantic 转为请求校验错误。
        if value < 1:
            raise ValueError('乘车人数必须大于0')
        _api_output_result = value
        print('[api_new.AddStationRequest.validate_passengers_number] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result


GETIN_ORDER_STATUS = 3


def attach_active_wait_records(vehicles: List[Dict[str, Any]]) -> None:
    # 输出：None，没有新的车辆列表返回。
    # 实际结果写回 vehicles 中的车辆字典：active_wait_record 保存候客记录，
    # current_stations 在需要时补入候客站点；没有候客记录的车辆保持原状。
    """Add today's active station-wait state to candidate vehicle context."""
    car_ids = [vehicle.get("real_car_id") for vehicle in vehicles]
    wait_records = get_active_wait_records(car_ids)

    for vehicle in vehicles:
        car_id = normalize_station_id(vehicle.get("real_car_id"))
        record = wait_records.get(car_id) if car_id is not None else None
        if not record:
            continue

        vehicle["active_wait_record"] = record
        wait_station_id = normalize_station_id(record.get("station_id"))
        if wait_station_id is None:
            continue

        current_stations = vehicle.get("current_stations") or []
        vehicle["current_stations"] = current_stations
        already_present = any(
            normalize_station_id(station.get("station_id")) == wait_station_id
            for station in current_stations
        )
        if already_present:
            continue

        location = record.get("location")
        if isinstance(location, str):
            try:
                location = [float(value) for value in location.split(",")]
            except (TypeError, ValueError):
                location = None

        current_stations.append({
            "station_id": wait_station_id,
            "location": location,
            "station_name": record.get("station_name", ""),
        })
        logger.info(
            "Vehicle %s is actively waiting at station %s (waitRecord=%s)",
            car_id,
            wait_station_id,
            record.get("id"),
        )
    print('[api_new.attach_active_wait_records] 输出：', None, "；修改后的数据：", vehicles)


def apply_waiting_station_boarding(
    schedule_list: List[Dict[str, Any]],
    current_stations: List[Dict[str, Any]],
    wait_record: Optional[Dict[str, Any]],
    order_id: Any,
    pickup_station_id: Any,
    car_id: Any,
    arrived_sort: int,
    pickup_location: str,
) -> Tuple[List[Dict[str, Any]], bool]:
    # 输出：(处理后的站点字典列表, direct_boarding 布尔值)。
    # True 表示新订单上车站与车辆当前有效候客站一致，可按直接上车处理；
    # False 表示不满足该条件，返回原 schedule_list。需要补当前站时会生成到站记录，
    # 并移除新订单重复的待上车任务；部分保留条目的 relateOrder 会被原地修改。
    # 此函数只整理内存中的路线，不代表订单状态已经写入数据库。
    """Treat an order at the vehicle's active wait station as boarded."""
    if not wait_record:
        _api_output_result = schedule_list, False
        print('[api_new.apply_waiting_station_boarding] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    wait_station_id = normalize_station_id(wait_record.get("station_id"))
    if wait_station_id != normalize_station_id(pickup_station_id):
        _api_output_result = schedule_list, False
        print('[api_new.apply_waiting_station_boarding] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    has_committed_current = any(
        station.get("stationStatus") == 1
        and is_active_schedule_item(station)
        and normalize_station_id(station.get("stationId")) == wait_station_id
        for station in current_stations
    )
    if has_committed_current:
        _api_output_result = schedule_list, True
        print('[api_new.apply_waiting_station_boarding] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    order_key = str(order_id).strip()
    filtered = []
    removed_pickup = False
    for item in schedule_list:
        related_order_ids = [
            value.strip()
            for value in str(item.get("relateOrder") or "").split(",")
            if value.strip()
        ]
        is_order_pickup = (
            normalize_station_id(item.get("stationId")) == wait_station_id
            and str(item.get("type") or "").strip().lower() == "pickup"
            and order_key in related_order_ids
        )
        if not is_order_pickup:
            filtered.append(item)
            continue

        removed_pickup = True
        retained_order_ids = [
            value for value in related_order_ids if value != order_key
        ]
        if retained_order_ids:
            item["relateOrder"] = ",".join(retained_order_ids)
            filtered.append(item)

    wait_location = wait_record.get("location") or pickup_location
    filtered.insert(0, {
        "id": None,
        "carryId": None,
        "carId": car_id,
        "relateOrder": order_key,
        "stationId": wait_station_id,
        "sort": arrived_sort + 1,
        "stationStatus": 1,
        "isNext": 0,
        "status": 0,
        "stationName": wait_record.get("station_name", ""),
        "type": "current",
        "location": wait_location,
        "time": 0,
        "leave_time": None,
    })
    logger.info(
        "Order %s boards directly at active wait station %s for car %s; "
        "removedPickup=%s",
        order_key,
        wait_station_id,
        car_id,
        removed_pickup,
    )
    _api_output_result = filtered, True
    print('[api_new.apply_waiting_station_boarding] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def plan_route_success_response(
    schedule_list: List[Dict[str, Any]],
    direct_boarding: bool = False,
    wait_record: Optional[Dict[str, Any]] = None,
):
    # 输出：HTTP 200、code=0 的 JSONResponse，data 为站点列表。
    # 直接上车时额外返回 directBoarding=True、orderStatus=3（已上车）、
    # waitStationId（候客站 ID）；普通派单不添加这三个顶层字段。
    """Keep route data compatible while exposing direct-boarding metadata."""
    if not direct_boarding:
        _api_output_result = success(schedule_list)
        print('[api_new.plan_route_success_response] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    _api_output_result = JSONResponse({
        "code": 0,
        "msg": "操作成功",
        "data": schedule_list,
        "directBoarding": True,
        "orderStatus": GETIN_ORDER_STATUS,
        "waitStationId": normalize_station_id(
            (wait_record or {}).get("station_id")
        ),
    })
    print('[api_new.plan_route_success_response] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def has_left_station(station: ScheduleLineItem) -> bool:
    # 输出：bool。leave_time 去掉空白后非空为 True（有离站时间），否则为 False。
    # 仅按输入字段判断，不查询数据库，也不检查 stationStatus。
    _api_output_result = bool((station.leave_time or "").strip())
    print('[api_new.has_left_station] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def get_arrived_unleft_stations(car_id: Any) -> List[Dict[str, Any]]:
    # 输出：站点记录字典列表，字段保持数据库的下划线命名，如 station_id、carry_id。
    # 查询当前有效行程里已到站但未离站的记录，按顺序取第一条，所以最多含一条。
    # 无车辆 ID、无记录、无法连接或查询异常时均返回 []，空列表不能区分这些原因。
    """读取车辆已经到站、但尚未离站的线路记录。"""
    if car_id is None:
        _api_output_result = []
        print('[api_new.get_arrived_unleft_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    connection = get_mysql_connection()
    if not connection:
        _api_output_result = []
        print('[api_new.get_arrived_unleft_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    sl.id, sl.carry_id, sl.car_id, sl.relate_order,
                    sl.station_id, sl.sort,
                    sl.station_status, sl.leave_time, sl.is_next, sl.status,
                    s.location, s.name AS station_name
                FROM bus_schedule_line sl
                LEFT JOIN bus_station s ON sl.station_id = s.id
                WHERE sl.car_id = %s
                  AND sl.carry_id = (
                      SELECT MAX(id)
                      FROM bus_carry_record
                      WHERE car_id = %s
                        AND carry_status = 0
                        AND status = 0
                  )
                  AND sl.station_status = 1
                  AND sl.leave_time IS NULL
                  AND sl.status = 0
                ORDER BY sl.sort ASC, sl.id ASC
                LIMIT 1
                """,
                (car_id, car_id),
            )
            _api_output_result = cursor.fetchall()
            print('[api_new.get_arrived_unleft_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
    except Exception as exc:
        logger.warning("查询车辆%s未离站记录失败: %s", car_id, exc)
        _api_output_result = []
        print('[api_new.get_arrived_unleft_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    finally:
        connection.close()


def get_current_carry_schedule(
    car_id: Any,
) -> Optional[Tuple[Any, List[Dict[str, Any]]]]:
    # 输出：(当前行程 ID, 当前行程的站点记录列表)，记录保留数据库字段名。
    # 站点包含待到达站及已到站未离站站，当前站优先，其余按 sort、id 排列。
    # 行程存在但没有符合条件的站点时返回 (carry_id, [])；
    # 无车辆 ID、无有效行程或数据库读取失败时返回 None。
    """Load the committed active route for the vehicle's current carry."""
    if car_id is None:
        _api_output_result = None
        print('[api_new.get_current_carry_schedule] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    connection = get_mysql_connection()
    if not connection:
        _api_output_result = None
        print('[api_new.get_current_carry_schedule] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id
                FROM bus_carry_record
                WHERE car_id = %s
                  AND carry_status = 0
                  AND status = 0
                ORDER BY id DESC
                LIMIT 1
                """,
                (car_id,),
            )
            carry = cursor.fetchone()
            if not carry:
                _api_output_result = None
                print('[api_new.get_current_carry_schedule] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
                return _api_output_result

            carry_id = carry.get("id")
            cursor.execute(
                """
                SELECT
                    sl.id, sl.carry_id, sl.car_id, sl.relate_order,
                    sl.station_id, sl.sort, sl.station_status,
                    sl.leave_time, sl.is_next, sl.status,
                    s.location, s.name AS station_name
                FROM bus_schedule_line sl
                LEFT JOIN bus_station s ON sl.station_id = s.id
                WHERE sl.carry_id = %s
                  AND sl.car_id = %s
                  AND sl.status = 0
                  AND (
                      sl.station_status = 0
                      OR (
                          sl.station_status = 1
                          AND sl.leave_time IS NULL
                      )
                  )
                ORDER BY
                    CASE WHEN sl.station_status = 1 THEN 0 ELSE 1 END,
                    sl.sort ASC,
                    sl.id ASC
                """,
                (carry_id, car_id),
            )
            _api_output_result = carry_id, cursor.fetchall()
            print('[api_new.get_current_carry_schedule] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
    except Exception as exc:
        logger.warning(
            "Failed to load committed schedule for car %s: %s",
            car_id,
            exc,
        )
        _api_output_result = None
        print('[api_new.get_current_carry_schedule] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    finally:
        connection.close()

def resolve_add_station_car_id(request: AddStationRequest) -> Optional[Any]:
    # 输出：解析出的车辆 ID，直接从请求提取时为正整数，数据库回查时沿用查询值。
    # 优先使用请求车辆 ID，再回查线路、订单，最后尝试用位置匹配附近车辆。
    # 无法确定车辆或无法建立数据库连接时返回 None；位置回退也无法匹配时同样返回 None。
    """从请求、线路记录或关联订单中解析车辆ID。"""
    direct_ids = [
        request.carId,
        request.newOrder.carId if request.newOrder is not None else None,
        request.newStation.carId,
        *[station.carId for station in request.scheduleLineList],
    ]
    for car_id in direct_ids:
        value = str(car_id or "").strip()
        if value.isdigit() and int(value) > 0:
            _api_output_result = int(value)
            print('[api_new.resolve_add_station_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

    line_ids = [
        station.id
        for station in [request.newStation, *request.scheduleLineList]
        if station.id is not None
    ]
    order_ids = []
    for station in [request.newStation, *request.scheduleLineList]:
        for value in (station.relateOrder or "").split(","):
            value = value.strip()
            if value.isdigit():
                order_ids.append(int(value))

    connection = get_mysql_connection()
    if not connection:
        _api_output_result = None
        print('[api_new.resolve_add_station_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    try:
        with connection.cursor() as cursor:
            if line_ids:
                placeholders = ",".join(["%s"] * len(line_ids))
                cursor.execute(
                    f"""
                    SELECT car_id
                    FROM bus_schedule_line
                    WHERE id IN ({placeholders})
                      AND car_id IS NOT NULL
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    tuple(line_ids),
                )
                row = cursor.fetchone()
                if row:
                    _api_output_result = row.get("car_id")
                    print('[api_new.resolve_add_station_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
                    return _api_output_result

            if order_ids:
                placeholders = ",".join(["%s"] * len(order_ids))
                cursor.execute(
                    f"""
                    SELECT car_id
                    FROM bus_travel_info
                    WHERE order_id IN ({placeholders})
                      AND car_id IS NOT NULL
                      AND status = 0
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    tuple(order_ids),
                )
                row = cursor.fetchone()
                if row:
                    _api_output_result = row.get("car_id")
                    print('[api_new.resolve_add_station_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
                    return _api_output_result

                cursor.execute(
                    f"""
                    SELECT car_id
                    FROM bus_order
                    WHERE id IN ({placeholders})
                      AND car_id IS NOT NULL
                      AND status = 0
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    tuple(order_ids),
                )
                row = cursor.fetchone()
                if row:
                    _api_output_result = row.get("car_id")
                    print('[api_new.resolve_add_station_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
                    return _api_output_result
    except Exception as exc:
        logger.warning("回查新增站点车辆ID失败: %s", exc)
    finally:
        connection.close()

    try:
        target_lng, target_lat = map(float, request.carLocation.split(","))
        candidates = []
        for car in get_near_buses(request.carLocation, grid_num=1):
            location = car.get("location")
            if not location:
                continue
            car_lng, car_lat = map(float, location.split(","))
            dx = (car_lng - target_lng) * 111320 * math.cos(math.radians(target_lat))
            dy = (car_lat - target_lat) * 110540
            candidates.append((math.hypot(dx, dy), car.get("id")))

        candidates.sort(key=lambda item: item[0])
        if candidates and candidates[0][0] <= 50:
            if len(candidates) == 1 or candidates[1][0] - candidates[0][0] >= 10:
                logger.info(
                    "根据车辆位置解析carId=%s，距离=%.1f米",
                    candidates[0][1],
                    candidates[0][0],
                )
                _api_output_result = candidates[0][1]
                print('[api_new.resolve_add_station_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
                return _api_output_result
    except Exception as exc:
        logger.warning("根据车辆位置回查carId失败: %s", exc)

    _api_output_result = None
    print('[api_new.resolve_add_station_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def get_vehicle_capacity_info(
    car_id: Any,
    station_id: Optional[int] = None,
    relate_order: Optional[str] = None,
    boarding_count: int = 0,
) -> Optional[Dict[str, int]]:
    # 输出：人数统计字典，所有数值的单位都是“人”。
    # capacity：座位数加可站人数；缺少座位数时 maximum_num 按总上限回退，不重复加站位；
    # onboard：当前行程已上车人数；reserved：未上车的活跃订单预占人数；
    # boarding：请求订单尚未在数据库中可见时额外计入的本次上车人数；
    # occupied=onboard+reserved+boarding；remaining=capacity-occupied，负数表示超容量。
    # 无车辆、连接失败或查询异常时返回 None；返回字典也不保证 capacity 大于 0。
    """Calculate capacity from active orders in the current carry."""
    if car_id is None:
        _api_output_result = None
        print('[api_new.get_vehicle_capacity_info] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    connection = get_mysql_connection()
    if not connection:
        _api_output_result = None
        print('[api_new.get_vehicle_capacity_info] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT seat_num, maximum_num
                FROM bus_car
                WHERE id = %s AND status = 0
                LIMIT 1
                """,
                (car_id,),
            )
            car = cursor.fetchone()
            if not car:
                _api_output_result = None
                print('[api_new.get_vehicle_capacity_info] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
                return _api_output_result

            capacity = get_vehicle_capacity(car)

            cursor.execute(
                """
                SELECT
                    COALESCE(SUM(
                        CASE WHEN order_status = 3
                             THEN COALESCE(passengers_number, 1) ELSE 0 END
                    ), 0) AS onboard_count,
                    COALESCE(SUM(
                        CASE WHEN order_status IN (0, 1, 2)
                             AND NOT (COALESCE(order_channel, '') = '3'
                                      AND (passengers_number IS NULL OR get_off_station_id IS NULL))
                             THEN COALESCE(passengers_number, 1) ELSE 0 END
                    ), 0) AS reserved_count
                FROM bus_order
                WHERE car_id = %s
                  AND status = 0
                  AND order_status IN (0, 1, 2, 3)
                  AND carry_id = (
                      SELECT MAX(id)
                      FROM bus_carry_record
                      WHERE car_id = %s
                        AND carry_status = 0
                        AND status = 0
                  )
                """,
                (car_id, car_id),
            )
            counts = cursor.fetchone()
            onboard = int(counts.get("onboard_count") or 0)
            reserved = int(counts.get("reserved_count") or 0)

            requested_order_ids = list(dict.fromkeys(
                value.strip()
                for value in (relate_order or "").split(",")
                if value.strip().isdigit()
            ))
            visible_order_ids = set()
            if requested_order_ids:
                placeholders = ",".join(["%s"] * len(requested_order_ids))
                cursor.execute(
                    f"SELECT id FROM bus_order WHERE id IN ({placeholders})",
                    tuple(requested_order_ids),
                )
                visible_order_ids = {
                    str(row["id"])
                    for row in cursor.fetchall()
                }

            uncommitted_order_ids = [
                order_id
                for order_id in requested_order_ids
                if order_id not in visible_order_ids
            ]
            boarding = (
                max(int(boarding_count or 0), 0)
                if uncommitted_order_ids
                else 0
            )
            occupied = onboard + reserved + boarding
            if uncommitted_order_ids:
                logger.info(
                    "Counting uncommitted scan orders %s as %s boarding passengers",
                    uncommitted_order_ids,
                    boarding,
                )

            _api_output_result = {
                "capacity": capacity,
                "onboard": onboard,
                "reserved": reserved,
                "occupied": occupied,
                "boarding": boarding,
                "remaining": capacity - occupied,
            }
            print('[api_new.get_vehicle_capacity_info] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
    except Exception as exc:
        logger.warning("Failed to query vehicle %s capacity: %s", car_id, exc)
        _api_output_result = None
        print('[api_new.get_vehicle_capacity_info] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    finally:
        connection.close()

def persist_add_station_result(
    car_id: Any,
    schedule_list: List[Dict[str, Any]],
    delete_ids: List[int],
) -> bool:
    # 输出：bool。True 表示更新、删除操作所在事务提交成功；False 表示连接失败或异常回滚。
    # 会更新当前行程已有路线记录，并删除符合条件的冗余记录；不会插入 id=None 的新记录。
    # True 不保证每条输入都匹配到数据库行，也不代表新订单已保存；当前接口未调用此函数。
    """持久化重排及同站合并结果。"""
    connection = get_mysql_connection()
    if not connection:
        _api_output_result = False
        print('[api_new.persist_add_station_result] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    try:
        with connection.cursor() as cursor:
            for station in schedule_list:
                station_id = station.get("id")
                if station_id is None or station_id in delete_ids:
                    continue
                cursor.execute(
                    """
                    UPDATE bus_schedule_line
                    SET relate_order = %s,
                        sort = %s,
                        is_next = %s,
                        station_status = %s
                    WHERE id = %s
                      AND car_id = %s
                      AND carry_id = (
                          SELECT current_carry.id
                          FROM (
                              SELECT MAX(id) AS id
                              FROM bus_carry_record
                              WHERE car_id = %s
                                AND carry_status = 0
                                AND status = 0
                          ) current_carry
                      )
                      AND status = 0
                    """,
                    (
                        station.get("relateOrder"),
                        station.get("sort"),
                        station.get("isNext"),
                        station.get("stationStatus"),
                        station_id,
                        car_id,
                        car_id,
                    ),
                )

            if delete_ids:
                placeholders = ",".join(["%s"] * len(delete_ids))
                cursor.execute(
                    f"""
                    DELETE FROM bus_schedule_line
                    WHERE id IN ({placeholders})
                      AND car_id = %s
                      AND carry_id = (
                          SELECT current_carry.id
                          FROM (
                              SELECT MAX(id) AS id
                              FROM bus_carry_record
                              WHERE car_id = %s
                                AND carry_status = 0
                                AND status = 0
                          ) current_carry
                      )
                      AND station_status <> 1
                      AND leave_time IS NULL
                    """,
                    tuple(delete_ids) + (car_id, car_id),
                )
        connection.commit()
        _api_output_result = True
        print('[api_new.persist_add_station_result] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    except Exception as exc:
        connection.rollback()
        logger.error("持久化车辆%s同站合并失败: %s", car_id, exc)
        _api_output_result = False
        print('[api_new.persist_add_station_result] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    finally:
        connection.close()


def schedule_row_to_item(row: Dict[str, Any]) -> ScheduleLineItem:
    # 输出：一个 ScheduleLineItem 对象，把数据库下划线字段转换为接口字段。
    # 例如 carry_id→carryId、station_id→stationId、relate_order→relateOrder；
    # car_id 非空时转为字符串。模型字段校验失败时抛出异常，不返回对象。
    _api_output_result = ScheduleLineItem(
        id=row.get("id"), carryId=row.get("carry_id"),
        stationId=row.get("station_id"),
        carId=str(row["car_id"]) if row.get("car_id") is not None else None,
        relateOrder=row.get("relate_order"),
        sort=row.get("sort"), stationStatus=row.get("station_status"),
        isNext=row.get("is_next"), status=row.get("status"),
        location=row.get("location"), leave_time=row.get("leave_time"),
    )
    print('[api_new.schedule_row_to_item] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def normalize_station_id(value: Any) -> Optional[Any]:
    # 输出：输入为 None 时返回 None；去掉首尾空白后是纯数字时返回 int，
    # 否则返回去掉空白的字符串（可能为空字符串），用于统一比较站点 ID。
    if value is None:
        _api_output_result = None
        print('[api_new.normalize_station_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    text = str(value).strip()
    _api_output_result = int(text) if text.isdigit() else text
    print('[api_new.normalize_station_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def get_cancel_order_ids(request: CancelOrderRequest) -> set:
    # 输出：待取消订单 ID 的集合 set[str]，合并单个 ID 与多个 ID 参数并去重。
    # 仅保留去掉空白后为纯数字的值；没有符合条件的 ID 时返回空集合。
    order_ids = []
    for value in [request.cancel_order_id, *request.cancel_order_ids]:
        order_id = str(value or "").strip()
        if order_id.isdigit() and order_id not in order_ids:
            order_ids.append(order_id)
    _api_output_result = set(order_ids)
    print('[api_new.get_cancel_order_ids] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def resolve_cancel_car_id(request: CancelOrderRequest) -> Optional[Any]:
    # 输出：取消订单对应的车辆 ID；优先取请求中的非空值，再按待取消订单回查。
    # 请求值是纯数字时转成 int，否则保留字符串；未找到或查询失败时返回 None。
    direct_ids = [
        request.car_id,
        *[station.carId for station in request.scheduleLineList],
    ]
    for car_id in direct_ids:
        value = str(car_id or "").strip()
        if value:
            _api_output_result = int(value) if value.isdigit() else value
            print('[api_new.resolve_cancel_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

    order_ids = sorted(get_cancel_order_ids(request))
    if not order_ids:
        _api_output_result = None
        print('[api_new.resolve_cancel_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    connection = get_mysql_connection()
    if not connection:
        _api_output_result = None
        print('[api_new.resolve_cancel_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    try:
        placeholders = ",".join(["%s"] * len(order_ids))
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT car_id
                FROM bus_order
                WHERE id IN ({placeholders})
                  AND car_id IS NOT NULL
                ORDER BY id DESC
                LIMIT 1
                """,
                tuple(order_ids),
            )
            row = cursor.fetchone()
            _api_output_result = row.get("car_id") if row else None
            print('[api_new.resolve_cancel_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
    except Exception as exc:
        logger.warning(
            "Failed to resolve cancel-order car from orders %s: %s",
            order_ids,
            exc,
        )
        _api_output_result = None
        print('[api_new.resolve_cancel_car_id] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    finally:
        connection.close()


def force_inactive_schedule_orders(
    stations: List[ScheduleLineItem],
    station_actions: Dict[int, Dict[str, set]],
    inactive_order_ids: set,
) -> None:
    # 输出：None；实际修改的是传入的 station_actions。
    # 把请求指定的取消订单加入对应站点的 inactive 集合，并从 pickup、dropoff、
    # requires_pickup 集合中移除，使后续排序立即按已取消处理；不修改数据库订单状态。
    """Apply cancellation from the request even before Java commits the order."""
    if not inactive_order_ids:
        print('[api_new.force_inactive_schedule_orders] 输出：', None, "；修改后的数据：", station_actions)
        return

    affected_order_ids = set()
    for station in stations:
        station_order_ids = {
            order_id.strip()
            for order_id in str(station.relateOrder or "").split(",")
            if order_id.strip()
        }
        forced_inactive = station_order_ids & inactive_order_ids
        if not forced_inactive:
            continue

        actions = station_actions[id(station)]
        actions["inactive"].update(forced_inactive)
        actions["pickup"].difference_update(forced_inactive)
        actions["dropoff"].difference_update(forced_inactive)
        actions["requires_pickup"].difference_update(forced_inactive)
        affected_order_ids.update(forced_inactive)

    logger.info(
        "Forced cancel-order request orders inactive: requested=%s affected=%s",
        sorted(inactive_order_ids),
        sorted(affected_order_ids),
    )
    print('[api_new.force_inactive_schedule_orders] 输出：', None, "；修改后的数据：", station_actions)


def get_max_arrived_sort(
    car_id: Optional[Any] = None,
    carry_id: Optional[Any] = None,
) -> int:
    # 输出：整数，表示指定行程中已到站且未删除记录的最大 sort，用于接续站点编号。
    # 优先按 carry_id 查询，否则按车辆当前有效行程查询；无记录、缺少条件或查询失败时返回 0。
    if carry_id is None and car_id is None:
        _api_output_result = 0
        print('[api_new.get_max_arrived_sort] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    connection = get_mysql_connection()
    if not connection:
        _api_output_result = 0
        print('[api_new.get_max_arrived_sort] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    try:
        with connection.cursor() as cursor:
            if carry_id is not None:
                cursor.execute(
                    """
                    SELECT COALESCE(MAX(sort), 0) AS max_sort
                    FROM bus_schedule_line
                    WHERE carry_id = %s
                      AND station_status = 1
                      AND status = 0
                    """,
                    (carry_id,),
                )
            else:
                cursor.execute(
                    """
                    SELECT COALESCE(MAX(sl.sort), 0) AS max_sort
                    FROM bus_schedule_line sl
                    WHERE sl.car_id = %s
                      AND sl.carry_id = (
                          SELECT MAX(id)
                          FROM bus_carry_record
                          WHERE car_id = %s
                            AND carry_status = 0
                            AND status = 0
                      )
                      AND sl.station_status = 1
                      AND sl.status = 0
                    """,
                    (car_id, car_id),
                )
            row = cursor.fetchone()
            _api_output_result = int(row.get("max_sort") or 0) if row else 0
            print('[api_new.get_max_arrived_sort] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
    except Exception as exc:
        logger.warning(
            "Failed to query max arrived sort for car=%s carry=%s: %s",
            car_id,
            carry_id,
            exc,
        )
        _api_output_result = 0
        print('[api_new.get_max_arrived_sort] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    finally:
        connection.close()


def get_schedule_order_actions(
    stations: List[ScheduleLineItem],
    fallback_order_stations: Optional[Dict[str, Dict[str, Any]]] = None,
    forced_inactive_order_ids: Optional[set] = None,
) -> Optional[Dict[int, Dict[str, set]]]:
    # 输出：字典 {id(station): 动作字典}，键是 Python 对象标识，不是数据库记录 ID。
    # 动作字典的值均为订单 ID 字符串集合：pickup=该站要上车的订单，dropoff=该站要下车的订单，
    # inactive=已失效的订单，requires_pickup=关联的活跃且尚未上车订单（用于先上后下检查）。
    # 无关联订单时仍返回各站对应的空集合；订单或必要站点信息缺失、数据库失败时返回 None。
    # 补全缺失动作时可能原地扩充站点的 relateOrder，但不写入数据库。
    order_ids = []
    for station in stations:
        for value in (station.relateOrder or "").split(","):
            value = value.strip()
            if value.isdigit() and value not in order_ids:
                order_ids.append(value)

    actions = {
        id(station): {"pickup": set(), "dropoff": set(), "inactive": set(), "requires_pickup": set()}
        for station in stations
    }
    if not order_ids:
        _api_output_result = actions
        print('[api_new.get_schedule_order_actions] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    connection = get_mysql_connection()
    if not connection:
        _api_output_result = None
        print('[api_new.get_schedule_order_actions] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    try:
        placeholders = ",".join(["%s"] * len(order_ids))
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT id, boarding_station_id, get_off_station_id, order_status,
                       order_channel, passengers_number
                FROM bus_order
                WHERE id IN ({placeholders})
                """,
                tuple(order_ids),
            )
            order_stations = {
                str(row["id"]): row
                for row in cursor.fetchall()
            }

        fallback_order_stations = fallback_order_stations or {}
        fallback_order_ids = []
        for order_id, order_info in fallback_order_stations.items():
            order_id = str(order_id)
            if order_id in order_ids and order_id not in order_stations:
                order_stations[order_id] = order_info
                fallback_order_ids.append(order_id)
        if fallback_order_ids:
            logger.info(
                "Using request data for uncommitted scan orders: %s",
                fallback_order_ids,
            )

        forced_inactive_order_ids = {
            str(order_id)
            for order_id in (forced_inactive_order_ids or set())
        }
        forced_order_ids = []
        for order_id in forced_inactive_order_ids:
            if order_id not in order_ids:
                continue
            order_info = dict(order_stations.get(order_id) or {"id": order_id})
            order_info["order_status"] = 102
            order_stations[order_id] = order_info
            forced_order_ids.append(order_id)
        if forced_order_ids:
            logger.info(
                "Treating request cancellation orders as inactive before "
                "route validation: %s",
                sorted(forced_order_ids),
            )

        missing_orders = [order_id for order_id in order_ids if order_id not in order_stations]
        if missing_orders:
            logger.warning("Missing order route info for reorder: %s", missing_orders)
            _api_output_result = None
            print('[api_new.get_schedule_order_actions] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

        for station in stations:
            station_id = normalize_station_id(station.stationId)
            station_actions = actions[id(station)]
            for value in (station.relateOrder or "").split(","):
                order_id = value.strip()
                order_info = order_stations.get(order_id)
                if not order_info:
                    continue
                order_status = int(order_info.get("order_status") or 0)
                if order_status not in {0, 1, 2, 3}:
                    station_actions["inactive"].add(order_id)
                    continue
                if order_status != 3:
                    station_actions["requires_pickup"].add(order_id)
                if (
                    station_id == normalize_station_id(order_info.get("boarding_station_id"))
                    and order_status != 3
                ):
                    station_actions["pickup"].add(order_id)
                if not is_pending_station_call(order_info) and station_id == normalize_station_id(order_info.get("get_off_station_id")):
                    station_actions["dropoff"].add(order_id)

        def existing_action_key(station):
            # 输出：(当前到站优先级, 原 sort, 原记录 ID) 排序元组，数值越小越优先。
            # 用于同一订单动作重复时选择保留项；缺失 sort 或 ID 用正无穷排在后面。
            _api_output_result = (
                0 if station.stationStatus == 1 else 1,
                station.sort if station.sort is not None else float("inf"),
                station.id if station.id is not None else float("inf"),
            )
            print('[api_new.get_schedule_order_actions.existing_action_key] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

        def missing_action_key(station):
            # 输出：(尚未到站优先级, 原 sort, 原记录 ID) 排序元组，数值越小越优先。
            # 用于把缺失的上下车动作补到同站记录中；缺失 sort 或 ID 用正无穷排在后面。
            _api_output_result = (
                0 if station.stationStatus != 1 else 1,
                station.sort if station.sort is not None else float("inf"),
                station.id if station.id is not None else float("inf"),
            )
            print('[api_new.get_schedule_order_actions.missing_action_key] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

        for order_id, order_info in order_stations.items():
            order_status = int(order_info.get("order_status") or 0)
            if order_status not in {0, 1, 2, 3}:
                continue

            if is_pending_station_call(order_info) and order_status == 3:
                logger.warning("已上车站杆订单 %s 仍缺少人数或终点", order_id)
                return None
            expected_actions = [] if is_pending_station_call(order_info) else [
                ("dropoff", order_info.get("get_off_station_id"))
            ]
            if order_status != 3:
                expected_actions.insert(
                    0,
                    ("pickup", order_info.get("boarding_station_id")),
                )

            for action_name, expected_station_id in expected_actions:
                expected_station_id = normalize_station_id(expected_station_id)
                matching = [
                    station
                    for station in stations
                    if order_id in actions[id(station)][action_name]
                ]
                if matching:
                    keep = min(matching, key=existing_action_key)
                    for duplicate in matching:
                        if duplicate is not keep:
                            actions[id(duplicate)][action_name].discard(order_id)
                    continue

                targets = [
                    station
                    for station in stations
                    if normalize_station_id(station.stationId)
                    == expected_station_id
                ]
                if not targets:
                    logger.warning(
                        "Missing canonical %s station %s for order %s",
                        action_name,
                        expected_station_id,
                        order_id,
                    )
                    _api_output_result = None
                    print('[api_new.get_schedule_order_actions] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
                    return _api_output_result

                target = min(targets, key=missing_action_key)
                target.relateOrder = merge_relate_order(
                    target.relateOrder,
                    order_id,
                )
                actions[id(target)][action_name].add(order_id)
                if order_status != 3:
                    actions[id(target)]["requires_pickup"].add(order_id)
        _api_output_result = actions
        print('[api_new.get_schedule_order_actions] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    except Exception as exc:
        logger.warning("Failed to resolve reorder station actions: %s", exc)
        _api_output_result = None
        print('[api_new.get_schedule_order_actions] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    finally:
        connection.close()


def sequence_schedule_stations(
    stations: List[ScheduleLineItem],
    station_actions: Dict[int, Dict[str, set]],
    start_position: List[float],
    forced_first: Optional[ScheduleLineItem] = None,
    preserve_existing_order: bool = False,
    distance_key=None,
) -> Tuple[Optional[List[ScheduleLineItem]], List[str], List[int]]:
    # 输出：三元组 (站点序列或 None, 被阻塞订单 ID 列表, 可移除的旧路线记录 ID 列表)。
    # 成功时第一项为“已到站记录 + 重新排序的待办记录”，第二项为 []；第三项中的 ID 已去重。
    # 无法满足先上车后下车或指定首站要求时，第一项为 None，第二项说明相关阻塞订单，可能为空。
    # 同一源记录需多次访问时会拆分对象：第一次保留旧 ID，后续记录的 ID 为 None，供调用方新增。
    # 结果是内存中的站点安排和删除候选，不会自动保存或删除数据库记录。
    """Sequence order actions, splitting a mixed stop when only part is legal."""
    arrived = sorted(
        (station for station in stations if station.stationStatus == 1),
        key=lambda station: (
            station.sort if station.sort is not None else float("inf"),
            station.id if station.id is not None else float("inf"),
        ),
    )
    pending = [station for station in stations if station.stationStatus != 1]
    completed_pickups = set()
    pickup_orders_in_route = set()
    removed_ids = []

    for station in stations:
        actions = station_actions[id(station)]
        pickup_orders_in_route.update(actions["requires_pickup"])
        if station.stationStatus == 1:
            completed_pickups.update(actions["pickup"])

    components = []
    for station in pending:
        actions = station_actions[id(station)]
        relation_orders = []
        for value in (station.relateOrder or "").split(","):
            order_id = value.strip()
            if order_id and order_id not in relation_orders:
                relation_orders.append(order_id)

        if not relation_orders:
            components.append({
                "source": station,
                "order_id": None,
                "pickup": False,
                "dropoff": False,
            })
            continue

        active_component_count = 0
        for order_id in relation_orders:
            if order_id in actions["inactive"]:
                continue
            is_pickup = order_id in actions["pickup"]
            is_dropoff = order_id in actions["dropoff"]
            if order_id.isdigit() and not (is_pickup or is_dropoff):
                continue
            components.append({
                "source": station,
                "order_id": order_id,
                "pickup": is_pickup,
                "dropoff": is_dropoff,
            })
            active_component_count += 1

        if active_component_count == 0 and station.id is not None:
            removed_ids.append(station.id)

    ordered = []
    emitted_sources = set()
    last_station = None

    def stop_key(station: ScheduleLineItem):
        # 输出：用于识别同一物理站点的元组，优先为 ("id", 规范化站点 ID)，
        # 其次为 ("location", 六位小数经度, 六位小数纬度)，均不可用时为 ("object", 对象标识)。
        station_id = normalize_station_id(station.stationId)
        if station_id is not None:
            _api_output_result = ("id", station_id)
            print('[api_new.sequence_schedule_stations.stop_key] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
        if station.location:
            try:
                longitude, latitude = map(float, station.location.split(","))
                _api_output_result = ("location", round(longitude, 6), round(latitude, 6))
                print('[api_new.sequence_schedule_stations.stop_key] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
                return _api_output_result
            except (TypeError, ValueError):
                pass
        _api_output_result = ("object", id(station))
        print('[api_new.sequence_schedule_stations.stop_key] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    def is_blocked(component) -> bool:
        # 输出：bool。True 表示该下车动作依赖的上车尚未完成，本轮不能执行；
        # False 表示没有这项先上后下阻碍，不代表其他业务约束也已经通过。
        order_id = component["order_id"]
        _api_output_result = bool(
            component["dropoff"]
            and order_id in pickup_orders_in_route
            and order_id not in completed_pickups
            and not component["pickup"]
        )
        print('[api_new.sequence_schedule_stations.is_blocked] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    def clone_for_visit(source, selected_components):
        # 输出：只包含本次选中订单动作的新 ScheduleLineItem 对象。
        # 首次使用源记录时保留源 ID，再次访问时 ID=None；actionType 标明 pickup、dropoff 或 mixed。
        # 同时更新闭包中的 emitted_sources，记录该源记录已经输出过。
        source_key = id(source)
        if hasattr(source, "model_dump"):
            values = source.model_dump()
        else:
            values = source.dict()

        order_ids = []
        action_types = set()
        for component in selected_components:
            order_id = component["order_id"]
            if order_id and order_id not in order_ids:
                order_ids.append(order_id)
            if component["pickup"]:
                action_types.add("pickup")
            if component["dropoff"]:
                action_types.add("dropoff")

        values["id"] = source.id if source_key not in emitted_sources else None
        values["relateOrder"] = ",".join(order_ids) if order_ids else source.relateOrder
        if len(action_types) == 1:
            values["actionType"] = next(iter(action_types))
        elif action_types:
            values["actionType"] = "mixed"
        emitted_sources.add(source_key)
        _api_output_result = ScheduleLineItem(**values)
        print('[api_new.sequence_schedule_stations.clone_for_visit] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    def visit_stop(
        seed: ScheduleLineItem,
        require_seed_action: bool = False,
    ) -> bool:
        # 输出：bool。True 表示本次站点访问执行了至少一个合法动作并生成结果；
        # False 表示没有可执行动作，或强制指定站点的动作被前置条件阻塞。
        # 成功时还会修改闭包中的待办动作、已完成上车集合、输出序列和最后访问站点。
        nonlocal last_station
        selected = []
        selected_key = stop_key(seed)

        if require_seed_action:
            seed_components = [
                component
                for component in components
                if id(component["source"]) == id(seed)
            ]
            if not any(not is_blocked(component) for component in seed_components):
                _api_output_result = False
                print('[api_new.sequence_schedule_stations.visit_stop] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
                return _api_output_result

        while True:
            available_here = [
                component
                for component in components
                if stop_key(component["source"]) == selected_key
                and not is_blocked(component)
            ]
            if not available_here:
                break
            for component in available_here:
                components.remove(component)
                selected.append(component)
                if component["pickup"] and component["order_id"]:
                    completed_pickups.add(component["order_id"])

        if not selected:
            _api_output_result = False
            print('[api_new.sequence_schedule_stations.visit_stop] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

        sources = []
        if any(id(component["source"]) == id(seed) for component in selected):
            sources.append(seed)
        for component in selected:
            source = component["source"]
            if all(id(existing) != id(source) for existing in sources):
                sources.append(source)

        emitted_at_stop = []
        for source in sources:
            source_components = [
                component
                for component in selected
                if id(component["source"]) == id(source)
            ]
            emitted_at_stop.append(clone_for_visit(source, source_components))

        ordered.extend(emitted_at_stop)
        last_station = seed
        _api_output_result = True
        print('[api_new.sequence_schedule_stations.visit_stop] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    if forced_first is not None:
        if forced_first.stationStatus == 1:
            _api_output_result = None, [], removed_ids
            print('[api_new.sequence_schedule_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
        if not visit_stop(forced_first, require_seed_action=True):
            blocked = {
                component["order_id"]
                for component in components
                if id(component["source"]) == id(forced_first)
                and is_blocked(component)
                and component["order_id"]
            }
            _api_output_result = None, sorted(blocked), removed_ids
            print('[api_new.sequence_schedule_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

    while components:
        eligible = [component for component in components if not is_blocked(component)]
        if not eligible:
            blocked = {
                component["order_id"]
                for component in components
                if is_blocked(component) and component["order_id"]
            }
            _api_output_result = None, sorted(blocked), removed_ids
            print('[api_new.sequence_schedule_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

        if preserve_existing_order:
            selected = min(
                eligible,
                key=lambda component: (
                    component["source"].sort
                    if component["source"].sort is not None
                    else float("inf"),
                    component["source"].id
                    if component["source"].id is not None
                    else float("inf"),
                ),
            )
        elif distance_key is not None:
            selected = min(
                eligible,
                key=lambda component: distance_key(
                    last_station,
                    component["source"],
                ),
            )
        else:
            origin = start_position
            if last_station is not None:
                origin = list(map(float, last_station.location.split(",")))
            selected = min(
                eligible,
                key=lambda component: calc_tau(
                    origin,
                    list(map(float, component["source"].location.split(","))),
                ),
            )

        visit_stop(selected["source"])

    _api_output_result = arrived + ordered, [], list(dict.fromkeys(removed_ids))
    print('[api_new.sequence_schedule_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def annotate_station_action_types(stations: List[ScheduleLineItem]) -> None:
    # 输出：None；在原站点对象上填写 actionType：pickup=上车、dropoff=下车、mixed=两者都有。
    # 依据订单的上下车站识别动作；无匹配动作时保留原字段，查询失败时记录日志并结束。
    order_ids = []
    for station in stations:
        for value in (station.relateOrder or "").split(","):
            value = value.strip()
            if value.isdigit() and value not in order_ids:
                order_ids.append(value)

    if not order_ids:
        print('[api_new.annotate_station_action_types] 输出：', None, "；修改后的数据：", stations)
        return

    connection = get_mysql_connection()
    if not connection:
        print('[api_new.annotate_station_action_types] 输出：', None, "；修改后的数据：", stations)
        return

    try:
        placeholders = ",".join(["%s"] * len(order_ids))
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT id, boarding_station_id, get_off_station_id
                FROM bus_order
                WHERE id IN ({placeholders})
                """,
                tuple(order_ids),
            )
            order_stations = {
                str(row["id"]): row
                for row in cursor.fetchall()
            }

        for station in stations:
            station_id = normalize_station_id(station.stationId)
            actions = set()
            for value in (station.relateOrder or "").split(","):
                order_info = order_stations.get(value.strip())
                if not order_info:
                    continue
                if station_id == normalize_station_id(order_info.get("boarding_station_id")):
                    actions.add("pickup")
                if station_id == normalize_station_id(order_info.get("get_off_station_id")):
                    actions.add("dropoff")

            if len(actions) == 1:
                station.actionType = actions.pop()
            elif len(actions) > 1:
                station.actionType = "mixed"
    except Exception as exc:
        logger.warning("Failed to resolve schedule action types: %s", exc)
    finally:
        connection.close()
    print('[api_new.annotate_station_action_types] 输出：', None, "；修改后的数据：", stations)


def schedule_row_to_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    # 输出：面向接口的站点字典，把数据库字段转换成 carryId、stationId、relateOrder 等。
    # 站点 ID 会规范化，type 固定为 current，time 固定为 0，表示作为当前站记录组装；
    # 此转换函数本身不验证输入记录是否真的已到站。
    _api_output_result = {
        "id": row.get("id"), "carryId": row.get("carry_id"),
        "carId": row.get("car_id"),
        "relateOrder": row.get("relate_order"),
        "stationId": normalize_station_id(row.get("station_id")),
        "sort": row.get("sort"),
        "stationStatus": row.get("station_status"),
        "isNext": row.get("is_next"), "status": row.get("status"),
        "stationName": row.get("station_name", ""), "type": "current",
        "location": row.get("location"), "time": 0,
        "leave_time": row.get("leave_time"),
    }
    print('[api_new.schedule_row_to_dict] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def merge_relate_order(old_value: Optional[str], new_value: Optional[str]) -> Optional[str]:
    # 输出：合并去重后的订单 ID 字符串，以逗号分隔，保留首次出现的顺序。
    # 没有有效订单片段时返回 old_value or new_value，因此结果可能为 None 或空字符串。
    orders = []
    for value in (old_value, new_value):
        for order in (value or "").split(","):
            order = order.strip()
            if order and order not in orders:
                orders.append(order)
    _api_output_result = ",".join(orders) if orders else old_value or new_value
    print('[api_new.merge_relate_order] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def can_merge_station(left: ScheduleLineItem, right: ScheduleLineItem) -> bool:
    # 输出：bool。左右记录站点 ID 相同且非 None，并且都没有离站时间时返回 True。
    # 此判断不检查订单动作、行程或删除状态；是否相邻由调用方决定。
    _api_output_result = (
        left.stationId is not None
        and left.stationId == right.stationId
        and not has_left_station(left)
        and not has_left_station(right)
    )
    print('[api_new.can_merge_station] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def merge_station(target: ScheduleLineItem, source: ScheduleLineItem) -> ScheduleLineItem:
    # 输出：合并后的 target 本身（ScheduleLineItem），不是副本。
    # 原地合并关联订单、补齐缺失的 ID/车辆/位置/离站时间，并保留已到站状态；不删除 source。
    target.relateOrder = merge_relate_order(target.relateOrder, source.relateOrder)
    if not target.id:
        target.id = source.id
    if not target.carId:
        target.carId = source.carId
    if not target.location:
        target.location = source.location
    if target.stationStatus != 1 and source.stationStatus == 1:
        target.stationStatus = source.stationStatus
    if not target.leave_time:
        target.leave_time = source.leave_time
    _api_output_result = target
    print('[api_new.merge_station] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def group_same_active_stations_with_delete_ids(
    stations: List[ScheduleLineItem],
    preserve_arrived: bool = False,
) -> Tuple[List[ScheduleLineItem], List[int]]:
    # 输出：(合并后的站点对象列表, 冗余旧路线记录 ID 列表)。
    # 只合并相邻且同站未离站的记录；preserve_arrived=True 时已到站输入行先直接保留。
    # 合并会修改保留的对象；删除列表去重，只给出候选 ID，本函数不执行数据库删除。
    grouped = []
    delete_ids = []
    for station in stations:
        # A station already reached is a physical state of the vehicle.  It
        # must remain addressable by its original ID until the vehicle leaves.
        if preserve_arrived and station.stationStatus == 1:
            grouped.append(station)
            continue

        matched = grouped[-1] if grouped and can_merge_station(grouped[-1], station) else None
        if matched:
            target_id = matched.id
            source_id = station.id
            merge_station(matched, station)
            if target_id and source_id and target_id != source_id:
                delete_ids.append(source_id)
        else:
            grouped.append(station)
    _api_output_result = grouped, list(dict.fromkeys(delete_ids))
    print('[api_new.group_same_active_stations_with_delete_ids] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def group_same_active_stations(stations: List[ScheduleLineItem]) -> List[ScheduleLineItem]:
    # 输出：相邻同站未离站记录合并后的 ScheduleLineItem 列表。
    # 内部会原地修改合并目标，并丢弃辅助函数返回的删除 ID 列表，不执行数据库操作。
    grouped, _ = group_same_active_stations_with_delete_ids(stations)
    _api_output_result = grouped
    print('[api_new.group_same_active_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def remove_inactive_arrived_station_orders(
    stations: List[ScheduleLineItem],
    station_actions: Dict[int, Dict[str, set]],
) -> None:
    # 输出：None；原地更新已到站对象的 relateOrder，去除失效订单。
    # 若去除后会变成空站点，则保留该站原关联内容，以保留车辆当前到站记录。
    """Clean inactive orders without turning a current stop into an empty row."""
    for station in stations:
        if station.stationStatus != 1:
            continue

        inactive_orders = station_actions.get(id(station), {}).get("inactive", set())
        if not inactive_orders:
            continue

        original_orders = [
            order_id.strip()
            for order_id in str(station.relateOrder or "").split(",")
            if order_id.strip()
        ]
        retained_orders = [
            order_id for order_id in original_orders
            if order_id not in inactive_orders
        ]
        if not retained_orders:
            logger.info(
                "Keeping arrived station id=%s stationId=%s with its original "
                "relation because all related orders are inactive",
                station.id,
                station.stationId,
            )
            continue

        station.relateOrder = ",".join(retained_orders)
        logger.info(
            "Removed inactive orders from arrived station id=%s stationId=%s "
            "removed=%s retained=%s",
            station.id,
            station.stationId,
            sorted(set(original_orders) - set(retained_orders)),
            retained_orders,
        )
    print('[api_new.remove_inactive_arrived_station_orders] 输出：', None, "；修改后的数据：", stations)


def exclude_arrived_station_ids(
    stations: List[ScheduleLineItem],
    station_ids: List[int],
) -> List[int]:
    # 输出：从候选 ID 列表中排除已到站路线记录 ID 后的新列表。
    # 这里的 ID 指路线记录主键 station.id，不是物理站点 stationId；保留剩余输入的顺序与重复项。
    """Never expose a physically arrived row as a deletion candidate."""
    arrived_ids = {
        str(station.id)
        for station in stations
        if station.id is not None and station.stationStatus == 1
    }
    _api_output_result = [
        station_id
        for station_id in station_ids
        if str(station_id) not in arrived_ids
    ]
    print('[api_new.exclude_arrived_station_ids] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def is_active_schedule_item(item: Dict[str, Any]) -> bool:
    # 输出：bool。leave_time 为空或仅含空白时返回 True，表示尚未离站。
    # 此处的 active 只检查离站时间，不检查 status、stationStatus 或订单状态。
    _api_output_result = not str(item.get("leave_time") or "").strip()
    print('[api_new.is_active_schedule_item] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def merge_schedule_item(target: Dict[str, Any], source: Dict[str, Any]) -> Dict[str, Any]:
    # 输出：原地修改后的 target 字典。合并 relateOrder；
    # 两条记录经 schedule_action_type 识别出的动作不一致时，将 type 改为 mixed。
    target["relateOrder"] = merge_relate_order(
        target.get("relateOrder"),
        source.get("relateOrder"),
    )
    if schedule_action_type(target) != schedule_action_type(source):
        target["type"] = "mixed"
    _api_output_result = target
    print('[api_new.merge_schedule_item] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def schedule_action_type(item: Dict[str, Any]) -> Optional[str]:
    # 输出：规范化后的 "pickup" 或 "dropoff" 字符串；
    # 输入 type 为 mixed、current、空值或其他内容时返回 None。
    action_type = str(item.get("type") or "").strip().lower()
    if action_type == 'station_call':
        # 合并同站访问时按到上车站处理；不据此更新订单为已上车或增加人数。
        return 'pickup'
    _api_output_result = action_type if action_type in {"pickup", "dropoff"} else None
    print('[api_new.schedule_action_type] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def absorb_current_station_pickups(
    current_stations: List[Dict[str, Any]],
    items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    # 输出：未被当前到站记录吸收的任务字典列表，保留输入顺序。
    # 同站待上车任务的订单会并入 current_stations 中对应记录的 relateOrder，原任务从返回列表排除。
    # 因此返回值只是剩余任务，合并后的当前站需要从被原地修改的 current_stations 中取得。
    """Merge pickups at an arrived-unleft station into its current row."""
    active_current_by_station = {}
    for current in current_stations:
        station_id = normalize_station_id(current.get("stationId"))
        if (
            station_id is not None
            and current.get("stationStatus") == 1
            and is_active_schedule_item(current)
        ):
            active_current_by_station.setdefault(station_id, current)

    remaining = []
    for item in items:
        station_id = normalize_station_id(item.get("stationId"))
        current = active_current_by_station.get(station_id)
        if (
            current is None
            or schedule_action_type(item) != "pickup"
            or not is_active_schedule_item(item)
        ):
            remaining.append(item)
            continue

        current["relateOrder"] = merge_relate_order(
            current.get("relateOrder"),
            item.get("relateOrder"),
        )
        logger.info(
            "Absorbed pickup orders %s into current station id=%s stationId=%s",
            item.get("relateOrder"),
            current.get("id"),
            station_id,
        )

    _api_output_result = remaining
    print('[api_new.absorb_current_station_pickups] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def remove_inactive_current_station_orders(
    current_stations: List[Dict[str, Any]],
    active_order_ids: set,
) -> None:
    # 输出：None；原地更新 current_stations 中的 relateOrder，仅保留有效订单。
    # 如果某条当前站记录没有任何有效订单可保留，则保留其原关联内容，不把当前站清成空记录。
    """Clean inactive orders without emptying the physical current stop."""
    for current in current_stations:
        original_orders = [
            order_id.strip()
            for order_id in str(current.get("relateOrder") or "").split(",")
            if order_id.strip()
        ]
        retained_orders = [
            order_id for order_id in original_orders
            if order_id in active_order_ids
        ]
        if not retained_orders:
            logger.info(
                "Keeping arrived-unleft station id=%s stationId=%s with its "
                "original relation because no active orders remain",
                current.get("id"),
                current.get("stationId"),
            )
            continue
        if retained_orders == original_orders:
            continue

        current["relateOrder"] = ",".join(retained_orders)
        logger.info(
            "Removed inactive orders from arrived-unleft station id=%s "
            "stationId=%s removed=%s retained=%s",
            current.get("id"),
            current.get("stationId"),
            sorted(set(original_orders) - set(retained_orders)),
            retained_orders,
        )
    print('[api_new.remove_inactive_current_station_orders] 输出：', None, "；修改后的数据：", current_stations)


def group_same_active_schedule_items(
    items: List[Dict[str, Any]],
    arrived_sort: int = 0,
) -> List[Dict[str, Any]]:
    # 输出：合并相邻同站未离站任务、重新设置顺序后的字典列表；输入字典会被原地修改。
    # 已到站记录保留原 sort，isNext=0；其他记录从 arrived_sort+1 连续编号，只有第一条 isNext=1。
    # 此函数不返回删除 ID，也不保存到数据库。
    grouped = []
    for item in items:
        matched = None
        if grouped:
            current = grouped[-1]
            if (
                is_active_schedule_item(current)
                and is_active_schedule_item(item)
                and normalize_station_id(current.get("stationId"))
                == normalize_station_id(item.get("stationId"))
                and normalize_station_id(current.get("stationId")) is not None
            ):
                matched = current
        if matched:
            merge_schedule_item(matched, item)
        else:
            grouped.append(item)

    pending_sort = arrived_sort + 1
    for item in grouped:
        if item.get("stationStatus") == 1:
            item["isNext"] = 0
        else:
            item["sort"] = pending_sort
            item["isNext"] = 1 if pending_sort == arrived_sort + 1 else 0
            pending_sort += 1
    _api_output_result = grouped
    print('[api_new.group_same_active_schedule_items] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def load_reorder_route_stations(
    request: ReorderRequest,
) -> Tuple[Optional[List[ScheduleLineItem]], Optional[Dict[str, Any]]]:
    # 输出：(站点对象列表或 None, 过期/不匹配详情或 None)。
    # 正常时返回数据库当前有效行程的站点和 None；请求没有车辆 ID 时回退为请求列表和 None。
    # 无有效行程、请求行程不匹配或指定记录不在当前线路中时，返回 (None, 详情字典)，供接口拒绝重排。
    """Use the committed current carry as the source of a driver reorder."""
    request_stations = request.scheduleLineList
    car_id = next(
        (station.carId for station in request_stations if station.carId is not None),
        None,
    )
    if car_id is None:
        _api_output_result = request_stations, None
        print('[api_new.load_reorder_route_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    current_schedule = get_current_carry_schedule(car_id)
    if current_schedule is None:
        _api_output_result = None, {
            "carId": car_id,
            "changedScheduleLineId": request.changedScheduleLineId,
            "reason": "noActiveCarry",
        }
        print('[api_new.load_reorder_route_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    current_carry_id, schedule_rows = current_schedule
    request_carry_id = next(
        (
            station.carryId
            for station in request_stations
            if station.carryId is not None
        ),
        None,
    )
    if (
        request_carry_id is not None
        and str(request_carry_id) != str(current_carry_id)
    ):
        _api_output_result = None, {
            "carId": car_id,
            "requestCarryId": request_carry_id,
            "currentCarryId": current_carry_id,
            "changedScheduleLineId": request.changedScheduleLineId,
        }
        print('[api_new.load_reorder_route_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    current_stations = [schedule_row_to_item(row) for row in schedule_rows]
    current_station_ids = {
        station.id for station in current_stations if station.id is not None
    }
    if request.changedScheduleLineId not in current_station_ids:
        _api_output_result = None, {
            "carId": car_id,
            "carryId": current_carry_id,
            "changedScheduleLineId": request.changedScheduleLineId,
            "currentScheduleLineIds": sorted(current_station_ids),
        }
        print('[api_new.load_reorder_route_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    logger.info(
        "Loaded %s committed route rows for reorder car=%s carry=%s; "
        "ignoring %s request snapshot rows",
        len(current_stations),
        car_id,
        current_carry_id,
        len(request_stations),
    )
    _api_output_result = current_stations, None
    print('[api_new.load_reorder_route_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


def load_cancel_route_stations(
    request: CancelOrderRequest,
) -> List[ScheduleLineItem]:
    # 输出：供取消订单后重排的 ScheduleLineItem 列表，优先使用数据库当前有效行程。
    # 车辆无法确定、当前行程无法读取或请求行程与当前行程不一致时，回退为请求中的原站点列表。
    # 可能返回 []；本函数本身不从路线删除订单。
    """Load the pre-commit current route while Java holds its cancel transaction."""
    request_stations = request.scheduleLineList
    car_id = resolve_cancel_car_id(request)
    if car_id is None:
        logger.warning(
            "cancel-order request has no carId; using %s request route rows",
            len(request_stations),
        )
        _api_output_result = request_stations
        print('[api_new.load_cancel_route_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    current_schedule = get_current_carry_schedule(car_id)
    if current_schedule is None:
        logger.warning(
            "No active committed route found for cancel-order car=%s; "
            "using %s request route rows",
            car_id,
            len(request_stations),
        )
        _api_output_result = request_stations
        print('[api_new.load_cancel_route_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    current_carry_id, schedule_rows = current_schedule
    request_carry_id = request.carry_id
    if request_carry_id is None:
        request_carry_id = next(
            (
                station.carryId
                for station in request_stations
                if station.carryId is not None
            ),
            None,
        )
    if (
        request_carry_id is not None
        and str(request_carry_id) != str(current_carry_id)
    ):
        logger.warning(
            "cancel-order carry changed for car=%s requestCarry=%s "
            "currentCarry=%s; using request rows",
            car_id,
            request_carry_id,
            current_carry_id,
        )
        _api_output_result = request_stations
        print('[api_new.load_cancel_route_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    current_stations = [schedule_row_to_item(row) for row in schedule_rows]
    logger.info(
        "Loaded %s pre-commit route rows for cancel-order car=%s carry=%s; "
        "ignoring %s post-delete request rows",
        len(current_stations),
        car_id,
        current_carry_id,
        len(request_stations),
    )
    _api_output_result = current_stations
    print('[api_new.load_cancel_route_stations] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


# ==============================
# Route planning endpoint
# ==============================

def express_dispatch_response(request, dispatch_fence_id, order_id=None):
    """输出快线预估/正式匹配响应；只关联已有固定站点，不持久化、不重排。"""
    try:
        match = match_express_vehicle(
            request.pickup_station.stationId, request.dropoff_station.stationId,
            request.passenger_count, dispatch_fence_id, order_id=order_id,
        )
        if match is None:
            return fail("未找到未锁定、已出车、方向站序匹配、未经过上车站且容量足够的快线车辆")
        if order_id is None:
            return success(build_express_estimate(match, request.pickup_station.stationId))
        return success(build_express_schedule(match, order_id))
    except Exception:
        logger.exception("快线匹配失败")
        return fail("快线匹配数据暂不可用，请稍后重试")


@app.post("/station-call/complete-info")
def station_call_complete_info(request: StationCallInput):
    """Body 提供订单补全字段；读取原车辆和既有任务，计算但不写库。"""
    try:
        return success(complete_station_call_order(request.model_dump()))
    except StationCallUnavailable as exc:
        return fail(str(exc))
    except (ValueError, TypeError, KeyError, IndexError, OverflowError):
        logger.exception('站杆补全任务数据无效')
        return fail('站杆订单或车辆任务数据不完整，无法补充路线')
    except Exception:
        logger.exception('站杆补全任务失败')
        return fail('站杆订单补全数据暂不可用，请稍后重试')


@app.post('/station-call/select-vehicle')
def station_call_select_vehicle(request: StationCallSelectionInput):
    """按订单 ID 重排选车，成功仅返回与普通巡游命名一致的站点任务列表。"""
    try:
        result = select_station_call_vehicle(request.id)
        logger.info('站杆选车计算详情 order_id=%s result=%s', request.id, result)
        schedule_list = [
            {
                'id': row['id'],
                'carId': row['car_id'],
                'carryId': row['carry_id'],
                'stationId': row['station_id'],
                'relateOrder': row['relate_order'],
                'sort': row['sort'],
                'stationStatus': row['station_status'],
                'isNext': row['is_next'],
                'status': row['status'],
                'leave_time': row['leave_time'],
                'time': row['estimated_arrival_duration'],
            }
            for row in result['schedule_line_list']
        ]
        return success(schedule_list)
    except StationCallUnavailable as exc:
        return fail(str(exc), {'rejected_vehicles': exc.diagnostics} if exc.diagnostics else None)
    except Exception:
        logger.exception('站杆重排选车失败')
        return fail('站杆选车数据暂不可用，请稍后重试')


@app.post("/plan-route")
async def plan_route(order: UserItem):

    # 输出：JSONResponse。成功时 code=0，data 是匹配车辆整理后的站点任务列表。
    # 每项的 carId=实际车辆 ID，stationId=物理站点 ID，relateOrder=逗号分隔的关联订单，
    # sort=执行序号，isNext=是否下一站，stationStatus=到站状态（0待到站、1已到站），
    # type=pickup/dropoff/current/mixed 等任务类型，time=算法相对时间（分钟），不是日期时间。
    # 当前站条目还可带已有路线记录 id、carryId；直接上车时有 directBoarding、orderStatus、waitStationId 顶层字段。
    # 无法确定运营区、没有合格车辆或未匹配成功时返回 code=1 和原因；本函数不把派单结果写入数据库。
    dispatch_fence_id = resolve_dispatch_fence_id(
        order_id=order.order_id,
        explicit_fence_id=order.fence_id,
        pickup_station_id=order.pickup_station.stationId,
    )
    if dispatch_fence_id is None:
        _api_output_result = fail('\u672a\u67e5\u8be2\u5230\u8ba2\u5355\u8fd0\u8425\u533a\uff0c\u65e0\u6cd5\u6d3e\u5355')
        print('[api_new.plan_route] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    logger.info(
        'Order %s dispatch fence resolved to %s',
        order.order_id,
        dispatch_fence_id,
    )

    if order.order_type == 3:
        return express_dispatch_response(order, dispatch_fence_id, order_id=order.order_id)

    logger.info(f"订单规划: {order.order_id}")
    curr_lng, curr_lat = map(float, order.current_position.split(','))
    pickup_lng, pickup_lat = map(float, order.pickup_station.location.split(','))
    dropoff_lng, dropoff_lat = map(float, order.dropoff_station.location.split(','))

    o = np.array([pickup_lng, pickup_lat])
    d = np.array([dropoff_lng, dropoff_lat])

    direct_distance = calc_tau(o, d)

    user_dict = {
        'id': order.order_id,
        'lon': curr_lng,
        'lat': curr_lat,
        'dest_lon': dropoff_lng,
        'dest_lat': dropoff_lat,
        'pickup_lon': pickup_lng,
        'pickup_lat': pickup_lat,
        'passenger_count': order.passenger_count,
        'pickup_station_id': order.pickup_station.stationId,
        'dropoff_station_id': order.dropoff_station.stationId,
        'current_location': order.current_position
    }

    O, V = generate_single_user_order_with_id(
        user_dict,
        direct_distance,
        {},
        require_active_roster=True,
        required_fence_id=dispatch_fence_id,
    )

    if not O or not V:
        _api_output_result = fail(
            f"\u8ba2\u5355{order.order_id}\u672a\u83b7\u53d6\u5230"
            "同运营区且满足巡游排班与固定线路运力锁定要求的附近车辆"
        )
        print('[api_new.plan_route] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    attach_active_wait_records(V)
    V_prime, feasible_pairs, direction_scores, eta_cache = screen_V_prime(O, V)

    if not V_prime:
        _api_output_result = fail("当前没有合适的车辆可以为您服务")
        print('[api_new.plan_route] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    status, matches = optimize_batch(O, V_prime, feasible_pairs, direction_scores, eta_cache)

    if not isinstance(matches, dict) or order.order_id not in matches:
        logger.warning(
            "Order %s has no optimized vehicle match, solverStatus=%s",
            order.order_id,
            status,
        )
        _api_output_result = fail("\u672a\u5339\u914d\u5230\u5408\u9002\u8f66\u8f86")
        print('[api_new.plan_route] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    vehicle_assignments = {v['id']: [] for v in V_prime}

    if isinstance(matches, dict):
        for order_id, info in matches.items():
            vehicle_assignments[info['vehicle']].append(
                (order_id, info['pickup_time'], info['dropoff_time'])
            )

    vehicle_routes = generate_vehicle_routes(
        O, V_prime, matches, vehicle_assignments
    )

    # 获取匹配到的真实车辆及其候客状态
    matched_vehicle = None
    car_id = None
    if isinstance(matches, dict):
        v_dict = {v['id']: v for v in V_prime}
        match_info = matches.get(order.order_id)
        if match_info:
            matched_vehicle = v_dict.get(match_info['vehicle'])
        if matched_vehicle:
            car_id = matched_vehicle.get('real_car_id')

    # 转换为 bus_schedule_line 格式的 list
    schedule_list = []
    for v_id, route_info in vehicle_routes.items():
        steps = route_info.get('steps', [])
        for idx, step in enumerate(steps):
            schedule_list.append({
                "carId": car_id,
                "relateOrder": str(step.get('order_id', '')),
                "stationId": step.get('station_id'),
                "sort": idx + 1,
                "stationStatus": 0,
                "isNext": 1 if idx == 0 else 0,
                "status": 0,
                "stationName": step.get('station_name', ''),
                "type": step.get('type', ''),
                "location": step.get('location', []),
                "time": step.get('time'),
                "leave_time": ""
            })

    current_stations = [
        schedule_row_to_dict(row)
        for row in get_arrived_unleft_stations(car_id)
    ]
    pickup_station_id = normalize_station_id(order.pickup_station.stationId)
    if any(
        normalize_station_id(station.get("stationId")) == pickup_station_id
        for station in current_stations
    ):
        remove_inactive_current_station_orders(
            current_stations,
            get_active_order_ids(car_id),
        )
    arrived_sort = get_max_arrived_sort(car_id=car_id)
    wait_record = (
        matched_vehicle.get("active_wait_record")
        if matched_vehicle
        else None
    )
    schedule_list, direct_boarding = apply_waiting_station_boarding(
        schedule_list=schedule_list,
        current_stations=current_stations,
        wait_record=wait_record,
        order_id=order.order_id,
        pickup_station_id=pickup_station_id,
        car_id=car_id,
        arrived_sort=arrived_sort,
        pickup_location=order.pickup_station.location,
    )
    schedule_list = absorb_current_station_pickups(
        current_stations,
        schedule_list,
    )
    effective_arrived_sort = arrived_sort
    for station in current_stations + schedule_list:
        if station.get("stationStatus") != 1:
            continue
        try:
            effective_arrived_sort = max(
                effective_arrived_sort,
                int(station.get("sort") or 0),
            )
        except (TypeError, ValueError):
            continue
    schedule_list = group_same_active_schedule_items(
        current_stations + schedule_list,
        arrived_sort=effective_arrived_sort,
    )

    _api_output_result = plan_route_success_response(
        schedule_list,
        direct_boarding=direct_boarding,
        wait_record=wait_record,
    )
    print('[api_new.plan_route] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


# ==============================
# 预估到达时间
# ==============================

@app.post("/estimate-arrival")
async def estimate_arrival(request: EstimateInput):

    # 输出：JSONResponse。成功时 code=0，data 包含 carId、stationId、onTheWay、estimatedArrivalTime、routes。
    # estimatedArrivalTime 是车辆当前位置直达上车站的预计分钟数（保留两位小数），
    # 不是完成已有路线后的到站时间，也不是钟表时间；onTheWay 在当前实现中固定为 True。
    # routes 按算法车辆 ID 索引，含 start_pos 和一个上车站 steps，用于展示这次直达预估。
    # 无运营区、无合格车辆或匹配失败时返回 code=1 和原因；此接口仅预估，不保存派单结果。
    dispatch_fence_id = resolve_dispatch_fence_id(
        explicit_fence_id=request.fence_id,
        pickup_station_id=request.pickup_station.stationId,
    )
    if dispatch_fence_id is None:
        _api_output_result = fail('\u672a\u67e5\u8be2\u5230\u8ba2\u5355\u8fd0\u8425\u533a\uff0c\u65e0\u6cd5\u9884\u4f30\u6d3e\u5355')
        print('[api_new.estimate_arrival] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    logger.info(
        'Estimate request dispatch fence resolved to %s',
        dispatch_fence_id,
    )

    if request.order_type == 3:
        return express_dispatch_response(request, dispatch_fence_id)

    curr_lng, curr_lat = map(float, request.current_position.split(','))
    pickup_lng, pickup_lat = map(float, request.pickup_station.location.split(','))
    dropoff_lng, dropoff_lat = map(float, request.dropoff_station.location.split(','))

    o = np.array([pickup_lng, pickup_lat])
    d = np.array([dropoff_lng, dropoff_lat])

    direct_distance = calc_tau(o, d)

    user_dict = {
        'id': 1,
        'lon': curr_lng,
        'lat': curr_lat,
        'dest_lon': dropoff_lng,
        'dest_lat': dropoff_lat,
        'pickup_lon': pickup_lng,
        'pickup_lat': pickup_lat,
        'passenger_count': request.passenger_count,
        'pickup_station_id': request.pickup_station.stationId,
        'dropoff_station_id': request.dropoff_station.stationId,
        'current_location': request.current_position
    }

    O, V = generate_single_user_order_with_id(
        user_dict,
        direct_distance,
        {},
        require_active_roster=True,
        required_fence_id=dispatch_fence_id,
    )

    if not O or not V:
        _api_output_result = fail("未获取到同运营区且满足巡游排班与固定线路运力锁定要求的附近车辆")
        print('[api_new.estimate_arrival] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    V_prime, feasible_pairs, direction_scores, eta_cache = screen_V_prime(O, V)

    if not V_prime:
        _api_output_result = fail("当前没有合适车辆")
        print('[api_new.estimate_arrival] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    status, matches = optimize_batch(O, V_prime, feasible_pairs, direction_scores, eta_cache)

    if not matches:
        _api_output_result = fail("未匹配到合适车辆")
        print('[api_new.estimate_arrival] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    matched_vehicle = None
    matched_info = None
    on_the_way = True
    if isinstance(matches, dict):
        v_dict = {v['id']: v for v in V_prime}
        for order_id, info in matches.items():
            matched_vehicle = v_dict.get(info['vehicle'])
            if matched_vehicle:
                matched_info = info
                break

    if matched_vehicle is None:
        _api_output_result = fail("未获取到匹配车辆")
        print('[api_new.estimate_arrival] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    car_id = matched_vehicle.get('real_car_id')
    direct_pickup_eta = calc_tau(matched_vehicle['pos'], O[0]['o'])
    logger.info(
        "estimate-arrival display ETA car=%s station=%s direct=%.2fmin "
        "scheduled=%.2fmin",
        car_id,
        request.pickup_station.stationId,
        direct_pickup_eta,
        float((matched_info or {}).get("pickup_time") or 0),
    )
    target_pickup = {
        "type": "pickup",
        "order_id": 1,
        "time": direct_pickup_eta,
        "location": O[0]['o'].tolist(),
        "station_name": f"上车站点({pickup_lng:.4f}, {pickup_lat:.4f})",
        "station_id": request.pickup_station.stationId,
    }
    estimate_routes = {
        matched_vehicle['id']: {
            "start_pos": matched_vehicle['pos'].tolist(),
            "steps": [target_pickup],
        }
    }

    result = {
        "carId": car_id,
        "onTheWay": on_the_way,
        "stationId": request.pickup_station.stationId,
        "estimatedArrivalTime": round(direct_pickup_eta, 2),
        "routes": estimate_routes,
    }

    _api_output_result = success(result)
    print('[api_new.estimate_arrival] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


# ==============================
# 重新排序
# ==============================

@app.post("/reorder-schedule")
async def reorder_schedule(request: ReorderRequest):

    # 输出：JSONResponse。正常成功时 code=0，data 是重新安排的待到站记录列表，
    # sort 从已到站最大序号之后递增，首条 isNext=1；isNew=True 表示还没有可复用的旧记录 ID。
    # 列表末尾可能追加只有 {"id": 旧记录ID} 的条目，表示需要删除的冗余记录，不是一个新站点。
    # 特殊分支：找不到指定记录时，data 是 {"scheduleLineList": [], "deleteIds": []}，并非列表。
    # 请求线路过期、订单动作信息不全或顺序不合法时返回 code=1，data 可含过期详情或 orderIds。
    # 这里只返回重排建议，不执行数据库更新或删除。
    car_lng, car_lat = map(float, request.carLocation.split(','))
    logger.info(
        "reorder-schedule request: changedScheduleLineId=%s, carLocation=%s, "
        "scheduleLineIds=%s",
        request.changedScheduleLineId,
        request.carLocation,
        [station.id for station in request.scheduleLineList],
    )

    def reorder_success(data):
        # 输出：记录本次重排日志后，返回 success(data) 生成的 HTTP 200、code=0 响应。
        # data 原样交给统一响应函数，不在此处改变站点格式。
        logger.info(
            "reorder-schedule result: changedScheduleLineId=%s, "
            "code=0, data=%s",
            request.changedScheduleLineId,
            data,
        )
        _api_output_result = success(data)
        print('[api_new.reorder_schedule.reorder_success] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    def reorder_fail(message, data=None):
        # 输出：记录本次重排失败日志后，返回 HTTP 200、code=1 的 JSONResponse。
        # msg 为 message，data 为错误详情；未提供详情时为 []。
        logger.warning(
            "reorder-schedule result: changedScheduleLineId=%s, "
            "code=1, msg=%s, data=%s",
            request.changedScheduleLineId,
            message,
            data if data is not None else [],
        )
        _api_output_result = fail(message, data)
        print('[api_new.reorder_schedule.reorder_fail] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    route_stations, stale_route_data = load_reorder_route_stations(request)
    if route_stations is None:
        _api_output_result = reorder_fail(
            "请求线路已过期，当前行程已变化，请刷新后重试",
            stale_route_data,
        )
        print('[api_new.reorder_schedule] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    next_station = None

    for s in route_stations:
        if s.id == request.changedScheduleLineId:
            next_station = s

    if not next_station:
        _api_output_result = reorder_success({"scheduleLineList": [], "deleteIds": []})
        print('[api_new.reorder_schedule] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    station_actions = get_schedule_order_actions(route_stations)
    if station_actions is None:
        _api_output_result = reorder_fail("\u672a\u67e5\u8be2\u5230\u5b8c\u6574\u7684\u8ba2\u5355\u4e0a\u4e0b\u8f66\u4fe1\u606f\uff0c\u65e0\u6cd5\u5b89\u5168\u91cd\u6392")
        print('[api_new.reorder_schedule] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    def local_distance_key(last_station, station):
        # 输出：用于比较远近的非负浮点分数，是纬度修正后的经纬度差平方和。
        # 分数越小越优先，不是公里数或分钟数；目标位置缺失或无法解析时返回正无穷。
        origin = [car_lng, car_lat]
        if last_station is not None and last_station.location:
            try:
                origin = list(map(float, last_station.location.split(',')))
            except (TypeError, ValueError):
                pass

        if not station.location:
            _api_output_result = float("inf")
            print('[api_new.reorder_schedule.local_distance_key] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
        try:
            destination = list(map(float, station.location.split(',')))
        except (TypeError, ValueError):
            _api_output_result = float("inf")
            print('[api_new.reorder_schedule.local_distance_key] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

        latitude_scale = math.cos(
            math.radians((origin[1] + destination[1]) / 2.0)
        )
        longitude_delta = (origin[0] - destination[0]) * latitude_scale
        latitude_delta = origin[1] - destination[1]
        _api_output_result = longitude_delta ** 2 + latitude_delta ** 2
        print('[api_new.reorder_schedule.local_distance_key] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    sequenced, blocked_orders, removed_ids = sequence_schedule_stations(
        route_stations,
        station_actions,
        [car_lng, car_lat],
        forced_first=next_station,
        distance_key=local_distance_key,
    )
    if sequenced is None:
        if blocked_orders:
            _api_output_result = reorder_fail(
                "\u6307\u5b9a\u987a\u5e8f\u4f1a\u5bfc\u81f4\u8ba2\u5355\u5148\u4e0b\u8f66\u540e\u4e0a\u8f66",
                {"orderIds": blocked_orders},
            )
            print('[api_new.reorder_schedule] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
        _api_output_result = reorder_fail("\u7ebf\u8def\u5b58\u5728\u65e0\u6cd5\u6ee1\u8db3\u7684\u4e0a\u4e0b\u8f66\u987a\u5e8f")
        print('[api_new.reorder_schedule] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    grouped, delete_ids = group_same_active_stations_with_delete_ids(
        sequenced,
        preserve_arrived=True,
    )
    delete_ids = exclude_arrived_station_ids(
        route_stations,
        list(dict.fromkeys(removed_ids + delete_ids)),
    )
    ordered = [station for station in grouped if station.stationStatus != 1]

    source_stations = {
        station.id: station
        for station in route_stations
        if station.id is not None
    }
    reusable_ids = []
    for delete_id in delete_ids:
        source = source_stations.get(delete_id)
        if (
            source is not None
            and source.stationStatus != 1
            and not has_left_station(source)
        ):
            reusable_ids.append(delete_id)

    reused_ids = set()
    for station in ordered:
        if station.id is None and reusable_ids:
            station.id = reusable_ids.pop(0)
            reused_ids.add(station.id)
    if reused_ids:
        delete_ids = [
            delete_id for delete_id in delete_ids
            if delete_id not in reused_ids
        ]

    carry_id = next(
        (s.carryId for s in route_stations if s.carryId is not None),
        None,
    )
    car_id = next(
        (s.carId for s in route_stations if s.carId is not None),
        None,
    )
    start_sort = get_max_arrived_sort(car_id=car_id, carry_id=carry_id)

    result = []
    for idx, station in enumerate(ordered):
        result.append({
            "id": station.id,
            "carryId": station.carryId,
            "stationId": station.stationId,
            "carId": station.carId,
            "relateOrder": station.relateOrder,
            "stationStatus": station.stationStatus,
            "leave_time": station.leave_time,
            "status": station.status,
            "isNew": station.id is None,
            "isNext": 1 if idx == 0 else 0,
            "sort": start_sort + idx + 1,
        })
    result.extend({"id": delete_id} for delete_id in delete_ids)
    _api_output_result = reorder_success(result)
    print('[api_new.reorder_schedule] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


# ==============================
# 取消订单
# ==============================

@app.post("/cancel-order")
async def cancel_order(request: CancelOrderRequest):

    # 输出：JSONResponse。成功时 code=0，data 是取消订单后保留的当前站及后续任务列表。
    # 每项含 id、carryId、stationId、carId、relateOrder、stationStatus、leave_time、status、isNew、isNext、sort。
    # 当前站保留原 sort 且 isNext=0；后续站顺序接在已到站序号之后，第一条待到站记录 isNext=1。
    # 当前实现没有把计算出的 delete_ids 单独返回；动作信息缺失或先上后下无法满足时返回 code=1。
    # 此函数不直接更新数据库中的订单状态，也不执行路线持久化。
    car_lng, car_lat = map(float, request.carLocation.split(','))
    route_stations = load_cancel_route_stations(request)

    cancel_order_ids = get_cancel_order_ids(request)
    cancel_order_fallbacks = {
        order_id: {
            "id": order_id,
            "boarding_station_id": None,
            "get_off_station_id": None,
            "order_status": 102,
        }
        for order_id in cancel_order_ids
    }
    station_actions = get_schedule_order_actions(
        route_stations,
        fallback_order_stations=cancel_order_fallbacks,
        forced_inactive_order_ids=cancel_order_ids,
    )
    if station_actions is None:
        _api_output_result = fail("Cannot safely reorder without complete order stop information")
        print('[api_new.cancel_order] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    force_inactive_schedule_orders(
        route_stations,
        station_actions,
        cancel_order_ids,
    )
    remove_inactive_arrived_station_orders(
        route_stations,
        station_actions,
    )

    sequenced, blocked_orders, removed_ids = sequence_schedule_stations(
        route_stations,
        station_actions,
        [car_lng, car_lat],
        preserve_existing_order=True,
    )
    if sequenced is None:
        _api_output_result = fail(
            "Remaining route violates pickup-before-dropoff",
            {"orderIds": blocked_orders},
        )
        print('[api_new.cancel_order] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    grouped, delete_ids = group_same_active_stations_with_delete_ids(
        sequenced,
        preserve_arrived=True,
    )
    delete_ids = exclude_arrived_station_ids(
        route_stations,
        list(dict.fromkeys(removed_ids + delete_ids)),
    )
    arrived = [station for station in grouped if station.stationStatus == 1]
    remaining = [station for station in grouped if station.stationStatus != 1]
    result = []

    for station in arrived:
        result.append({
            "id": station.id,
            "carryId": station.carryId,
            "stationId": station.stationId,
            "carId": station.carId,
            "relateOrder": station.relateOrder,
            "stationStatus": station.stationStatus,
            "leave_time": station.leave_time,
            "status": station.status,
            "isNew": station.id is None,
            "isNext": 0,
            "sort": station.sort,
        })

    carry_id = next(
        (s.carryId for s in route_stations if s.carryId is not None),
        None,
    )
    car_id = next(
        (s.carId for s in route_stations if s.carId is not None),
        None,
    )
    sort_offset = max(
        get_max_arrived_sort(car_id=car_id, carry_id=carry_id),
        max((s.sort for s in arrived if s.sort is not None), default=0),
    )

    for idx, s in enumerate(remaining):

        result.append({
            "id": s.id,
            "carryId": s.carryId,
            "stationId": s.stationId,
            "carId": s.carId,
            "relateOrder": s.relateOrder,
            "stationStatus": s.stationStatus,
            "leave_time": s.leave_time,
            "status": s.status,
            "isNew": s.id is None,
            "isNext": 1 if idx == 0 else 0,
            "sort": sort_offset + idx + 1
        })

    _api_output_result = success(result)
    print('[api_new.cancel_order] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


# ==============================
# 新增站点并重新排序
# ==============================

@app.post("/add-station-reorder")
async def add_station_reorder(request: AddStationRequest):

    # 输出：JSONResponse。成功时 code=0，data 是加入扫码订单后整理的当前站及后续站点列表。
    # 每项含 id、carryId、stationId、carId、relateOrder、stationStatus、leave_time、status、isNew、isNext、sort。
    # isNew=True 表示记录 ID 为 None；当前站保持原序号且 isNext=0，第一条待到站记录 isNext=1。
    # 字段冲突、运营区/排班/固定线路锁定/容量不满足或路线顺序不合法时返回 code=1，data 可带具体原因。
    # 会修改部分请求站点对象；当前实现只返回结果，不调用 persist_add_station_result，也不返回 delete_ids。
    car_lng, car_lat = map(float, request.carLocation.split(','))

    car_id = resolve_add_station_car_id(request)
    if car_id is None:
        _api_output_result = fail("请求缺少车辆ID，且无法从线路、订单或车辆位置回查")
        print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    new_order = request.newOrder
    print("add-station-reorder: newOrder=%s" % new_order)
    new_order_status = 3
    boarding_station_id = None
    get_off_station_id = request.newStation.stationId
    boarding_count = request.passengersNumber

    if new_order is not None:
        new_order_id = str(new_order.id).strip()
        if not new_order_id.isdigit():
            _api_output_result = fail("newOrder.id必须是有效订单ID")
            print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
        station_order_ids = {
            value.strip()
            for value in (request.newStation.relateOrder or "").split(",")
            if value.strip()
        }
        if station_order_ids and station_order_ids != {new_order_id}:
            _api_output_result = fail(
                "newStation.relateOrder与newOrder.id不一致",
                {
                    "newOrderId": new_order_id,
                    "newStationRelateOrder": request.newStation.relateOrder,
                },
            )
            print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
        if new_order.orderStatus is not None:
            new_order_status = int(new_order.orderStatus)
        if new_order_status != 3:
            _api_output_result = fail("订单orderStatus必须为3（已上车）")
            print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

        if new_order.carId is not None:
            new_order_car_id = str(new_order.carId).strip()
            if not new_order_car_id.isdigit() or int(new_order_car_id) != int(car_id):
                _api_output_result = fail(
                    "newOrder.carId与请求车辆不一致",
                    {"carId": car_id, "newOrderCarId": new_order.carId},
                )
                print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
                return _api_output_result

        boarding_station_id = normalize_station_id(
            new_order.boardingStationId
        )
        order_get_off_station_id = normalize_station_id(
            new_order.getOffStationId
        )
        request_get_off_station_id = normalize_station_id(
            request.newStation.stationId
        )
        if (
            order_get_off_station_id is not None
            and request_get_off_station_id is not None
            and order_get_off_station_id != request_get_off_station_id
        ):
            _api_output_result = fail(
                "newOrder下车站与newStation不一致",
                {
                    "newOrderGetOffStationId": order_get_off_station_id,
                    "newStationId": request_get_off_station_id,
                },
            )
            print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
        get_off_station_id = (
            order_get_off_station_id
            if order_get_off_station_id is not None
            else request_get_off_station_id
        )
        if not isinstance(get_off_station_id, int):
            _api_output_result = fail("新订单缺少有效下车站点")
            print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

        request.newStation.stationId = get_off_station_id
        request.newStation.relateOrder = new_order_id
        if not request.newStation.location and new_order.destination:
            request.newStation.location = new_order.destination
        boarding_count = (
            int(new_order.passengersNumber)
            if new_order.passengersNumber is not None
            else request.passengersNumber
        )
        scan_order_ids = [new_order_id]
    else:
        scan_order_ids = list(dict.fromkeys(
            value.strip()
            for value in (request.newStation.relateOrder or "").split(",")
            if value.strip().isdigit()
        ))

    if not scan_order_ids:
        _api_output_result = fail("请求缺少有效的新订单ID")
        print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    if not request.newStation.location:
        _api_output_result = fail("新订单缺少下车站点坐标")
        print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    order_fence_id = resolve_dispatch_fence_id(
        order_id=scan_order_ids[0],
        explicit_fence_id=(new_order.fenceId if new_order else None),
        pickup_station_id=boarding_station_id,
    )
    if order_fence_id is None:
        _api_output_result = fail('\u672a\u67e5\u8be2\u5230\u8ba2\u5355\u8fd0\u8425\u533a\uff0c\u65e0\u6cd5\u6d3e\u5355')
        print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    car_fence_id = get_active_dispatch_fence_ids([car_id]).get(int(car_id))
    if car_fence_id != order_fence_id:
        _api_output_result = fail(
            '\u8ba2\u5355\u4e0e\u8f66\u8f86\u4e0d\u5728\u540c\u4e00\u8fd0\u8425\u533a\uff0c\u65e0\u6cd5\u6d3e\u5355',
            {
                'carId': car_id,
                'orderFenceId': order_fence_id,
                'carFenceId': car_fence_id,
            },
        )
        print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    logger.info(
        'Scan order %s and car %s share dispatch fence %s',
        scan_order_ids[0],
        car_id,
        order_fence_id,
    )

    roster_info = get_car_roster_availability([car_id]).get(int(car_id), {})
    if not roster_info.get("available"):
        roster_message = {
            "fixed_route_locked": "车辆已进入固定线路提前运力锁定时段，无法接新订单",
            "fixed_route_active": "司机当前处于固定线路排班，无法接迅游新订单",
            "roster_query_failed": "车辆排班查询失败，暂时无法派单",
            "roster_config_invalid": "车辆排班或固定线路配置异常，暂时无法派单",
        }.get(roster_info.get("reason"), "车辆司机当前不在有效巡游排班时间内，无法派单")
        _api_output_result = fail(
            roster_message,
            {
                "carId": car_id,
                "roster": roster_info,
            },
        )
        print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    request.newStation.carId = str(car_id)
    if request.newStation.stationStatus is None:
        request.newStation.stationStatus = 0
    if request.newStation.status is None:
        request.newStation.status = 0

    capacity_info = get_vehicle_capacity_info(
        car_id,
        request.newStation.stationId,
        request.newStation.relateOrder,
        boarding_count=boarding_count,
    )
    if capacity_info is None or capacity_info["capacity"] <= 0:
        _api_output_result = fail(
            "未查询到车辆有效车位数",
            {"carId": car_id},
        )
        print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result
    if capacity_info["remaining"] < 0:
        _api_output_result = fail(
            "车辆座位不足",
            {
                "carId": car_id,
                "seatCount": capacity_info["capacity"],
                "onboardCount": capacity_info["onboard"],
                "reservedCount": capacity_info["reserved"],
                "occupiedCount": capacity_info["occupied"],
                "boardingCount": capacity_info["boarding"],
                "remainingSeats": capacity_info["remaining"],
            },
        )
        print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    current_schedule = get_current_carry_schedule(car_id)
    if current_schedule is None:
        request_carry_ids = [
            new_order.carryId if new_order is not None else None,
            request.newStation.carryId,
            *[station.carryId for station in request.scheduleLineList],
        ]
        carry_id = next(
            (
                int(value)
                for value in request_carry_ids
                if str(value or "").strip().isdigit()
                and int(value) > 0
            ),
            None,
        )
        if carry_id is None:
            _api_output_result = fail(
                "未查询到车辆当前有效行程，且请求缺少新行程ID",
                {"carId": car_id},
            )
            print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
        schedule_rows = []
        logger.info(
            "Active carry %s for car %s is not committed yet; "
            "building the scan route without committed rows",
            carry_id,
            car_id,
        )
    else:
        carry_id, schedule_rows = current_schedule
    if new_order is not None and new_order.carryId is not None:
        new_order_carry_id = str(new_order.carryId).strip()
        if not new_order_carry_id.isdigit() or int(new_order_carry_id) != int(carry_id):
            _api_output_result = fail(
                "newOrder.carryId与车辆当前行程不一致",
                {"carryId": carry_id, "newOrderCarryId": new_order.carryId},
            )
            print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result

    committed_stations = [
        schedule_row_to_item(row)
        for row in schedule_rows
    ]
    arrived_stations = [
        station
        for station in committed_stations
        if station.stationStatus == 1 and not has_left_station(station)
    ]
    if len(arrived_stations) > 1:
        logger.warning(
            "Vehicle %s carry %s has %s arrived-unleft stations; using the first",
            car_id,
            carry_id,
            len(arrived_stations),
        )
    current_stations = arrived_stations[:1]
    active_schedule_stations = [
        station
        for station in committed_stations
        if station.stationStatus != 1 and not has_left_station(station)
    ]

    request.newStation.carryId = carry_id
    for station in committed_stations:
        station.carryId = carry_id
        if station.carId is None:
            station.carId = str(car_id)
        if station.status is None:
            station.status = 0

    if current_stations:
        current_station = current_stations[0]
        for order_id in scan_order_ids:
            current_station.relateOrder = merge_relate_order(
                current_station.relateOrder,
                order_id,
            )

    logger.info(
        "Loaded %s committed route rows for car %s carry %s; "
        "adding scan orders %s and ignoring %s request route rows",
        len(committed_stations),
        car_id,
        carry_id,
        scan_order_ids,
        len(request.scheduleLineList),
    )
    candidate_stations = current_stations + active_schedule_stations + [request.newStation]
    scan_order_fallbacks = {
        order_id: {
            "id": order_id,
            "boarding_station_id": (
                boarding_station_id
                if boarding_station_id is not None
                else (
                    current_stations[0].stationId
                    if current_stations
                    else None
                )
            ),
            "get_off_station_id": get_off_station_id,
            "order_status": new_order_status,
        }
        for order_id in scan_order_ids
    }
    station_actions = get_schedule_order_actions(
        candidate_stations,
        fallback_order_stations=scan_order_fallbacks,
    )
    if station_actions is None:
        _api_output_result = fail("Cannot safely reorder without complete order stop information")
        print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    pending_candidates = [
        station for station in candidate_stations if station.stationStatus != 1
    ]
    candidate_positions = [
        list(map(float, station.location.split(',')))
        for station in pending_candidates
    ]
    position_indexes = {
        id(station): index + 1
        for index, station in enumerate(pending_candidates)
    }
    distance_matrix = amap_distance_matrix(
        [[car_lng, car_lat]] + candidate_positions,
        candidate_positions,
    ) if candidate_positions else {}

    def distance_key(last_station, station):
        # 输出：供站点排序使用的数值，优先取高德距离矩阵的 duration（秒），数值越小越优先。
        # 矩阵缺少对应项时回退为经纬度差的欧氏距离；回退值与秒的单位不同，不能当作实际到达时间。
        origin_index = 0 if last_station is None else position_indexes[id(last_station)]
        destination_index = position_indexes[id(station)] - 1
        matrix_item = distance_matrix.get((origin_index, destination_index))
        if matrix_item:
            _api_output_result = matrix_item["duration"]
            print('[api_new.add_station_reorder.distance_key] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
            return _api_output_result
        origin = [car_lng, car_lat]
        if last_station is not None:
            origin = list(map(float, last_station.location.split(',')))
        destination = candidate_positions[destination_index]
        _api_output_result = math.hypot(
            origin[0] - destination[0],
            origin[1] - destination[1],
        )
        print('[api_new.add_station_reorder.distance_key] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    sequenced, blocked_orders, removed_ids = sequence_schedule_stations(
        candidate_stations,
        station_actions,
        [car_lng, car_lat],
        distance_key=distance_key,
    )
    if sequenced is None:
        _api_output_result = fail(
            "Route violates pickup-before-dropoff",
            {"orderIds": blocked_orders},
        )
        print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
        return _api_output_result

    ordered, delete_ids = group_same_active_stations_with_delete_ids(
        sequenced,
        preserve_arrived=True,
    )
    delete_ids = exclude_arrived_station_ids(
        candidate_stations,
        list(dict.fromkeys(removed_ids + delete_ids)),
    )

    result = []
    arrived_sort = get_max_arrived_sort(car_id=car_id)
    pending_sort = arrived_sort + 1

    for s in ordered:
        is_arrived = s.stationStatus == 1
        item_sort = s.sort if is_arrived else pending_sort
        is_next = 0 if is_arrived else (1 if pending_sort == arrived_sort + 1 else 0)
        if not is_arrived:
            pending_sort += 1

        result.append({
            "id": s.id,
            "carryId": s.carryId,
            "stationId": s.stationId,
            "carId": s.carId,
            "relateOrder": s.relateOrder,
            "stationStatus": s.stationStatus,
            "leave_time": s.leave_time,
            "status": s.status,
            "isNew": s.id is None,
            "isNext": is_next,
            "sort": item_sort
        })

    logger.info(
        "add-station-reorder result car=%s carry=%s rows=%s deleteIds=%s",
        car_id,
        carry_id,
        result,
        delete_ids,
    )
    _api_output_result = success(result)
    print('[api_new.add_station_reorder] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


# ==============================
# 健康检查
# ==============================

@app.get("/health")
async def health():

    # 输出：HTTP 200、code=0 的 JSONResponse，data 中 status="healthy"，
    # time 为服务器本地当前时间的 ISO 字符串，version 为接口版本 "1.0.0"。
    # 只说明接口能够响应，不检查 MySQL、Redis、高德或优化求解器是否可用。
    _api_output_result = success({
        "status": "healthy",
        "time": datetime.now().isoformat(),
        "version": "1.0.0"
    })
    print('[api_new.health] 输出：', _api_output_result.body.decode("utf-8") if isinstance(_api_output_result, JSONResponse) else _api_output_result)
    return _api_output_result


# ==============================
# 启动
# ==============================

if __name__ == "__main__":

    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8002)
