"""
数据生成模块 - 生成订单和车辆数据
"""
import math
import numpy as np
import random
from typing import List, Dict, Optional, Tuple
from amap_client import api_post, find_nearest_station
from distance_calculator import calc_tau
from db_client import get_vehicle_schedule_lines, get_onboard_passengers_count, get_reserved_passengers_count, get_near_stations, get_near_buses, get_onboard_order_ids, get_order_pickup_stations, get_onboard_orders_dropoff, get_order_dropoff_stations, get_active_order_ids, get_pending_station_call_orders
from db_client import get_arrived_unleft_schedule_lines
from vehicle_capacity import get_vehicle_capacity

random.seed(42)


def calculate_walking_distance_and_time(origin, destination):
    """Calculate geodesic walking distance and minutes at 5 km/h."""
    lon1, lat1 = map(math.radians, map(float, origin))
    lon2, lat2 = map(math.radians, map(float, destination))
    delta_lon = lon2 - lon1
    delta_lat = lat2 - lat1
    haversine = (
        math.sin(delta_lat / 2.0) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2.0) ** 2
    )
    distance_m = 2.0 * 6371000.0 * math.asin(min(math.sqrt(haversine), 1.0))
    walking_minutes = distance_m / (5000.0 / 60.0)
    return distance_m, walking_minutes


def generate_data(user_pos: List[float] = None) -> Tuple[List[Dict], List[Dict]]:
    """从API生成订单和车辆数据"""
    if user_pos is None:
        user_pos = [117.2095, 39.1682]

    stops_resp = api_post("api-service/station/list/page", {"current": 1, "size": 10}, use_auth=True)
    stops = []
    print(f"DEBUG: 站点API响应: {stops_resp}")
    if stops_resp and stops_resp.get('code') == 0:
        data = stops_resp.get('data', {})
        records = data.get('records', [])
        print(f"✓ 获取到{len(records)}个站点")
        # 转换新格式为旧格式以保持兼容
        for record in records:
            location_str = record.get('location', '')
            if location_str:
                try:
                    lon, lat = map(float, location_str.split(','))
                    stops.append({
                        'id': record.get('id'),
                        'name': record.get('name'),
                        'geom': {'coordinates': [lon, lat]},
                        'location': {'coordinates': [lon, lat]}
                    })
                except Exception as e:
                    print(f"⚠ 解析站点坐标失败: {e}")
        print(f"✓ 成功解析{len(stops)}个站点")
    else:
        print(f"⚠ 站点API调用失败或返回空数据")

    # 使用新的getNearStation接口（使用默认orderId=1）
    search_resp = api_post("api-service/station/getNearStation", {"orderId": 2, "gridNum": 5}, use_auth=True)
    buses = []
    nearby_stops = []
    if search_resp and search_resp.get('code') == 0:
        cars = search_resp.get('car', [])
        stations = search_resp.get('station', [])
        # 转换为旧格式
        for car in cars:
            if stations:
                location_str = stations[0].get('location', '')
                if location_str:
                    lon, lat = map(float, location_str.split(','))
                    buses.append({'id': car.get('id'), 'position': {'coordinates': [lon, lat]}})
        for station in stations:
            location_str = station.get('location', '')
            if location_str:
                lon, lat = map(float, location_str.split(','))
                nearby_stops.append({'position': {'coordinates': [lon, lat]}, 'name': station.get('name')})

    O = []
    for idx in range(3):
        if stops:
            o_pos = np.array(stops[idx % len(stops)]['geom']['coordinates'])
        else:
            o_pos = np.array([117.2 + idx*0.01, 39.1 + idx*0.01])

        if nearby_stops:
            d_pos = np.array(random.choice(nearby_stops)['position']['coordinates'])
        else:
            d_pos = o_pos + np.array([0.01 + idx*0.005, 0.01 + idx*0.005])

        direct = calc_tau(o_pos, d_pos)

        O.append({
            'id': chr(65 + idx),
            'r': random.uniform(0, 1),
            'u_to': None,
            'o': o_pos,
            'd': d_pos,
            'direct': direct
        })

    V = []
    for idx in range(2):
        if buses:
            pos = np.array(buses[idx % len(buses)]['position']['coordinates'])
        else:
            pos = np.array([117.2 + idx*0.02, 39.1 + idx*0.02])

        onboard = [] if idx == 0 else [{'d': np.array([117.25, 39.15]), 'old_eta': 20}]
        detour_old = 0 if idx == 0 else 3

        V.append({
            'id': idx + 1,
            'pos': pos,
            'eta_base': 0,
            'onboard': onboard,
            'detour_old': detour_old
        })

    print("\n" + "="*60)
    print("⚙️  动态计算 u_to (用户到达时间) - 使用高德API:")
    print("="*60)
    
    for order in O:
        min_eta = float('inf')
        for v in V:
            eta = calc_tau(v['pos'], order['o'])
            min_eta = min(min_eta, eta)
        
        u_to = min_eta * random.uniform(1.0, 1.2)
        order['u_to'] = u_to
        
        print(f"订单{order['id']}: 最快车辆eta={min_eta:.2f}min, "
              f"设置u_to={u_to:.2f}min")

    print(f"\nAPI拉取: {len(stops)}站点, {len(buses)}公交")
    return O, V


