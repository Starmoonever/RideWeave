"""Adapters for the cruise solver; existing HTTP contracts stay in api_new.

No orders or schedules are written here. Passenger waiting is measured from the original order time to bus arrival.
"""
from copy import deepcopy
from functools import partial
from cruise_execution import evaluate_dispatch_candidates, solve_pair, EvaluationTimeout
from datetime import datetime, timedelta, timezone
import logging
import math

import config
from amap_client import amap_distance_matrix, amap_driving_route
from db_client import (get_near_buses, get_station_call_vehicle_state,
                       get_station_call_order,
                       is_pending_station_call)
from express_dispatch import parse_position
from station_call_dispatch import build_existing_stops
from vehicle_capacity import get_cruise_hard_capacity
from cruise_solver import solve_route, evaluate_current, RouteUnavailable, RouteTimeout

logger = logging.getLogger(__name__)
LOCAL = timezone(timedelta(hours=8))


def as_datetime(value):
    if isinstance(value, bytes):
        value = value.decode('utf-8')
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=LOCAL) if value.tzinfo is None else value


def offset(value, now):
    value = as_datetime(value)
    return None if value is None else (value - now).total_seconds() / 60


class RoadMetrics:
    def __init__(self):
        self.cache = {}

    def prepare(self, points):
        points = list(dict.fromkeys(tuple(parse_position(p) if isinstance(p, str) else p) for p in points if p))
        if not points:
            return
        # Amap accepts multiple origins for one destination per HTTP request.
        # Group destinations by missing origins to avoid refetching cached arcs
        # or splitting a destination across multiple requests.
        groups = {}
        for destination in points:
            missing = tuple(p for p in points if p != destination and (p, destination) not in self.cache)
            if missing:
                groups.setdefault(missing, []).append(destination)
        for origins, destinations in groups.items():
            rows = amap_distance_matrix([list(p) for p in origins], [list(p) for p in destinations])
            for (i, j), cell in rows.items():
                if cell and 'duration' in cell and 'distance' in cell:
                    self.cache.setdefault((origins[i], destinations[j]), dict(minutes=float(cell['duration']) / 60,
                                                           meters=float(cell['distance'])))

    def __call__(self, origin, destination):
        key = tuple(origin), tuple(destination)
        if key[0] == key[1]:
            return dict(minutes=0.0, meters=0.0)
        if key not in self.cache:
            response = amap_driving_route(origin=list(origin), destination=list(destination), strategy=0)
            try:
                path = response['paths'][0]
                self.cache[key] = dict(minutes=float(path['duration']) / 60, meters=float(path['distance']))
            except (KeyError, TypeError, IndexError, ValueError) as exc:
                raise RouteUnavailable('道路时间与距离不可用') from exc
        result = self.cache[key]
        if not all(math.isfinite(v) and v >= 0 for v in result.values()):
            raise RouteUnavailable('道路时间与距离无效')
        return result


class FrozenMetrics:
    """A request snapshot: solver threads never call maps or mutate a cache."""
    def __init__(self, values):
        self.values = values

    def prepare(self, points):
        pass

    def __call__(self, origin, destination):
        return self.values[tuple(origin), tuple(destination)]


def prepare_candidate_inputs(vehicle, tasks, rows, now, metrics, extra_points=()):
    # Resolve every required road leg before starting the
    # shared solver deadline. Each worker subsequently reads only this snapshot.
    points = [parse_position(vehicle['location']), *extra_points,
              *[t['location'] for t in tasks],
              *[r.get('pickup_location') or r.get('departure') for r in rows.values()]]
    points = list(dict.fromkeys(tuple(parse_position(p) if isinstance(p, str) else p)
                               for p in points if p))
    if hasattr(metrics, 'prepare'):
        metrics.prepare(points)
    return FrozenMetrics({(a, b): dict(metrics(a, b)) for a in points for b in points})


