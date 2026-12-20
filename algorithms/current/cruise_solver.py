"""Three route constructors sharing the cruise model's exact route evaluator.

No CBC, database, writes, or global random state. The existing MILP is retained
under test/milp_reference.py for offline comparisons. All clocks and costs use minutes.
"""
from copy import deepcopy
import math
import random
import time

from cruise_execution import candidate_deadline
class RouteUnavailable(ValueError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or []


class RouteTimeout(RouteUnavailable):
    pass


class RideLimitUnavailable(RouteUnavailable):
    """Legacy exception retained for external adapters; not raised in this copy."""
    pass


def station_key(task):
    return (str(task['station_id']), tuple(task['location']))


def check_onboard_ride_limits(orders, *, ride_limit_factor=3., ride_limit_extra=10.,
                             remaining_lower_bound=None):
    """Compatibility entry point: this copy has no hard passenger ride limit.

    Kept for external simulation adapters; do not call the remaining-time reader.
    """
    return None


class RouteProblem:
    def __init__(self, tasks, orders, origin, capacity, travel, *, current_station=None,
                 first_station=None, preserve_order=False, relaxed=None,
                 wait_limit=20., stop_minutes=.5,
                 confirmation_minutes=1., time_limit=.1, occupancy_threshold=30,
                 wait_weight=20., ride_weight=1., ride_double_weight=100., overload_weight=10.,
                 ride_penalty_mode='quadratic', ride_normalization_minutes=5.,
                 base_wait_weight=1., base_ride_weight=1., ride_tolerance_minutes=3.,
                 ride_tolerance_factor=1.5, ride_double_extra_minutes=5.,
                 random_starts=8, greedy_width=3, random_seed=0, distance=None,
                 protect_old_riders=False, ride_limit_factor=3., ride_limit_extra=10.,
                 old_wait_limit=15.):
        self.started = time.monotonic()
        limits = (wait_limit, stop_minutes, confirmation_minutes,
                  time_limit, occupancy_threshold, wait_weight, ride_weight, ride_double_weight, overload_weight,
                  base_wait_weight, base_ride_weight, ride_tolerance_minutes,
                  ride_tolerance_factor, ride_double_extra_minutes, ride_normalization_minutes)
        if any(not math.isfinite(float(x)) or x < 0 for x in limits) or time_limit <= 0:
            raise RouteUnavailable('路线参数无效')
        if not 1 <= ride_tolerance_factor <= 2 or ride_double_extra_minutes < ride_tolerance_minutes:
            raise RouteUnavailable('乘车容忍区间无效')
        if ride_penalty_mode not in ('linear', 'quadratic') or ride_normalization_minutes <= 0:
            raise RouteUnavailable('乘车罚分曲线或归一化分钟无效')
        # Legacy admission-cap arguments are accepted for caller compatibility,
        # but ignored in this copy. Waiting and riding remain soft costs.
        for value, low, high in ((random_starts, 0, 1000), (greedy_width, 1, 100), (random_seed, 0, 2147483647)):
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise RouteUnavailable('启发式搜索参数无效')
        if capacity is not None and (isinstance(capacity, bool) or int(capacity) != capacity or capacity < 0):
            raise RouteUnavailable('车辆实际载客上限无效')
        if isinstance(occupancy_threshold, bool) or int(occupancy_threshold) != occupancy_threshold:
            raise RouteUnavailable('运营人数阈值必须是非负整数')
        self.deadline = min(self.started + time_limit, candidate_deadline.get() or float('inf'))
        self.tasks, self.orders = deepcopy(tasks), {str(k): dict(v) for k, v in orders.items()}
        self.origin, self.capacity, self.travel, self.distance = tuple(origin), capacity, travel, distance or travel
        self.wait_limit = wait_limit
        self.stop_minutes, self.confirmation_minutes, self.threshold = stop_minutes, confirmation_minutes, occupancy_threshold
        self.weights = (wait_weight, ride_weight, ride_double_weight, overload_weight)
        self.base_weights = (base_wait_weight, base_ride_weight)
        self.ride_penalty_mode, self.ride_normalization_minutes = ride_penalty_mode, ride_normalization_minutes
        self.ride_tolerance_minutes, self.ride_tolerance_factor = ride_tolerance_minutes, ride_tolerance_factor
        self.ride_double_extra_minutes = ride_double_extra_minutes
        self.random_starts, self.greedy_width, self.rng = random_starts, greedy_width, random.Random(random_seed)
        self.preserve_order = preserve_order
        expected = set()
        for oid, row in self.orders.items():
            if row.get('pending_call'):
                if row['onboard'] or row.get('count', 0) != 0:
                    raise RouteUnavailable('未知站杆订单不能虚构载客人数或已上车状态')
                expected.add((oid, 'station_call'))
            else:
                if isinstance(row['count'], bool) or not isinstance(row['count'], int) or row['count'] < 1:
                    raise RouteUnavailable('乘车人数无效')
                if capacity is not None and row['count'] > capacity:
                    raise RouteUnavailable('单笔订单人数超过车辆实际容量')
                expected.add((oid, 'dropoff'))
                if not row['onboard']:
                    expected.add((oid, 'pickup'))
                if row.get('direct') is None or not math.isfinite(row['direct']) or row['direct'] <= 0:
                    raise RouteUnavailable('缺少有效的上下车站直达时间')
            clock = row.get('boarded') if row['onboard'] else row.get('ready')
            if clock is None or not math.isfinite(float(clock)) or (row['onboard'] and clock > 0):
                raise RouteUnavailable('订单时间基准无效')
        seen = [(str(t['order_id']), t['type']) for t in self.tasks if t['type'] != 'visit']
        if set(seen) != expected or len(seen) != len(expected):
            raise RouteUnavailable('未完成任务缺失或重复')
        self.initial_onboard = {k for k, v in self.orders.items() if v['onboard']}
        self.initial_load = sum(self.orders[k]['count'] for k in self.initial_onboard)
        if capacity is not None and self.initial_load > capacity:
            raise RouteUnavailable('车辆当前载客人数超过实际容量')
        self.indices = tuple(range(len(self.tasks)))
        self.keys = [station_key(t) for t in self.tasks]
        self.points = [tuple(t['location']) for t in self.tasks]
        self.oid = [str(t['order_id']) for t in self.tasks]
        self.kinds = [t['type'] for t in self.tasks]
        self.sequence = [t.get('sequence', i) for i, t in enumerate(self.tasks)]
        self.current = {i for i, t in enumerate(self.tasks) if t.get('current')}
        self.first = {i for i, t in enumerate(self.tasks) if str(t['station_id']) == str(first_station)
                      and (t['type'] != 'dropoff' or self.orders[str(t['order_id'])]['onboard'])}
        if first_station is not None and not self.first:
            raise RouteUnavailable('指定下一站必须先完成其他上车任务')
        self.new = {i for i in self.indices if self.orders.get(self.oid[i], {}).get('new')}
        self.delta = [self.orders.get(self.oid[i], {}).get('count', 0) *
                      (1 if kind == 'pickup' else -1 if kind == 'dropoff' else 0)
                      for i, kind in enumerate(self.kinds)]
        self.time_cache, self.distance_cache = {}, {}


    def expired(self):
        return time.monotonic() >= self.deadline

    def ride_thresholds(self, direct):
        # Exceeding either threshold affects only the route score.
        return (max(direct + self.ride_tolerance_minutes, self.ride_tolerance_factor * direct),
                max(direct + self.ride_double_extra_minutes, 2 * direct))

    def ride_penalty(self, duration, direct):
        threshold, severe = self.ride_thresholds(direct)
        excess = max(duration - threshold, 0.)
        if self.ride_penalty_mode == 'quadratic':
            # Minute-equivalent convex cost; avoid amplifying tiny direct trips.
            return self.weights[1] * excess ** 2 / max(direct, self.ride_normalization_minutes)
        return self.weights[1] * excess + self.weights[2] * max(duration - severe, 0.)


    def leg(self, left, right, distance=False):
        if left is None and right in self.current:
            return 0.
        a, b = self.origin if left is None else self.points[left], self.points[right]
        if a == b:
            return 0.
        cache = self.distance_cache if distance else self.time_cache
        if (a, b) not in cache:
            value = float((self.distance if distance else self.travel)(a, b))
            if not math.isfinite(value) or value < 0:
                raise RouteUnavailable('道路行驶时间或距离不可用')
            cache[a, b] = value
        return cache[a, b]

    def eligible(self, i, remaining, onboard, load, preserve=False, sequence_checked=False):
        if remaining & self.current and i not in self.current:
            return False
        if remaining & self.first and i not in self.first and i not in self.current:
            return False
        if not sequence_checked and (preserve or self.preserve_order) and any(self.sequence[j] < self.sequence[i] for j in remaining):
            return False
        kind, oid = self.kinds[i], self.oid[i]
        if kind == 'dropoff' and oid not in onboard:
            return False
        if kind == 'pickup' and oid in onboard:
            return False
        after = load + self.delta[i]
        if after < 0 or (self.capacity is not None and after > self.capacity):
            return False
        return not (kind == 'station_call' and self.orders[oid].get('require_space')
                    and self.capacity is not None and after >= self.capacity)

    def construct(self, indices=None, *, preserve=False, width=1):
        remaining = set(self.indices if indices is None else indices)
        onboard, load, previous, route = set(self.initial_onboard), self.initial_load, None, []
        while remaining:
            if self.expired():
                return None
            choices = sorted(remaining)
            if preserve or self.preserve_order:
                # Check the sequence group once, not once per remaining task.
                # Baseline scoring must not turn into a cubic sorting search.
                first_sequence = min(self.sequence[i] for i in choices)
                choices = [i for i in choices if self.sequence[i] == first_sequence]
            available = [i for i in choices if self.eligible(i, remaining, onboard, load,
                                                            sequence_checked=True)]
            if not available:
                return None
            # Preserve an existing sequence exactly, except interchangeable actions
            # in the same sequence group; otherwise use real road distance.
            available.sort(key=(lambda i: i) if preserve else
                           (lambda i: (self.leg(previous, i, distance=True), self.sequence[i], i)))
            i = available[0] if width == 1 else self.rng.choice(available[:width])
            route.append(i)
            remaining.remove(i)
            load += self.delta[i]
            if self.kinds[i] == 'pickup':
                onboard.add(self.oid[i])
            elif self.kinds[i] == 'dropoff':
                onboard.remove(self.oid[i])
            previous = i
        return tuple(route)

    def evaluate(self, route, *, details=False):
        """Replay every stop; return None for hard infeasibility, never soft excess."""
        if route is None or len(route) != len(self.indices) or set(route) != set(self.indices):
            return None
        onboard, load = set(self.initial_onboard), self.initial_load
        boarding = {k: self.orders[k]['boarded'] for k in onboard}
        remaining = set(route)
        clock = driving_minutes = passenger_excess = ride_excess = ride_double_excess = overload = 0.
        passenger_wait_time = passenger_ride_time = 0.
        ride_cost = ride_quadratic = 0.
        previous, steps, violations, load_rows = None, [], {}, []
        for i in route:
            # No expensive eligibility scan here; each hard constraint is checked
            # directly, keeping route evaluation linear except sequence validation.
            if remaining & self.current and i not in self.current:
                return None
            if remaining & self.first and i not in self.first and i not in self.current:
                return None
            if self.preserve_order and previous is not None and self.sequence[previous] > self.sequence[i]:
                return None
            different_visit = previous is not None and self.keys[previous] != self.keys[i]
            if previous is not None:
                clock += self.confirmation_minutes if self.kinds[previous] == 'station_call' else 0.
                if different_visit:
                    clock += self.stop_minutes
            driving = different_visit or (previous is None and i not in self.current and self.origin != self.points[i])
            if driving:
                excess = max(load - self.threshold, 0)
                overload += excess
                if details and excess:
                    load_rows.append(dict(from_station_id=None if previous is None else self.tasks[previous]['station_id'],
                                          to_station_id=self.tasks[i]['station_id'], count=load, excess=excess))
            leg_minutes = self.leg(previous, i)
            driving_minutes += leg_minutes
            clock += leg_minutes
            arrival = clock
            oid, kind = self.oid[i], self.kinds[i]
            row = self.orders.get(oid, {})
            if kind in ('pickup', 'station_call'):
                clock = max(clock, row['ready'])
                excess = max(arrival - row['ready'] - self.wait_limit, 0.)
                passenger_excess += (1 if row.get('pending_call') else row['count']) * excess
                # Unknown calls carry one waiting promise, never a fictitious rider.
                passenger_wait_time += (1 if row.get('pending_call') else row['count']) * max(clock - row['ready'], 0.)
                if details:
                    violations.setdefault(oid, {})['wait'] = excess
            if kind == 'pickup':
                if oid in onboard:
                    return None
                onboard.add(oid)
                boarding[oid] = clock
            elif kind == 'dropoff':
                if oid not in onboard:
                    return None
                # boarding contains the original negative time offset for riders
                # already onboard: elapsed travel must never reset on replanning.
                ride_minutes = clock - boarding[oid]
                passenger_ride_time += row['count'] * ride_minutes
                onboard.remove(oid)
                ride_threshold, double_threshold = self.ride_thresholds(row['direct'])
                excess = max(ride_minutes - double_threshold, 0.)
                ride_double_excess += row['count'] * excess
                ride_excess += row['count'] * max(ride_minutes - ride_threshold, 0.)
                ride_quadratic += row['count'] * max(ride_minutes - ride_threshold, 0.) ** 2 / max(
                    row['direct'], self.ride_normalization_minutes)
                ride_cost += row['count'] * self.ride_penalty(ride_minutes, row['direct'])
                if details:
                    violations.setdefault(oid, {})['ride_double'] = excess
                    violations[oid]['ride'] = max(ride_minutes - ride_threshold, 0.)
            load += self.delta[i]
            if load < 0 or (self.capacity is not None and load > self.capacity):
                return None
            if kind == 'station_call' and row.get('require_space') and self.capacity is not None and load >= self.capacity:
                return None
            if details:
                steps.append(dict(self.tasks[i], time=clock, arrival=arrival, load=load))
            remaining.remove(i)
            previous = i
        if onboard:
            return None
        if previous is not None:
            clock += self.stop_minutes + (self.confirmation_minutes if self.kinds[previous] == 'station_call' else 0.)
        penalties = (passenger_excess, ride_excess, ride_double_excess, overload)
        objective = (driving_minutes + self.base_weights[0] * passenger_wait_time
                     + self.base_weights[1] * passenger_ride_time
                     + self.weights[0] * passenger_excess + ride_cost + self.weights[3] * overload)
        if not details:
            return objective
        return dict(steps=steps, completion=clock, driving_time=driving_minutes, objective=objective,
                    penalties=dict(zip(('passenger_wait', 'ride', 'ride_double', 'overload'), penalties),
                                   passenger_wait_time=passenger_wait_time, passenger_ride_time=passenger_ride_time,
                                   ride_quadratic=ride_quadratic),
                    ride_penalty_mode=self.ride_penalty_mode, ride_penalty_cost=ride_cost,
                    violations=[dict(order_id=k, **v) for k, v in violations.items() if max(v.values()) > 1e-5],
                    overload_segments=load_rows, optimal=False,
                    method='heuristic')


def insertions(old, new):
    """Enumerate all paired pickup/dropoff positions, preserving old order."""
    if len(new) == 1:
        for i in range(len(old) + 1):
            yield old[:i] + new + old[i:]
    elif len(new) == 2:
        for i in range(len(old) + 1):
            pickup = old[:i] + new[:1] + old[i:]
            for j in range(i + 1, len(pickup) + 1):
                yield pickup[:j] + new[1:] + pickup[j:]


def insertion_transition(problem, left, right):
    """Travel and service between actions, including final-stop service."""
    service = 0.
    if left is not None:
        service += problem.confirmation_minutes if problem.kinds[left] == 'station_call' else 0.
        if right is None or problem.keys[left] != problem.keys[right]:
            service += problem.stop_minutes
    return service + (problem.leg(left, right) if right is not None else 0.)


def insertion_prefix(problem, route, deadline):
    """Estimate action times once for a partial route; no full objective replay."""
    clocks, boarding, previous, clock = [], {}, None, 0.
    for i in route:
        if time.monotonic() >= deadline:
            return None
        clock += insertion_transition(problem, previous, i)
        if problem.kinds[i] in ('pickup', 'station_call'):
            clock = max(clock, problem.orders[problem.oid[i]]['ready'])
        if problem.kinds[i] == 'pickup':
            boarding[problem.oid[i]] = clock
        clocks.append(clock)
        previous = i
    return clocks, boarding


def insertion_gaps(problem, route, task, limit, deadline, *, start=0):
    """Rank gaps cheaply; time/comfort excess affects rank, never feasibility."""
    prefix = insertion_prefix(problem, route, deadline)
    if prefix is None:
        return []
    clocks, boarding = prefix
    kind, oid = problem.kinds[task], problem.oid[task]
    row = problem.orders.get(oid, {})
    count = 1 if row.get('pending_call') else row.get('count', 0)

    def phase(i):
        return 0 if i in problem.current else 1 if i in problem.first else 2

    ranked, same_stop = [], []
    for gap in range(start, len(route) + 1):
        if time.monotonic() >= deadline:
            return []
        left = route[gap - 1] if gap else None
        right = route[gap] if gap < len(route) else None
        # Only frozen-prefix and explicit sequence rules exclude a gap here.
        # Capacity and all other hard constraints are checked on the full route.
        if ((left is not None and phase(left) > phase(task)) or
                (right is not None and phase(task) > phase(right))):
            continue
        if problem.preserve_order and (
                (left is not None and problem.sequence[left] > problem.sequence[task]) or
                (right is not None and problem.sequence[task] > problem.sequence[right])):
            continue
        arrival = (clocks[gap - 1] if gap else 0.) + insertion_transition(problem, left, task)
        begin = max(arrival, row['ready']) if kind in ('pickup', 'station_call') else arrival
        score = (problem.leg(left, task)
                 + (problem.leg(task, right) - problem.leg(left, right) if right is not None else 0.))
        if kind in ('pickup', 'station_call'):
            score += problem.base_weights[0] * count * max(begin - row['ready'], 0.)
            score += problem.weights[0] * count * max(arrival - row['ready'] - problem.wait_limit, 0.)
        elif kind == 'dropoff':
            boarded = boarding.get(oid, row.get('boarded'))
            if boarded is not None:
                score += problem.base_weights[1] * count * (begin - boarded)
                score += count * problem.ride_penalty(begin - boarded, row['direct'])
        item = (score, gap)
        ranked.append(item)
        if ((left is not None and problem.keys[left] == problem.keys[task]) or
                (right is not None and problem.keys[right] == problem.keys[task])):
            same_stop.append(item)
    if not ranked:
        return []
    # Reserve diverse positions before filling by score. A larger shortlist
    # contains the smaller one, so one expansion really adds new candidates.
    ranked.sort()
    selected = []

    def include(gap):
        if gap not in selected and len(selected) < limit:
            selected.append(gap)

    include(ranked[0][1])
    if same_stop:
        include(min(same_stop)[1])
    include(min(gap for _, gap in ranked))
    include(max(gap for _, gap in ranked))
    for _, gap in ranked:
        include(gap)
        if len(selected) == limit:
            break
    return selected


def limited_insertions(problem, old, new, limit, deadline):
    """At most limit squared complete routes, without scanning all pairs."""
    if len(new) not in (1, 2):
        return
    for pickup_gap in insertion_gaps(problem, old, new[0], limit, deadline):
        if time.monotonic() >= deadline:
            return
        route = old[:pickup_gap] + new[:1] + old[pickup_gap:]
        if len(new) == 1:
            yield route
            continue
        for dropoff_gap in insertion_gaps(problem, route, new[1], limit, deadline, start=pickup_gap + 1):
            if time.monotonic() >= deadline:
                return
            yield route[:dropoff_gap] + new[1:] + route[dropoff_gap:]


def evaluate_current(*args, **kwargs):
    """Score the actual current sequence; do not improve the selection baseline."""
    # Preserve the existing scoring entry point and legacy keyword compatibility.
    kwargs['protect_old_riders'] = False
    problem = RouteProblem(*args, **kwargs)
    route = problem.construct(preserve=True)
    result = problem.evaluate(route, details=True)
    if result is None:
        if problem.expired():
            raise RouteTimeout('当前路线评分超时')
        raise RouteUnavailable('当前执行路线不满足硬约束，无法作为统一成本基线')
    result.update(method='current_route', operator='current', optimal=False, evaluations=1)
    return result


def coalesced_pickups(problem, route):
    """Try one visit per pickup station; full replay may reject capacity/locks.

    Try both delivery directions for a pooled pair, without factorial search.
    Only identical physical stations qualify; full replay validates every move.
    """
    if route is None:
        return
    groups = {}
    for i in route:
        if problem.kinds[i] == 'pickup':
            groups.setdefault(problem.keys[i], []).append(i)
    for group in groups.values():
        if problem.expired():
            return
        if len(group) > 1:
            others = set(group[1:])
            pooled = tuple(j for i in route if i not in others
                           for j in (group if i == group[0] else (i,)))
            yield pooled
            orders = {problem.oid[i] for i in group}
            dropoffs = [i for i in pooled if problem.kinds[i] == 'dropoff' and problem.oid[i] in orders]
            if len(dropoffs) > 1:
                reversed_dropoffs = iter(reversed(dropoffs))
                positions = set(dropoffs)
                yield tuple(next(reversed_dropoffs) if i in positions else i for i in pooled)


def solve_route(tasks, orders, origin, capacity, travel, *, current_station=None,
                first_station=None, preserve_order=False, relaxed=None,
                wait_limit=20., stop_minutes=.5, confirmation_minutes=1., time_limit=.1,
                occupancy_threshold=30, wait_weight=20., ride_weight=1., ride_double_weight=100., overload_weight=10., random_starts=8,
                ride_penalty_mode='quadratic', ride_normalization_minutes=5.,
                base_wait_weight=1., base_ride_weight=1., ride_tolerance_minutes=3.,
                ride_tolerance_factor=1.5, ride_double_extra_minutes=5.,
                greedy_width=3, random_seed=0, distance=None,
                protect_old_riders=False, ride_limit_factor=3., ride_limit_extra=10.,
                old_wait_limit=15.):
    # Retain the existing public route-sort entry point and result dictionary.
    problem = RouteProblem(tasks, orders, origin, capacity, travel,
                           current_station=current_station, first_station=first_station,
                           preserve_order=preserve_order, relaxed=relaxed,
                           wait_limit=wait_limit, stop_minutes=stop_minutes, confirmation_minutes=confirmation_minutes,
                           time_limit=time_limit, occupancy_threshold=occupancy_threshold,
                           wait_weight=wait_weight, ride_weight=ride_weight, ride_double_weight=ride_double_weight, overload_weight=overload_weight,
                           base_wait_weight=base_wait_weight, base_ride_weight=base_ride_weight,
                           ride_penalty_mode=ride_penalty_mode, ride_normalization_minutes=ride_normalization_minutes,
                           ride_tolerance_minutes=ride_tolerance_minutes, ride_tolerance_factor=ride_tolerance_factor,
                           ride_double_extra_minutes=ride_double_extra_minutes,
                           random_starts=random_starts, greedy_width=greedy_width,
                           random_seed=random_seed, distance=distance,
                           protect_old_riders=protect_old_riders,
                           ride_limit_factor=ride_limit_factor, ride_limit_extra=ride_limit_extra,
                           old_wait_limit=old_wait_limit)
    best, best_cost, best_key, best_operator = None, float('inf'), None, None
    evaluated, seen, operators = 0, {}, {}

    def offer(route, operator):
        nonlocal best, best_cost, best_key, best_operator, evaluated
        if route is None:
            return False
        if route in seen:
            return seen[route]
        if problem.expired():
            return False
        cost = problem.evaluate(route)
        seen[route] = cost is not None
        evaluated += 1
        operators[operator] = operators.get(operator, 0) + 1
        if cost is None:
            return False
        if cost > best_cost + 1e-7:
            return True
        # Stable old-task ordering breaks equal-cost ties only.
        old = [i for i in route if i not in problem.new and 'sequence' in problem.tasks[i]]
        changes = sum(problem.sequence[a] > problem.sequence[b] for k, a in enumerate(old) for b in old[k + 1:])
        key = (changes, route)
        if cost < best_cost - 1e-7 or best_key is None or key < best_key:
            best, best_cost, best_key, best_operator = route, cost, key, operator
        return True

    # Always retain the executable incumbent if available. For a new order this
    # also considers simple append; operator 2 adapts its breadth to route size.
    for seed, operator in ((problem.construct(preserve=True), 'current'),
                           (problem.construct(), 'distance_greedy')):
        offer(seed, operator)
        for route in coalesced_pickups(problem, seed):
            offer(route, 'same_station_pickup')
    new = tuple(sorted(problem.new, key=lambda i: (problem.kinds[i] == 'dropoff', i)))
    old_indices = set(problem.indices) - problem.new
    old = problem.construct(old_indices, preserve=True)
    insertion_end = problem.started + .65 * (problem.deadline - problem.started)
    if old is not None and new:
        limit = None if len(old) <= 20 else 6 if len(old) <= 60 else 4
        candidates = (insertions(old, new) if limit is None else
                      limited_insertions(problem, old, new, limit, insertion_end))
        insertion_feasible = False
        for route in candidates:
            if time.monotonic() >= insertion_end:
                break
            feasible = offer(route, 'ordered_insertion')
            insertion_feasible = insertion_feasible or feasible
        # A failed shortlist is not a proof of infeasibility. Expand once,
        # keeping the same operator deadline and deduplicating scored routes.
        if limit is not None and not insertion_feasible and time.monotonic() < insertion_end:
            for route in limited_insertions(problem, old, new, limit * 2, insertion_end):
                if time.monotonic() >= insertion_end:
                    break
                offer(route, 'ordered_insertion_expanded')

    # Deterministic greedy old route first; randomized nearest-k routes next.
    # Short routes get full insertion enumeration; long routes get bounded
    # random samples. Each sample is validated by the identical route scorer.
    for attempt in range(problem.random_starts):
        if problem.expired():
            break
        width = 1 if attempt == 0 else problem.greedy_width
        if not new:
            offer(problem.construct(width=width), 'randomized_greedy')
            continue
        base = problem.construct(old_indices, width=width)
        if base is None:
            continue
        if len(base) <= 24:
            for route in insertions(base, new):
                if problem.expired():
                    break
                offer(route, 'greedy_reinsert')
        else:
            for _ in range(32):
                if problem.expired():
                    break
                i = problem.rng.randrange(len(base) + 1)
                route = base[:i] + new[:1] + base[i:]
                if len(new) == 2:
                    j = problem.rng.randrange(i + 1, len(route) + 1)
                    route = route[:j] + new[1:] + route[j:]
                elif len(new) != 1:
                    break
                offer(route, 'greedy_reinsert')
    if best is None:
        if problem.expired():
            raise RouteTimeout('启发式搜索达到时限，尚未找到完整可行路线')
        raise RouteUnavailable('启发式算子未找到完整可行路线（不代表模型不可行）')
    result = problem.evaluate(best, details=True)
    result.update(operator=best_operator, evaluations=evaluated, operator_evaluations=operators,
                  search_timed_out=problem.expired())
    return result
