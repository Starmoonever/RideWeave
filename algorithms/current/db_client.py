"""
数据库连接模块 - MySQL和Redis连接和查询
"""
import math
import pymysql
import redis
from datetime import datetime, time, timedelta
from dbutils.pooled_db import PooledDB
from typing import Any, List, Dict, Optional
from config import (
    MYSQL_HOST, MYSQL_PORT, MYSQL_DB, MYSQL_USER, MYSQL_PASSWORD,
    REDIS_HOST, REDIS_PORT, REDIS_DB, REDIS_PASSWORD, REDIS_CAR_LOCATION_KEY
)

MAX_DISPATCH_DISTANCE_M = 2000.0

# ==============================
# MySQL 连接池
# ==============================
_mysql_pool = None

def _get_mysql_pool():
    """懒初始化 MySQL 连接池"""
    global _mysql_pool
    if _mysql_pool is None:
        try:
            _mysql_pool = PooledDB(
                creator=pymysql,
                maxconnections=10,
                mincached=2,
                maxcached=5,
                blocking=True,
                host=MYSQL_HOST,
                port=MYSQL_PORT,
                user=MYSQL_USER,
                password=MYSQL_PASSWORD,
                database=MYSQL_DB,
                charset='utf8mb4',
                cursorclass=pymysql.cursors.DictCursor
            )
            print("✓ MySQL连接池已初始化 (max=10, cached=2~5)")
        except Exception as e:
            print(f"⚠ MySQL连接池初始化失败: {e}")
    return _mysql_pool


def get_mysql_connection():
    """从连接池获取MySQL连接（close时自动归还）"""
    try:
        pool = _get_mysql_pool()
        if pool:
            return pool.connection()
        return None
    except Exception as exc:
        print(f'MySQL connection acquisition failed: {exc}')
        return None


def _normalize_optional_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def resolve_dispatch_fence_id(
    order_id: Any = None,
    explicit_fence_id: Any = None,
    pickup_station_id: Any = None,
) -> Optional[int]:
    '''Resolve the order fence, preferring the committed order record.'''
    explicit_fence = _normalize_optional_int(explicit_fence_id)
    connection = get_mysql_connection()
    if not connection:
        return explicit_fence
    try:
        with connection.cursor() as cursor:
            order_id = _normalize_optional_int(order_id)
            if order_id is not None:
                cursor.execute(
                    'SELECT fence_id FROM bus_order '
                    'WHERE id=%s AND status=0 LIMIT 1',
                    (order_id,),
                )
                row = cursor.fetchone()
                order_fence = _normalize_optional_int(
                    row.get('fence_id') if row else None
                )
                if order_fence is not None:
                    return order_fence
            if explicit_fence is not None:
                return explicit_fence
            station_id = _normalize_optional_int(pickup_station_id)
            if station_id is not None:
                cursor.execute(
                    'SELECT fence_id FROM bus_station '
                    'WHERE id=%s AND status=0 LIMIT 1',
                    (station_id,),
                )
                row = cursor.fetchone()
                return _normalize_optional_int(
                    row.get('fence_id') if row else None
                )
    except Exception as exc:
        print(f'Failed to resolve dispatch fence: {exc}')
        return explicit_fence
    finally:
        connection.close()
    return None


def _query_active_dispatch_fence_ids(
    cursor,
    car_ids: List[int],
) -> Dict[int, Optional[int]]:
    if not car_ids:
        return {}

    placeholders = ','.join(['%s'] * len(car_ids))
    cursor.execute(
        f'''
        SELECT car_id, fence_id
        FROM bus_dispatch_record
        WHERE car_id IN ({placeholders})
          AND dispatch_date = CURDATE()
          AND dispatch_status = 0
          AND status = 0
        ORDER BY car_id ASC, dispatch_start_time DESC, id DESC
        ''',
        tuple(car_ids),
    )
    fences = {}
    for row in cursor.fetchall():
        car_id = _normalize_optional_int(row.get('car_id'))
        if car_id is None or car_id in fences:
            continue
        fences[car_id] = _normalize_optional_int(row.get('fence_id'))
    return fences


def get_active_dispatch_fence_ids(
    car_ids: List[Any],
) -> Dict[int, Optional[int]]:
    '''Return each vehicle's latest active dispatch fence for today.'''
    normalized_ids = list(dict.fromkeys(
        car_id
        for car_id in (_normalize_optional_int(value) for value in car_ids)
        if car_id is not None
    ))
    if not normalized_ids:
        return {}

    connection = get_mysql_connection()
    if not connection:
        return {}
    try:
        with connection.cursor() as cursor:
            return _query_active_dispatch_fence_ids(cursor, normalized_ids)
    except Exception as exc:
        print(f'Failed to query active dispatch fences: {exc}')
        return {}
    finally:
        connection.close()