def active_orders(state):
    return {str(row['id']): dict(row) for row in state['orders']
            if row.get('status', 0) == 0 and int(row['order_status']) in (0, 1, 2, 3)}


def snapshot_tasks(vehicle, state):
    snapshot = deepcopy(state)
    wait = snapshot.get('active_wait')
    if wait:
        current = [r for r in snapshot['schedule'] if r['station_status'] == 1]
        if not current or any(int(r['station_id']) != int(wait['station_id']) for r in current):
            raise RouteUnavailable('候客站与当前任务不一致')
        snapshot['active_wait'] = None  # Current visit is frozen; pickup waiting is priced by the shared objective.
    stops, _, capacity = build_existing_stops(vehicle, snapshot, enforce_capacity=False)
    from station_call_selection import task_events
    orders = active_orders(snapshot)
    tasks = task_events(stops, orders)
    sources = {row['id']: row for row in snapshot['schedule']}
    for task in tasks:
        rows = [sources[i] for i in task.get('source_ids', [])]
        task['sequence'] = min((r['sort'] for r in rows), default=0)
        task['current'] = any(r['station_status'] == 1 for r in rows)
    current = next((stop['station_id'] for stop in stops if stop['current']), None)
    return tasks, orders, capacity, current


def order_specs(rows, tasks, now, metrics, new_id=None):
    points = {(str(t['order_id']), t['type']): t['location'] for t in tasks}
    specs = {}
    for oid, row in rows.items():
        pending = is_pending_station_call(row)
        onboard = int(row['order_status']) == 3
        # ready is the original order time, not a predicted walking arrival.
        ready = None if onboard else offset(row.get('order_time'), now)
        if not onboard and ready is None:
            raise RouteUnavailable(f'订单{oid}缺少下单时间，无法计算候车成本')
        boarded = offset(row.get('boarding_time'), now) if onboard else None
        if onboard and boarded is None:
            # This is deliberately conservative, not a reset to now.
            boarded = offset(row.get('order_time'), now)
            logger.warning('订单 %s 缺上车时间，使用下单时间作为保守乘车基准', oid)
        direct = None
        if not pending:
            pickup = points.get((oid, 'pickup'))
            if pickup is None:
                location = row.get('pickup_location') or row.get('departure')
                pickup = parse_position(location) if location else None
            dropoff = points.get((oid, 'dropoff'))
            if dropoff is None and row.get('dropoff_location'):
                dropoff = parse_position(row['dropoff_location'])
            if pickup is None or dropoff is None:
                raise RouteUnavailable(f'订单{oid}缺少真实上下车站坐标')
            direct = metrics(pickup, dropoff)['minutes']
        raw_count = row.get('passengers_number')
        count = 0 if pending else int(1 if raw_count is None else raw_count)
        if not pending and (isinstance(raw_count, bool) or count < 1 or
                            (raw_count is not None and str(raw_count).strip() != str(count))):
            raise RouteUnavailable(f'订单{oid}乘车人数无效')
        specs[oid] = dict(count=count, onboard=onboard, ready=ready, boarded=boarded,
                          direct=direct, pending_call=pending, new=oid == str(new_id),
                          require_space=pending and oid == str(new_id))
    return specs


