"""Adapt local simulation snapshots to the selected project's cruise heuristic.

The project owns the objective and constraints. The simulator supplies its road
matrix, passenger clocks and stop duration.
No production API, database or Redis is used by this adapter.
"""
from .algorithm_source import load_cruise_algorithm
from .diagnostics import describe
from .parameters import resolve_parameters
from functools import partial


class CruiseAlgorithm:
    def __init__(self, engine, roads):
        self.solver, self.config, self.source = load_cruise_algorithm()
        self.parameters = resolve_parameters('cruise_solver',engine.parameter_overrides,config=self.config)
        self.engine, self.roads = engine, roads
        # This algorithm assumes passengers are ready from order creation.
        for order in engine.orders.values():
            order['ready_at'] = order['request']
        from cruise_execution import evaluate_dispatch_candidates, solve_pair
        self.evaluate_candidates = evaluate_dispatch_candidates
        self.solve_pair = solve_pair
        self.routes = {}

    def prepare(self, vehicle, new_order=None, *, travel_cache=None):
        e, cfg = self.engine, self.config
        orders = [e.orders[oid] for oid in vehicle['orders']
                  if e.orders[oid]['state'] in ('assigned', 'onboard')]
        if new_order is not None:
            orders.append(new_order)
        # Remaining stop service is fixed, not a decision or hidden passenger wait.
        waiting_here = any(o['state'] != 'onboard' and o['ready_at'] > e.now
                           and e.stations[o['pickup']]['node'] == vehicle['node'] for o in orders)
        delay = max(0, vehicle['dwell_until'] - e.now) if not vehicle['leg'] and not waiting_here else 0
        clock = e.now + delay
        prior = {(t['order'], t['kind']): i for i, t in enumerate(vehicle['tasks'])}
        tasks, specs = [], {}
        for o in orders:
            onboard = o['state'] == 'onboard'
            oid = str(o['id'])
            specs[oid] = dict(count=o['passengers'], onboard=onboard,
                              ready=o['request'] - clock,
                              boarded=o['pickup_at'] - clock if onboard else None,
                              direct=o['direct'], new=o is new_order, pending_call=False)
            for kind in (['dropoff'] if onboard else ['pickup', 'dropoff']):
                station = e.stations[o[kind]]
                task = dict(order_id=oid, type=kind, station_id=station['id'], location=station['pos'],
                            current=not vehicle['leg'] and station['node'] == vehicle['node']
                            and (kind == 'pickup' or onboard))
                if (o['id'], kind) in prior:
                    task['sequence'] = prior[o['id'], kind]
                tasks.append(task)
        origin = e.position(vehicle)
        points = list(dict.fromkeys(tuple(p) for p in [origin, *[t['location'] for t in tasks]]))
        # One immutable time snapshot per dispatch, shared by baseline, augmented
        # routes and candidates. Never retain moving-position values next request.
        if travel_cache is None:
            travel_cache = {}
        for a in points:
            for b in points:
                if a != b and (a, b) not in travel_cache:
                    travel_cache[a, b] = self.roads.tau(a, b)
        parameters = {k: v for k, v in self.parameters.items() if k != 'dispatch_time_limit'}
        problem = dict(tasks=tasks, orders=specs, origin=origin, capacity=vehicle['capacity'],
                       travel=lambda a, b: 0.0 if tuple(a) == tuple(b) else travel_cache[tuple(a), tuple(b)],
                       stop_minutes=e.settings['stop_seconds'] / 60,
                       confirmation_minutes=cfg.CRUISE_CONFIRMATION_MINUTES, **parameters)
        return problem, delay

    def solve_prepared(self, prepared, baseline=False):
        problem, _ = prepared
        result = (self.solver.evaluate_current if baseline else self.solver.solve_route)(**problem)
        return result

    def solve(self, vehicle, new_order=None):
        self.engine.solve_calls += 1
        return self.solve_prepared(self.prepare(vehicle, new_order))

    @staticmethod
    def tasks(result):
        return [dict(order=int(step['order_id']), kind=step['type'], station=step['station_id'])
                for step in result['steps']]

    def choose(self, order):
        e = self.engine
        self.roads.refresh_positions()
        candidates, jobs, vehicles, calls = [], [], [], []
        empty_distances = {}
        travel_cache = {}
        for v in e.buses.values():
            if e.locked(v):
                e.reject_vehicle(v, 'locked', '已进入该车快线排班的提前锁定窗口')
                continue
            if not e.can_cruise(v):
                e.reject_vehicle(v, 'cruise_unavailable', '车辆状态：' + e.service_label(v))
                continue
            if order['passengers'] > v['capacity']:
                e.reject_vehicle(v, 'capacity', '本单人数超过车辆实际容量')
                continue
            try:
                augmented = self.prepare(v, order, travel_cache=travel_cache)
                baseline = self.prepare(v, travel_cache=travel_cache)
                idle = not baseline[0]['tasks'] and not baseline[0]['orders'] and not v['tasks']
                task = v['tasks'][0] if v['tasks'] else None
                origin = e.stations[task['station']]['node'] if task else None
                destination = e.stations[order['pickup']]
                distance = (e.graph.shortest(origin, destination['node'])[0] if origin is not None
                            else self.roads.tau(e.position(v), destination['pos']) * e.settings['speed'] / 60)
            except self.solver.RouteUnavailable as exc:
                e.reject_vehicle(v, 'solver_failure', str(exc))
                continue
            count = [0]
            calls.append(count)
            def evaluate(baseline, augmented, distance, vid, count, idle):
                def solve(prepared, current=False):
                    count[0] += 1
                    return self.solve_prepared(prepared, baseline=current)
                before, after = self.solve_pair(partial(solve, baseline, True), partial(solve, augmented, idle))
                after['optimal'] = before['optimal'] and after['optimal']
                return (round((after['objective'] - before['objective']) * 60, 6), distance, vid, after)
            if idle:
                empty_distances[len(jobs)] = (distance, v['id'])
            jobs.append(partial(evaluate, baseline, augmented, distance, v['id'], count, idle))
            vehicles.append(v)
        values, errors = self.evaluate_candidates(jobs, empty_distances, self.parameters['dispatch_time_limit'])
        e.solve_calls += sum(count[0] for count in calls)
        candidates = list(values.values())
        for i, exc in errors.items():
            e.reject_vehicle(vehicles[i], 'solver_failure', str(exc))
        if not candidates:
            return None, describe(e.attempt_rejections)
        _, _, vid, result = min(candidates, key=lambda row: row[:3])
        self.routes[vid] = (e.now, self.tasks(result))
        return vid, '已分配'

    def reorder(self, vehicle):
        saved = self.routes.pop(vehicle['id'], None)
        if saved is not None and saved[0] == self.engine.now:
            return saved[1]
        self.roads.refresh_positions()
        return self.tasks(self.solve(vehicle))

    def service(self, vehicle):
        """Execute this visit's ordered prefix, including any passenger wait.

        A later return to the same stop must not board those later passengers
        now. Charge one stop service duration after the whole visit, matching
        the solver rather than charging again after each waiting passenger.
        """
        e = self.engine
        while vehicle['tasks']:
            task = vehicle['tasks'][0]
            if e.stations[task['station']]['node'] != vehicle['node']:
                break
            o = e.orders[task['order']]
            if task['kind'] == 'pickup':
                if o['state'] != 'assigned':
                    raise RuntimeError('巡游路线出现无效上车动作')
                if o['ready_at'] > e.now + 1e-8:
                    vehicle['dwell_until'] = o['ready_at']
                    e.push(vehicle['dwell_until'], 'service', vehicle['id'])
                    return
                if vehicle['onboard'] + o['passengers'] > vehicle['capacity']:
                    raise RuntimeError('仿真检测到超过实际容量上限')
                o.update(state='onboard', pickup_at=e.now, reason='已上车')
                vehicle['onboard'] += o['passengers']
            else:
                if o['state'] != 'onboard':
                    raise RuntimeError('巡游路线出现先下后上')
                o.update(state='completed', dropoff_at=e.now, reason='已抵达终点')
                o['delay'] = max(0, e.now - o['pickup_at'] - o['direct'])
                vehicle['onboard'] -= o['passengers']
                vehicle['orders'].remove(o['id'])
            vehicle['tasks'].pop(0)
        vehicle['dwell_until'] = e.now + e.settings['stop_seconds'] / 60
        if vehicle['tasks']:
            if vehicle['dwell_until'] > e.now:
                e.push(vehicle['dwell_until'], 'service', vehicle['id'])
            else:
                e.advance(vehicle)
