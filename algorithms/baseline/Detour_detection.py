"""
绕路检测模块 - 公交/大巴防掉头顺路判定

核心逻辑:
1. 方向一致性检查: 车辆行驶方向 vs 订单(上车站→下车站)方向的夹角 ≤ 顺路容忍角度
2. 防掉头检查: 乘客上车点必须在车头前方视野锥角内（严禁掉头去接人）

坐标约定: [lon, lat] 格式（经度在前，纬度在后），与高德API一致
"""
import math
from dataclasses import dataclass
from typing import Dict, Optional


@dataclass
class Point:
    """地理坐标点，带有合法性校验"""
    lat: float
    lng: float

    def __post_init__(self):
        if not (-90.0 <= self.lat <= 90.0):
            raise ValueError(f"纬度不合法: {self.lat}")
        if not (-180.0 <= self.lng <= 180.0):
            raise ValueError(f"经度不合法: {self.lng}")


class DistanceTooShortError(Exception):
    """距离过短，防止GPS漂移导致方位角乱飞"""
    pass


class GeoCalculator:
    """地球球面几何计算引擎"""
    EARTH_RADIUS_METERS = 6371000.0
    MIN_VALID_DISTANCE = 10.0

    @classmethod
    def calculate_distance(cls, p1: Point, p2: Point) -> float:
        """Haversine公式计算真实的物理球面距离（米）"""
        lat1, lng1 = math.radians(p1.lat), math.radians(p1.lng)
        lat2, lng2 = math.radians(p2.lat), math.radians(p2.lng)
        dlat = lat2 - lat1
        dlng = lng2 - lng1
        a = math.sin(dlat / 2)**2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2)**2
        c = 2 * math.asin(math.sqrt(a))
        return cls.EARTH_RADIUS_METERS * c

    @classmethod
    def calculate_bearing(cls, start: Point, end: Point) -> float:
        """球面方位角计算 (0~360度，正北为0)"""
        distance = cls.calculate_distance(start, end)
        if distance < cls.MIN_VALID_DISTANCE:
            raise DistanceTooShortError(f"两点距离过短({distance:.1f}m)，无法计算准确方向")

        lat1, lng1 = math.radians(start.lat), math.radians(start.lng)
        lat2, lng2 = math.radians(end.lat), math.radians(end.lng)
        dlng = lng2 - lng1

        y = math.sin(dlng) * math.cos(lat2)
        x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlng)
        compass_bearing = (math.degrees(math.atan2(y, x)) + 360) % 360
        return compass_bearing

    @staticmethod
    def calculate_angle_diff(angle1: float, angle2: float) -> float:
        """计算两角度之间的最短夹角 (0~180度)"""
        diff = abs(angle1 - angle2)
        return min(diff, 360.0 - diff)


def check_detour(
    car_pos, next_station_pos, pickup_pos, dropoff_pos,
    route_threshold=45.0, front_cone=85.0
) -> Dict:
    """
    公交防掉头顺路检测

    判定逻辑:
      1. 车辆行驶方向(car_pos→next_station)与订单方向(pickup→dropoff)夹角 ≤ route_threshold → 方向一致
      2. 乘客上车点相对车头偏角(car_pos→pickup vs car_pos→next_station) ≤ front_cone → 在前方

    Args:
        car_pos:          车辆当前位置 [lon, lat]
        next_station_pos: 车辆下一站位置 [lon, lat]
        pickup_pos:       乘客上车站位置 [lon, lat]
        dropoff_pos:      乘客下车站位置 [lon, lat]
        route_threshold:  顺路容忍角度（度），默认45
        front_cone:       前方视野锥角（度），默认85（<90严禁掉头）

    Returns:
        dict: {
            'is_feasible': bool,       # 是否通过检测
            'reject_reason': str|None, # 拒绝原因
            'route_diff': float,       # 路线方向夹角(0~180°)
            'ahead_diff': float,       # 乘客偏离车头角度(0~180°)
            'car_bearing': float,      # 车头朝向(0~360°)
            'order_bearing': float,    # 订单行驶方向(0~360°)
            'direction_score': float,  # 方向综合得分(0~1, 1=完美顺路)
        }
    """
    # 坐标转换: [lon, lat] → Point(lat, lng)
    car_point = Point(lat=car_pos[1], lng=car_pos[0])
    next_point = Point(lat=next_station_pos[1], lng=next_station_pos[0])
    pickup_point = Point(lat=pickup_pos[1], lng=pickup_pos[0])
    dropoff_point = Point(lat=dropoff_pos[1], lng=dropoff_pos[0])

    try:
        car_bearing = GeoCalculator.calculate_bearing(car_point, next_point)
        order_bearing = GeoCalculator.calculate_bearing(pickup_point, dropoff_point)
        to_pickup_bearing = GeoCalculator.calculate_bearing(car_point, pickup_point)

        route_diff = GeoCalculator.calculate_angle_diff(car_bearing, order_bearing)
        ahead_diff = GeoCalculator.calculate_angle_diff(car_bearing, to_pickup_bearing)

        # 方向得分: 0~1, 1=完美顺路, 0=完全反向
        # route_diff: 0°~180°, 归一化到 0~1 (0°→1, 180°→0)
        # ahead_diff: 0°~180°, 归一化到 0~1 (0°→1, 180°→0)
        route_score = max(0.0, 1.0 - route_diff / 180.0)
        ahead_score = max(0.0, 1.0 - ahead_diff / 180.0)
        # 综合得分: 路线方向占60%权重, 前方位置占40%权重
        direction_score = 0.6 * route_score + 0.4 * ahead_score

        result = {
            'is_feasible': True,
            'reject_reason': None,
            'route_diff': route_diff,
            'ahead_diff': ahead_diff,
            'car_bearing': car_bearing,
            'order_bearing': order_bearing,
            'direction_score': direction_score,
        }

        if route_diff > route_threshold:
            result['is_feasible'] = False
            result['reject_reason'] = f"路线不顺路(夹角{route_diff:.1f}°>{route_threshold}°)"
        elif ahead_diff > front_cone:
            result['is_feasible'] = False
            result['reject_reason'] = f"乘客在车后方需掉头(偏角{ahead_diff:.1f}°>{front_cone}°)"

        return result

    except DistanceTooShortError:
        # 距离过短无法判断方向，给满分放行
        return {
            'is_feasible': True,
            'reject_reason': None,
            'route_diff': 0.0,
            'ahead_diff': 0.0,
            'car_bearing': 0.0,
            'order_bearing': 0.0,
            'direction_score': 1.0,
        }