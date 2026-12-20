"""
优化算法核心模块 - 车辆订单匹配优化
"""
import math
import time
from copy import deepcopy

import pulp
import numpy as np
from typing import List, Dict, Tuple
from distance_calculator import eta_to_o, calc_tau
from detour_calculator import calculate_detour_impact_matrix
from amap_client import amap_distance_matrix, amap_driving_route
from config import lambda_p, mu, gamma, M, C, VEHICLE_WAIT_TOLERANCE, DISTANCE_PENALTY_WEIGHT, ENABLE_DETOUR_CHECK, LOAD_BALANCE_WEIGHT, ROUTE_THRESHOLD, FRONT_CONE, DIRECTION_PENALTY_WEIGHT
from Detour_detection import check_detour


def get_onboard_passenger_count(vehicle):
    """按订单乘车人数统计车辆当前实际已上车人数。"""
    seen_orders = set()
    total = 0
    for index, passenger in enumerate(vehicle.get('onboard', [])):
        if passenger.get('is_station_call'):
            continue
        if not passenger.get('is_onboard', True):
            continue
        order_id = passenger.get('order_id', passenger.get('passenger_id'))
        order_key = order_id if order_id is not None else ('item', index)
        if order_key in seen_orders:
            continue
        seen_orders.add(order_key)
        total += max(int(passenger.get('passenger_count', 1) or 1), 1)
    return total


def get_reserved_passenger_count(vehicle):
    reserved = vehicle.get('reserved_passenger_count')
    if reserved is not None:
        return max(int(reserved or 0), 0)
    return get_onboard_passenger_count(vehicle)


def estimate_route_aware_pickup_eta(vehicle, pickup_position, direct_eta):
    """Return an ETA that can include finishing the vehicle's active route."""
    planned_stops = vehicle.get("planned_route_stops") or []
    if not planned_stops:
        return direct_eta, False

    destination = (
        pickup_position.tolist()
        if hasattr(pickup_position, "tolist")
        else list(pickup_position)
    )
    destination_key = (
        round(float(destination[0]), 6),
        round(float(destination[1]), 6),
    )
    waypoints = []
    previous_key = None
    for stop in planned_stops:
        location = stop.get("location")
        if not isinstance(location, (list, tuple)) or len(location) < 2:
            continue
        try:
            point = [float(location[0]), float(location[1])]
        except (TypeError, ValueError):
            continue
        point_key = (round(point[0], 6), round(point[1], 6))
        if point_key == destination_key or point_key == previous_key:
            continue
        previous_key = point_key
        waypoints.append(point)

    if not waypoints:
        return direct_eta, False

    # Amap accepts at most 16 waypoints. A route prefix is enough to prove
    # that the vehicle can remain busy instead of waiting at the pickup stop.
    if len(waypoints) > 16:
        print(
            f"Vehicle {vehicle['id']} has {len(waypoints)} pending stops; "
            "using the first 16 for pickup ETA"
        )
        waypoints = waypoints[:16]

    origin = (
        vehicle["pos"].tolist()
        if hasattr(vehicle["pos"], "tolist")
        else list(vehicle["pos"])
    )
    try:
        route = amap_driving_route(
            origin=origin,
            destination=destination,
            waypoints=waypoints,
            strategy=0,
        )
        paths = route.get("paths", []) if route else []
        if paths and paths[0].get("duration") is not None:
            route_eta = max(float(paths[0]["duration"]) / 60.0, 0.0)
            if route_eta > direct_eta:
                print(
                    f"Vehicle {vehicle['id']} pickup ETA uses current route: "
                    f"direct={direct_eta:.2f}min, routed={route_eta:.2f}min"
                )
                return route_eta, True
    except (TypeError, ValueError, IndexError) as exc:
        print(f"Vehicle {vehicle['id']} route-aware pickup ETA failed: {exc}")

    return direct_eta, False


