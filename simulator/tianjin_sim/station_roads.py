"""Attach real stations to road segments without moving them to distant intersections."""
import math

from .scenario import km, inside


def attach_stations(raw, stations, polygon):
    nodes = {str(k): list(v) for k, v in raw['nodes'].items()}
    directed = {tuple(edge) for edge in raw['edges']}
    edges = sorted({tuple(sorted(edge)) for edge in directed})
    groups, assignments = {}, {}
    next_node = max(map(int, nodes)) + 1
    for index, station in enumerate(stations):
        if station.source_station_id is None:
            continue
        pos = station.pos
        scale = math.cos(math.radians(pos[1]))
        best = None
        for a, b in edges:
            pa, pb = nodes[str(a)], nodes[str(b)]
            dx, dy = (pb[0]-pa[0])*scale, pb[1]-pa[1]
            length = dx*dx+dy*dy
            if length == 0:
                continue
            fraction = max(0., min(1., ((pos[0]-pa[0])*scale*dx+(pos[1]-pa[1])*dy)/length))
            projected = [pa[i]+fraction*(pb[i]-pa[i]) for i in (0, 1)]
            if not inside(projected, polygon):
                continue
            candidate = (km(pos, projected), a, b, fraction, projected)
            if best is None or candidate[:4] < best[:4]:
                best = candidate
        if best is None or best[0] > .25:
            raise ValueError(f'数据库站点 {station.source_station_id}“{station.name}”距可行驶道路超过 250 米，请核对坐标系或扩大选区；未跳过该站点')
        distance, a, b, fraction, projected = best
        if fraction <= 1e-10:
            node = a
        elif fraction >= 1-1e-10:
            node = b
        else:
            # Keep nearby stops distinct. Exactly coincident points share a road node,
            # but their database IDs and station records are never merged.
            group = groups.setdefault((a, b), [])
            same = next((n for t, n in group if abs(t-fraction) < 1e-10), None)
            node = same if same is not None else next_node
            if same is None:
                next_node += 1
                nodes[str(node)] = projected
                group.append((fraction, node))
        assignments[index] = (node, distance*1000)
    for (a, b), group in groups.items():
        sequence = [a] + [n for _, n in sorted(group)] + [b]
        if (a, b) in directed:
            directed.remove((a, b))
            directed.update(zip(sequence, sequence[1:]))
        if (b, a) in directed:
            directed.remove((b, a))
            directed.update(zip(sequence[::-1], sequence[-2::-1]))
    graph = {**raw, 'nodes': nodes, 'edges': [list(e) for e in sorted(directed)],
             'stop_nodes': sorted(set(raw['stop_nodes']) | {v[0] for v in assignments.values()})}
    return graph, assignments
