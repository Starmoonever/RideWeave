# Offline reference only; never imported by the application.
"""Single-vehicle pickup/delivery MILP. Times in minutes; no I/O or persistence.

Every task is mandatory. Physical arrival is propagated by equality, so the
solver cannot hide an early pickup by arbitrarily delaying a timestamp.
"""
from copy import deepcopy
import logging
import math
import time

import pulp
from cruise_execution import DeadlineCBC, EvaluationTimeout, candidate_deadline

logger = logging.getLogger(__name__)


class RouteUnavailable(ValueError):
    pass


class RouteTimeout(RouteUnavailable):
    pass


def station_key(task):
    return (str(task['station_id']), tuple(task['location']))


def solve_route(tasks, orders, origin, capacity, travel, *, current_station=None,
                first_station=None, preserve_order=False, relaxed=None,
                wait_limit=20.0, stop_minutes=0.5, confirmation_minutes=1.0, time_limit=5.0,
                occupancy_threshold=30, wait_weight=20.0, ride_weight=2.0, ride_double_weight=100.0, overload_weight=500.0,
                base_wait_weight=1., base_ride_weight=1., ride_tolerance_minutes=3.,
                ride_tolerance_factor=1.5, ride_double_extra_minutes=5.):
    """orders: count, onboard, ready, boarded, direct, new, pending_call.

    ready/boarded are offsets from a shared request timestamp (may be negative).
    All service promises use the same weighted soft objective, regardless of channel.
    capacity is an optional explicit physical maximum, NOT the soft occupancy threshold.
    relaxed is accepted only for Python-call compatibility and does not change policy.
    Count bus waiting once per visit and excess passengers once per driven segment.
    Unknown station calls have zero load and one call-level waiting penalty.
    """
    started = time.monotonic()
    deadline = min(started + time_limit, candidate_deadline.get() or float('inf'))
    def check_deadline():
        if time.monotonic() >= deadline:
            raise RouteTimeout('路线建模或求解已达到时限')
    check_deadline()
    tasks = deepcopy(tasks)
    orders = {str(k): dict(v) for k, v in orders.items()}
    limits = (wait_limit, stop_minutes,
              confirmation_minutes, time_limit, occupancy_threshold, wait_weight,
              ride_weight, ride_double_weight, overload_weight, base_wait_weight, base_ride_weight,
              ride_tolerance_minutes, ride_tolerance_factor, ride_double_extra_minutes)
    if any(not math.isfinite(float(x)) or x < 0 for x in limits) or time_limit <= 0:
        raise RouteUnavailable('路线参数无效')
    if not 1 <= ride_tolerance_factor <= 2 or ride_double_extra_minutes < ride_tolerance_minutes:
        raise RouteUnavailable('乘车容忍区间无效')
    if capacity is not None and (isinstance(capacity, bool) or int(capacity) != capacity or capacity < 0):
        raise RouteUnavailable('车辆实际载客上限无效')
    if isinstance(occupancy_threshold, bool) or int(occupancy_threshold) != occupancy_threshold:
        raise RouteUnavailable('运营人数阈值必须是非负整数')
    expected = set()
    for oid, row in orders.items():
        if row.get('pending_call'):
            if row['onboard']:
                raise RouteUnavailable('已上车站杆订单尚未补全')
            expected.add((oid, 'station_call'))
        else:
            if not isinstance(row['count'], int) or row['count'] < 1:
                raise RouteUnavailable('乘车人数无效')
            expected.add((oid, 'dropoff'))
            if not row['onboard']:
                expected.add((oid, 'pickup'))
            if row.get('direct') is None or not math.isfinite(row['direct']) or row['direct'] <= 0:
                raise RouteUnavailable('缺少有效的上下车站直达时间')
            if row['onboard'] and row.get('boarded') is None:
                raise RouteUnavailable('缺少已上车订单的时间基准')
        if not row['onboard'] and row.get('ready') is None:
            raise RouteUnavailable('缺少候车订单的到站时间基准')
        clock = row.get('boarded') if row['onboard'] else row.get('ready')
        if not math.isfinite(float(clock)) or (row['onboard'] and clock > 0):
            raise RouteUnavailable('订单时间基准无效')
    seen = [(str(t['order_id']), t['type']) for t in tasks if t['type'] != 'visit']
    if set(seen) != expected or len(seen) != len(expected):
        raise RouteUnavailable('未完成任务缺失或重复')
    initial_load = sum(o['count'] for o in orders.values() if o['onboard'])
    if initial_load < 0 or (capacity is not None and initial_load > capacity):
        raise RouteUnavailable('车辆当前载客人数超过实际容量')
    max_load = sum(o['count'] for o in orders.values() if not o.get('pending_call'))
    load_bound = min(max_load, capacity) if capacity is not None else max_load
    if not tasks:
        return dict(steps=[], completion=0.0, driving_time=0.0, objective=0.0, violations=[], optimal=True,
                    overload_segments=[],
                    penalties=dict(passenger_wait=0.0, ride=0.0, ride_double=0.0, overload=0.0,
                                   passenger_wait_time=0., passenger_ride_time=0.))

    n, start, end = len(tasks), -1, len(tasks)
    keys = [station_key(t) for t in tasks]
    current = [i for i, t in enumerate(tasks) if t.get('current')]
    first = [i for i, t in enumerate(tasks) if str(t['station_id']) == str(first_station)
             and (t['type'] != 'dropoff' or orders[str(t['order_id'])]['onboard'])]
    if first_station is not None and not first:
        raise RouteUnavailable('指定下一站必须先完成其他上车任务')
    points = {start: list(origin), **{i: t['location'] for i, t in enumerate(tasks)}}
    cache = {}

    def minutes(i, j):
        check_deadline()
        if i == start and j in current:
            return 0.0
        key = (tuple(points[i]), tuple(points[j]))
        if key[0] == key[1]:
            return 0.0
        if key not in cache:
            value = float(travel(*key))
            if not math.isfinite(value) or value < 0:
                raise RouteUnavailable('道路行驶时间不可用')
            cache[key] = value
        return cache[key]

    arcs = [(i, j) for i in [start, *range(n)] for j in [*range(n), end]
            if i != j and (i, j) != (start, end)]
    duration = {(i, j): (0.0 if j == end else minutes(i, j)) for i, j in arcs}
    overhead = {i: confirmation_minutes if t['type'] == 'station_call' else 0.0
                for i, t in enumerate(tasks)}

    def service(i, j):
        if i == start:
            return 0.0
        return overhead[i] + (stop_minutes if j == end or keys[i] != keys[j] else 0.0)

    historical = max([abs(float(o.get('ready') or 0)) + abs(float(o.get('boarded') or 0))
                      + 2 * float(o.get('direct') or 0) for o in orders.values()] or [0])
    horizon = max(60.0, (n + 1) * (max(duration.values()) + stop_minutes
                                  + confirmation_minutes) + historical + wait_limit)
    big = 3 * horizon
    model = pulp.LpProblem('CruiseSingleVehicle', pulp.LpMinimize)
    x = pulp.LpVariable.dicts('arc', arcs, cat='Binary')
    arrival = pulp.LpVariable.dicts('arrival', range(n), 0, horizon)
    begin = pulp.LpVariable.dicts('service', range(n), 0, horizon)
    rank = pulp.LpVariable.dicts('rank', range(n), 1, n, cat='Integer')
    load = pulp.LpVariable.dicts('load', range(n), 0, load_bound)
    finish = pulp.LpVariable('completion', 0, horizon)
    model += pulp.lpSum(x[start, j] for j in range(n)) == 1
    model += pulp.lpSum(x[i, end] for i in range(n)) == 1
    for j in range(n):
        model += pulp.lpSum(x[i, j] for i in [start, *range(n)] if i != j) == 1
        model += pulp.lpSum(x[j, k] for k in [*range(n), end] if k != j) == 1

    def equal_on_arc(left, right, edge, bound=big):
        model.addConstraint(left - right <= bound * (1 - x[edge]))
        model.addConstraint(left - right >= -bound * (1 - x[edge]))

    delta = {}
    for i, task in enumerate(tasks):
        check_deadline()
        row = orders.get(str(task['order_id']), {})
        delta[i] = row.get('count', 0) * (1 if task['type'] == 'pickup' else
                                         -1 if task['type'] == 'dropoff' else 0)
        if capacity is not None and task['type'] == 'station_call' and row.get('require_space'):
            model += load[i] <= capacity - 1
        if task['type'] in ('pickup', 'station_call'):
            ready = float(row['ready'])
            early = pulp.LpVariable(f'early_{i}', cat='Binary')
            model += begin[i] >= arrival[i]
            model += begin[i] >= ready
            model += begin[i] <= arrival[i] + big * early
            model += begin[i] <= ready + big * (1 - early)
        else:
            model += begin[i] == arrival[i]
        if current and i in current:
            for j in range(n):
                if j not in current:
                    model += rank[i] + 1 <= rank[j]
        if first and i in first and i not in current:
            for j in range(n):
                if j not in first and j not in current:
                    model += rank[i] + 1 <= rank[j]
    for i, j in arcs:
        check_deadline()
        if j == end:
            equal_on_arc(finish, begin[i] + service(i, j), (i, j))
            continue
        if i == start:
            equal_on_arc(arrival[j], duration[i, j], (i, j))
            equal_on_arc(load[j], initial_load + delta[j], (i, j), 3 * max_load + 1)
        else:
            model += rank[j] >= rank[i] + 1 - (n + 1) * (1 - x[i, j])
            equal_on_arc(arrival[j], begin[i] + service(i, j) + duration[i, j], (i, j))
            equal_on_arc(load[j], load[i] + delta[j], (i, j), 3 * max_load + 1)
    if preserve_order:
        for i in range(n):
            for j in range(n):
                if tasks[i].get('sequence', i) < tasks[j].get('sequence', j):
                    model += rank[i] + 1 <= rank[j]

    indexed = {(str(t['order_id']), t['type']): i for i, t in enumerate(tasks)}
    wait_slacks, ride_slacks, ride_double_slacks = [], [], []
    wait_times, ride_times = [], []
    for oid, row in orders.items():
        row_excess = []
        if not row['onboard']:
            i = indexed[oid, 'station_call' if row.get('pending_call') else 'pickup']
            slack = pulp.LpVariable(f'wait_excess_{i}', 0, horizon)
            model += begin[i] - row['ready'] <= wait_limit + slack
            wait_times.append((1 if row.get('pending_call') else row['count']) * (begin[i] - row['ready']))
            row_excess.append(('wait', slack))
        if not row.get('pending_call'):
            j = indexed[oid, 'dropoff']
            if row['onboard']:
                boarding = row['boarded']
            else:
                i = indexed[oid, 'pickup']
                model += rank[j] >= rank[i] + 1
                boarding = begin[i]
            ride_times.append(row['count'] * (begin[j] - boarding))
            for kind, threshold in (
                    ('ride', max(row['direct'] + ride_tolerance_minutes, ride_tolerance_factor * row['direct'])),
                    ('ride_double', max(row['direct'] + ride_double_extra_minutes, 2 * row['direct']))):
                slack = pulp.LpVariable(f'{kind}_excess_{j}', 0, horizon)
                model += begin[j] - boarding <= threshold + slack
                row_excess.append((kind, slack))
        for kind, slack in row_excess:
            # One unknown call is one waiting promise, not a fictitious passenger.
            count = 1 if row.get('pending_call') else row['count']
            {'wait': wait_slacks, 'ride': ride_slacks, 'ride_double': ride_double_slacks}[kind].append(count * slack)

    load_slacks = []
    for i in range(n):
        drives_next = pulp.lpSum(x[i, j] for j in range(n) if keys[i] != keys[j])
        overload = pulp.LpVariable(f'overload_{i}', 0, max_load)
        model += overload >= load[i] - occupancy_threshold - max_load * (1 - drives_next)
        load_slacks.append(overload)
    # The initial leg also carries existing passengers; there is no leg after the last stop.
    initial_excess = max(initial_load - occupancy_threshold, 0) * pulp.lpSum(
        x[start, j] for j in range(n) if j not in current and tuple(points[start]) != tuple(points[j]))
    driving_time = pulp.lpSum(duration[i, j] * x[i, j] for i, j in arcs)
    weighted_objective = (driving_time + wait_weight * pulp.lpSum(wait_slacks)
                          + base_wait_weight * pulp.lpSum(wait_times)
                          + base_ride_weight * pulp.lpSum(ride_times)
                          + ride_weight * pulp.lpSum(ride_slacks)
                          + ride_double_weight * pulp.lpSum(ride_double_slacks)
                          + overload_weight * (pulp.lpSum(load_slacks) + initial_excess))

    changes = []
    if not preserve_order:
        for i in range(n):
            for j in range(n):
                if ('sequence' in tasks[i] and 'sequence' in tasks[j] and
                        tasks[i]['sequence'] < tasks[j]['sequence']):
                    inverted = pulp.LpVariable(f'inverted_{i}_{j}', cat='Binary')
                    model += rank[i] + 1 <= rank[j] + n * inverted
                    changes.append(inverted)
    objectives = [weighted_objective]
    if changes:
        objectives.append(pulp.lpSum(changes))
    optimal = True
    saved = None
    for tier, objective in enumerate(objectives):
        objective = pulp.lpSum([objective])
        # A constant objective makes PuLP introduce a dummy column which can
        # survive the next objective replacement as an invalid CBC MPS column.
        if not len(objective):
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            optimal = False
            break
        model.setObjective(objective + pulp.lpSum([]))
        try:
            # CBC's serial mode avoids the Windows worker-thread shutdown hang.
            model.solve(DeadlineCBC(deadline))
        except EvaluationTimeout as exc:
            if saved is not None:
                optimal = False
                break
            raise RouteTimeout(str(exc)) from exc
        except pulp.PulpSolverError as exc:
            raise RouteUnavailable('路线求解器运行失败') from exc
        if model.sol_status not in (pulp.LpSolutionOptimal, pulp.LpSolutionIntegerFeasible):
            if saved is not None:
                optimal = False
                break
            if model.status == pulp.LpStatusInfeasible:
                raise RouteUnavailable('无满足任务、容量和时间约束的路线')
            raise RouteTimeout('路线求解超时，尚未找到可执行方案')
        saved = {variable.name: variable.value() for variable in model.variables()}
        if model.sol_status != pulp.LpSolutionOptimal:
            optimal = False
            break
        value = pulp.value(objective)
        if value is not None:
            model += objective <= value + 1e-6, f'lexicographic_{tier}'
    if saved is None:
        raise RouteTimeout('路线求解超时')
    for variable in model.variables():
        variable.varValue = saved.get(variable.name)
    indices, cursor = [], start
    for _ in range(n + 1):
        following = [j for i, j in arcs if i == cursor and (x[i, j].value() or 0) > 0.5]
        if len(following) != 1:
            raise RouteUnavailable('求解器未返回完整整数路线')
        cursor = following[0]
        if cursor == end:
            break
        if cursor in indices:
            raise RouteUnavailable('求解路线包含子回路')
        indices.append(cursor)
    if len(indices) != n:
        raise RouteUnavailable('求解路线遗漏任务')

    # Replay independently: never trust a timeout incumbent's continuous values.
    driving_minutes = 0.0
    elapsed, onboard = 0.0, {k for k, v in orders.items() if v['onboard']}
    boarding = {k: v['boarded'] for k, v in orders.items() if v['onboard']}
    occupancy, previous = initial_load, start
    violations, steps = {}, []
    overload_segments = []
    passenger_wait_time = passenger_ride_time = 0.

    def record_overload(left, right, count):
        excess = max(count - occupancy_threshold, 0)
        if excess:
            overload_segments.append(dict(from_station_id=None if left == start else tasks[left]['station_id'],
                                          to_station_id=tasks[right]['station_id'], count=count, excess=excess))

    for i in indices:
        task, oid = tasks[i], str(tasks[i]['order_id'])
        row = orders.get(oid, {})
        driving_minutes += duration[previous, i]
        elapsed += service(previous, i) + duration[previous, i]
        if previous == start:
            if i not in current and tuple(points[start]) != tuple(points[i]):
                record_overload(start, i, occupancy)
        elif keys[previous] != keys[i]:
            record_overload(previous, i, occupancy)
        at = elapsed
        if task['type'] in ('pickup', 'station_call'):
            elapsed = max(elapsed, row['ready'])
            passenger_wait_time += (1 if row.get('pending_call') else row['count']) * (elapsed - row['ready'])
            violations.setdefault(oid, {})['wait'] = max(elapsed - row['ready'] - wait_limit, 0.0)
        if task['type'] == 'pickup':
            if oid in onboard:
                raise RouteUnavailable('重复上车')
            onboard.add(oid)
            boarding[oid] = elapsed
        elif task['type'] == 'dropoff':
            if oid not in onboard:
                raise RouteUnavailable('先下后上')
            onboard.remove(oid)
            passenger_ride_time += row['count'] * (elapsed - boarding[oid])
            violations.setdefault(oid, {})['ride'] = max(
                elapsed - boarding[oid] - max(row['direct'] + ride_tolerance_minutes, ride_tolerance_factor * row['direct']), 0.0)
            violations[oid]['ride_double'] = max(
                elapsed - boarding[oid] - max(row['direct'] + ride_double_extra_minutes, 2 * row['direct']), 0.0)
        occupancy += delta[i]
        if occupancy < 0 or (capacity is not None and occupancy > capacity):
            raise RouteUnavailable('分段容量超限')
        steps.append(dict(task, time=elapsed, arrival=at, load=occupancy))
        previous = i
    elapsed += service(previous, end)
    penalties = dict(
        passenger_wait=sum((1 if orders[k].get('pending_call') else orders[k]['count']) * v.get('wait', 0)
                           for k, v in violations.items()),
        ride=sum(orders[k]['count'] * v.get('ride', 0) for k, v in violations.items()),
        ride_double=sum(orders[k]['count'] * v.get('ride_double', 0) for k, v in violations.items()),
        overload=sum(s['excess'] for s in overload_segments),
        passenger_wait_time=passenger_wait_time, passenger_ride_time=passenger_ride_time)
    objective_value = (driving_minutes + wait_weight * penalties['passenger_wait']
                       + base_wait_weight * passenger_wait_time + base_ride_weight * passenger_ride_time
                       + ride_double_weight * penalties['ride_double'] + ride_weight * penalties['ride'] + overload_weight * penalties['overload'])
    violations = [dict(order_id=k, **v) for k, v in violations.items() if max(v.values()) > 1e-5]
    if violations or overload_segments:
        logger.warning('巡游软约束方案 objective=%.6f completion=%.6f penalties=%s orders=%s overload=%s',
                       objective_value, elapsed, penalties, violations, overload_segments)
    modeled_objective = pulp.value(weighted_objective)
    if modeled_objective is None or objective_value > modeled_objective + 1e-3:
        raise RouteUnavailable('路线惩罚重放与求解结果不一致')
    if optimal and abs(objective_value - modeled_objective) > 1e-3:
        raise RouteUnavailable('最优路线惩罚重放与求解结果不一致')
    if abs(elapsed - finish.value()) > 1e-4:
        raise RouteUnavailable('路线时间重放与求解结果不一致')
    return dict(steps=steps, completion=elapsed, driving_time=driving_minutes, objective=objective_value,
                penalties=penalties, violations=violations,
                overload_segments=overload_segments, optimal=optimal)