def generate_single_user_order_with_id(
    user_dict: Dict,
    direct_distance: float,
    vehicles_onboard_map: Dict[int, List[Dict]] = None,
    require_active_roster: bool = False,
    required_fence_id: Optional[int] = None,
):
    """生成单个用户订单和车辆数据（使用已确定的上下车站点）"""
    try:
        user_id = user_dict.get('id', 1)
        user_pos = [user_dict['lon'], user_dict['lat']]
        print(f"DEBUG: user_pos = {user_pos} (lon={user_dict['lon']}, lat={user_dict['lat']})")
        
        # 使用已确定的上下车站点位置
        if 'pickup_lon' in user_dict and 'pickup_lat' in user_dict:
            pickup_pos = [user_dict['pickup_lon'], user_dict['pickup_lat']]
            dropoff_pos = [user_dict['dest_lon'], user_dict['dest_lat']]
            
            # 计算人去接站的时间（从当前位置到上车站点）
            # 使用球面距离计算，步行速度按 5km/h。
            walking_distance_m, walking_time = calculate_walking_distance_and_time(
                user_pos,
                pickup_pos,
            )
            print(f"DEBUG: 人去接站 - 当前位置{user_pos} -> 上车站点{pickup_pos}, 距离={walking_distance_m:.0f}m, 步行时间={walking_time:.2f}分钟")
            
            pickup_station = {
                'id': user_dict.get('pickup_station_id'),
                'name': f'上车站点({pickup_pos[0]:.4f}, {pickup_pos[1]:.4f})',
                'coordinates': pickup_pos,
                'distance': walking_distance_m,
                'walking_time': walking_time
            }
            
            dropoff_station = {
                'id': user_dict.get('dropoff_station_id'),
                'name': f'下车站点({dropoff_pos[0]:.4f}, {dropoff_pos[1]:.4f})',
                'coordinates': dropoff_pos,
                'distance': 0,
                'walking_time': 0
            }
            
            print(f"订单{user_id}: 使用已确定的上车站点{pickup_pos}(ID:{user_dict.get('pickup_station_id')}), 下车站点{dropoff_pos}(ID:{user_dict.get('dropoff_station_id')})")
        else:
            # 兼容旧格式，查找最近站点
            dest_pos = [user_dict['dest_lon'], user_dict['dest_lat']]
            pickup_station = find_nearest_station(user_pos, "pickup")
            dropoff_station = find_nearest_station(dest_pos, "dropoff")
            pickup_pos = pickup_station['coordinates']
            dropoff_pos = dropoff_station['coordinates']
            print(f"用户{user_id}接客站点: {pickup_station['name']} (距离: {pickup_station['distance']:.2f}km)")
            print(f"用户{user_id}送客站点: {dropoff_station['name']} (距离: {dropoff_station['distance']:.2f}km)")

        direct_time = calc_tau(
            np.array(pickup_pos), 
            np.array(dropoff_pos)
        )
        
        print(f"✅ 高德API计算直达时间: {direct_time:.2f}分钟")

        # u_to = 乘客从当前位置步行到上车站的时间（分钟）
        walking_time_to_pickup = pickup_station.get('walking_time', 0)

        user_order = {
            'id': user_id,
            'o': np.array(pickup_pos),
            'd': np.array(dropoff_pos),
            'direct': direct_time,
            'r': user_dict.get('request_time', 0.0),
            'u_to': walking_time_to_pickup,
            'is_user': True,
            'user_original_pos': np.array(user_pos),
            'dest_original_pos': np.array(dropoff_pos),
            'pickup_station': pickup_station,
            'dropoff_station': dropoff_station,
            'passenger_count': user_dict.get('passenger_count', 1)  # 订单乘客数量
        }

        O = [user_order]

        V = []

        # 从 user_dict 获取 current_position，直接使用
        current_location = user_dict.get('current_location', f"{user_dict['lon']},{user_dict['lat']}")
        
        # 从数据库获取附近站点（替代 getNearStation 接口）
        print(f"DEBUG: 从数据库查询附近站点, 中心位置: {current_location}")
        near_stations = get_near_stations(current_location, grid_num=5)
        
        # 从数据库获取附近车辆（替代 getNearBus 接口）
        print(f"DEBUG: 从数据库查询附近车辆, 中心位置: {current_location}")
        near_buses = get_near_buses(
            current_location,
            grid_num=5,
            require_active_roster=require_active_roster,
            required_fence_id=required_fence_id,
        )
        
        # 转换数据库查询结果为统一格式
        buses = []
        if near_buses:
            print(f"获取到{len(near_buses)}辆车辆")
            
            for vehicle in near_buses:
                location_str = vehicle.get('location', '')
                if location_str and ',' in location_str:
                    try:
                        lon, lat = map(float, location_str.split(','))
                        buses.append({
                            'id': vehicle.get('id'),
                            'position': {'coordinates': [lon, lat]},
                            'seatNum': vehicle.get('seat_num'),
                            'maximum_num': vehicle.get('maximum_num')
                        })
                        print(f"DEBUG: 车辆{len(buses)} location={location_str} -> {[lon, lat]}")
                    except Exception as e:
                        print(f"⚠ 车辆{vehicle.get('id')}位置解析失败: {e}")
                else:
                    print(f"⚠ 车辆{vehicle.get('id')}缺location字段或格式无效: {location_str}")
            
            print(f"✓ 获取{len(buses)}个车辆真实位置")
        else:
            print(f"⚠ 数据库未查询到附近车辆")
        
        if not buses:
            print(f"⚠ 订单{user_id}未获取到附近车辆，返回空车辆列表")
            return O, []  # 返回订单和空车辆列表，不抛出异常

        print(f"获取到{len(buses)}辆真实公交车辆，使用前{min(10, len(buses))}辆进行匹配")
        for idx, bus in enumerate(buses[:10]):
            try:
                pos = np.array(bus['position']['coordinates'])
                print(f"DEBUG: 车辆{idx+1}原始位置: {pos}")
                
                # 暂时禁用围栏过滤，因为围栏范围与实际业务区域不匹配
                # if fence_bounds and not in_fence(pos, fence_bounds):
                #     print(f"DEBUG: 车辆{idx+1}不在围栏内，跳过该车辆")
                #     continue
                
                print(f"DEBUG: 车辆{idx+1}最终位置: {pos}")

                vehicle_id = idx + 1
                car_id = bus.get('id')  # 车辆的真实ID
                
                # 获取该车辆的已上车乘客和未到达站点
                onboard = []
                detour_old = 0
                current_stations = []
                planned_route_stops = []
                
                if car_id:
                    arrived_lines = get_arrived_unleft_schedule_lines(car_id)
                    for line in arrived_lines:
                        location = line.get('location')
                        if not location:
                            continue
                        try:
                            current_stations.append({
                                'station_id': line.get('station_id'),
                                'location': list(map(float, location.split(','))),
                            })
                        except (TypeError, ValueError):
                            continue

                    # 1. 从 bus_order 表获取已上车订单的下车站点
                    onboard_dropoffs = get_onboard_orders_dropoff(car_id)
                    onboard_order_ids = {d['order_id'] for d in onboard_dropoffs}
                    passenger_count = sum(
                        dropoff.get('passenger_count', 1)
                        for dropoff in onboard_dropoffs
                    )
                    print(f"DEBUG: 车辆{car_id}当前已上车乘客数: {passenger_count}")
                    
                    # 为已上车订单添加下车站点
                    for dropoff in onboard_dropoffs:
                        location_str = dropoff.get('location')
                        if location_str:
                            try:
                                dest_lng, dest_lat = map(float, location_str.split(','))
                                eta_to_dropoff = calc_tau(pos, np.array([dest_lng, dest_lat]))
                                onboard.append({
                                    'passenger_id': f"passenger_{dropoff['order_id']}",
                                    'order_id': int(dropoff['order_id']) if dropoff['order_id'].isdigit() else dropoff['order_id'],
                                    'd': np.array([dest_lng, dest_lat]),
                                    'dropoff_station_id': dropoff['station_id'],
                                    'passenger_count': dropoff.get('passenger_count', 1),
                                    'old_eta': eta_to_dropoff,
                                    'is_onboard': True
                                })
                                print(f"  订单{dropoff['order_id']}(已上车) - 下车站点ID: {dropoff['station_id']}, ETA={eta_to_dropoff:.2f}min")
                            except Exception as e:
                                print(f"⚠ 解析订单{dropoff['order_id']}下车站点失败: {e}")
                    
                    # 2. 从数据库查询车辆未到达的站点 (station_status=0)
                    schedule_lines = get_vehicle_schedule_lines(car_id, station_status=0)
                    print(f"DEBUG: 从数据库查询到{len(schedule_lines)}个未到达站点")
                    
                    # 提取车辆下一站位置（is_next=1），用于绕路检测的方向判定
                    next_station_pos = None
                    for line in schedule_lines:
                        if line.get('is_next') == 1 and line.get('location'):
                            try:
                                ns_lng, ns_lat = map(float, line['location'].split(','))
                                next_station_pos = [ns_lng, ns_lat]
                                print(f"DEBUG: 车辆{vehicle_id}下一站: {line.get('station_name', '未知')}(ID:{line.get('station_id')}) 位置={next_station_pos}")
                            except Exception as e:
                                print(f"⚠ 解析车辆{vehicle_id}下一站位置失败: {e}")
                            break
                    # 如果没有is_next=1，取sort最小的未到达站点
                    if next_station_pos is None and schedule_lines:
                        first_line = schedule_lines[0]  # 已按sort ASC排序
                        if first_line.get('location'):
                            try:
                                ns_lng, ns_lat = map(float, first_line['location'].split(','))
                                next_station_pos = [ns_lng, ns_lat]
                                print(f"DEBUG: 车辆{vehicle_id}下一站(fallback): {first_line.get('station_name', '未知')} 位置={next_station_pos}")
                            except:
                                pass
                    
                    # 3. 将所有未到达站点加入车辆路线
                    # 按订单分组站点
                    order_stations = {}
                    for line in schedule_lines:
                        relate_order = line.get('relate_order', '')
                        if relate_order:
                            order_ids = relate_order.split(',')
                            for order_id in order_ids:
                                order_id = order_id.strip()
                                if order_id not in order_stations:
                                    order_stations[order_id] = []
                                order_stations[order_id].append(line)
                    
                    # 4. 过滤掉已取消/已完成的订单，只保留活跃订单
                    active_order_ids = get_active_order_ids(car_id)
                    inactive_ids = [oid for oid in order_stations.keys() if oid not in active_order_ids]
                    for oid in inactive_ids:
                        print(f"  ⚠ 订单{oid}非活跃状态，已跳过")
                        del order_stations[oid]
                    
                    for line in schedule_lines:
                        related_ids = {
                            value.strip()
                            for value in str(line.get('relate_order') or '').split(',')
                            if value.strip()
                        }
                        if not related_ids.intersection(active_order_ids):
                            continue
                        location = line.get('location')
                        if not location:
                            continue
                        try:
                            longitude, latitude = map(float, location.split(','))
                        except (TypeError, ValueError):
                            continue
                        planned_route_stops.append({
                            'station_id': line.get('station_id'),
                            'location': [longitude, latitude],
                            'sort': line.get('sort'),
                        })

                    # 5. 从 bus_order 表查询未上车订单的上车站点和下车站点
                    not_onboard_order_ids = [oid for oid in order_stations.keys() if oid not in onboard_order_ids]
                    pickup_stations = get_order_pickup_stations(car_id, not_onboard_order_ids) if not_onboard_order_ids else {}
                    dropoff_stations_from_order = get_order_dropoff_stations(car_id, not_onboard_order_ids) if not_onboard_order_ids else {}
                    
                    # 处理未上车订单的站点（已上车订单已在上面处理过了）
                    for order_id, stations in order_stations.items():
                        if order_id not in onboard_order_ids:
                            # 未上车订单：先添加上车站点，再添加下车站点
                            # 1. 从 bus_order 表获取上车站点
                            if order_id in pickup_stations:
                                pickup_info = pickup_stations[order_id]
                                pickup_location = pickup_info.get('location')
                                pickup_station_id = pickup_info.get('station_id')
                                
                                if pickup_location:
                                    try:
                                        p_lng, p_lat = map(float, pickup_location.split(','))
                                        eta_to_pickup = calc_tau(pos, np.array([p_lng, p_lat]))
                                        onboard.append({
                                            'passenger_id': f"passenger_{order_id}",
                                            'order_id': int(order_id) if order_id.isdigit() else order_id,
                                            'd': np.array([p_lng, p_lat]),
                                            'dropoff_station_id': pickup_station_id,
                                            'old_eta': eta_to_pickup,
                                            'is_onboard': False,
                                            'passenger_count': pickup_info.get('passenger_count', 1),
                                            'is_station_call': pickup_info.get('is_station_call', False),
                                            'is_pickup': True  # 上车站点
                                        })
                                        print(f"  订单{order_id}(未上车) - 上车站点ID: {pickup_station_id}")
                                    except Exception as e:
                                        print(f"⚠ 解析上车站点失败: {e}")
                            
                            # 2. 添加下车站点（跳过sort最小的记录，那是上车站点）
                            # Always use canonical order fields for the dropoff. Route sort
                            # can change after driver reorder and must never define action type.
                            if order_id in dropoff_stations_from_order:
                                dropoff_info = dropoff_stations_from_order[order_id]
                                dropoff_location = dropoff_info.get('location')
                                dropoff_station_id = dropoff_info.get('station_id')

                                if dropoff_location:
                                    try:
                                        d_lng, d_lat = map(float, dropoff_location.split(','))
                                        eta_to_dropoff = calc_tau(
                                            pos,
                                            np.array([d_lng, d_lat]),
                                        )
                                        onboard.append({
                                            'passenger_id': f"passenger_{order_id}",
                                            'order_id': int(order_id) if order_id.isdigit() else order_id,
                                            'd': np.array([d_lng, d_lat]),
                                            'dropoff_station_id': dropoff_station_id,
                                            'old_eta': eta_to_dropoff,
                                            'is_onboard': False,
                                            'passenger_count': dropoff_info.get('passenger_count', 1),
                                            'is_pickup': False,
                                        })
                                        print(
                                            f"  Order {order_id} pending - dropoff station: "
                                            f"{dropoff_station_id}, ETA={eta_to_dropoff:.2f}min"
                                        )
                                    except Exception as e:
                                        print(f"Failed to read canonical dropoff station: {e}")

                    detour_old = len([o for o in onboard if o.get('is_onboard', False)]) * 1.5
                    if onboard:
                        onboard_count = len([o for o in onboard if o.get('is_onboard', False)])
                        not_onboard_count = len([o for o in onboard if not o.get('is_onboard', False)])
                        print(f"车辆{vehicle_id}(真实ID:{car_id}): 已上车{onboard_count}个订单, 未上车{not_onboard_count}个订单")
                
                if vehicles_onboard_map and vehicle_id in vehicles_onboard_map:
                    # 如果有手动传入的onboard数据，优先使用
                    onboard = vehicles_onboard_map[vehicle_id]
                    detour_old = len(onboard) * 1.5
                    print(f"使用手动传入的onboard数据: {len(onboard)}位乘客")

                # 必须到站的订单独立核对，不依赖是否能查到下车任务或关联路线记录。
                if car_id:
                    try:
                        pending_calls = get_pending_station_call_orders(car_id)
                        pending_ids = {str(row['id']) for row in pending_calls}
                        onboard = [row for row in onboard if str(row.get('order_id')) not in pending_ids]
                        for row in pending_calls:
                            point = np.array([float(value) for value in row['location'].split(',')])
                            if len(point) != 2 or not np.all(np.isfinite(point)):
                                raise ValueError('站杆坐标无效')
                            onboard.append(dict(order_id=row['id'], d=point,
                                                dropoff_station_id=row['boarding_station_id'],
                                                old_eta=calc_tau(pos, point), is_onboard=False,
                                                is_pickup=True, is_station_call=True, passenger_count=None))
                    except Exception as exc:
                        print(f"车辆{car_id}站杆任务核对失败，排除该候选车辆: {exc}")
                        continue

                # 原始座位数加可站人数；转换后的 capacity 是总容量，后续不重复增加。
                seat_num = bus.get('seatNum')
                maximum_num = bus.get('maximum_num')
                try:
                    capacity = get_vehicle_capacity(bus)
                except ValueError as exc:
                    print(f"车辆{car_id}容量无效，排除该候选车辆: {exc}")
                    continue
                print(f"DEBUG: 车辆{vehicle_id} - seat_num={seat_num}, maximum_num={maximum_num}, 最终capacity={capacity}")
                
                # 活跃订单数 = 已分配但未完成的所有订单（用于负载均衡）
                active_count = len(active_order_ids) if car_id else 0
                reserved_passenger_count = get_reserved_passengers_count(car_id) if car_id else 0
                print(f"DEBUG: 车辆{vehicle_id}(真实ID:{car_id}) 活跃订单数: {active_count}")
                print(f"DEBUG: 车辆{vehicle_id}(真实ID:{car_id}) 已预占人数: {reserved_passenger_count}")
                
                V.append({
                    'id': vehicle_id,
                    'real_car_id': car_id,  # 保存真实的car_id
                    'pos': pos,
                    'eta_base': 0,
                    'onboard': onboard,
                    'detour_old': detour_old,
                    'capacity': capacity,
                    'reserved_passenger_count': reserved_passenger_count,
                    'active_order_count': active_count,
                    'current_stations': current_stations,
                    'planned_route_stops': planned_route_stops,
                    'next_station': next_station_pos  # 下一站位置 [lon, lat]，用于绕路检测
                })
            except (KeyError, IndexError) as e:
                print(f"解析公交数据失败: {e}")
                continue

        if not V:
            raise Exception("解析公交车辆数据失败，无法生成有效车辆")

        # 计算车去接站的时间
        print(f"\nDEBUG: 计算车辆到上车站点的时间:")
        for v in V:
            eta = calc_tau(v['pos'], user_order['o'])
            print(f"  车辆{v['id']}: 位置{v['pos']} -> 上车站点{user_order['o']}, ETA={eta:.2f}分钟")
        
        print(f"\n✅ u_to={user_order['u_to']:.2f}min (乘客步行到上车站的时间)")

        print(f"成功生成单个用户订单: ID={user_order['id']}, 起点={user_pos}, 终点={dropoff_pos}")
        print(f"生成车辆数据: {len(V)}辆车")

        return O, V

    except Exception as e:
        print(f"生成单个用户订单失败: {e}")
        return [], []