def get_active_wait_records(car_ids: List[Any]) -> Dict[int, Dict[str, Any]]:
    """Return each vehicle's latest active station-wait record for today."""
    normalized_ids = list(dict.fromkeys(
        car_id
        for car_id in (_normalize_optional_int(value) for value in car_ids)
        if car_id is not None
    ))
    if not normalized_ids:
        return {}

    connection = get_mysql_connection()
    if not connection:
        return {}

    try:
        placeholders = ",".join(["%s"] * len(normalized_ids))
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT wr.id, wr.car_id, wr.station_id, wr.wait_date,
                       wr.wait_start_time, wr.wait_end_time, wr.wait_status,
                       wr.status, wr.carry_id, wr.dispatch_id,
                       s.location, s.name AS station_name
                FROM bus_wait_record wr
                LEFT JOIN bus_station s ON s.id = wr.station_id
                WHERE wr.car_id IN ({placeholders})
                  AND wr.wait_date = CURDATE()
                  AND wr.wait_status = 0
                  AND wr.status = 0
                  AND wr.wait_end_time IS NULL
                ORDER BY wr.car_id ASC, wr.wait_start_time DESC, wr.id DESC
                """,
                tuple(normalized_ids),
            )
            records = {}
            for row in cursor.fetchall():
                car_id = _normalize_optional_int(row.get("car_id"))
                if car_id is not None and car_id not in records:
                    records[car_id] = row
            return records
    except Exception as exc:
        print(f"Failed to query active wait records: {exc}")
        return {}
    finally:
        connection.close()


# ==============================
# Redis 连接池
# ==============================
_redis_pool = None

def _get_redis_pool():
    """懒初始化 Redis 连接池"""
    global _redis_pool
    if _redis_pool is None:
        try:
            _redis_pool = redis.ConnectionPool(
                host=REDIS_HOST,
                port=REDIS_PORT,
                db=REDIS_DB,
                password=REDIS_PASSWORD,
                decode_responses=True,
                max_connections=10
            )
            print("✓ Redis连接池已初始化 (max=10)")
        except Exception as e:
            print(f"⚠ Redis连接池初始化失败: {e}")
    return _redis_pool


def get_redis_connection():
    """从连接池获取Redis连接（自动复用）"""
    try:
        pool = _get_redis_pool()
        if pool:
            r = redis.Redis(connection_pool=pool)
            r.ping()
            return r
        return None
    except Exception as e:
        print(f"⚠ Redis连接获取失败: {e}")
        return None


def get_vehicle_schedule_lines(car_id: int, station_status: int = 0) -> List[Dict]:
    """
    查询车辆的行程站点
    
    Args:
        car_id: 车辆ID
        station_status: 站点状态，0=未到达，1=已到达
    
    Returns:
        站点列表
    """
    connection = get_mysql_connection()
    if not connection:
        return []
    
    try:
        with connection.cursor() as cursor:
            sql = """
                SELECT 
                    sl.id, sl.car_id, sl.relate_order, sl.station_id, sl.sort, 
                    sl.station_status, sl.is_next, sl.status,
                    s.location, s.location_h3, s.name as station_name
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
                  AND sl.station_status = %s
                  AND sl.status = 0
                ORDER BY sl.sort ASC
            """
            cursor.execute(sql, (car_id, car_id, station_status))
            results = cursor.fetchall()
            
            print(f"✓ 从数据库查询到车辆{car_id}的{len(results)}个未到达站点")
            return results
    except Exception as e:
        print(f"⚠ 查询bus_schedule_line失败: {e}")
        return []
    finally:
        connection.close()


def get_arrived_unleft_schedule_lines(car_id: int) -> List[Dict]:
    """Return arrived stations that the current vehicle has not left."""
    connection = get_mysql_connection()
    if not connection:
        return []

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT sl.id, sl.car_id, sl.station_id, sl.sort,
                       sl.station_status, sl.leave_time,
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
            return cursor.fetchall()
    except Exception as exc:
        print(f"Failed to query arrived-unleft stations for car {car_id}: {exc}")
        return []
    finally:
        connection.close()

def get_onboard_order_ids(car_id: int) -> set:
    """
    从MySQL查询车辆已上车的订单ID（order_status=3 GETIN状态）
    
    Args:
        car_id: 车辆ID
    
    Returns:
        已上车订单ID集合
    """
    connection = get_mysql_connection()
    if not connection:
        return set()
    
    try:
        with connection.cursor() as cursor:
            sql = """
                SELECT id
                FROM bus_order
                WHERE car_id = %s
                  AND order_status = 3
                  AND status = 0
                  AND carry_id = (
                      SELECT MAX(id)
                      FROM bus_carry_record
                      WHERE car_id = %s
                        AND carry_status = 0
                        AND status = 0
                  )
            """
            cursor.execute(sql, (car_id, car_id))
            results = cursor.fetchall()
            order_ids = {str(row['id']) for row in results}
            print(f"✓ 从数据库查询到车辆{car_id}已上车订单(order_status=3): {order_ids}")
            return order_ids
    except Exception as e:
        print(f"⚠ 查询已上车订单失败: {e}")
        return set()
    finally:
        connection.close()


def get_active_order_ids(car_id: int) -> set:
    """
    从 bus_order 表查询车辆的活跃订单ID
    活跃状态: 0=已下单, 1=已接单, 2=已到达, 3=已上车
    排除: 4=已下车, 5=完成, 6=申诉, 7=关闭, 100/101/102=取消
    
    Args:
        car_id: 车辆ID
    
    Returns:
        活跃订单ID集合(字符串)
    """
    connection = get_mysql_connection()
    if not connection:
        return set()
    
    try:
        with connection.cursor() as cursor:
            sql = """
                SELECT id, order_status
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
            """
            cursor.execute(sql, (car_id, car_id))
            results = cursor.fetchall()
            active_ids = {str(row['id']) for row in results}
            print(f"✓ 车辆{car_id}活跃订单(status=0,1,2,3): {active_ids}")
            return active_ids
    except Exception as e:
        print(f"⚠ 查询活跃订单失败: {e}")
        return set()
    finally:
        connection.close()


def get_onboard_passengers_count(car_id: int) -> int:
    """
    从MySQL查询车辆已上车乘客数量
    
    Args:
        car_id: 车辆ID
    
    Returns:
        已上车乘客数量
    """
    return sum(
        order.get('passenger_count', 1)
        for order in get_onboard_orders_dropoff(car_id)
    )


def get_reserved_passengers_count(car_id: int) -> int:
    """Count passengers on active orders in the current carry."""
    connection = get_mysql_connection()
    if not connection:
        return 0

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT COALESCE(SUM(CASE
                           WHEN order_channel = '3' AND order_status IN (0, 1, 2)
                                AND (passengers_number IS NULL OR get_off_station_id IS NULL)
                           THEN 0 ELSE COALESCE(passengers_number, 1) END), 0)
                       AS passenger_count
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
            return int(cursor.fetchone()["passenger_count"] or 0)
    except Exception as exc:
        print(f"??????????: {exc}")
        return 0
    finally:
        connection.close()

def get_onboard_orders_dropoff(car_id: int) -> List[Dict]:
    """
    从 bus_order 表查询已上车订单的下车站点信息
    
    Args:
        car_id: 车辆ID
    
    Returns:
        [{order_id, station_id, location}]
    """
    connection = get_mysql_connection()
    if not connection:
        return []
    
    try:
        with connection.cursor() as cursor:
            sql = """
                SELECT o.id as order_id, o.get_off_station_id,
                       COALESCE(o.passengers_number, 1) AS passengers_number,
                       s.location
                FROM bus_order o
                LEFT JOIN bus_station s ON o.get_off_station_id = s.id
                WHERE o.car_id = %s
                  AND o.order_status = 3
                  AND o.status = 0
                  AND o.carry_id = (
                      SELECT MAX(id)
                      FROM bus_carry_record
                      WHERE car_id = %s
                        AND carry_status = 0
                        AND status = 0
                  )
            """
            cursor.execute(sql, (car_id, car_id))
            results = cursor.fetchall()
            
            dropoff_list = []
            for row in results:
                dropoff_list.append({
                    'order_id': str(row['order_id']),
                    'station_id': row['get_off_station_id'],
                    'location': row['location'],
                    'passenger_count': max(int(row['passengers_number'] or 1), 1)
                })
            
            print(f"✓ 从 bus_order 表查询到{len(dropoff_list)}个已上车订单的下车站点")
            return dropoff_list
    except Exception as e:
        print(f"⚠ 查询已上车订单下车站点失败: {e}")
        return []
    finally:
        connection.close()


def get_order_pickup_stations(car_id: int, order_ids: List[str]) -> Dict[str, Dict]:
    """
    从 bus_order 表查询订单的上车站点信息
    
    Args:
        car_id: 车辆ID
        order_ids: 订单ID列表
    
    Returns:
        {order_id: {'station_id': xx, 'location': 'lng,lat'}}
    """
    connection = get_mysql_connection()
    if not connection:
        return {}
    
    try:
        with connection.cursor() as cursor:
            if not order_ids:
                return {}
            
            placeholders = ','.join(['%s'] * len(order_ids))
            sql = f"""
                SELECT o.id, o.boarding_station_id, s.location,
                       o.order_channel, o.get_off_station_id, o.passengers_number,
                       COALESCE(o.passengers_number, 1) AS passenger_count
                FROM bus_order o
                LEFT JOIN bus_station s ON o.boarding_station_id = s.id
                WHERE o.id IN ({placeholders}) AND o.car_id = %s
            """
            cursor.execute(sql, order_ids + [car_id])
            results = cursor.fetchall()
            
            pickup_stations = {}
            for row in results:
                pickup_stations[str(row['id'])] = {
                    'station_id': row['boarding_station_id'],
                    'passenger_count': row.get('passenger_count', 1),
                    'location': row['location']
                }
                if is_pending_station_call(row):
                    pickup_stations[str(row['id'])].update(
                        is_station_call=True, passenger_count=None,
                    )
            
            print(f"✓ 从 bus_order 表查询到{len(pickup_stations)}个订单的上车站点")
            return pickup_stations
    except Exception as e:
        print(f"⚠ 查询订单上车站点失败: {e}")
        return {}
    finally:
        connection.close()


def get_order_dropoff_stations(car_id: int, order_ids: List[str]) -> Dict[str, Dict]:
    """
    从 bus_order 表查询订单的下车站点信息（通过 get_off_station_id）
    
    Args:
        car_id: 车辆ID
        order_ids: 订单ID列表
    
    Returns:
        {order_id: {'station_id': xx, 'location': 'lng,lat'}}
    """
    connection = get_mysql_connection()
    if not connection:
        return {}
    
    try:
        with connection.cursor() as cursor:
            if not order_ids:
                return {}
            
            placeholders = ','.join(['%s'] * len(order_ids))
            sql = f"""
                SELECT o.id, o.get_off_station_id, s.location,
                       COALESCE(o.passengers_number, 1) AS passenger_count
                FROM bus_order o
                LEFT JOIN bus_station s ON o.get_off_station_id = s.id
                WHERE o.id IN ({placeholders}) AND o.car_id = %s
                  AND NOT (COALESCE(o.order_channel, '') = '3'
                           AND (o.passengers_number IS NULL OR o.get_off_station_id IS NULL))
            """
            cursor.execute(sql, order_ids + [car_id])
            results = cursor.fetchall()
            
            dropoff_stations = {}
            for row in results:
                dropoff_stations[str(row['id'])] = {
                    'station_id': row['get_off_station_id'],
                    'passenger_count': row.get('passenger_count', 1),
                    'location': row['location']
                }
            
            print(f"✓ 从 bus_order 表查询到{len(dropoff_stations)}个订单的下车站点")
            return dropoff_stations
    except Exception as e:
        print(f"⚠ 查询订单下车站点失败: {e}")
        return {}
    finally:
        connection.close()


def get_near_stations(center_location: str, grid_num: int = 20) -> List[Dict]:
    """
    从数据库查询附近站点（替代 getNearStation 接口）
    
    Args:
        center_location: 中心位置 "lng,lat"
        grid_num: 网格数（用于计算范围）
    
    Returns:
        附近站点列表
    """
    connection = get_mysql_connection()
    if not connection:
        return []
    
    try:
        lng, lat = map(float, center_location.split(','))
        # 根据grid_num计算范围（每个网格约 0.01 度）
        range_offset = grid_num * 0.01
        
        with connection.cursor() as cursor:
            sql = """
                SELECT 
                    id, name, location, location_h3, address, district,
                    station_type, wait_radius, status
                FROM bus_station
                WHERE status = 0
                ORDER BY id ASC
                LIMIT 100
            """
            cursor.execute(sql)
            results = cursor.fetchall()
            
            # 计算距离并排序
            stations_with_dist = []
            for station in results:
                if station.get('location'):
                    try:
                        s_lng, s_lat = map(float, station['location'].split(','))
                        dist = ((lng - s_lng)**2 + (lat - s_lat)**2)**0.5
                        stations_with_dist.append((dist, station))
                    except:
                        continue
            
            # 按距离排序，取前10个
            stations_with_dist.sort(key=lambda x: x[0])
            near_stations = [s[1] for s in stations_with_dist[:10]]
            
            print(f"✓ 从数据库查询到{len(near_stations)}个附近站点")
            return near_stations
    except Exception as e:
        print(f"⚠ 查询附近站点失败: {e}")
        return []
    finally:
        connection.close()


def get_config_value(config_key: str, default_value=None):
    """
    从 sys_config 表读取配置值
    
    Args:
        config_key: 配置键名
        default_value: 默认值（如果配置不存在）
    
    Returns:
        配置值（自动转换类型）
    """
    connection = get_mysql_connection()
    if not connection:
        return default_value
    
    try:
        with connection.cursor() as cursor:
            sql = "SELECT config_value FROM sys_config WHERE config_key = %s"
            cursor.execute(sql, (config_key,))
            result = cursor.fetchone()
            
            if result:
                value_str = result['config_value']
                # 尝试转换类型
                try:
                    # 尝试转为数字
                    if '.' in value_str:
                        return float(value_str)
                    else:
                        return int(value_str)
                except ValueError:
                    # 布尔值
                    if value_str.lower() in ['true', 'false']:
                        return value_str.lower() == 'true'
                    # 字符串
                    return value_str
            return default_value
    except Exception as e:
        print(f"⚠ 读取配置{config_key}失败: {e}")
        return default_value
    finally:
        connection.close()


def set_config_value(config_key: str, config_value, config_name: str = ""):
    """
    写入配置到 sys_config 表
    
    Args:
        config_key: 配置键名
        config_value: 配置值
        config_name: 配置说明
    """
    connection = get_mysql_connection()
    if not connection:
        return False
    
    try:
        with connection.cursor() as cursor:
            # 检查配置是否存在
            cursor.execute("SELECT config_id FROM sys_config WHERE config_key = %s", (config_key,))
            exists = cursor.fetchone()
            
            value_str = str(config_value)
            
            if exists:
                # 更新
                sql = "UPDATE sys_config SET config_value = %s WHERE config_key = %s"
                cursor.execute(sql, (value_str, config_key))
            else:
                # 插入
                sql = """INSERT INTO sys_config (config_key, config_value, config_name, config_type, create_by, create_time) 
                         VALUES (%s, %s, %s, 'Y', '1', NOW())"""
                cursor.execute(sql, (config_key, value_str, config_name))
            
            connection.commit()
            print(f"✓ 配置{config_key}已保存")
            return True
    except Exception as e:
        print(f"⚠ 保存配置{config_key}失败: {e}")
        return False
    finally:
        connection.close()


def _roster_datetime(roster_date, roster_time):
    """Combine MySQL DATE/TIME values into a datetime."""
    if isinstance(roster_date, datetime):
        roster_date = roster_date.date()
    elif isinstance(roster_date, str):
        roster_date = datetime.strptime(roster_date, "%Y-%m-%d").date()

    midnight = datetime.combine(roster_date, time.min)
    if isinstance(roster_time, timedelta):
        return midnight + roster_time
    if isinstance(roster_time, time):
        return datetime.combine(roster_date, roster_time)

    value = str(roster_time).split(".")[0]
    parsed = datetime.strptime(value, "%H:%M:%S").time()
    return datetime.combine(roster_date, parsed)


def check_fixed_route_lock(fixed_roster: Optional[Dict], now: datetime) -> Dict:
    """检查已选出的后续固定线路排班是否进入提前锁定时段。"""
    if fixed_roster is None:
        return {"locked": False}
    start_at = _roster_datetime(
        fixed_roster["roster_date"], fixed_roster["roster_start_time"]
    )
    minutes = fixed_roster.get("advance_lock_duration")
    if not isinstance(minutes, int) or isinstance(minutes, bool) or minutes < 0:
        raise ValueError("固定线路提前锁定时长必须是非负整数")
    lock_start_at = start_at - timedelta(minutes=minutes)
    return {
        "locked": lock_start_at <= now < start_at,
        "fixedRosterId": fixed_roster["id"],
        "fixedLineId": fixed_roster["line_id"],
        "fixedStartAt": start_at.strftime("%Y-%m-%d %H:%M:%S"),
        "lockStartAt": lock_start_at.strftime("%Y-%m-%d %H:%M:%S"),
        "advanceLockMinutes": minutes,
    }


def _driver_roster_availability(rows: List[Dict], now: datetime, order_type: int = 1) -> Dict:
    """当天接单资格：所有订单先检查提前锁定，再区分巡游/快线排班。"""
    result = {
        "available": False,
        "reason": "no_roster",
        "checkedAt": now.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if isinstance(order_type, bool) or order_type not in (1, 2):
        result["reason"] = "invalid_order_type"
        return result
    windows = []
    try:
        for row in rows:
            # SQL 已过滤删除排班；这里也保持独立判定的完整性。
            if row.get("status") != 0:
                continue
            start_at = _roster_datetime(row["roster_date"], row["roster_start_time"])
            if start_at.date() != now.date():
                continue
            roster_type = row.get("roster_type")
            if roster_type not in (1, 2):
                raise ValueError("未知排班类型")
            if roster_type == 2:
                if row.get("line_status") == 1:
                    continue  # 禁用线路不参与接单资格判断。
                if row.get("line_id") is None or row.get("line_status") != 0:
                    raise ValueError("固定线路排班缺少有效的线路配置")
            end_at = _roster_datetime(row["roster_date"], row["roster_end_time"])
            if end_at <= start_at:
                raise ValueError("仅支持当天开始并结束的排班")
            windows.append((start_at, end_at, row))
    except (KeyError, TypeError, ValueError, OverflowError):
        result["reason"] = "roster_config_invalid"
        return result

    def describe(window):
        start_at, end_at, row = window
        return {
            "rosterId": row["id"],
            "rosterType": row["roster_type"],
            "rosterDate": str(row["roster_date"]),
            "rosterStartAt": start_at.strftime("%Y-%m-%d %H:%M:%S"),
            "rosterEndAt": end_at.strftime("%Y-%m-%d %H:%M:%S"),
        }

    active = [w for w in windows if w[0] <= now < w[1]]
    # 延续原规则，取当天最近的后续有效固定班次；进入锁定窗口后所有新单都拒绝。
    try:
        future_fixed = sorted(
            [w for w in windows if w[2]["roster_type"] == 2 and w[0] > now],
            key=lambda w: (w[0], w[2]["id"]),
        )
        next_fixed = future_fixed[0][2] if future_fixed else None
        lock_info = check_fixed_route_lock(next_fixed, now)
        if lock_info["locked"]:
            result.update(lock_info)
            result["reason"] = "fixed_route_locked"
            return result
    except (KeyError, TypeError, ValueError, OverflowError):
        result["reason"] = "roster_config_invalid"
        return result

    # 即使排班重叠，正在固定线路排班中也不能接巡游新单。
    active_fixed = [w for w in active if w[2]["roster_type"] == 2]
    if order_type == 2:
        if len(active_fixed) != 1:
            result["reason"] = "ambiguous_fixed_roster" if active_fixed else "no_active_fixed_roster"
            return result
        window = active_fixed[0]
        result.update(describe(window))
        result.update(lock_info)
        result.update(available=True, locked=False, reason="active",
                      lineId=window[2]["line_id"],
                      departureDirection=window[2].get("departure_direction"))
        return result
    if active_fixed:
        result.update(describe(max(active_fixed, key=lambda w: (w[0], w[2]["id"]))))
        result["reason"] = "fixed_route_active"
        return result

    active_cruise = [w for w in active if w[2]["roster_type"] == 1]
    if not active_cruise:
        if windows:
            result.update(describe(max(windows, key=lambda w: (w[0], w[2]["id"]))))
            result["reason"] = (
                "roster_not_started" if any(w[0] > now for w in windows)
                else "roster_expired"
            )
        return result

    result.update(describe(max(active_cruise, key=lambda w: (w[0], w[2]["id"]))))
    result.update(lock_info)
    result["available"] = not lock_info["locked"]
    result["reason"] = "fixed_route_locked" if lock_info["locked"] else "active"
    return result


def get_car_roster_availability(car_ids: List[int], order_type: int = 1) -> Dict[int, Dict]:
    """批量检查当前司机的排班和提前锁定状态；1 巡游，2 固定线路。"""
    normalized_ids = []
    for car_id in car_ids:
        try:
            value = int(car_id)
        except (TypeError, ValueError):
            continue
        if value > 0 and value not in normalized_ids:
            normalized_ids.append(value)

    availability = {
        car_id: {
            "available": False,
            "carId": car_id,
            "driverId": None,
            "reason": "no_current_driver",
        }
        for car_id in normalized_ids
    }
    if not normalized_ids:
        return availability

    connection = get_mysql_connection()
    if not connection:
        for item in availability.values():
            item["reason"] = "roster_query_failed"
        return availability

    try:
        placeholders = ",".join(["%s"] * len(normalized_ids))
        with connection.cursor() as cursor:
            cursor.execute("SELECT NOW() AS checked_at")
            current_time = cursor.fetchone()["checked_at"]

            cursor.execute(
                f"""
                SELECT c.id AS car_id,
                       COALESCE(
                           NULLIF((
                               SELECT d.driver_id
                               FROM bus_dispatch_record d
                               WHERE d.car_id = c.id
                                 AND d.dispatch_status = 0
                                 AND d.status = 0
                               ORDER BY d.id DESC
                               LIMIT 1
                           ), ''),
                           NULLIF((
                               SELECT cr.driver_id
                               FROM bus_carry_record cr
                               WHERE cr.car_id = c.id
                                 AND cr.carry_status = 0
                                 AND cr.status = 0
                               ORDER BY cr.id DESC
                               LIMIT 1
                           ), '')
                       ) AS driver_id
                FROM bus_car c
                WHERE c.id IN ({placeholders})
                  AND c.status = 0
                """,
                tuple(normalized_ids),
            )
            car_drivers = cursor.fetchall()
            driver_ids = []
            for row in car_drivers:
                car_id = int(row["car_id"])
                driver_id = str(row.get("driver_id") or "").strip()
                if not driver_id:
                    continue
                availability[car_id]["driverId"] = driver_id
                availability[car_id]["reason"] = "no_roster"
                if driver_id not in driver_ids:
                    driver_ids.append(driver_id)

            roster_rows = []
            if driver_ids:
                driver_placeholders = ",".join(["%s"] * len(driver_ids))
                cursor.execute(
                    f"""
                    SELECT r.id, r.driver_id, r.roster_date,
                           r.roster_start_time, r.roster_end_time,
                           r.roster_type, r.line_id, r.departure_direction, r.status,
                           l.status AS line_status, l.advance_lock_duration
                    FROM bus_roster r
                    LEFT JOIN bus_line l ON l.id = r.line_id
                    WHERE r.driver_id IN ({driver_placeholders})
                      AND r.status = 0
                      AND r.roster_date = DATE(%s)
                    ORDER BY r.roster_start_time, r.id
                    """,
                    tuple(driver_ids) + (current_time,),
                )
                roster_rows = cursor.fetchall()

        rows_by_driver = {}
        for row in roster_rows:
            driver_id = str(row.get("driver_id") or "").strip()
            rows_by_driver.setdefault(driver_id, []).append(row)

        for car_id, item in availability.items():
            driver_id = item.get("driverId")
            if not driver_id:
                continue

            item.update(_driver_roster_availability(
                rows_by_driver.get(driver_id, []), current_time, order_type
            ))

        return availability
    except Exception as exc:
        print(f"Failed to query vehicle roster availability: {exc}")
        for item in availability.values():
            item["available"] = False
            item["reason"] = "roster_query_failed"
        return availability
    finally:
        connection.close()


def get_express_dispatch_candidates(
    pickup_station_id: int, dropoff_station_id: int,
    required_fence_id: int, exclude_order_id: Optional[int] = None,
    *, check_roster: bool = True,
) -> List[Dict]:
    """读取同运营区快线出车、固定站序和预占人数；只读，不限巡游的两公里范围。

    快线任务通过 dispatch_id 关联，不能使用可能为空的 sl.car_id/carry_id。
    数据不可用时抛出异常，由接口返回失败，不将查询失败当作空座。
    """
    connection = get_mysql_connection()
    if connection is None:
        raise RuntimeError("快线数据库连接不可用")
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT DISTINCT d.id AS dispatch_id, d.car_id, d.driver_id,
                       l.id AS line_id, l.is_loop, c.seat_num, c.maximum_num
                FROM bus_dispatch_record d
                JOIN bus_car c ON c.id = d.car_id AND c.status = 0
                JOIN bus_schedule_line p ON p.dispatch_id = d.id AND p.status = 0
                JOIN bus_line l ON l.id = p.line_id AND l.status = 0
                WHERE d.status = 0 AND d.dispatch_status = 0
                  AND d.dispatch_start_time <= NOW() AND d.dispatch_end_time IS NULL
                  AND d.dispatch_date = CURRENT_DATE()
                  AND c.car_status IN ('1', '2', '3', '4', '5')
                  AND d.fence_id = %s AND l.fence_id = %s
                  AND ((l.is_loop = 0 AND %s IS NOT NULL) OR (
                      p.station_id = %s AND EXISTS (
                          SELECT 1 FROM bus_schedule_line q
                          WHERE q.dispatch_id = d.id AND q.line_id = p.line_id
                            AND q.status = 0 AND p.sort < q.sort
                            AND (%s IS NULL OR q.station_id = %s)
                      )
                  ))
                  AND NOT EXISTS (
                      SELECT 1 FROM bus_dispatch_record newer
                      WHERE newer.car_id = d.car_id AND newer.status = 0
                        AND newer.dispatch_status = 0 AND newer.id > d.id
                  )
                ORDER BY d.car_id, d.id, l.id
                """,
                (required_fence_id, required_fence_id, dropoff_station_id, pickup_station_id,
                 dropoff_station_id, dropoff_station_id),
            )
            candidates = cursor.fetchall()
            loop_templates = {}
            for candidate in candidates:
                line_id = candidate["line_id"]
                cursor.execute(
                    """SELECT sl.id, sl.dispatch_id, sl.carry_id, sl.line_id,
                              sl.station_id, sl.sort, sl.station_status, sl.is_next,
                              sl.leave_time, sl.relate_order, sl.status, s.location,
                              s.status AS station_enabled_status
                       FROM bus_schedule_line sl
                       LEFT JOIN bus_station s ON s.id = sl.station_id
                       WHERE sl.dispatch_id = %s AND sl.line_id = %s AND sl.status = 0
                       ORDER BY sl.sort, sl.id""",
                    (candidate["dispatch_id"], line_id),
                )
                candidate["schedule"] = cursor.fetchall()
                if candidate.get("is_loop") in (0, "0") and dropoff_station_id is not None:
                    if line_id not in loop_templates:
                        cursor.execute(
                            """SELECT ls.direction, ls.station_id, ls.sort, s.location
                               FROM bus_line_station ls
                               JOIN bus_station s ON s.id = ls.station_id AND s.status = 0
                               WHERE ls.line_id = %s AND ls.status = 0
                               ORDER BY ls.direction, ls.sort, ls.id""",
                            (line_id,),
                        )
                        loop_templates[line_id] = cursor.fetchall()
                    candidate["loop_template"] = loop_templates[line_id]
                cursor.execute(
                    """SELECT COALESCE(SUM(CASE
                                  WHEN order_channel = '3' AND order_status IN (0, 1, 2)
                                       AND (passengers_number IS NULL OR get_off_station_id IS NULL)
                                  THEN 0 ELSE GREATEST(COALESCE(passengers_number, 1), 1) END), 0)
                                  AS reserved_count,
                                  SUM(order_channel = '3' AND order_status = 3
                                      AND (passengers_number IS NULL OR get_off_station_id IS NULL)) AS invalid_onboard
                       FROM bus_order
                       WHERE dispatch_id = %s AND status = 0
                         AND order_status IN (0, 1, 2, 3)
                         AND (%s IS NULL OR id <> %s)""",
                    (candidate["dispatch_id"], exclude_order_id, exclude_order_id),
                )
                counts = cursor.fetchone()
                candidate["reserved_count"] = int(counts["reserved_count"])
                candidate["invalid_onboard"] = bool(counts.get("invalid_onboard"))
    finally:
        connection.close()

    if not candidates:
        return []
    availability = get_car_roster_availability(
        [row["car_id"] for row in candidates], order_type=2,
    ) if check_roster else {row['car_id']: {} for row in candidates}
    candidates = [row for row in candidates
                  if not check_roster or (availability.get(row["car_id"], {}).get("available")
                  and availability[row["car_id"]].get("lineId") == row["line_id"]
                  and str(availability[row["car_id"]].get("driverId")) == str(row["driver_id"]))]
    if not candidates:
        return []
    redis_connection = get_redis_connection()
    if redis_connection is None:
        raise RuntimeError("快线车辆实时位置不可用")
    positions = redis_connection.hmget(
        REDIS_CAR_LOCATION_KEY, [str(row["car_id"]) for row in candidates],
    )
    for row, position in zip(candidates, positions):
        row["location"] = position
        row["roster"] = availability[row["car_id"]]
    return candidates


