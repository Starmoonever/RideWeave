"""
绕路距离和时间计算模块 - 使用高德API计算真实绕路影响
"""
import numpy as np
from typing import List, Dict, Tuple
from distance_calculator import calc_tau
from config import MAX_DETOUR_TIME


def calculate_detour_for_onboard(vehicle_pos, new_pickup_pos, new_dropoff_pos, onboard_passengers):
    """
    计算接新用户对已上车乘客的绕路影响
    
    使用高德API计算真实路线,比较:
    1. 原路线: 车辆当前位置 → 老乘客目的地
    2. 新路线: 车辆当前位置 → 新用户上车点 → 新用户下车点 → 老乘客目的地
    
    Args:
        vehicle_pos: 车辆当前位置 [lon, lat]
        new_pickup_pos: 新用户上车点 [lon, lat]
        new_dropoff_pos: 新用户下车点 [lon, lat]
        onboard_passengers: 已上车乘客列表 [{'d': [lon, lat], 'old_eta': float, ...}, ...]
    
    Returns:
        dict: {
            'max_detour_time': float,  # 最大绕路时间增量(分钟)
            'avg_detour_time': float,  # 平均绕路时间增量(分钟)
            'detour_per_passenger': list,  # 每位乘客的绕路时间
            'is_acceptable': bool  # 是否可接受(绕路不超过阈值)
        }
    """
    if not onboard_passengers:
        return {
            'max_detour_time': 0,
            'avg_detour_time': 0,
            'detour_per_passenger': [],
            'is_acceptable': True
        }
    
    detours = []
    
    # 预计算共享路段时间，减少重复API调用
    time_to_new_pickup = calc_tau(vehicle_pos, new_pickup_pos)
    time_pickup_to_dropoff = calc_tau(new_pickup_pos, new_dropoff_pos)
    
    for passenger in onboard_passengers:
        passenger_dest = passenger['d']
        old_eta = passenger.get('old_eta', 15)
        
        # 原路线: 车辆 → 老乘客目的地 (直达)
        direct_time = calc_tau(vehicle_pos, passenger_dest)
        
        # 新路线方案A: 车辆 → 接新用户 → 送新用户 → 送老乘客
        time_dropoff_to_old = calc_tau(new_dropoff_pos, passenger_dest)
        route_a = time_to_new_pickup + time_pickup_to_dropoff + time_dropoff_to_old
        
        # 新路线方案B: 车辆 → 接新用户 → 先送老乘客 → 再送新用户
        time_pickup_to_old = calc_tau(new_pickup_pos, passenger_dest)
        route_b = time_to_new_pickup + time_pickup_to_old
        
        # 取对老乘客最优的方案(绕路最少)
        new_route_time = min(route_a, route_b)
        
        # 绕路时间增量 = 新路线到老乘客目的地的时间 - 原直达时间
        detour_time = max(0, new_route_time - direct_time)
        
        detours.append({
            'passenger_id': passenger.get('passenger_id', 'unknown'),
            'direct_time': direct_time,
            'new_route_time': new_route_time,
            'detour_time': detour_time,
            'old_eta': old_eta
        })
        
        print(f"    乘客{passenger.get('passenger_id', 'unknown')}: "
              f"原路线{direct_time:.2f}min → 新路线{new_route_time:.2f}min "
              f"(绕路+{detour_time:.2f}min)")
    
    max_detour = max([d['detour_time'] for d in detours])
    avg_detour = sum([d['detour_time'] for d in detours]) / len(detours)
    
    # 可接受性判断: 绕路时间不超过配置的阈值
    is_acceptable = max_detour <= MAX_DETOUR_TIME
    
    return {
        'max_detour_time': max_detour,
        'avg_detour_time': avg_detour,
        'detour_per_passenger': detours,
        'is_acceptable': is_acceptable
    }