def solve_tasks(tasks, rows, vehicle, now, metrics, *, new_id=None, relaxed=False,
                current_station=None, first_station=None, preserve_order=False, baseline=False,
                protect_old_riders=False):
    specs = order_specs(rows, tasks, now, metrics, new_id)
    # An idle car has only this order's fixed pickup/dropoff (or pole visit).
    # Validate it directly so fallback does not need another search budget.
    direct_route = new_id is not None and set(specs) == {str(new_id)} and not any(
        t.get('source_ids') or t['type'] == 'visit' for t in tasks)
    result = (evaluate_current if baseline or direct_route else solve_route)(
        tasks, specs, parse_position(vehicle['location']), get_cruise_hard_capacity(vehicle),
        lambda a, b: metrics(a, b)['minutes'], distance=lambda a, b: metrics(a, b)['meters'],
        current_station=current_station,
        first_station=first_station, preserve_order=preserve_order,
        wait_limit=config.CRUISE_MAX_PASSENGER_WAIT_MINUTES,
        protect_old_riders=protect_old_riders and not baseline,
        ride_limit_factor=config.CRUISE_RIDE_LIMIT_FACTOR,
        ride_limit_extra=config.CRUISE_RIDE_LIMIT_EXTRA_MINUTES,
        old_wait_limit=config.CRUISE_OLD_PASSENGER_WAIT_LIMIT_MINUTES,
        stop_minutes=config.CRUISE_STOP_MINUTES,
        confirmation_minutes=config.CRUISE_CONFIRMATION_MINUTES,
        time_limit=config.CRUISE_SOLVER_TIME_LIMIT_SECONDS,
        occupancy_threshold=config.CRUISE_OCCUPANCY_THRESHOLD,
        wait_weight=config.CRUISE_PASSENGER_WAIT_WEIGHT,
        base_wait_weight=config.CRUISE_BASE_WAIT_WEIGHT,
        base_ride_weight=config.CRUISE_BASE_RIDE_WEIGHT,
        ride_tolerance_minutes=config.CRUISE_RIDE_TOLERANCE_MINUTES,
        ride_tolerance_factor=config.CRUISE_RIDE_TOLERANCE_FACTOR,
        ride_double_extra_minutes=config.CRUISE_RIDE_DOUBLE_EXTRA_MINUTES,
        ride_weight=config.CRUISE_RIDE_WEIGHT,
        ride_penalty_mode=config.CRUISE_RIDE_PENALTY_MODE,
        ride_normalization_minutes=config.CRUISE_RIDE_NORMALIZATION_MINUTES,
        ride_double_weight=config.CRUISE_RIDE_DOUBLE_WEIGHT,
        overload_weight=config.CRUISE_OVERLOAD_WEIGHT,
        random_starts=config.CRUISE_HEURISTIC_RANDOM_STARTS,
        greedy_width=config.CRUISE_HEURISTIC_GREEDY_WIDTH,
        random_seed=config.CRUISE_HEURISTIC_RANDOM_SEED)
    return result


def visits_from_result(result):
    visits = []
    for step in result['steps']:
        if not visits or visits[-1]['station_id'] != step['station_id']:
            visits.append(dict(station_id=step['station_id'], point=step['location'],
                               arrival=step['arrival'], events=[]))
        visits[-1]['events'].append(step)
    return visits


def execution_point(state, origin):
    current = next((r for r in state['schedule'] if r['station_status'] == 1), None)
    target = current or next((r for r in state['schedule'] if r.get('is_next') == 1), None)
    return parse_position(target['location']) if target else origin