def is_pending_station_call(order: Dict) -> bool:
    """站杆订单尚未补全乘车信息；此时只承诺到站，不虚构人数或终点。"""
    return str(order.get('order_channel')) == '3' and (
        order.get('passengers_number') is None or
        order.get('get_off_station_id') is None
    )


def get_station_call_order(order_id: int) -> Optional[Dict]:
    """按 bus_order.id 读取站杆业务所需字段；只读，不创建或修改订单。"""
    connection = get_mysql_connection()
    if connection is None:
        raise RuntimeError('站杆订单数据库不可用')
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT id, order_type, order_channel, boarding_station_id,
                          get_off_station_id, passengers_number, departure, destination,
                          fence_id, car_id, carry_id, dispatch_id, order_status, status,
                          car_arrival_time, boarding_time, order_time,
                          (SELECT location FROM bus_station WHERE id=bus_order.boarding_station_id) AS pickup_location,
                          (SELECT location FROM bus_station WHERE id=bus_order.get_off_station_id) AS dropoff_location
                   FROM bus_order WHERE id = %s LIMIT 1""", (order_id,),
            )
            return cursor.fetchone()
    finally:
        connection.close()


def get_pending_station_call_orders(car_id: int) -> List[Dict]:
    """独立读取已派但未补全的站杆订单，不能因缺少下车站而在普通派单中丢失。"""
    connection = get_mysql_connection()
    if connection is None:
        raise RuntimeError('无法核对车辆必须服务的站杆订单')
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT o.id, o.boarding_station_id, o.carry_id, o.order_status,
                          s.location, s.status AS station_enabled_status,
                          (SELECT MAX(id) FROM bus_carry_record WHERE car_id=%s
                           AND carry_status=0 AND status=0) AS current_carry_id
                   FROM bus_order o LEFT JOIN bus_station s ON s.id=o.boarding_station_id
                   WHERE o.car_id=%s AND o.status=0 AND o.order_channel='3'
                     AND o.order_status IN (0,1,2,3)
                     AND (o.passengers_number IS NULL OR o.get_off_station_id IS NULL)""", (car_id, car_id),
            )
            rows = cursor.fetchall()
        for row in rows:
            if (row['order_status'] == 3 or row['carry_id'] is None or
                    row['carry_id'] != row['current_carry_id'] or row['station_enabled_status'] != 0 or
                    not row['location']):
                raise ValueError('车辆存在未补全但已上车、运载不一致或站点无效的站杆订单')
        return rows
    finally:
        connection.close()