def calculate_optimal_route_order(vehicle_pos, new_order, onboard_passengers):
    """
    计算最优的接送顺序,使总绕路时间最小
    
    尝试不同的接送顺序:
    1. 先送老乘客,再接新用户
    2. 先接新用户,再送老乘客
    3. 接新用户后,交替送达
    
    Args:
        vehicle_pos: 车辆当前位置
        new_order: 新订单 {'o': pickup_pos, 'd': dropoff_pos}
        onboard_passengers: 已上车乘客列表
    
    Returns:
        dict: {
            'best_order': str,  # 最优顺序描述
            'total_time': float,  # 总时间
            'detour_times': dict  # 各乘客绕路时间
        }
    """
    if not onboard_passengers:
        # 没有已上车乘客,直接接送新用户
        time = calc_tau(vehicle_pos, new_order['o']) + calc_tau(new_order['o'], new_order['d'])
        return {
            'best_order': 'pickup_new_then_dropoff_new',
            'total_time': time,
            'detour_times': {}
        }
    
    # 方案1: 先送完所有老乘客,再接新用户
    time_dropoff_old_first = 0
    current_pos = vehicle_pos
    for passenger in onboard_passengers:
        time_dropoff_old_first += calc_tau(current_pos, passenger['d'])
        current_pos = passenger['d']
    time_dropoff_old_first += calc_tau(current_pos, new_order['o'])
    time_dropoff_old_first += calc_tau(new_order['o'], new_order['d'])
    
    # 方案2: 先接新用户,再送所有人
    time_pickup_new_first = calc_tau(vehicle_pos, new_order['o'])
    current_pos = new_order['o']
    
    # 简化:先送新用户,再送老乘客
    time_pickup_new_first += calc_tau(current_pos, new_order['d'])
    current_pos = new_order['d']
    for passenger in onboard_passengers:
        time_pickup_new_first += calc_tau(current_pos, passenger['d'])
        current_pos = passenger['d']
    
    # 选择最优方案
    if time_dropoff_old_first < time_pickup_new_first:
        return {
            'best_order': 'dropoff_old_first',
            'total_time': time_dropoff_old_first,
            'detour_times': {}
        }
    else:
        return {
            'best_order': 'pickup_new_first',
            'total_time': time_pickup_new_first,
            'detour_times': {}
        }


def calculate_detour_impact_matrix(O, V_prime):
    """
    为所有订单-车辆对计算真实的绕路影响矩阵
    
    使用高德API计算每个新订单对每辆车上已有乘客的绕路影响
    
    Args:
        O: 订单列表
        V_prime: 候选车辆列表
    
    Returns:
        dict: {(order_id, vehicle_id): detour_info}
    """
    detour_matrix = {}
    
    print("\n" + "=" * 60)
    print("🔄 计算绕路影响矩阵 (使用高德API真实路线):")
    print("=" * 60)
    
    for order in O:
        order_id = order['id']
        pickup_pos = order['o'].tolist() if hasattr(order['o'], 'tolist') else order['o']
        dropoff_pos = order['d'].tolist() if hasattr(order['d'], 'tolist') else order['d']
        
        print(f"\n订单 {order_id}:")
        
        for vehicle in V_prime:
            vehicle_id = vehicle['id']
            vehicle_pos = vehicle['pos'].tolist() if hasattr(vehicle['pos'], 'tolist') else vehicle['pos']
            onboard = vehicle.get('onboard', [])
            
            if onboard:
                print(f"  车辆{vehicle_id} (已载{len(onboard)}人):")
                detour_info = calculate_detour_for_onboard(
                    vehicle_pos,
                    pickup_pos,
                    dropoff_pos,
                    onboard
                )
                
                detour_matrix[(order_id, vehicle_id)] = detour_info
                
                status = "✓ 可接受" if detour_info['is_acceptable'] else "✗ 绕路过多"
                print(f"    最大绕路: {detour_info['max_detour_time']:.2f}min, "
                      f"平均绕路: {detour_info['avg_detour_time']:.2f}min {status}")
            else:
                # 空车,无绕路影响
                detour_matrix[(order_id, vehicle_id)] = {
                    'max_detour_time': 0,
                    'avg_detour_time': 0,
                    'detour_per_passenger': [],
                    'is_acceptable': True
                }
    
    print("=" * 60)
    return detour_matrix
