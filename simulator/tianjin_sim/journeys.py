"""按实际驶入道路边计算里程、乘车轨迹；不以最终计划代替已发生的行驶。"""
from .scenario import RoadGraph, km, minute


def clip_segments(segments, nodes, start, end):
    """截取时间区间内的实际路段，包括截止时刻只走了一部分的道路边。"""
    clipped = []
    for _, departed, arrived, a, b in segments:
        lo, hi = max(start, departed), min(end, arrived)
        if hi <= lo or arrived <= departed:
            continue
        p, q = nodes[str(a)], nodes[str(b)]
        f0, f1 = (lo-departed)/(arrived-departed), (hi-departed)/(arrived-departed)
        point = lambda f: [p[0]+(q[0]-p[0])*f, p[1]+(q[1]-p[1])*f]
        clipped.append({'points': [point(f0), point(f1)], 'distance_km': km(p, q)*(f1-f0)})
    return clipped


def mileage_report(buses, trajectories, nodes, start, end):
    """车均总里程含零里程车辆；每车小时均里程分母含空闲、候客与锁定时间。"""
    hours = max(0, end-start)/60
    measured = []
    for bus in buses:
        segments = trajectories.get(str(bus['id']), trajectories.get(bus['id']))
        # 老文件完全没有轨迹时，不能把缺失信息当成零里程。
        distance = None if segments is None else sum(r['distance_km'] for r in clip_segments(segments, nodes, start, end))
        measured.append({'id': bus['id'], 'distance_km': distance,
                         'average_km_per_hour': distance/hours if hours and distance is not None else None})
    complete = all(b['distance_km'] is not None for b in measured)
    total = sum(b['distance_km'] for b in measured) if complete else None
    return {'buses': measured, 'total_distance_km': total,
            'average_distance_km': total/len(buses) if total is not None and buses else None,
            'operating_hours': hours}


def direct_route(scene, order, graph=None):
    """网约车基准：同一 OSM 路网和恒定速度下的最短直达路线，并非高德实时路线。"""
    graph = graph or RoadGraph(scene['graph'])
    stations = {s['id']: s for s in scene['days'][0]['stations']}
    length, path = graph.shortest(stations[order['pickup']]['node'], stations[order['dropoff']]['node'])
    return {'points': [graph.nodes[n] for n in path], 'distance_km': length,
            'minutes': length/scene['settings']['speed']*60}


def order_route(scene, day, order, at=None, graph=None):
    """输出一单直达路径及上车至下车/当前时刻的实际路径；未上车不伪造路径。"""
    end = minute(scene['settings']['end_time'])
    at = end if at is None else min(at, end)
    direct = direct_route(scene, order, graph)
    pickup = order.get('pickup_at')
    segments = day.get('trajectories', {}).get(str(order.get('vehicle')),
               day.get('trajectories', {}).get(order.get('vehicle')))
    status, actual, length = 'not_boarded', [], None
    if pickup is not None and pickup <= at:
        if segments is None:
            status = 'unavailable'
        else:
            dropoff = order.get('dropoff_at')
            until = min(at, dropoff) if dropoff is not None else at
            clipped = clip_segments(segments, scene['graph']['nodes'], pickup, until)
            actual = [r['points'] for r in clipped]
            length = sum(r['distance_km'] for r in clipped)
            status = 'completed' if dropoff is not None and dropoff <= at else 'partial'
    return {'order_id': order['id'], 'direct': direct, 'actual_segments': actual,
            'actual_distance_km': length, 'actual_status': status}


def refresh_mileage(scene, result):
    """旧结果读取时重算含末段的里程；磁盘原始记录保持不变。"""
    start, end = (minute(scene['settings'][key]) for key in ('start_time', 'end_time'))
    for day, source in zip(result['days'], scene['days']):
        day['mileage'] = mileage_report(source['buses'], day.get('trajectories', {}), scene['graph']['nodes'], start, end)
        indexed = {b['id']: b for b in day['mileage']['buses']}
        for bus in day.get('buses', []):
            bus.update(indexed.get(bus['id'], {}))
        for key in ('final', 'cutoff'):
            day.setdefault(key, {}).update({k: day['mileage'][k] for k in ('total_distance_km', 'average_distance_km')})
    if len(result['days']) == 1:
        result.setdefault('summary', {}).update({k: result['days'][0]['mileage'][k]
                                                 for k in ('total_distance_km', 'average_distance_km')})
    return result
