"""Group task rows belonging to one scoped journey into station visits."""
from itertools import groupby


def group_schedule_visits(rows):
    rows = sorted(rows, key=lambda row: (int(row['sort']), int(row['id'])))
    if len({int(row['id']) for row in rows}) != len(rows):
        raise ValueError('旧任务编号重复')
    visits = []
    for _, grouped in groupby(rows, key=lambda row: int(row['sort'])):
        visit = list(grouped)
        if len({int(row['station_id']) for row in visit}) != 1:
            raise ValueError('同一站序对应不同站点')
        visits.append(visit)
    return visits