def get_station_call_station(station_id: int) -> Optional[Dict]:
    """输出有效站点的坐标和运营区；不存在返回 None，查询失败抛出异常。"""
    connection = get_mysql_connection()
    if connection is None:
        raise RuntimeError("站桩站点数据库不可用")
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT id, name, location, fence_id FROM bus_station
                   WHERE id = %s AND status = 0 LIMIT 1""", (station_id,),
            )
            return cursor.fetchone()
    finally:
        connection.close()


def get_station_call_fixed_tasks(dispatch_id: int) -> List[Dict]:
    """读取已有固定线路出车的未完成任务，用于站杆订单重试时核对绑定。"""
    connection = get_mysql_connection()
    if connection is None:
        raise RuntimeError('固定线路任务数据库不可用')
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT sl.id, sl.station_id, sl.relate_order, sl.carry_id, d.car_id
                   FROM bus_schedule_line sl
                   JOIN bus_dispatch_record d ON d.id = sl.dispatch_id
                   WHERE sl.dispatch_id = %s AND sl.status = 0 AND d.status = 0
                     AND d.dispatch_status = 0 AND d.dispatch_end_time IS NULL
                     AND (sl.station_status = 0 OR
                          (sl.station_status = 1 AND sl.leave_time IS NULL))""", (dispatch_id,),
            )
            return cursor.fetchall()
    finally:
        connection.close()


