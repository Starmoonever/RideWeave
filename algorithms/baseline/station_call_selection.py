"""巡游站杆两阶段调度：按旧乘客延误与站杆等待加权选车，确认后按真实任务重排。"""
import math
import logging
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import config

from amap_client import amap_driving_route
from config import STATION_CALL_STOP_MINUTES
from db_client import get_near_buses, get_station_call_vehicle_state, is_pending_station_call
from express_dispatch import parse_position
from optimizer import order_route_events, route_station_key
from station_call_dispatch import (
    StationCallUnavailable, RouteTimeUnavailable, build_existing_stops, dispatch_station_call_order,
)

logger = logging.getLogger(__name__)


def make_metrics_reader():
    """本次请求缓存高德路段时间和道路距离；失败时不使用直线估计冒充道路结果。"""
    cache = {}

    def read(origin, destination):
        key = (tuple(origin), tuple(destination))
        if key[0] == key[1]:
            return {'minutes': 0.0, 'meters': 0.0}
        if key not in cache:
            cache[key] = None
            try:
                route = amap_driving_route(origin=list(origin), destination=list(destination), strategy=0)
                path = route['paths'][0]
                minutes, meters = float(path['duration']) / 60, float(path['distance'])
                if all(math.isfinite(value) and value >= 0 for value in (minutes, meters)):
                    cache[key] = dict(minutes=minutes, meters=meters)
            except (TypeError, ValueError, KeyError, IndexError, OSError):
                pass
        if cache[key] is None:
            raise RouteTimeUnavailable('高德道路时间或距离不可用')
        return cache[key]
    return read


def active_orders(state):
    return {str(row['id']): row for row in state['orders']
            if row['status'] == 0 and int(row['order_status']) in (0, 1, 2, 3)}


def task_events(stops, orders):
    """拆为现有贪心排序器使用的动作，同时保留每个动作对应的原任务记录。"""
    events = []
    for stop in stops:
        used = set()
        for kind, keys in (('dropoff', stop['dropoff']), ('pickup', stop['pickup'])):
            for oid in sorted(keys):
                sources = [row['id'] for row in stop['rows']
                           if oid in {part.strip() for part in str(row.get('relate_order') or '').split(',')}]
                used.update(sources)
                action = 'station_call' if is_pending_station_call(orders[oid]) else kind
                events.append(dict(type=action, order_id=oid, station_id=stop['station_id'],
                                   location=stop['point'], source_ids=sources))
        # 不关联活跃订单的现有访问仍然保留，不能为了重排把它默默丢弃。
        for row in stop['rows']:
            if row['id'] not in used:
                events.append(dict(type='visit', order_id=None, station_id=stop['station_id'],
                                   location=stop['point'], source_ids=[row['id']],
                                   original_relate_order=row.get('relate_order')))
    return events


def greedy_visits(events, origin, stops, travel_time):
    """复用现有最近可行站点排序；当前站先服务，未上车订单须先上后下。"""
    coordinates = {}
    for event in events:
        key = route_station_key(event['station_id'])
        if key in coordinates and coordinates[key] != event['location']:
            raise ValueError('同一站点的坐标不一致')
        coordinates[key] = event['location']
    current_keys = {route_station_key(stop['station_id']) for stop in stops if stop['current']}

    def lookup(from_key, to_key):
        minutes = float(travel_time(origin if from_key is None else coordinates[from_key], coordinates[to_key]))
        if not math.isfinite(minutes) or minutes < 0:
            raise RouteTimeUnavailable('路线行驶时间无效')
        return minutes

    ordered = order_route_events(events, origin, current_keys, travel_time_lookup=lookup)
    visits = []
    for event in ordered:
        if not visits or visits[-1]['station_id'] != event['station_id']:
            visits.append(dict(station_id=event['station_id'], point=event['location'], events=[]))
        visits[-1]['events'].append(event)
    now = 0.0
    for index, visit in enumerate(visits):
        if not (index == 0 and route_station_key(visit['station_id']) in current_keys):
            now += lookup(None if index == 0 else route_station_key(visits[index - 1]['station_id']),
                          route_station_key(visit['station_id']))
        visit['arrival'] = now
        now += STATION_CALL_STOP_MINUTES
    return visits