def dispatch_cruise_order(request, fence_id, *, estimate=False, rejected_vehicles=None):
    from dispatch_diagnostics import from_error
    diagnostics = rejected_vehicles if rejected_vehicles is not None else []
    now, metrics = datetime.now(LOCAL), RoadMetrics()
    pickup, dropoff = parse_position(request.pickup_station.location), parse_position(request.dropoff_station.location)
    oid = '__preview__' if estimate else str(request.order_id)
    row = {'order_time': now} if estimate else (get_station_call_order(request.order_id) or {})
    channel = row.get('order_channel') or getattr(request, 'order_channel', None) or 1
    new_row = dict(row, id=oid, status=0, order_status=1, order_type=1, order_channel=channel,
                   passengers_number=request.passenger_count,
                   boarding_station_id=request.pickup_station.stationId,
                   get_off_station_id=request.dropoff_station.stationId,
                   pickup_location=request.pickup_station.location,
                   dropoff_location=request.dropoff_station.location)
    candidates = get_near_buses(request.pickup_station.location, require_active_roster=True,
                                required_fence_id=fence_id, rejected_vehicles=diagnostics)
    plans, jobs, empty_distances = [], [], {}
    rejected, job_contexts = [], []
    for vehicle in candidates:  # Evaluate every eligible vehicle; no first-ten truncation.
        try:
            state = get_station_call_vehicle_state(vehicle['id'], current_carry_only=True)
        except Exception:
            logger.exception('巡游候选车 %s 任务快照不可用', vehicle.get('id'))
            rejected.append(f"车辆{vehicle['id']}：读取任务数据失败，请检查数据库连接和任务记录")
            diagnostics.append(dict(carId=vehicle['id'], carryId=None,
                                    reason='读取任务数据失败，请检查数据库连接和任务记录'))
            continue
        try:
            tasks, rows, _, current = snapshot_tasks(vehicle, state)
            if oid in rows:
                raise RouteUnavailable('订单已绑定车辆，请刷新订单')
            frozen = prepare_candidate_inputs(vehicle, tasks, rows, now, metrics, (pickup, dropoff))
            augmented = deepcopy(tasks)
            for kind, station, point in (('pickup', request.pickup_station, pickup),
                                          ('dropoff', request.dropoff_station, dropoff)):
                augmented.append(dict(type=kind, order_id=oid, station_id=station.stationId,
                                      location=point, source_ids=[],
                                      current=kind == 'pickup' and str(current) == str(station.stationId)))
            tie = frozen(execution_point(state, parse_position(vehicle['location'])), pickup)['meters']
            def evaluate(vehicle, state, tasks, rows, augmented, frozen, tie, current):
                baseline, plan = solve_pair(
                    partial(solve_tasks, tasks, rows, vehicle, now, frozen, current_station=current, baseline=True),
                    partial(solve_tasks, augmented, dict(rows, **{oid: new_row}), vehicle, now, frozen,
                            new_id=oid, current_station=current, protect_old_riders=False))
                plan['optimal'] = plan['optimal'] and baseline['optimal']
                return (round((plan['objective'] - baseline['objective']) * 60, 6),
                        tie, int(vehicle['id']), plan, vehicle, state)
            if not tasks and not rows and not state.get('active_wait'):
                empty_distances[len(jobs)] = (
                    frozen(parse_position(vehicle['location']), pickup)['meters'], int(vehicle['id']))
            jobs.append(partial(evaluate, vehicle, state, tasks, rows, augmented, frozen, tie, current))
            job_contexts.append(f"车辆{vehicle['id']}（运载{state.get('carry_id')}）")
        except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
            logger.info('巡游候选车 %s 不可用: %s', vehicle.get('id'), exc)
            reason = str(exc) if isinstance(exc, ValueError) else '任务数据缺失或格式错误，请检查服务日志'
            rejected.append(f"车辆{vehicle['id']}（运载{state.get('carry_id')}）：{reason}")
            diagnostics.append(from_error(vehicle['id'], exc, state.get('carry_id')))
    values, errors = evaluate_dispatch_candidates(jobs, empty_distances, config.CRUISE_DISPATCH_TIME_LIMIT_SECONDS)
    plans = list(values.values())
    for index, exc in errors.items():
        logger.warning('巡游候选评估 %s 未返回可执行结果: %s', index, exc)
        reason = str(exc) if isinstance(exc, (ValueError, EvaluationTimeout)) else '路线评估失败，请检查服务日志'
        rejected.append(f"{job_contexts[index]}：{reason}")
        failed_vehicle, failed_state = jobs[index].args[:2]
        diagnostics.append(from_error(failed_vehicle['id'], exc, failed_state.get('carry_id')))
    if not plans and rejected:
        message = '派车失败；' + '；'.join(rejected)
        if any(isinstance(exc, (EvaluationTimeout, RouteTimeout)) for exc in errors.values()):
            raise RouteTimeout(message)
        raise RouteUnavailable(message)
    if not plans:
        raise RouteUnavailable('未找到可派车辆：请检查车辆听单状态、当前出车运营区、排班及实时位置')
    winner = min(plans, key=lambda p: p[:3])
    _, _, _, result, vehicle, state = winner
    logger.info('巡游订单 %s 选择车辆 %s 综合成本增量 %.3f，最优性=%s',
                oid, vehicle['id'], winner[0] / 60, result['optimal'])
    logger.info('巡游评分分项 order=%s car=%s objective=%s driving=%s penalties=%s operator=%s timed_out=%s ride_mode=%s ride_cost=%s',
                oid, vehicle['id'], result.get('objective'), result.get('driving_time'),
                result.get('penalties'), result.get('operator'), result.get('search_timed_out'),
                result.get('ride_penalty_mode'), result.get('ride_penalty_cost'))
    pickup_step = next(t for t in result['steps'] if str(t['order_id']) == oid and t['type'] == 'pickup')
    if estimate:
        return dict(carId=vehicle['id'], onTheWay=True, stationId=request.pickup_station.stationId,
                    estimatedArrivalTime=round(pickup_step['arrival'], 2),
                    routes={vehicle['id']: dict(start_pos=parse_position(vehicle['location']), steps=[dict(
                        type='pickup', order_id=1, time=pickup_step['arrival'], location=pickup,
                        station_name=f'上车站点({pickup[0]:.4f}, {pickup[1]:.4f})',
                        station_id=request.pickup_station.stationId)])})
    schedule = plan_schedule(result, state, vehicle['id'])
    wait = state.get('active_wait')
    direct = bool(wait and str(wait['station_id']) == str(request.pickup_station.stationId))
    return schedule, direct, wait