def get_station_call_car(car_id: int) -> Optional[Dict]:
    """补全已派站杆订单时读取原车辆容量、运营区和实时位置，不重新选车。"""
    connection = get_mysql_connection()
    if connection is None:
        raise RuntimeError('站杆车辆数据库不可用')
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT id, plate, seat_num, maximum_num FROM bus_car WHERE id=%s AND status=0', (car_id,))
            car = cursor.fetchone()
            if car:
                car['dispatch_fence_id'] = _query_active_dispatch_fence_ids(cursor, [car_id]).get(car_id)
    finally:
        connection.close()
    if car:
        redis_connection = get_redis_connection()
        if redis_connection is None:
            raise RuntimeError('站杆车辆实时位置不可用')
        car['location'] = redis_connection.hget(REDIS_CAR_LOCATION_KEY, str(car_id))
    return car


def get_station_call_vehicle_state(car_id: int, *, current_carry_only: bool = True) -> Dict:
    """只读获取当前运载、订单、未完成站点和候客记录，不把查询失败当作空车。

    首次选车使用 current_carry_only：只规划当前有效运载，没有运载时返回空任务，
    由后端收到选车结果后创建运载。历史运载的任务不属于本次待创建的运载。
    默认仅读取当前有效运载的任务和订单，历史运载不参与本次规划。
    各查询共用一次事务快照；连接归还前回滚只读事务，不持久化任何业务数据。
    """
    connection = get_mysql_connection()
    if connection is None:
        raise RuntimeError("站桩车辆数据库不可用")
    try:
        connection.begin()
        with connection.cursor() as cursor:
            cursor.execute(
                """SELECT cr.id,
                          (SELECT COALESCE(MAX(sl.sort), 0) FROM bus_schedule_line sl
                           WHERE sl.carry_id=cr.id AND sl.status=0) AS last_sort
                   FROM bus_carry_record cr
                   WHERE cr.car_id = %s AND cr.carry_status = 0 AND cr.status = 0
                   ORDER BY cr.id DESC LIMIT 1""", (car_id,),
            )
            carry = cursor.fetchone()
            carry_id = carry["id"] if carry else None
            if current_carry_only and carry_id is None:
                return {"carry_id": None, "orders": [], "schedule": [],
                        "next_sort": 1, "active_wait": None}
            cursor.execute(
                """SELECT id, carry_id, boarding_station_id, get_off_station_id,
                          passengers_number, order_status, status, order_channel, order_type,
                          order_time, boarding_time, car_arrival_time, departure, destination,
                          (SELECT location FROM bus_station WHERE id=bus_order.boarding_station_id) AS pickup_location,
                          (SELECT location FROM bus_station WHERE id=bus_order.get_off_station_id) AS dropoff_location
                   FROM bus_order WHERE car_id = %s
                     AND (carry_id = %s OR (%s = 0 AND status = 0 AND order_status IN (0, 1, 2, 3)))""",
                (car_id, carry_id, int(current_carry_only)),
            )
            orders = cursor.fetchall()
            cursor.execute(
                """SELECT sl.id, sl.carry_id, sl.dispatch_id, sl.station_id, sl.sort,
                          sl.station_status, sl.is_next, sl.leave_time, sl.relate_order,
                          s.location, s.status AS station_enabled_status
                   FROM bus_schedule_line sl
                   LEFT JOIN bus_station s ON s.id = sl.station_id
                   WHERE sl.car_id = %s AND sl.status = 0
                     AND (%s = 0 OR sl.carry_id = %s)
                     AND (sl.station_status = 0 OR
                          (sl.station_status = 1 AND
                           (sl.leave_time IS NULL OR TRIM(sl.leave_time) = '')))
                   ORDER BY sl.sort, sl.id""", (car_id, int(current_carry_only), carry_id),
            )
            # 选车与补全默认都只返回当前有效运载。
            schedule = cursor.fetchall()
            cursor.execute(
                """SELECT id, station_id FROM bus_wait_record
                   WHERE car_id = %s AND wait_date = CURDATE()
                     AND (%s = 0 OR carry_id = %s)
                     AND wait_status = 0 AND status = 0 AND wait_end_time IS NULL
                   ORDER BY wait_start_time DESC, id DESC LIMIT 1""", (car_id, int(current_carry_only), carry_id),
            )
            return {"carry_id": carry_id, "orders": orders, "schedule": schedule,
                    "next_sort": int(carry.get('last_sort') or 0) + 1 if carry else 1,
                    "active_wait": cursor.fetchone()}
    finally:
        try:
            connection.rollback()
        finally:
            connection.close()