def screen_V_prime(O, V):
    """时间窗和容量决定可行性；低方向分数通过优化成本降低派单优先级。"""
    feasible_pairs = {}
    direction_scores = {}  # (order_id, vehicle_id) -> 方向得分 0~1
    eta_cache = {}  # (order_id, vehicle_id) -> eta(分钟), 供optimize_batch复用
    vehicle_feasible_orders = {v['id']: [] for v in V}
    order_feasible_vehicles = {o['id']: [] for o in O}
    
    print("\n" + "="*60)
    print("📊 订单-车辆匹配可行性分析（使用高德API真实时间）:")
    print("="*60)
    
    for v in V:
        n_onboard = get_reserved_passenger_count(v)
        vehicle_capacity = v.get('capacity', C)
        print(f"\n🚌 车辆 {v['id']} (已预占{n_onboard}人, 容量{vehicle_capacity}):")
        
        # 满载车辆可能先送后接。批量订单的容量必须在联合路线中验证，
        # 不能按每个订单单独排出的路线提前排除（其他任务可能改变贪心顺序）。
        
        for o in O:
            pickup_station = o.get('pickup_station', {})
            pickup_key = route_station_key(
                pickup_station.get('id'),
                pickup_station.get('coordinates'),
            )
            current_station_keys = {
                route_station_key(
                    station.get('station_id'), station.get('location')
                )
                for station in v.get('current_stations', [])
            }
            pickup_is_current = pickup_key is not None and pickup_key in current_station_keys
            eta = 0.0 if pickup_is_current else eta_to_o(v['pos'], o['o'])
            if eta < o['u_to'] - VEHICLE_WAIT_TOLERANCE:
                eta, _ = estimate_route_aware_pickup_eta(v, o['o'], eta)
            eta_cache[(o['id'], v['id'])] = eta  # 缓存，避免optimize_batch重复调用API
            u_to = o['u_to']
            passenger_count = o.get('passenger_count', 1)
            
            # 时间窗检查 + 容量检查（硬约束）
            time_ok = eta >= u_to - VEHICLE_WAIT_TOLERANCE
            capacity_ok = passenger_count <= vehicle_capacity
            
            # 方向评分（软约束：不过滤，只记录分数用于目标函数惩罚）
            dir_score = 1.0  # 默认满分（无下一站信息时不惩罚）
            direction_msg = ""
            next_station = v.get('next_station')
            if pickup_is_current:
                direction_msg = (
                    "pickup station is current and vehicle has not left"
                )
            elif next_station is not None and time_ok and capacity_ok:
                v_pos = v['pos'].tolist() if hasattr(v['pos'], 'tolist') else list(v['pos'])
                o_pos = o['o'].tolist() if hasattr(o['o'], 'tolist') else list(o['o'])
                d_pos = o['d'].tolist() if hasattr(o['d'], 'tolist') else list(o['d'])
                detour_result = check_detour(
                    car_pos=v_pos,
                    next_station_pos=next_station,
                    pickup_pos=o_pos,
                    dropoff_pos=d_pos,
                    route_threshold=ROUTE_THRESHOLD,
                    front_cone=FRONT_CONE
                )
                dir_score = detour_result['direction_score']
                direction_msg = f"方向得分{dir_score:.2f}, 夹角{detour_result['route_diff']:.1f}°, 偏角{detour_result['ahead_diff']:.1f}°"
            
            direction_scores[(o['id'], v['id'])] = dir_score
            is_feasible = time_ok and capacity_ok
            feasible_pairs[(o['id'], v['id'])] = is_feasible
            
            if is_feasible:
                vehicle_feasible_orders[v['id']].append(o['id'])
                order_feasible_vehicles[o['id']].append(v['id'])
                status = "✓"
                extra = f", {direction_msg}" if direction_msg else ""
                msg = (f"人等车 {eta-u_to:.2f}min" if eta > u_to else "完美同步") + extra
            else:
                status = "✗"
                if not capacity_ok:
                    msg = f"本单人数超过整车容量 ({passenger_count}>{vehicle_capacity})"
                elif eta < u_to - VEHICLE_WAIT_TOLERANCE:
                    msg = (
                        f"Vehicle waits {u_to-eta:.2f}min, exceeding "
                        f"{VEHICLE_WAIT_TOLERANCE:.0f}min"
                    )
                else:
                    msg = "Vehicle cannot meet the pickup time window"
            
            print(f"  {status} 订单{o['id']}: eta={eta:.2f}min, u_to={u_to:.2f}min ({msg})")
        
        if vehicle_feasible_orders[v['id']]:
            print(f"  ➤ 车辆{v['id']}能接订单: {vehicle_feasible_orders[v['id']]} ✅")
        else:
            print(f"  ➤ 车辆{v['id']}无可接订单 ❌")
    
    print("\n" + "="*60)
    print("📋 订单可行性汇总:")
    print("="*60)
    
    unserviceable_orders = []
    for o in O:
        if order_feasible_vehicles[o['id']]:
            print(f"✅ 订单{o['id']}: 可被车辆 {order_feasible_vehicles[o['id']]} 服务")
        else:
            print(f"❌ 订单{o['id']}: 无车辆能满足人等车规定!")
            unserviceable_orders.append(o['id'])
    
    V_prime = [v for v in V if vehicle_feasible_orders[v['id']]]
    
    print("\n" + "="*60)
    print(f"🚗 车辆筛选结果: {len(V_prime)}/{len(V)} 辆车有可接订单")
    if V_prime:
        print(f"可用车辆: {[v['id'] for v in V_prime]}")
    if unserviceable_orders:
        print(f"⚠️  无法服务的订单: {unserviceable_orders}")
    print("="*60)
    
    return V_prime, feasible_pairs, direction_scores, eta_cache


def route_station_key(station_id=None, location=None):
    if station_id is not None and str(station_id).strip():
        return ("id", str(station_id).strip())
    if isinstance(location, (list, tuple)) and len(location) >= 2:
        return (
            "location",
            round(float(location[0]), 6),
            round(float(location[1]), 6),
        )
    return None