def plan_schedule(result, state, car_id):
    """Preserve plan-route's existing task dictionary shape and physical visits."""
    sources = {r['id']: r for r in state['schedule']}
    used, output = set(), []
    pending_sort = max([int(r['sort']) for r in state['schedule'] if r['station_status'] == 1]
                       + [int(state.get('next_sort', 1)) - 1]) + 1
    next_assigned = False
    for visit in visits_from_result(result):
        ids = list(dict.fromkeys(i for t in visit['events'] for i in t.get('source_ids', []) if i not in used))
        current = next((sources[i] for i in ids if sources[i]['station_status'] == 1), None)
        kinds = {t['type'] for t in visit['events'] if t['type'] != 'visit'}
        related = []
        for t in visit['events']:
            values = (str(t.get('original_relate_order') or '').split(',') if t['type'] == 'visit'
                      else [str(t['order_id'])])
            related.extend(v.strip() for v in values if v.strip())
        if current:
            related = str(current.get('relate_order') or '').split(',') + related
        item = dict(carId=car_id, relateOrder=','.join(dict.fromkeys(v for v in related if v)),
                    stationId=visit['station_id'], sort=current['sort'] if current else pending_sort,
                    stationStatus=1 if current else 0, isNext=0 if current or next_assigned else 1,
                    status=0, stationName='', type=next(iter(kinds)) if len(kinds) == 1 else
                    ('mixed' if kinds else 'current'), location=visit['point'],
                    time=visit['arrival'], leave_time='')
        if current:
            item.update(id=current['id'], carryId=current['carry_id'])
        else:
            pending_sort += 1
            next_assigned = True
        used.update(ids)
        output.append(item)
    return output


class CallPlan(dict):
    """Internal selection metadata is never serialized into the HTTP payload."""
    pass


