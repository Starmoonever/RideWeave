"""
距离和时间计算模块
"""
import numpy as np
import random
import time
from typing import List
from amap_client import amap_driving_route, _amap_rate_limiter
from config import H3_RES

random.seed(42)

_distance_cache = {}


def _pos_to_key(pos):
    """将位置转换为可哈希的键"""
    if hasattr(pos, 'tolist'):
        pos = pos.tolist()
    return tuple(round(x, 6) for x in pos)


def calc_tau(p1, p2):
    """
    使用高德地图API计算两点之间的真实行驶时间（分钟）
    
    Args:
        p1: 起点坐标 [lon, lat] 或 numpy array
        p2: 终点坐标 [lon, lat] 或 numpy array
        
    Returns:
        float: 行驶时间（分钟）
    """
    key = (_pos_to_key(p1), _pos_to_key(p2))
    if key in _distance_cache:
        return _distance_cache[key]
    
    pos1 = p1.tolist() if hasattr(p1, 'tolist') else list(p1)
    pos2 = p2.tolist() if hasattr(p2, 'tolist') else list(p2)
    
    route_data = amap_driving_route(origin=pos1, destination=pos2, strategy=0)
    
    if route_data and 'paths' in route_data and len(route_data['paths']) > 0:
        path = route_data['paths'][0]
        
        if 'duration' in path:
            try:
                duration_seconds = float(path['duration'])
                tau = duration_seconds / 60.0
                print(f"  ✓ 高德API返回: {pos1} -> {pos2} = {tau:.2f}分钟")
                _distance_cache[key] = tau
                return tau
            except (ValueError, TypeError):
                pass
        
        if 'distance' in path:
            try:
                distance_meters = float(path['distance'])
                tau = (distance_meters / 1000.0) * 60.0 / 30.0
                print(f"  ⚠ 高德API返回距离: {distance_meters}m，估算时间 {tau:.2f}分钟")
                _distance_cache[key] = tau
                return tau
            except (ValueError, TypeError):
                pass
    
    # 高德API失败，不使用欧氏距离，返回一个默认值或抛出错误
    print(f"  ✗ 高德API失败，请检查坐标参数: {pos1} -> {pos2}")
    # 返回一个合理的默认值（基于直线距离估算）
    dist_km = np.linalg.norm(np.array(p1) - np.array(p2)) * 111  # 1度约111km
    tau = (dist_km / 30.0) * 60.0  # 假设30km/h速度
    print(f"  ⚠ 使用直线距离估算: {dist_km:.2f}km, 时间{tau:.2f}分钟")
    _distance_cache[key] = tau
    return tau


def eta_to_o(v_pos, o_pos):
    """计算车辆到订单起点的预计到达时间"""
    return calc_tau(v_pos, o_pos)


def calc_ride_time(pickup_pos, dropoff_pos):
    """计算乘客从上车点到下车点的行驶时间"""
    return calc_tau(pickup_pos, dropoff_pos)


def in_fence(pos: np.ndarray, fence_bounds: List[float] = None) -> bool:
    """检查位置是否在围栏内"""
    if fence_bounds is None:
        return True
    lon, lat = pos
    min_lon, min_lat, max_lon, max_lat = fence_bounds
    return min_lon <= lon <= max_lon and min_lat <= lat <= max_lat