def order_route_events(
    events,
    start_position=None,
    initial_station_keys=None,
    travel_time_lookup=None,
    use_distance_matrix=True,
    distance_cache=None,
):
    """Build a cumulative route while enforcing pickup-before-dropoff."""
    remaining = [(index, dict(event)) for index, event in enumerate(events)]
    pickup_orders = {
        str(event.get("order_id"))
        for _, event in remaining
        if event.get("type") == "pickup"
    }
    completed_pickups = set()
    ordered = []
    current_station = None
    current_time = 0.0
    initial_station_keys = {
        key for key in (initial_station_keys or set()) if key is not None
    }

    event_keys = {}
    stop_locations = {}
    stop_order = []
    for original_index, event in remaining:
        key = route_station_key(
            event.get("station_id"),
            event.get("location"),
        )
        if key is None:
            key = ("event", original_index)
        event_keys[id(event)] = key
        location = event.get("location")
        if (
            key not in stop_locations
            and isinstance(location, (list, tuple))
            and len(location) >= 2
        ):
            stop_locations[key] = [float(location[0]), float(location[1])]
            stop_order.append(key)

    try:
        start_position = [float(start_position[0]), float(start_position[1])]
    except (TypeError, ValueError, IndexError):
        start_position = None

    if travel_time_lookup is None:
        distance_matrix = {}
        if (
            use_distance_matrix
            and start_position is not None
            and stop_order
            and len(stop_order) <= 20
        ):
            origins = [start_position] + [stop_locations[key] for key in stop_order]
            destinations = [stop_locations[key] for key in stop_order]
            try:
                distance_matrix = cached_route_matrix(origins, destinations, distance_cache)
            except Exception as exc:
                print(f"Route distance matrix failed, using local distance: {exc}")

        origin_indexes = {
            key: index + 1 for index, key in enumerate(stop_order)
        }
        destination_indexes = {
            key: index for index, key in enumerate(stop_order)
        }

        def fallback_minutes(origin, destination):
            if origin is None or destination is None:
                return float("inf")
            latitude_scale = math.cos(
                math.radians((origin[1] + destination[1]) / 2.0)
            )
            dx = (origin[0] - destination[0]) * 111.32 * latitude_scale
            dy = (origin[1] - destination[1]) * 110.54
            distance_km = math.hypot(dx, dy)
            return distance_km / 25.0 * 60.0

        def travel_time_lookup(origin_key, destination_key):
            if origin_key == destination_key:
                return 0.0
            origin_index = 0 if origin_key is None else origin_indexes.get(origin_key)
            destination_index = destination_indexes.get(destination_key)
            if origin_index is not None and destination_index is not None:
                matrix_item = distance_matrix.get((origin_index, destination_index))
                if matrix_item is not None:
                    return max(float(matrix_item.get("duration") or 0) / 60.0, 0.0)
            origin = (
                start_position
                if origin_key is None
                else stop_locations.get(origin_key)
            )
            return fallback_minutes(origin, stop_locations.get(destination_key))

    def is_blocked(event):
        order_id = str(event.get("order_id"))
        return bool(
            event.get("type") == "dropoff"
            and order_id in pickup_orders
            and order_id not in completed_pickups
        )

    def visit_station(selected_key):
        nonlocal current_station, current_time
        if not (
            current_station is None
            and selected_key in initial_station_keys
        ):
            travel_minutes = travel_time_lookup(current_station, selected_key)
            if math.isfinite(travel_minutes):
                current_time += max(float(travel_minutes), 0.0)
        initial_station_keys.discard(selected_key)
        current_station = selected_key

        while True:
            available_here = [
                pair
                for pair in remaining
                if event_keys[id(pair[1])] == selected_key
                and not is_blocked(pair[1])
            ]
            if not available_here:
                break
            selected = min(
                available_here,
                key=lambda pair: (
                    0 if pair[1].get("type") == "dropoff" else 1,
                    pair[0],
                ),
            )
            remaining.remove(selected)
            event = selected[1]
            if event.get("type") == "pickup":
                ready_time = max(float(event.get("ready_time") or 0), 0.0)
                current_time = max(current_time, ready_time)
                completed_pickups.add(str(event.get("order_id")))
            event["time"] = current_time
            ordered.append(event)

    while remaining:
        eligible = [pair for pair in remaining if not is_blocked(pair[1])]
        if not eligible:
            raise ValueError("Route events contain an invalid pickup/dropoff dependency")

        same_station = [
            pair
            for pair in eligible
            if current_station is not None
            and event_keys[id(pair[1])] == current_station
        ]
        current_stop = [
            pair
            for pair in eligible
            if current_station is None
            and event_keys[id(pair[1])] in initial_station_keys
        ]
        if same_station or current_stop:
            selected_key = event_keys[id((same_station or current_stop)[0][1])]
        else:
            candidate_keys = {}
            for original_index, event in eligible:
                key = event_keys[id(event)]
                candidate_keys.setdefault(key, original_index)
            selected_key = min(
                candidate_keys,
                key=lambda key: (
                    travel_time_lookup(current_station, key),
                    candidate_keys[key],
                ),
            )
        visit_station(selected_key)

    return ordered

class ValidatedMatches(dict):
    """Normal match mapping plus request-local, capacity-checked execution routes."""
    def __init__(self):
        super().__init__()
        self.vehicle_routes = {}


def cached_route_matrix(origins, destinations, cache=None):
    """Request-local coordinate-pair cache; remember failed cells as well."""
    if cache is None:
        return amap_distance_matrix(origins, destinations)
    result = {}
    for di, destination in enumerate(destinations):
        dest = tuple(destination)
        missing = list(dict.fromkeys(tuple(p) for p in origins
                                     if (tuple(p), dest) not in cache))
        if missing:
            try:
                rows = amap_distance_matrix([list(p) for p in missing], [destination])
            except Exception as exc:
                print(f"Route matrix failed, using local distance: {exc}")
                rows = {}
            for oi, origin in enumerate(missing):
                cache[(origin, dest)] = rows.get((oi, 0))
        for oi, origin in enumerate(origins):
            cell = cache[(tuple(origin), dest)]
            if cell is not None:
                result[(oi, di)] = cell
    return result


def passenger_size(row):
    value = row.get('passenger_count', 1)
    count = int(value or 1)
    if count < 1 or float(value or 1) != count:
        raise ValueError('Invalid passenger count')
    return count