def validate_capacity(visits, orders, capacity, call_id=None):
    """沿重排后路线逐动作验容量；未知站杆任务不虚构上车人数。"""
    known = {key: row for key, row in orders.items() if not is_pending_station_call(row)}
    counts = {key: int(row['passengers_number'] if row['passengers_number'] is not None else 1)
              for key, row in known.items()}
    if any(count < 1 for count in counts.values()):
        raise ValueError('旧订单人数无效')
    onboard = {key for key, row in known.items() if int(row['order_status']) == 3}
    load = sum(counts[key] for key in onboard)
    if not 0 <= load <= capacity:
        raise ValueError('车辆当前已超载')
    expected = {(key, 'dropoff') for key in known}
    expected.update((key, 'pickup') for key in known if key not in onboard)
    expected.update((key, 'station_call') for key in orders if key not in known)
    if call_id is not None:
        expected.add((str(call_id), 'station_call'))
    seen, available = set(), None
    for visit in visits:
        for event in visit['events']:
            key, kind = str(event['order_id']), event['type']
            if kind == 'visit':
                continue
            if (key, kind) not in expected or (key, kind) in seen:
                raise ValueError('任务重复或上下车动作不完整')
            seen.add((key, kind))
            if kind == 'dropoff':
                if key not in onboard:
                    raise ValueError('订单出现先下后上')
                onboard.remove(key)
                load -= counts[key]
            elif kind == 'pickup':
                if key in onboard:
                    raise ValueError('重复上车')
                onboard.add(key)
                load += counts[key]
            if not 0 <= load <= capacity:
                raise ValueError('贪心重排后的路线出现超载')
        if call_id is not None and any(event['type'] == 'station_call' and
                                       str(event['order_id']) == str(call_id) for event in visit['events']):
            available = capacity - load
    if seen != expected or onboard:
        raise ValueError('重排遗漏已接订单任务')
    if call_id is not None and (available is None or available < 1):
        raise ValueError('公交到站杆服务时没有空位')
    return available


def format_schedule(visits, state, car_id, original_rows=None):
    """将重排后的动作分配回原任务 ID；同一记录拆成两次访问时，第二次需新建。"""
    sources = {row['id']: row for row in (original_rows if original_rows is not None else state['schedule'])}
    first_sort = min((int(row['sort']) for row in state['schedule']), default=state.get('next_sort', 1))
    emitted, rows = set(), []
    for visit in visits:
        source_ids = list(dict.fromkeys(source for event in visit['events'] for source in event.get('source_ids', [])))
        available_ids = [source for source in source_ids if source not in emitted]
        destinations = available_ids or [None]
        related = {source: [] for source in destinations}
        for event in visit['events']:
            target = next((source for source in event.get('source_ids', []) if source in related), destinations[0])
            values = (str(event.get('original_relate_order') or '').split(',') if event['type'] == 'visit'
                      else [str(event['order_id'])])
            related[target].extend(value.strip() for value in values if value.strip())
        for source in destinations:
            old = sources.get(source, {})
            rows.append(dict(id=source, car_id=car_id, carry_id=state['carry_id'], station_id=visit['station_id'],
                             relate_order=','.join(dict.fromkeys(related[source])) or None,
                             sort=first_sort + len(rows), station_status=old.get('station_status', 0),
                             is_next=0, status=0, leave_time=None,
                             estimated_arrival_duration=visit['arrival']))
            if source is not None:
                emitted.add(source)
    if set(sources) != emitted:
        raise ValueError('重排遗漏原任务记录')
    next_row = next((row for row in rows if row['station_status'] == 0), None)
    if next_row:
        next_row['is_next'] = 1
    return rows


