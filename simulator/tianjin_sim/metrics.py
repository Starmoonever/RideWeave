"""实验指标：人数加权乘车延迟、订单候车、接单率、时间加权载客和派单耗时。"""
import math

METRIC_VERSION = 6
WAIT_BASIS = '订单候车 = max(0, 实际上车时间 - 匹配成功时间)；平均值为已上车且有匹配记录订单的候车总分钟 / 这些订单数，每单等权'


def station_arrival(order):
    """到站时刻来自仿真记录；旧结果可用下单时刻加步行时长还原。"""
    if order.get('ready_at') is not None:
        return order['ready_at']
    if order.get('request') is not None and order.get('walk') is not None:
        return order['request'] + order['walk']
    return None


def station_wait(order):
    """已上车乘客的站点候车时长（分钟）；负值归零，缺记录留空。"""
    ready = station_arrival(order)
    pickup = order.get('pickup_at')
    return max(0, pickup-ready) if pickup is not None and ready is not None else None


def assignment_wait(order):
    """每单匹配成功到上车的分钟数；未上车或无匹配记录留空，负值归零。"""
    assigned, pickup = order.get('assigned_at'), order.get('pickup_at')
    return max(0, pickup-assigned) if assigned is not None and pickup is not None else None


def metrics(orders, at=None):
    def happened(order, key):
        value = order.get(key)
        return value is not None and (at is None or value <= at)

    completed = [o for o in orders if happened(o, 'dropoff_at')]
    accepted = [o for o in orders if happened(o, 'assigned_at')]
    boarded = [o for o in orders if happened(o, 'pickup_at')]
    waited = [o for o in boarded if assignment_wait(o) is not None]
    delayed = [o for o in completed if o.get('pickup_at') is not None]
    people = sum(o['passengers'] for o in completed)
    delay_people = sum(o['passengers'] for o in delayed)
    delay_sum = sum(o['passengers'] * max(0, o['dropoff_at']-o['pickup_at']-o['direct']) for o in delayed)
    order_wait_sum = sum(assignment_wait(o) for o in waited)
    total = len(orders)
    return dict(total=total, completed=len(completed), accepted=len(accepted),
                acceptance_rate=len(accepted)/total if total else None,
                completion_rate=len(completed)/total if total else None,
                completed_passengers=people, delay_passengers=delay_people,
                boarded_passengers=sum(o['passengers'] for o in boarded),
                delay_sum=delay_sum,
                average_delay=delay_sum/delay_people if delay_people else None,
                waited_orders=len(waited), order_wait_sum=order_wait_sum,
                average_order_wait=order_wait_sum/len(waited) if waited else None,
                accepted_unfinished=len([o for o in accepted if not happened(o, 'dropoff_at')]),
                unfinished=total-len(completed))


def refresh_wait_metrics(result):
    """读取旧结果时只重算候车统计，不改磁盘记录、派单结果或车辆轨迹。"""
    if result.get('metric_version') == METRIC_VERSION:
        return result

    def update(summary, orders, at=None):
        measured = metrics(orders, at)
        for key in ('average_wait', 'wait_sum', 'wait_passengers'):
            summary.pop(key, None)
        for key in ('boarded_passengers', 'waited_orders', 'order_wait_sum', 'average_order_wait'):
            summary[key] = measured[key]

    result.setdefault('source_metric_version', result.get('metric_version'))
    for day in result['days']:
        orders = day['orders']
        for order in orders:
            order['wait'] = assignment_wait(order)
        for key in ('final', 'cutoff'):
            if key in day:
                update(day[key], orders)
        for kind, summary in day.get('by_type', {}).items():
            update(summary, [o for o in orders if (str(o.get('order_Type')) == '3') == (kind == 'express')])
        for frame in day.get('frames', []):
            for key in ('metrics', 'within_hours'):
                if key in frame:
                    update(frame[key], orders, frame['time'])
            frame['metric_version'] = METRIC_VERSION
        day['metric_version'] = METRIC_VERSION
    summary = result.setdefault('summary', {})
    update(summary, [o for day in result['days'] for o in day['orders']])
    summary['wait_basis'] = WAIT_BASIS
    result['metric_version'] = METRIC_VERSION
    return result


def passenger_minutes(orders, start, end, vehicle=None):
    total = 0.0
    for o in orders:
        pickup = o.get('pickup_at')
        if pickup is None or (vehicle is not None and o.get('vehicle') != vehicle):
            continue
        dropoff = o.get('dropoff_at')
        total += o['passengers'] * max(0, min(end, dropoff if dropoff is not None else end)-max(start, pickup))
    return total


def occupancy(orders, buses, start, end):
    """分母包含所有配置车辆的营业时间，包括空驶、停站、锁定及无任务时段。"""
    duration = max(0, end-start)
    vehicle_minutes = len(buses)*duration
    carried = passenger_minutes(orders, start, end)
    seat_minutes = sum(v['capacity'] for v in buses)*duration
    return dict(passenger_minutes=carried, vehicle_minutes=vehicle_minutes,
                average_onboard=carried/vehicle_minutes if vehicle_minutes else None,
                seat_utilization=carried/seat_minutes if seat_minutes else None)


def occupancy_report(orders, buses, start, end):
    hourly = []
    cursor = start
    while cursor < end:
        stop = min(end, (math.floor(cursor/60)+1)*60)
        hourly.append(dict(start=cursor, end=stop, **occupancy(orders, buses, cursor, stop),
                           buses=[dict(id=v['id'], average_onboard=passenger_minutes(orders, cursor, stop, v['id'])/(stop-cursor))
                                  for v in buses]))
        cursor = stop
    duration = end-start
    per_bus = [dict(id=v['id'], capacity=v['capacity'],
                    passenger_minutes=passenger_minutes(orders, start, end, v['id']),
                    average_onboard=passenger_minutes(orders, start, end, v['id'])/duration if duration > 0 else None)
               for v in buses]
    return dict(**occupancy(orders, buses, start, end), hourly=hourly, buses=per_bus)


def runtime_metrics(attempts):
    elapsed = sum(a['elapsed_ms'] for a in attempts)
    values = sorted(a['elapsed_ms'] for a in attempts)
    return dict(dispatch_calls=len(attempts), dispatch_total_ms=elapsed,
                average_runtime_ms=elapsed/len(attempts) if attempts else None,
                p95_runtime_ms=values[max(0, math.ceil(len(values)*.95)-1)] if values else None)