def generate_multiple_user_orders(users: List[Dict], direct_distance: float, vehicles_onboard_map: Dict[int, List[Dict]] = None):
    """生成多个用户订单和车辆数据（使用已确定的上下车站点）"""
    O = []

    for user in users:
        user_id = user.get('id')
        if user_id is None:
            print(f"用户缺少ID字段，跳过: {user}")
            continue

        user_pos = [user['lon'], user['lat']]
        
        # 使用已确定的上下车站点位置
        if 'pickup_lon' in user and 'pickup_lat' in user:
            pickup_pos = [user['pickup_lon'], user['pickup_lat']]
            dropoff_pos = [user['dest_lon'], user['dest_lat']]
            
            pickup_station = {
                'id': None,
                'name': f'上车站点({pickup_pos[0]:.4f}, {pickup_pos[1]:.4f})',
                'coordinates': pickup_pos,
                'distance': 0,
                'walking_time': 0
            }
            
            dropoff_station = {
                'id': None,
                'name': f'下车站点({dropoff_pos[0]:.4f}, {dropoff_pos[1]:.4f})',
                'coordinates': dropoff_pos,
                'distance': 0,
                'walking_time': 0
            }
            
            print(f"订单{user_id}: 使用已确定的上车站点{pickup_pos}, 下车站点{dropoff_pos}")
        else:
            # 兼容旧格式，查找最近站点
            dest_pos = [user['dest_lon'], user['dest_lat']]
            pickup_station = find_nearest_station(user_pos, "pickup")
            dropoff_station = find_nearest_station(dest_pos, "dropoff")
            pickup_pos = pickup_station['coordinates']
            dropoff_pos = dropoff_station['coordinates']
            print(f"用户{user_id}接客站点: {pickup_station['name']} (距离: {pickup_station['distance']:.2f}km, 步行: {pickup_station['walking_time']:.1f}分钟)")
            print(f"用户{user_id}送客站点: {dropoff_station['name']} (距离: {dropoff_station['distance']:.2f}km)")

        direct_time = calc_tau(
            np.array(pickup_pos), 
            np.array(dropoff_pos)
        )
        
        print(f"✅ 用户{user_id}高德API计算直达时间: {direct_time:.2f}分钟")

        user_order = {
            'id': user_id,
            'o': np.array(pickup_pos),
            'd': np.array(dropoff_pos),
            'direct': direct_time,
            'r': user.get('request_time', 0.0),
            'u_to': direct_time * 0.8,
            'is_user': True,
            'user_original_pos': np.array(user_pos),
            'dest_original_pos': np.array(dropoff_pos),
            'pickup_station': pickup_station,
            'dropoff_station': dropoff_station,
            'passenger_count': user.get('passenger_count', 1)  # 订单乘客数量
        }
        O.append(user_order)

    V = []
    bus_map = {}
    print(f"DEBUG: 开始搜索{len(O)}个订单附近的车辆")
    for order in O:
        try:
            order_id = order['id']
            order_location = f"{order['o'][0]},{order['o'][1]}"
            
            # 从数据库获取附近车辆（替代 getNearBus 接口）
            print(f"DEBUG: 从数据库查询订单{order_id}附近车辆, 位置: {order_location}")
            vehicles = get_near_buses(order_location, grid_num=5)
            
            if vehicles:
                print(f"DEBUG: 获取到{len(vehicles)}辆车辆")
                
                for vehicle in vehicles:
                    try:
                        location_str = vehicle.get('location', '')
                        if location_str:
                            lon, lat = map(float, location_str.split(','))
                            pos = np.array([lon, lat])
                            
                            key = vehicle.get('id')
                            if key is None:
                                key = tuple([round(float(pos[0]), 6), round(float(pos[1]), 6)])
                            
                            # 计算距离
                            min_d = float(np.linalg.norm(pos - order['o'])) * 1000.0
                            
                            if key not in bus_map or min_d < bus_map[key]['min_dist']:
                                bus_map[key] = {
                                    "bus": {'id': vehicle.get('id'), 'plate': vehicle.get('plate')},
                                    "pos": pos,
                                    "min_dist": min_d
                                }
                    except Exception as e:
                        print(f"解析车辆数据失败: {e}")
                        continue
            else:
                print(f"⚠ 数据库查询车辆失败")
        except Exception as e:
            print(f"搜索车辆失败: {e}")
            continue

    if not bus_map:
        print(f"⚠ 所有订单未获取到附近车辆，返回空车辆列表")
        return O, []  # 返回订单和空车辆列表，不抛出异常

    top_k = 10
    sorted_buses = sorted(bus_map.values(), key=lambda x: x['min_dist'])[:top_k]
    print(f"获取到{len(bus_map)}辆去重后的公交车辆，使用前{len(sorted_buses)}辆进行匹配")

    for idx, item in enumerate(sorted_buses):
        pos = item['pos']
        vehicle_id = idx + 1
        onboard = []
        detour_old = 0
        
        if vehicles_onboard_map and vehicle_id in vehicles_onboard_map:
            onboard = vehicles_onboard_map[vehicle_id]
            detour_old = len(onboard) * 1.5
            print(f"车辆{vehicle_id}已有{len(onboard)}位乘客在车上")

        V.append({
            'id': vehicle_id,
            'pos': pos,
            'eta_base': 0,
            'onboard': onboard,
            'detour_old': detour_old
        })

    if not V:
        raise Exception("解析公交车辆数据失败，无法生成有效车辆")

    buffer = 1.0
    print("\n" + "="*60)
    print("⚙️  动态计算每个订单的 u_to (使用高德API):")
    print("="*60)
    
    for order in O:
        min_eta = min([calc_tau(v['pos'], order['o']) for v in V])
        order['u_to'] = max(0.0, min_eta - buffer)
        print(f"订单{order['id']}: min_eta={min_eta:.2f}min, u_to={order['u_to']:.2f}min")

    print(f"成功生成{len(O)}个用户订单，生成车辆数据: {len(V)}辆车")
    return O, V


def debug_print_data(O, V):
    """打印数据用于调试"""
    print("\n" + "="*60)
    print("📊 生成的订单数据:")
    print("="*60)
    for o in O:
        print(f"订单 {o['id']}:")
        print(f"  起点: [{o['o'][0]:.4f}, {o['o'][1]:.4f}]")
        print(f"  终点: [{o['d'][0]:.4f}, {o['d'][1]:.4f}]")
        print(f"  请求时间 r: {o['r']:.2f}min")
        print(f"  用户到达上车点时间 u_to: {o['u_to']:.2f}min")
        print(f"  直达时间: {o['direct']:.2f}min")
    
    print("\n" + "="*60)
    print("🚌 生成的车辆数据:")
    print("="*60)
    for v in V:
        print(f"车辆 {v['id']}:")
        print(f"  位置: [{v['pos'][0]:.4f}, {v['pos'][1]:.4f}]")
        print(f"  已上车乘客数: {len(v['onboard'])}")
        if v['onboard']:
            print(f"  历史绕路: {v['detour_old']:.2f}min")