def get_near_buses(
    center_location: str,
    grid_num: int = 5,
    require_active_roster: bool = False,
    required_fence_id: Optional[int] = None,
    rejected_vehicles=None,
    *,
    raise_on_error: bool = False,
) -> List[Dict]:
    """
    从Redis和MySQL查询附近车辆（使用H3索引）
    
    Args:
        center_location: 中心位置 "lng,lat"
        grid_num: 网格数
        raise_on_error: 将数据源异常与正常空结果区分
    
    Returns:
        附近车辆列表
    """
    import h3
    from dispatch_diagnostics import rejection
    rejected = rejected_vehicles if rejected_vehicles is not None else []
    
    redis_conn = get_redis_connection()
    mysql_conn = get_mysql_connection()
    
    try:
        if not redis_conn or not mysql_conn:
            if raise_on_error:
                raise RuntimeError('附近车辆数据源不可用')
            return []
        lng, lat = map(float, center_location.split(','))
        
        # 1. 使用H3获取附近网格的索引（使用更大的范围）
        center_h3 = h3.latlng_to_cell(lat, lng, 9)
        search_range = max(grid_num * 3, 60)  # 至少搜索15个网格，确保覆盖范围
        near_indexes = h3.grid_disk(center_h3, search_range)
        print(f"DEBUG: 中心点H3索引: {center_h3}, 附近网格数: {len(near_indexes)} (search_range={search_range})")
        
        # 2. 从Redis获取车辆位置 (carLocation)
        car_locations = redis_conn.hgetall(REDIS_CAR_LOCATION_KEY)
        if rejected_vehicles is not None:
            with mysql_conn.cursor() as cursor:
                cursor.execute('SELECT id FROM bus_car WHERE status=0')
                for car in cursor.fetchall():
                    if str(car['id']) not in car_locations:
                        rejected.append(rejection(car['id'], '缺少Redis实时位置，无法评估车辆', 'LOCATION_MISSING',
                                                  details=[dict(source='Redis', field='carLocation', carId=car['id'])]))
        print(f"DEBUG: Redis中总车辆数: {len(car_locations)}")
        
        # 3. 筛选附近网格内的车辆
        near_car_ids = []
        car_location_map = {}
        for car_id, location_data in car_locations.items():
            # location_data 格式: "lng,lat-0" 或 "lng,lat" 或 '"lng,lat"'
            location_str = location_data.split('-')[0] if '-' in location_data else location_data
            # 移除可能的引号
            location_str = location_str.strip('"').strip("'")
            
            try:
                c_lng, c_lat = map(float, location_str.split(','))
                car_h3 = h3.latlng_to_cell(c_lat, c_lng, 9)
                
                if car_h3 in near_indexes:
                    near_car_ids.append(car_id)
                    print(car_id)
                    car_location_map[car_id] = location_str
                else:
                    rejected.append(rejection(car_id, '车辆位置超出附近网格范围', 'OUT_OF_RANGE'))
            except Exception as e:
                rejected.append(rejection(car_id, 'Redis车辆位置格式异常', details=[dict(source='Redis', field='carLocation', value=str(location_data))]))
                print(f"DEBUG: 车辆{car_id}位置解析失败: {location_data}, 错误: {e}")
                continue
        
        print(f"DEBUG: 附近网格内的车辆数: {len(near_car_ids)}")
        
        if not near_car_ids:
            return []
        
        # 4. 从MySQL查询车辆详细信息
        with mysql_conn.cursor() as cursor:
            placeholders = ','.join(['%s'] * len(near_car_ids))
            print(f"DEBUG: 准备查询MySQL, near_car_ids={near_car_ids} (类型: {[type(x).__name__ for x in near_car_ids]})")
            sql = f"""
                SELECT 
                    id, plate, seat_num, maximum_num,
                    car_status, model, color, status
                FROM bus_car
                WHERE id IN ({placeholders})
                  AND status = 0
            """
            cursor.execute(sql, near_car_ids)
            results = cursor.fetchall()
            eligible = []
            for car in results:
                if str(car['car_status']) in ('1', '4', '5'):
                    eligible.append(car)
                else:
                    rejected.append(rejection(car['id'], '车辆不处于可接巡游订单状态', 'VEHICLE_STATUS',
                                              details=[dict(table='bus_car', id=car['id'], field='car_status', value=car['car_status'])]))
            results = eligible
            required_fence = _normalize_optional_int(required_fence_id)
            if required_fence_id is not None and required_fence is None:
                print(f'DEBUG: invalid required fence id: {required_fence_id}')
                return []
            if required_fence is not None and results:
                dispatch_fences = _query_active_dispatch_fence_ids(
                    cursor,
                    [int(car['id']) for car in results],
                )
                same_fence_results = []
                for car in results:
                    car_id = int(car['id'])
                    dispatch_fence = dispatch_fences.get(car_id)
                    if dispatch_fence == required_fence:
                        car['dispatch_fence_id'] = dispatch_fence
                        same_fence_results.append(car)
                    else:
                        rejected.append(rejection(car_id, '当前有效出车运营区与订单不匹配或缺少有效出车', 'FENCE_MISMATCH',
                                                  details=[dict(dispatchFenceId=dispatch_fence, orderFenceId=required_fence)]))
                        print(
                            f'DEBUG: vehicle {car_id} excluded by fence: '
                            f'dispatch_fence={dispatch_fence}, '
                            f'order_fence={required_fence}'
                        )
                results = same_fence_results
            if not results:
                # 不带条件查一下这些ID是否存在
                sql_debug = f"SELECT id, car_status, status FROM bus_car WHERE id IN ({placeholders})"
                cursor.execute(sql_debug, near_car_ids)
                debug_results = cursor.fetchall()
                print(f"DEBUG: 不带过滤条件查询结果: {debug_results}")
            
            # 5. 添加位置信息到车辆数据
            for car in results:
                car_id = str(car['id'])
                if car_id in car_location_map:
                    car['location'] = car_location_map[car_id]
                    c_lng, c_lat = map(float, car['location'].split(','))
                    car['location_h3'] = h3.latlng_to_cell(c_lat, c_lng, 9)

            def distance_from_center(car):
                try:
                    car_lng, car_lat = map(float, car['location'].split(','))
                    latitude_scale = math.cos(math.radians((lat + car_lat) / 2.0))
                    dx = (car_lng - lng) * 111320 * latitude_scale
                    dy = (car_lat - lat) * 110540
                    return math.hypot(dx, dy)
                except (KeyError, TypeError, ValueError):
                    return float('inf')

            for car in results:
                car['distance_m'] = distance_from_center(car)
            within_dispatch_range = []
            for car in results:
                if car['distance_m'] <= MAX_DISPATCH_DISTANCE_M:
                    within_dispatch_range.append(car)
                else:
                    rejected.append(rejection(car['id'], '车辆距离超过派车范围', 'OUT_OF_RANGE',
                                              details=[dict(distanceMeters=car['distance_m'], limitMeters=MAX_DISPATCH_DISTANCE_M)]))
                    print(
                        f'DEBUG: vehicle {car["id"]} excluded by distance: '
                        f'distance={car["distance_m"]:.1f}m, '
                        f'max={MAX_DISPATCH_DISTANCE_M:.0f}m'
                    )
            results = within_dispatch_range
            results.sort(key=lambda car: (car['distance_m'], int(car['id'])))


            if require_active_roster and results:
                roster_status = get_car_roster_availability(
                    [car.get("id") for car in results]
                )
                if raise_on_error and any(row.get('reason') == 'roster_query_failed'
                                          for row in roster_status.values()):
                    raise RuntimeError('车辆排班查询失败')
                eligible_results = []
                for car in results:
                    status = roster_status.get(int(car["id"]), {})
                    if status.get("available"):
                        car["roster"] = status
                        eligible_results.append(car)
                    else:
                        reason = status.get('reason', 'unknown')
                        fixed = reason == 'fixed_route_active' or status.get('rosterType') == 2
                        rejected.append(rejection(car['id'], '当前为固定线路任务或排班，巡游及站杆订单需要巡游公交' if fixed else '当前排班不可接单：' + reason,
                                                  'VEHICLE_TYPE_MISMATCH' if fixed else 'ROSTER_UNAVAILABLE',
                                                  details=[dict(rosterType=status.get('rosterType'), rosterReason=reason)]))
                        print(
                            f"DEBUG: vehicle {car['id']} excluded by roster: "
                            f"{status.get('reason', 'unknown')}"
                        )
                results = eligible_results
            
            print(f"✓ 从Redis+MySQL查询到{len(results)}辆附近车辆")
            return results
    except Exception as e:
        if raise_on_error:
            raise
        print(f"⚠ 查询附近车辆失败: {e}")
        return []
    finally:
        if mysql_conn:
            mysql_conn.close()
