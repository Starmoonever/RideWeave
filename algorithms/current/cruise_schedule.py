"""Use the cruise solver for driver reorder, cancellation and scan boarding.

This adapter retains ScheduleLineItem IDs and the existing (rows, errors,
delete_ids) Python return contract. Public JSON is still produced by api_new.
"""
from datetime import datetime
import logging

from cruise_planner import LOCAL, RoadMetrics, solve_tasks, visits_from_result
from cruise_solver import RouteUnavailable
from db_client import is_pending_station_call
from express_dispatch import parse_position

logger = logging.getLogger(__name__)


class ScheduleActions(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.orders = {}
        self.error = None


def sequence_with_solver(stations, actions, start, capacity_reader, *, forced_first=None,
                         preserve_order=False):
    rows = {str(k): dict(v) for k, v in actions.orders.items()
            if int(v.get('order_status', 0)) in (0, 1, 2, 3) and v.get('status', 0) == 0}
    events, removed, sources = [], [], {id(s): s for s in stations}
    for station in stations:
        action = actions[id(station)]
        produced = False
        related = [v.strip() for v in (station.relateOrder or '').split(',') if v.strip()]
        for kind in ('dropoff', 'pickup'):
            for oid in sorted(action[kind]):
                if oid not in rows or oid in action['inactive']:
                    continue
                row = rows[oid]
                actual = 'station_call' if is_pending_station_call(row) else kind
                events.append(dict(type=actual, order_id=oid, station_id=station.stationId,
                                   location=parse_position(station.location), source_ids=[id(station)],
                                   sequence=station.sort or 0,
                                   current=station.stationStatus == 1 and
                                   (kind != 'dropoff' or int(row['order_status']) == 3)))
                produced = True
        has_current_action = any(e.get('current') and id(station) in e['source_ids'] for e in events)
        if not produced or (station.stationStatus == 1 and not has_current_action):
            if station.stationStatus == 1 or not related:
                events.append(dict(type='visit', order_id=None, station_id=station.stationId,
                                   location=parse_position(station.location), source_ids=[id(station)],
                                   sequence=station.sort or 0, current=station.stationStatus == 1,
                                   original_relate_order=station.relateOrder))
            elif station.id is not None:
                removed.append(station.id)
    car_id = next((s.carId for s in stations if s.carId is not None), None)
    if car_id is None:
        car_id = next((r.get('car_id') for r in rows.values() if r.get('car_id') is not None), None)
    try:
        if rows:
            info = capacity_reader(car_id) if car_id is not None else None
            if info is None:
                raise RouteUnavailable('缺少车辆容量，无法核对分段人数')
            capacity = info.get('hard_capacity')
        else:
            capacity = None
        vehicle = dict(location=list(start), hard_capacity=capacity)
        metrics = RoadMetrics()
        metrics.prepare([start, *[e['location'] for e in events],
                         *[r.get('pickup_location') for r in rows.values()]])
        if forced_first is not None and forced_first.stationStatus == 1:
            raise RouteUnavailable('不能将已到站记录指定为下一站')
        result = solve_tasks(events, rows, vehicle, datetime.now(LOCAL), metrics,
                             current_station=next((s.stationId for s in stations if s.stationStatus == 1), None),
                             first_station=forced_first.stationId if forced_first is not None else None,
                             preserve_order=preserve_order)
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        logger.warning('巡游路线调整不可行: %s', exc)
        actions.error = str(exc)
        return None, sorted(rows), list(dict.fromkeys(removed))
    emitted, output = set(), []
    for visit in visits_from_result(result):
        visit_sources = list(dict.fromkeys(i for e in visit['events'] for i in e['source_ids']))
        for source_id in visit_sources:
            source = sources[source_id]
            selected = [e for e in visit['events'] if source_id in e['source_ids']]
            item = source.model_copy(deep=True)
            item.id = source.id if source_id not in emitted else None
            if source_id in emitted:
                item.stationStatus = 0
                item.leave_time = None
            relations = []
            for event in selected:
                relations.extend(str(event.get('original_relate_order') or '').split(',')
                                 if event['type'] == 'visit' else [str(event['order_id'])])
            if item.stationStatus == 1:
                relations = (source.relateOrder or '').split(',') + relations
            item.relateOrder = ','.join(dict.fromkeys(v.strip() for v in relations if v.strip())) or None
            types = {e['type'] for e in selected if e['type'] != 'visit'}
            item.actionType = next(iter(types)) if len(types) == 1 else ('mixed' if types else None)
            output.append(item)
            emitted.add(source_id)
    return output, [], list(dict.fromkeys(removed))