def evaluate_station_call(vehicle, state, station, call_id, estimate, metrics):
    from station_call_selection import format_schedule, validate_capacity
    roster = vehicle.get('roster') or {}
    if not roster.get('available') or roster.get('locked') or roster.get('rosterType') != 1:
        raise RouteUnavailable('车辆不具备巡游接单资格或已锁定')
    if vehicle.get('dispatch_fence_id') != station['fence_id']:
        raise RouteUnavailable('车辆与站杆不在同一运营区')
    now = state.get('_planning_now') or datetime.now(LOCAL)
    tasks, rows, capacity, current = snapshot_tasks(vehicle, state)
    if str(call_id) in rows:
        raise RouteUnavailable('站杆订单已经存在于车辆任务中')
    target = parse_position(station['location'])
    if hasattr(metrics, 'prepare'):
        metrics.prepare([parse_position(vehicle['location']), target, *[t['location'] for t in tasks],
                         *[r.get('pickup_location') for r in rows.values()]])
    call = dict(state.get('_call_order') or {}, id=call_id, order_channel='3', order_status=1,
                passengers_number=None, get_off_station_id=None,
                boarding_station_id=station['id'])
    if not call.get('order_time'):
        call['order_time'] = now - timedelta(minutes=float(state.get('_elapsed_wait') or 0))
    augmented = tasks + [dict(type='station_call', order_id=str(call_id), station_id=station['id'],
                              location=target, source_ids=[], current=str(current) == str(station['id']))]
    baseline, result = solve_pair(
        partial(solve_tasks, tasks, rows, vehicle, now, metrics, current_station=current, baseline=True),
        partial(solve_tasks, augmented, dict(rows, **{str(call_id): call}), vehicle, now, metrics,
                new_id=call_id, current_station=current, protect_old_riders=False))
    visits = visits_from_result(result)
    seats = validate_capacity(visits, rows, capacity, call_id,
                              hard_capacity=get_cruise_hard_capacity(vehicle), soft=True)
    before = {str(t['order_id']): t['time'] for t in baseline['steps'] if t['type'] == 'dropoff'}
    delays = [dict(id=rows[str(t['order_id'])]['id'], original_dropoff_minutes=before[str(t['order_id'])],
                   reordered_dropoff_minutes=t['time'], scoring_dropoff_minutes=t['time'],
                   added_delay_minutes=max(t['time'] - before[str(t['order_id'])], 0.0))
              for t in result['steps'] if t['type'] == 'dropoff']
    pickup = next(t for t in result['steps'] if t['type'] == 'station_call' and str(t['order_id']) == str(call_id))
    origin = parse_position(vehicle['location'])
    plan = CallPlan(car_id=int(vehicle['id']), carry_id=state['carry_id'],
                    estimated_arrival_duration=pickup['arrival'],
                    estimated_order_completion_duration=pickup['time'] + config.CRUISE_CONFIRMATION_MINUTES,
                    estimated_service_minutes=estimate,
                    max_existing_passenger_delay_minutes=max([r['added_delay_minutes'] for r in delays] or [0]),
                    direct_distance_m=metrics(origin, target)['meters'], available_seats_at_arrival=seats,
                    existing_passenger_delays=delays,
                    unscored_station_call_order_ids=[r['id'] for r in rows.values() if is_pending_station_call(r)],
                    schedule_line_list=format_schedule(visits, state, int(vehicle['id'])))
    plan.increment = result['objective'] - baseline['objective']
    plan.tie_distance = metrics(execution_point(state, origin), target)['meters']
    plan.optimal = result['optimal'] and baseline['optimal']
    logger.info('站杆候选车 %s 综合成本增量=%.3f 任务站距离=%.1f 最优性=%s',
                vehicle['id'], plan.increment, plan.tie_distance, plan.optimal)
    return plan


def choose_station_call(plans, elapsed_wait_minutes=None):
    for row in plans:
        waiting = row['estimated_arrival_duration'] + (elapsed_wait_minutes or 0)
        row.update(elapsed_wait_minutes=elapsed_wait_minutes,
                   estimated_total_wait_minutes=waiting if elapsed_wait_minutes is not None else None,
                   scoring_wait_minutes=waiting,
                   waiting_time_basis='order_time' if elapsed_wait_minutes is not None else 'remaining_only',
                   delay_weight=0.0, wait_weight=0.0, weighted_cost=row.increment)
    return min(plans, key=lambda r: (round(r.increment * 60, 6), r.tie_distance, r['car_id'])) if plans else None