def vehicle_order_manifest(vehicle):
    """Unique old orders; refuse incomplete/inconsistent occupancy snapshots."""
    manifest = {}
    for index, row in enumerate(vehicle.get('onboard', [])):
        if row.get('is_station_call'):
            if row.get('is_onboard', True):
                raise ValueError('Station call cannot be onboard before completion')
            continue
        raw_id = row.get('order_id', row.get('passenger_id'))
        key = str(raw_id) if raw_id is not None else f'__onboard_{index}'
        count = passenger_size(row)
        state = bool(row.get('is_onboard', True))
        old = manifest.setdefault(key, {'count': count, 'onboard': state})
        if old != {'count': count, 'onboard': state}:
            raise ValueError(f'Inconsistent old order {key}')
    reserved = vehicle.get('reserved_passenger_count')
    if reserved is not None and int(reserved) != sum(x['count'] for x in manifest.values()):
        raise ValueError('Reserved count does not match complete old-order tasks')
    return manifest


def build_vehicle_events(orders, vehicle, assignments):
    events = []
    manifest = vehicle_order_manifest(vehicle)
    for oid, pickup_time, dropoff_time in assignments:
        if str(oid) in manifest:
            raise ValueError(f'Order {oid} is already assigned to this vehicle')
        order = orders[oid]
        for kind, when, coord_key in [('pickup', pickup_time, 'o'), ('dropoff', dropoff_time, 'd')]:
            station = order.get(kind + '_station', {})
            location = station.get('coordinates', order[coord_key])
            location = location.tolist() if hasattr(location, 'tolist') else list(location)
            event = dict(type=kind, order_id=oid, time=when, location=location,
                         station_name=station.get('name', '未知站点'), station_id=station.get('id'),
                         passenger_count=passenger_size(order))
            if kind == 'pickup':
                event['ready_time'] = pickup_time
            events.append(event)
    seen = {}
    for index, row in enumerate(vehicle.get('onboard', [])):
        oid = row.get('order_id', row.get('passenger_id'))
        if oid is None:
            oid = f'__onboard_{index}'
        kind = 'station_call' if row.get('is_station_call') else (
            'dropoff' if row.get('is_onboard', True) else ('pickup' if row.get('is_pickup', False) else 'dropoff'))
        location = row['d'].tolist() if hasattr(row['d'], 'tolist') else list(row['d'])
        station_id = row.get('dropoff_station_id')
        key = (str(oid), kind)
        station_key = route_station_key(station_id, location)
        if key in seen:
            if seen[key] != station_key:
                raise ValueError(f'Conflicting task for order {oid}')
            continue
        seen[key] = station_key
        events.append(dict(type=kind, order_id=oid,
                           time=vehicle.get('eta_base', 0) + row.get('old_eta', 15),
                           ready_time=row.get('ready_time', 0), location=location,
                           station_name=f'订单{oid}的站点', station_id=station_id,
                           passenger_count=None if kind == 'station_call' else passenger_size(row)))
    return events


def check_route_capacity(vehicle, steps, new_orders):
    """Check every pickup/dropoff, including pending old orders and duplicates."""
    manifest = vehicle_order_manifest(vehicle)
    counts = {key: row['count'] for key, row in manifest.items()}
    onboard = {key for key, row in manifest.items() if row['onboard']}
    expected = {(key, 'dropoff') for key in counts}
    expected.update((key, 'pickup') for key, row in manifest.items() if not row['onboard'])
    station_calls = {str(row.get('order_id', row.get('passenger_id')))
                     for row in vehicle.get('onboard', []) if row.get('is_station_call')}
    if station_calls & set(counts):
        raise ValueError('Station call has conflicting passenger tasks')
    expected.update((key, 'station_call') for key in station_calls)
    for order in new_orders:
        key = str(order['id'])
        if key in counts or key in station_calls:
            raise ValueError(f'Duplicate order {key}')
        counts[key] = passenger_size(order)
        expected.update([(key, 'pickup'), (key, 'dropoff')])
    capacity = int(vehicle.get('capacity', C))
    load = sum(counts[key] for key in onboard)
    if not 0 <= load <= capacity:
        raise ValueError(f'Initial occupancy {load} exceeds capacity {capacity}')
    seen = set()
    peak = load
    for step in steps:
        key, kind = str(step['order_id']), step['type']
        action = (key, kind)
        if action not in expected or action in seen:
            raise ValueError(f'Unexpected or repeated route task {action}')
        seen.add(action)
        if kind == 'station_call':
            continue  # 必须访问的站杆任务不代表乘客已上车；人数补全后再检验乘车容量。
        if kind == 'pickup':
            if key in onboard:
                raise ValueError(f'Duplicate pickup {key}')
            onboard.add(key)
            load += counts[key]
        else:
            if key not in onboard:
                raise ValueError(f'Dropoff before pickup {key}')
            onboard.remove(key)
            load -= counts[key]
        if not 0 <= load <= capacity:
            raise ValueError(f'Route occupancy {load} exceeds capacity {capacity} at {action}')
        peak = max(peak, load)
    if seen != expected or onboard:
        raise ValueError('Route omits unfinished passenger tasks')
    return peak


def generate_vehicle_routes(O, V_prime, matches, vehicle_assignments,
                            use_distance_matrix=True, distance_cache=None):
    """Return the exact validated route when available; never reorder it on output."""
    result = {}
    vehicles, orders = {v['id']: v for v in V_prime}, {o['id']: o for o in O}
    cached = getattr(matches, 'vehicle_routes', {})
    for vid, assignments in vehicle_assignments.items():
        if not assignments:
            continue
        vehicle = vehicles[vid]
        new_orders = [orders[oid] for oid, _, _ in assignments]
        if vid in cached:
            route = deepcopy(cached[vid])
        else:
            events = build_vehicle_events(orders, vehicle, assignments)
            current = {route_station_key(s.get('station_id'), s.get('location'))
                       for s in vehicle.get('current_stations', [])}
            steps = order_route_events(events, vehicle.get('pos'), current,
                                       use_distance_matrix=use_distance_matrix,
                                       distance_cache=distance_cache)
            pos = vehicle['pos']
            route = {'start_pos': pos.tolist() if hasattr(pos, 'tolist') else list(pos), 'steps': steps}
        check_route_capacity(vehicle, route['steps'], new_orders)
        result[vid] = route
    return result