def evaluate_reordered_station_call(vehicle, state, station, call_id, estimated_service_minutes, metrics):
    roster = vehicle.get('roster') or {}
    if not roster.get('available') or roster.get('locked') or roster.get('rosterType') != 1:
        raise ValueError('车辆不具备巡游接单资格或已进入运力锁定时间')
    if vehicle.get('dispatch_fence_id') != station['fence_id']:
        raise ValueError('车辆与站杆不在同一运营区')
    stops, _, capacity = build_existing_stops(vehicle, state)
    orders = active_orders(state)
    if str(call_id) in orders:
        raise ValueError('站杆订单已经存在于车辆任务中')
    origin, target = parse_position(vehicle['location']), parse_position(station['location'])
    travel = lambda start, end: metrics(start, end)['minutes']
    before, elapsed, previous = {}, 0.0, origin
    for index, stop in enumerate(stops):
        if not (index == 0 and stop['current']):
            elapsed += travel(previous, stop['point'])
        for oid in stop['dropoff']:
            before[oid] = elapsed
        elapsed += STATION_CALL_STOP_MINUTES
        previous = stop['point']
    events = task_events(stops, orders)
    events.append(dict(type='station_call', order_id=str(call_id), station_id=station['id'],
                       location=target, source_ids=[]))
    visits = greedy_visits(events, origin, stops, travel)
    seats = validate_capacity(visits, orders, capacity, call_id)
    call_visit = next(index for index, visit in enumerate(visits) if any(
        event['type'] == 'station_call' and str(event['order_id']) == str(call_id) for event in visit['events']))
    delays = []
    for index, visit in enumerate(visits):
        for event in visit['events']:
            if event['type'] != 'dropoff':
                continue
            oid = str(event['order_id'])
            # 本站旧乘客先下车；只有站杆访问之后的任务承担未知送达服务用时。
            score_eta = visit['arrival'] + (estimated_service_minutes if index > call_visit else 0.0)
            delays.append(dict(id=orders[oid]['id'], original_dropoff_minutes=before[oid],
                               reordered_dropoff_minutes=visit['arrival'],
                               scoring_dropoff_minutes=score_eta,
                               added_delay_minutes=max(score_eta - before[oid], 0.0)))
    pickup_eta = visits[call_visit]['arrival']
    return dict(car_id=int(vehicle['id']), carry_id=state['carry_id'],
                estimated_arrival_duration=pickup_eta,
                estimated_order_completion_duration=pickup_eta + estimated_service_minutes,
                estimated_service_minutes=estimated_service_minutes,
                max_existing_passenger_delay_minutes=max((row['added_delay_minutes'] for row in delays), default=0.0),
                direct_distance_m=metrics(origin, target)['meters'],
                available_seats_at_arrival=seats, existing_passenger_delays=delays,
                unscored_station_call_order_ids=[row['id'] for row in orders.values() if is_pending_station_call(row)],
                schedule_line_list=format_schedule(visits, state, int(vehicle['id'])))


def request_wait_minutes(order, now):
    """使用 bus_order.order_time 下单时间；缺失或无效时不伪称已知总等待时间。"""
    created = order.get('order_time')
    try:
        if isinstance(created, str):
            created = datetime.fromisoformat(created)
        if not isinstance(created, datetime):
            return None
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone(timedelta(hours=8)))
        # 服务器时钟或源数据在未来时，不用负等待抵扣行驶时间。
        return max((now - created).total_seconds() / 60.0, 0.0)
    except (TypeError, ValueError, OverflowError):
        return None


def choose_weighted_vehicle(plans, elapsed_wait_minutes=None):
    """所有车辆使用同一下单等待基准；成本相同优先早到，再按车辆 ID 确定结果。"""
    weights = (config.STATION_CALL_DELAY_WEIGHT, config.STATION_CALL_WAIT_WEIGHT)
    if (any(isinstance(value, bool) or not isinstance(value, (int, float)) or
            not math.isfinite(value) or value < 0 for value in weights) or
            not math.isclose(sum(weights), 1.0, abs_tol=1e-9)):
        raise StationCallUnavailable('站杆选车权重必须是非负有限数且总和为 1')
    for row in plans:
        remaining = row['estimated_arrival_duration']
        waiting = remaining + (elapsed_wait_minutes if elapsed_wait_minutes is not None else 0.0)
        row.update(elapsed_wait_minutes=elapsed_wait_minutes,
                   estimated_total_wait_minutes=waiting if elapsed_wait_minutes is not None else None,
                   scoring_wait_minutes=waiting,
                   waiting_time_basis='order_time' if elapsed_wait_minutes is not None else 'remaining_only',
                   delay_weight=weights[0], wait_weight=weights[1],
                   weighted_cost=weights[0] * row['max_existing_passenger_delay_minutes'] + weights[1] * waiting)
    if not plans:
        return None
    return min(plans, key=lambda row: (round(row['weighted_cost'], 9),
                                      row['estimated_arrival_duration'], row['car_id']))