def get_order_pickup_estimate(vehicle_routes, order_id, station_id=None):
    """Return only the requested order's pickup step from generated routes."""
    order_key = str(order_id)
    station_key = str(station_id) if station_id is not None else None

    for vehicle_id, route in (vehicle_routes or {}).items():
        for step in route.get('steps', []):
            if step.get('type') != 'pickup':
                continue
            if str(step.get('order_id')) != order_key:
                continue
            if (
                station_key is not None
                and str(step.get('station_id')) != station_key
            ):
                continue

            return step, {
                vehicle_id: {
                    'start_pos': route.get('start_pos'),
                    'steps': [step],
                }
            }

    return None, {}


def optimize_batch(O, V_prime, feasible_pairs, direction_scores=None, eta_cache=None):
    """批量动态VRP优化"""
    if not V_prime:
        print("无可用车辆匹配")
        return "无匹配车", {}

    n_orders = len(O)
    n_vehicles = len(V_prime)
    orders_by_id = {order['id']: order for order in O}
    if len(orders_by_id) != n_orders:
        raise ValueError('Batch contains duplicate order IDs')

    # 使用较小的M值避免Linux CBC求解器数值不稳定
    M_big = 100.0

    prob = pulp.LpProblem("NetBus_Batch_Optimization", pulp.LpMinimize)

    x_iv = {}
    for i in O:
        for v in V_prime:
            if feasible_pairs.get((i['id'], v['id']), False):
                x_iv[(i['id'], v['id'])] = pulp.LpVariable(f"x_{i['id']}_{v['id']}", cat='Binary')

    u_o = {i['id']: pulp.LpVariable(f"u_o_{i['id']}", lowBound=0) for i in O}
    u_d = {i['id']: pulp.LpVariable(f"u_d_{i['id']}", lowBound=0) for i in O}

    eta_dict = {}
    direct_dict = {}
    detour_dict = {}
    dist_to_vehicle = {}

    print("\n" + "=" * 60)
    print("📊 预计算成本参数（使用高德API）:")
    print("=" * 60)
    
    # 根据配置决定是否计算绕路影响
    detour_impact_matrix = {}
    if ENABLE_DETOUR_CHECK:
        print("✅ 绕路检查已启用 - 使用高德API计算真实绕路影响")
        detour_impact_matrix = calculate_detour_impact_matrix(O, V_prime)
    else:
        print("⚡ 绕路检查已禁用 - 快速模式(使用固定绕路惩罚)")

    for i in O:
        direct_dict[i['id']] = i['direct']
        print(f"\n订单 {i['id']}:")
        for v in V_prime:
            # 复用screen_V_prime已计算的eta，避免重复调用高德API
            if eta_cache and (i['id'], v['id']) in eta_cache:
                eta = eta_cache[(i['id'], v['id'])]
            else:
                eta = eta_to_o(v['pos'], i['o'])
            eta_dict[(i['id'], v['id'])] = eta

            # ✅ 使用高德API计算真实行驶距离(从车辆到用户目的地)
            vehicle_pos = v['pos'].tolist() if hasattr(v['pos'], 'tolist') else v['pos']
            dest_pos = i['d'].tolist() if hasattr(i['d'], 'tolist') else i['d']
            real_distance = calc_tau(vehicle_pos, dest_pos)
            dist_to_vehicle[(i['id'], v['id'])] = real_distance

            # 使用真实的绕路时间(从高德API计算) 或 固定惩罚(快速模式)
            if v['onboard']:
                if ENABLE_DETOUR_CHECK:
                    # 精确模式: 使用高德API计算真实绕路
                    detour_info = detour_impact_matrix.get((i['id'], v['id']), {})
                    
                    # 如果绕路不可接受,直接标记为不可行
                    if not detour_info.get('is_acceptable', True):
                        feasible_pairs[(i['id'], v['id'])] = False
                        pair_key = (i['id'], v['id'])
                        if pair_key in x_iv:
                            prob += x_iv[pair_key] == 0, (
                                f"RejectDetour_{i['id']}_{v['id']}"
                            )
                        print(f"  车辆{v['id']}: ⊗ 不可行 (绕路过多, 最大绕路={detour_info.get('max_detour_time', 0):.2f}min > 阈值)")
                        detour_dict[(i['id'], v['id'])] = 0
                    else:
                        detour_increment = detour_info.get('max_detour_time', 1.5)
                        detour_dict[(i['id'], v['id'])] = detour_increment
                else:
                    # 快速模式: 使用固定惩罚,根据已上车人数
                    n_onboard = len(v['onboard'])
                    detour_dict[(i['id'], v['id'])] = n_onboard * 0.5  # 每位乘客0.5分钟惩罚
            else:
                detour_dict[(i['id'], v['id'])] = 0

            if not feasible_pairs.get((i['id'], v['id']), False):
                if eta < i['u_to'] - VEHICLE_WAIT_TOLERANCE:
                    print(
                        f"  Vehicle {v['id']}: infeasible "
                        f"(waits {i['u_to']-eta:.2f}min, max "
                        f"{VEHICLE_WAIT_TOLERANCE:.0f}min)"
                    )
                else:
                    print(f"  Vehicle {v['id']}: rejected by another constraint")
            else:
                print(f"  车辆{v['id']}: eta={eta:.2f}min, u_to={i['u_to']:.2f}min ✓")

    waiting_cost = pulp.lpSum([
        (eta_dict[(i['id'], v['id'])] - i['r']) * x_iv[(i['id'], v['id'])]
        for i in O for v in V_prime
        if (i['id'], v['id']) in x_iv
    ])

    # 延迟成本：只对被分配的订单生效，用辅助变量 delay_i 表示
    delay_vars = {}
    for i in O:
        delay_vars[i['id']] = pulp.LpVariable(f"delay_{i['id']}", lowBound=0)
        # delay_i >= u_d[i] - r_i - direct_i - M*(1 - sum(x_iv))  当被分配时激活
        assigned_sum = pulp.lpSum([x_iv[(i['id'], v['id'])] for v in V_prime if (i['id'], v['id']) in x_iv])
        prob += delay_vars[i['id']] >= u_d[i['id']] - i['r'] - direct_dict[i['id']] - M_big * (1 - assigned_sum), \
            f"DelayActivate_{i['id']}"
    delay_cost = lambda_p * pulp.lpSum([delay_vars[i['id']] for i in O])

    onboard_penalty = 0
    for v in V_prime:
        if v['onboard']:
            n_onboard = len(v['onboard'])
            onboard_penalty += mu * n_onboard * pulp.lpSum([
                detour_dict.get((i['id'], v['id']), 0) * x_iv[(i['id'], v['id'])]
                for i in O
                if (i['id'], v['id']) in x_iv
            ])

    # 负载均衡惩罚：活跃订单越多的车辆，接新单的成本越高
    # 使用指数级惩罚：空车=0, 1单=3, 2单=7, 3单=15...
    # 确保有订单的车比空车贵得多，优先分配给空车
    load_balance_penalty = 0
    for v in V_prime:
        active_count = v.get('active_order_count', len(v.get('onboard', [])))
        # 指数惩罚: 2^(active_count+1) - 2，空车=0，有1单=2，有2单=6，有3单=14
        load_factor = (2 ** (active_count + 1) - 2) if active_count > 0 else 0
        load_balance_penalty += LOAD_BALANCE_WEIGHT * load_factor * pulp.lpSum([
            x_iv[(i['id'], v['id'])]
            for i in O
            if (i['id'], v['id']) in x_iv
        ])
    if LOAD_BALANCE_WEIGHT > 0:
        for v in V_prime:
            ac = v.get('active_order_count', len(v.get('onboard', [])))
            lf = (2 ** (ac + 1) - 2) if ac > 0 else 0
            print(f"  车辆{v['id']}: 活跃订单={ac}, 负载惩罚={LOAD_BALANCE_WEIGHT * lf:.1f}min")
        print(f"✅ 负载均衡已启用 (权重={LOAD_BALANCE_WEIGHT}, 指数惩罚, 基于活跃订单数)")

    distance_penalty = 0
    s_early = {}
    for v in V_prime:
        for idx_i, i in enumerate(O):
            for idx_m, m in enumerate(O):
                if idx_i < idx_m:
                    if (i['id'], v['id']) not in x_iv or (m['id'], v['id']) not in x_iv:
                        continue
                    dist_i = dist_to_vehicle[(i['id'], v['id'])]
                    dist_m = dist_to_vehicle[(m['id'], v['id'])]
                    if dist_i < dist_m:
                        key = (i['id'], m['id'], v['id'])
                        s_early[key] = pulp.LpVariable(f"s_early_{i['id']}_{m['id']}_{v['id']}", lowBound=0)
                        prob += s_early[key] >= (u_d[i['id']] - u_d[m['id']]) - M_big * (
                                    2 - x_iv[(i['id'], v['id'])] - x_iv[(m['id'], v['id'])])
                        distance_penalty += DISTANCE_PENALTY_WEIGHT * s_early[key]

    # 方向惩罚：方向得分越低(不顺路)，惩罚越高；有合适替代车时尽量少派。
    # 不设方向硬阈值，保留低分车辆作为备选，并与接人时间等成本共同权衡。
    # penalty = DIRECTION_PENALTY_WEIGHT * (1 - direction_score) * x_iv
    # 得分1.0(完美顺路)→惩罚0, 得分0.0(完全反向)→惩罚=DIRECTION_PENALTY_WEIGHT
    direction_penalty = 0
    if direction_scores is not None and DIRECTION_PENALTY_WEIGHT > 0:
        for i in O:
            for v in V_prime:
                if (i['id'], v['id']) in x_iv:
                    score = direction_scores.get((i['id'], v['id']), 1.0)
                    penalty_value = (1.0 - score) * DIRECTION_PENALTY_WEIGHT
                    direction_penalty += penalty_value * x_iv[(i['id'], v['id'])]
        print(f"✅ 方向惩罚已启用 (权重={DIRECTION_PENALTY_WEIGHT}min)")
        for v in V_prime:
            for i in O:
                if (i['id'], v['id']) in x_iv:
                    score = direction_scores.get((i['id'], v['id']), 1.0)
                    if score < 1.0:
                        print(f"  车辆{v['id']}-订单{i['id']}: 方向得分={score:.2f}, 惩罚={(1.0-score)*DIRECTION_PENALTY_WEIGHT:.1f}min")

    # 未分配惩罚：允许订单不分配，但施加高惩罚
    UNASSIGN_PENALTY = 500.0
    unassign_penalty = UNASSIGN_PENALTY * pulp.lpSum([
        1 - pulp.lpSum([x_iv[(i['id'], v['id'])] for v in V_prime if (i['id'], v['id']) in x_iv])
        for i in O
    ])

    prob += (waiting_cost + delay_cost + onboard_penalty +
             distance_penalty + load_balance_penalty + direction_penalty + unassign_penalty), "Total_Cost"

    for i in O:
        feasible_vehicles = [v for v in V_prime if (i['id'], v['id']) in x_iv]
        if feasible_vehicles:
            prob += pulp.lpSum([x_iv[(i['id'], v['id'])] for v in feasible_vehicles]) <= 1, \
                f"Assign_{i['id']}"
        else:
            print(f"⚠️  警告: 订单{i['id']}没有可行车辆!")

    for i in O:
        for v in V_prime:
            if (i['id'], v['id']) in x_iv and passenger_size(i) > int(v.get('capacity', C)):
                prob += x_iv[(i['id'], v['id'])] == 0

    for i in O:
        for v in V_prime:
            if (i['id'], v['id']) not in x_iv:
                continue

            eta = eta_dict[(i['id'], v['id'])]

            # 上车时间 = max(eta, u_to)：车到了等人，人到了等车
            # 当车早到(eta < u_to)时，上车时间 = u_to（车等人）
            # 当车晚到(eta >= u_to)时，上车时间 = eta（人等车）
            effective_pickup = max(eta, i['u_to'])

            prob += u_o[i['id']] >= effective_pickup - M_big * (1 - x_iv[(i['id'], v['id'])]), \
                f"PickupTime_{i['id']}_{v['id']}_lower"
            prob += u_o[i['id']] <= effective_pickup + M_big * (1 - x_iv[(i['id'], v['id'])]), \
                f"PickupTime_{i['id']}_{v['id']}_upper"


    for i in O:
        for v in V_prime:
            if (i['id'], v['id']) not in x_iv:
                continue
            ride_time = direct_dict[i['id']] + detour_dict[(i['id'], v['id'])]
            prob += u_d[i['id']] >= u_o[i['id']] + ride_time - M_big * (1 - x_iv[(i['id'], v['id'])]), \
                f"RideTime_{i['id']}_{v['id']}"

    # 站点访问顺序约束：同车多订单时，接送顺序必须符合物理路线
    # y_im_v = 1 表示在车辆v上，订单i先于订单m被接
    # 当两个订单都分配给同一辆车时，必须选择一个先后顺序
    y_order = {}
    for v in V_prime:
        for idx_i, i in enumerate(O):
            for idx_m, m in enumerate(O):
                if idx_i >= idx_m:
                    continue
                if (i['id'], v['id']) not in x_iv or (m['id'], v['id']) not in x_iv:
                    continue
                
                key = (i['id'], m['id'], v['id'])
                y_order[key] = pulp.LpVariable(f"y_{i['id']}_{m['id']}_{v['id']}", cat='Binary')
                
                # 计算两个上车站之间的行驶时间（已在eta_dict中有车辆到各站的时间）
                # 近似：站点间行驶时间 ≈ |eta_i - eta_m|（两站到车辆的ETA差值的绝对值）
                eta_i = eta_dict[(i['id'], v['id'])]
                eta_m = eta_dict[(m['id'], v['id'])]
                
                # 两个订单都在同一辆车上时（x_i + x_m = 2），顺序约束生效
                both_assigned = x_iv[(i['id'], v['id'])] + x_iv[(m['id'], v['id'])]
                
                # 如果y=1（i先于m）: u_o[m] >= u_o[i] + 行驶间隔
                # 行驶间隔用 |eta_m - eta_i| 近似（车辆从i的上车站到m的上车站的时间）
                travel_between = abs(eta_m - eta_i)
                
                # y=1: i先接 → m的上车时间 >= i的上车时间 + 站间行驶时间
                prob += u_o[m['id']] >= u_o[i['id']] + travel_between - M_big * (3 - both_assigned - y_order[key]), \
                    f"SeqPickup_{i['id']}_{m['id']}_{v['id']}_iFist"
                
                # y=0: m先接 → i的上车时间 >= m的上车时间 + 站间行驶时间
                prob += u_o[i['id']] >= u_o[m['id']] + travel_between - M_big * (2 - both_assigned + y_order[key]), \
                    f"SeqPickup_{i['id']}_{m['id']}_{v['id']}_mFirst"

    print("\n" + "=" * 60)
    print("🔧 开始求解网约公交批量调度优化问题...")
    print(f"订单数: {n_orders}, 候选车辆数: {n_vehicles}")
    print("=" * 60)

    # A no-good cut excludes only an exact invalid vehicle/order combination.
    # Greedy routing is not monotone: adding another order can change the route,
    # so excluding all supersets would incorrectly remove potentially valid plans.
    deadline = time.monotonic() + 30.0
    distance_cache, route_cache = {}, {}
    validated_routes = {}
    status = 'Not Solved'
    for iteration in range(100):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        prob.solve(pulp.PULP_CBC_CMD(msg=0, timeLimit=remaining))
        if prob.sol_status not in (pulp.LpSolutionOptimal, pulp.LpSolutionIntegerFeasible):
            status = pulp.LpStatus[prob.status]
            break
        selected = {v['id']: [] for v in V_prime}
        for (oid, vid), variable in x_iv.items():
            if variable.value() is not None and variable.value() > 0.5:
                selected[vid].append((oid, max(eta_dict[(oid, vid)], orders_by_id[oid]['u_to']),
                                      float(pulp.value(u_d[oid]) or 0)))
        invalid = []
        validated_routes = {}
        for vehicle in V_prime:
            vid = vehicle['id']
            assignments = selected[vid]
            if not assignments:
                continue
            key = (vid, frozenset(oid for oid, _, _ in assignments))
            if key not in route_cache:
                try:
                    route_cache[key] = (generate_vehicle_routes(
                        O, [vehicle], {}, {vid: assignments},
                        distance_cache=distance_cache)[vid], None)
                except (ValueError, KeyError, TypeError, IndexError) as exc:
                    route_cache[key] = (None, str(exc))
            route, error = route_cache[key]
            if error is not None:
                invalid.append((vid, key[1]))
                print(f'车辆 {vid} 联合路线容量检查未通过: {error}')
            else:
                validated_routes[vid] = route
        if not invalid:
            status = ('Optimal' if prob.sol_status == pulp.LpSolutionOptimal else 'Feasible')
            break
        for vid, assigned_ids in invalid:
            prob += (pulp.lpSum(var if oid in assigned_ids else -var
                                for (oid, vehicle_id), var in x_iv.items() if vehicle_id == vid)
                     <= len(assigned_ids) - 1), f'RouteCapacity_{iteration}_{vid}'
    else:
        status = 'Not Solved'
    if status not in ('Optimal', 'Feasible'):
        print(f'联合路线未在计算预算内找到可执行分配: {status}')
        return status, {}
    print(f"\n✅ 求解状态: {status}")

    if status == 'Optimal' or status == 'Feasible':
        total_cost = pulp.value(prob.objective)
        print(f"💰 总成本: {total_cost:.2f} 分钟")

        vehicle_assignments = {v['id']: [] for v in V_prime}
        matches = ValidatedMatches()
        matches.vehicle_routes = deepcopy(validated_routes)

        for i in O:

            for v in V_prime:
                if (i['id'], v['id']) in x_iv and pulp.value(x_iv[(i['id'], v['id'])]) > 0.5:
                    pickup_time = pulp.value(u_o[i['id']])
                    dropoff_time = pulp.value(u_d[i['id']])
                    waiting = eta_dict[(i['id'], v['id'])] - i['r']
                    delay = dropoff_time - i['r'] - direct_dict[i['id']]

                    match_info = {
                        'vehicle': v['id'],
                        'pickup_time': pickup_time,
                        'dropoff_time': dropoff_time,
                        'waiting': waiting,
                        'delay': delay,
                        'eta': eta_dict[(i['id'], v['id'])],
                        'u_to': i['u_to']
                    }
                    matches[i['id']] = match_info
                    vehicle_assignments[v['id']].append((i['id'], pickup_time, dropoff_time))

        vehicle_routes = generate_vehicle_routes(
            O,
            V_prime,
            matches,
            vehicle_assignments,
            use_distance_matrix=False,
        )

        print("\n" + "=" * 60)
        print("🚗 车辆调度方案与行驶路线:")
        print("=" * 60)
        for v_id, assignments in vehicle_assignments.items():
            if assignments:
                assignments.sort(key=lambda x: x[1])
                print(f"\n🚌 车辆 {v_id} (共{len(assignments)}个订单):")

                for order_id, pickup_t, dropoff_t in assignments:
                    match = matches[order_id]
                    print(f"  📋 订单 {order_id}:")
                    print(f"     • 等待时间: {match['waiting']:.2f}分钟")
                    print(f"     • 上车时间: t={pickup_t:.2f}分钟")
                    print(f"     • 下车时间: t={dropoff_t:.2f}分钟")
                    print(f"     • 延迟: {match['delay']:.2f}分钟")
                    print(
                        f"     • eta={match['eta']:.2f}, u_to={match['u_to']:.2f} (人等车: {'✓' if (match['eta'] >= match['u_to'] - VEHICLE_WAIT_TOLERANCE) else '✗'})")

                if v_id in vehicle_routes:
                    route = vehicle_routes[v_id]
                    print(f"\n  🗺️  行驶路线 (按时间顺序):")
                    print(f"     起点: 车辆当前位置 [{route['start_pos'][0]:.4f}, {route['start_pos'][1]:.4f}]")
                    for i, step in enumerate(route['steps'], 1):
                        icon = "🟢" if step['type'] == 'pickup' else "🔴"
                        action = "接" if step['type'] == 'pickup' else "送"
                        print(f"     {i}. {icon} t={step['time']:.2f}min - {action}乘客{step['order_id']} "
                              f"@ [{step['location'][0]:.4f}, {step['location'][1]:.4f}]")

        unmatched = [i['id'] for i in O if i['id'] not in matches]
        if unmatched:
            print(f"\n⚠️  未匹配订单: {unmatched}")

        print("\n" + "=" * 60)
        print(f"📊 匹配成功率: {len(matches)}/{len(O)} = {len(matches) / len(O) * 100:.1f}%")
        print("=" * 60)

        return status, matches
    else:
        print("\n❌ 未找到可行解")
        print("可能原因：")
        print("  1. 车辆容量不足")
        print("  2. 时间窗约束过严 (零等待规定)")
        print("  3. 距离优先顺序冲突")
        print("\n建议：")
        print("  • 增加 u_to 的范围 (让用户更晚到达)")
        print("  • 增加车辆数量")
        print("  • 放宽零等待容忍度")
        return status, {}