def select_station_call_vehicle(order_id):
    """按订单 ID 读取订单、候选车辆及任务；估算服务时间取服务端配置。"""
    value = config.STATION_CALL_ESTIMATED_SERVICE_MINUTES
    estimate = float(value)
    if isinstance(value, bool) or not math.isfinite(estimate) or estimate < 0:
        raise StationCallUnavailable('估算送达时间必须是非负有限分钟数')

    def select(order, station):
        elapsed_wait = request_wait_minutes(order, datetime.now(timezone.utc))
        location = ','.join(str(value) for value in parse_position(station['location']))
        vehicles = get_near_buses(location, require_active_roster=True, required_fence_id=station['fence_id'])
        metrics = make_metrics_reader()
        plans, rejected = [], []
        for vehicle in vehicles:
            try:
                state = get_station_call_vehicle_state(vehicle['id'])
            except Exception:
                logger.exception('站杆选车读取车辆 %s 任务失败', vehicle['id'])
                rejected.append(dict(car_id=vehicle['id'], reason='车辆任务数据不可用'))
                continue
            try:
                plans.append(evaluate_reordered_station_call(vehicle, state, station, order_id, estimate, metrics))
            except (ValueError, TypeError, KeyError, IndexError, OverflowError, RouteTimeUnavailable) as exc:
                rejected.append(dict(car_id=vehicle['id'], reason=str(exc) if isinstance(exc, ValueError)
                                     else '车辆任务或道路时间数据不可用'))
        winner = choose_weighted_vehicle(plans, elapsed_wait)
        if winner is None:
            raise StationCallUnavailable('没有满足排班、运力锁定、任务完整性和路线容量条件的巡游车辆', rejected)
        return dict(winner, id=order_id, order_type=1, order_channel=3,
                    boarding_station_id=station['id'], get_off_station_id=order['get_off_station_id'],
                    passengers_number=order['passengers_number'], fence_id=station['fence_id'],
                    already_assigned=False, needs_completion=True, requires_driver_confirmation=True,
                    candidate_scores=[{key: row[key] for key in ('car_id', 'estimated_arrival_duration',
                                      'estimated_order_completion_duration', 'max_existing_passenger_delay_minutes',
                                      'direct_distance_m', 'weighted_cost', 'scoring_wait_minutes',
                                      'estimated_total_wait_minutes', 'elapsed_wait_minutes', 'waiting_time_basis',
                                      'delay_weight', 'wait_weight', 'available_seats_at_arrival')}
                                      for row in sorted(plans, key=lambda row: row['car_id'])],
                    rejected_vehicles=rejected)

    result = dispatch_station_call_order(order_id, cruise_selector=select)
    result['requires_driver_confirmation'] = True
    return result


def complete_cruise_station_route(vehicle, state, order, target, travel_time):
    """司机确认后的真实上下车任务走同一贪心排序器，不再应用首次评分的估算服务时间。"""
    baseline = deepcopy(state)
    baseline['orders'] = [row for row in baseline['orders'] if str(row['id']) != str(order['id'])]
    for row in baseline['schedule']:
        row['relate_order'] = ','.join(value.strip() for value in str(row.get('relate_order') or '').split(',')
                                     if value.strip() and value.strip() != str(order['id'])) or None
    if baseline.get('active_wait'):
        if int(baseline['active_wait']['station_id']) != int(order['boarding_station_id']):
            raise StationCallUnavailable('车辆正在其他站点候客，暂不能计算补全路线')
        baseline['active_wait'] = None
    stops, _, capacity = build_existing_stops(vehicle, baseline)
    orders = active_orders(baseline)
    events = task_events(stops, orders)
    orders[str(order['id'])] = order
    if order['order_status'] != 3:
        current = next(stop for stop in stops if stop['current'] and stop['station_id'] == order['boarding_station_id'])
        sources = [row['id'] for row in state['schedule'] if row['station_status'] == 1 and
                   int(row['station_id']) == order['boarding_station_id'] and str(order['id']) in
                   {value.strip() for value in str(row.get('relate_order') or '').split(',')}]
        events.append(dict(type='pickup', order_id=str(order['id']), station_id=current['station_id'],
                           location=current['point'], source_ids=sources))
    events.append(dict(type='dropoff', order_id=str(order['id']), station_id=target['id'],
                       location=parse_position(target['location']), source_ids=[]))
    visits = greedy_visits(events, parse_position(vehicle['location']), stops, travel_time)
    try:
        validate_capacity(visits, orders, capacity)
    except ValueError as exc:
        raise StationCallUnavailable(str(exc)) from exc
    rows = format_schedule(visits, baseline, vehicle['id'])
    # 已到站记录保留原订单关联；它是历史上车站访问，不表示重复上车。
    original = {row['id']: row for row in state['schedule']}
    for row in rows:
        old = original.get(row['id'])
        if old and old['station_status'] == 1:
            row['relate_order'] = ','.join(dict.fromkeys(value.strip() for value in
                (str(old.get('relate_order') or '') + ',' + str(row.get('relate_order') or '')).split(',') if value.strip())) or None
    return dict(id=order['id'], order_type=1, order_channel=3, car_id=vehicle['id'], carry_id=state['carry_id'],
                passengers_number=order['passengers_number'], boarding_station_id=order['boarding_station_id'],
                get_off_station_id=order['get_off_station_id'], needs_completion=False,
                already_completed=False, schedule_line_list=rows)
