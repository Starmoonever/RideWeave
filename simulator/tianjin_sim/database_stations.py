"""Read bus_station on explicit request; keep credentials and writes out of the simulator."""
import ast
import hashlib
import json
import math
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pymysql

from .scenario import inside

SOURCE_CONFIG = Path(__file__).with_name('station_source.json')


def connection_options():
    """Read literal MYSQL settings without importing config.py or running its startup SQL."""
    path = (SOURCE_CONFIG.parent / json.loads(SOURCE_CONFIG.read_text(encoding='utf-8'))['config_path']).resolve()
    names = {'MYSQL_HOST': 'host', 'MYSQL_PORT': 'port', 'MYSQL_DB': 'database',
             'MYSQL_USER': 'user', 'MYSQL_PASSWORD': 'password'}
    values = {}
    for statement in ast.parse(path.read_text(encoding='utf-8-sig')).body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id in names:
                    try:
                        values[names[target.id]] = ast.literal_eval(statement.value)
                    except (ValueError, TypeError):
                        raise ValueError('数据库配置需为直接赋值的 MYSQL_* 参数，请检查 station_source.json 指向的文件') from None
    if set(values) != set(names.values()):
        raise ValueError('数据库配置缺少 MYSQL_* 连接参数')
    return values


def wgs84_to_gcj02(point):
    """Local approximate coordinate transform, used only for simulation alignment."""
    lng, lat = point
    x, y = lng - 105, lat - 35
    dlat = -100 + 2*x + 3*y + .2*y*y + .1*x*y + .2*math.sqrt(abs(x))
    dlng = 300 + x + 2*y + .1*x*x + .1*x*y + .1*math.sqrt(abs(x))
    common = (20*math.sin(6*x*math.pi) + 20*math.sin(2*x*math.pi))*2/3
    dlat += common + (20*math.sin(y*math.pi)+40*math.sin(y/3*math.pi))*2/3
    dlat += (160*math.sin(y/12*math.pi)+320*math.sin(y/30*math.pi))*2/3
    dlng += common + (20*math.sin(x*math.pi)+40*math.sin(x/3*math.pi))*2/3
    dlng += (150*math.sin(x/12*math.pi)+300*math.sin(x/30*math.pi))*2/3
    radians = math.radians(lat)
    magic = 1 - .00669342162296594323*math.sin(radians)**2
    root = math.sqrt(magic)
    return [lng + dlng*180/(6378245/root*math.cos(radians)*math.pi),
            lat + dlat*180/((6378245*(1-.00669342162296594323))/(magic*root)*math.pi)]


def gcj02_to_wgs84(point):
    guess = list(point)
    for _ in range(8):
        projected = wgs84_to_gcj02(guess)
        error = [projected[i]-point[i] for i in (0, 1)]
        guess = [guess[i]-error[i] for i in (0, 1)]
        if max(map(abs, error)) < 1e-9:
            break
    return guess


def station_snapshot(rows, coordinate_system='GCJ-02', fence_id=None, polygon=None):
    """Keep every distinct station ID, including same-name / nearby opposite platforms."""
    if coordinate_system not in ('GCJ-02', 'WGS84'):
        raise ValueError('站点坐标系仅支持 GCJ-02 或 WGS84')
    stations, excluded = [], []
    for row in rows:
        if str(row.get('status')) != '0':
            continue
        if fence_id is not None and str(row.get('fence_id')) != str(fence_id):
            continue
        try:
            point = [float(x.strip()) for x in row['location'].split(',')]
            if len(point) != 2 or not all(map(math.isfinite, point)):
                raise ValueError()
            if not (116.65 <= point[0] <= 118.1 and 38.55 <= point[1] <= 40.3):
                raise ValueError()
        except (KeyError, AttributeError, TypeError, ValueError):
            excluded.append({'id': str(row.get('id')), 'reason': '坐标无效或不在天津范围'})
            continue
        pos = gcj02_to_wgs84(point) if coordinate_system == 'GCJ-02' else point[:]
        if polygon and not inside(pos, polygon):
            continue
        stations.append({'name': str(row.get('name') or f"站点 {row['id']}"), 'pos': pos,
                         'source_station_id': str(row['id']), 'source_location': point,
                         'source_coordinate_system': coordinate_system,
                         'source_fence_id': str(row['fence_id']) if row.get('fence_id') is not None else None})
    stations.sort(key=lambda s: int(s['source_station_id']))
    if len(stations) < 2:
        raise ValueError(f'筛选后只有 {len(stations)} 个有效站点，至少需要两个；请扩大区域或调整运营区 ID')
    if len(stations) > 60:
        raise ValueError(f'筛选后有 {len(stations)} 个站点，当前最多支持 60 个固定站点，请按运营区或地图选区缩小范围')
    if len({s['source_station_id'] for s in stations}) != len(stations):
        raise ValueError('数据库站点 ID 重复')
    west = min(s['pos'][0] for s in stations) - .003
    east = max(s['pos'][0] for s in stations) + .003
    south = min(s['pos'][1] for s in stations) - .003
    north = max(s['pos'][1] for s in stations) + .003
    bounds = polygon or [[west, south], [east, south], [east, north], [west, north]]
    return {'stations': stations, 'polygon': bounds, 'excluded': excluded,
            'source': {'table': 'bus_station', 'status': 0, 'coordinate_system': coordinate_system,
                       'fence_id': fence_id, 'count': len(stations),
                       'loaded_at': datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds'),
                       'snapshot_hash': hashlib.sha256(json.dumps(stations, sort_keys=True).encode()).hexdigest()[:16]}}


def load_stations(coordinate_system='GCJ-02', fence_id=None, polygon=None):
    try:
        options = connection_options()
    except (OSError, KeyError, SyntaxError, json.JSONDecodeError):
        raise ValueError('无法读取数据库连接配置，请检查 tianjin_sim/station_source.json') from None
    try:
        connection = pymysql.connect(**options, charset='utf8mb4', connect_timeout=6,
                                     read_timeout=12, write_timeout=6, cursorclass=pymysql.cursors.DictCursor)
        try:
            with connection.cursor() as cursor:
                cursor.execute('START TRANSACTION READ ONLY')
                sql = 'SELECT id,name,location,fence_id,status FROM bus_station WHERE status = 0'
                args = ()
                if fence_id is not None:
                    sql += ' AND fence_id = %s'
                    args = (fence_id,)
                cursor.execute(sql + ' ORDER BY id LIMIT 10001', args)
                rows = cursor.fetchall()
                if len(rows) > 10000:
                    raise ValueError('站点数据超过一次加载上限，请按运营区筛选')
        finally:
            connection.rollback()
            connection.close()
    except pymysql.MySQLError as exc:
        # Never expose connection strings, user names or passwords through API errors.
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else '未知'
        raise ValueError(f'站点数据库连接或查询失败（MySQL {code}），请检查网络和数据库配置；未改用随机站点') from None
    return station_snapshot(rows, coordinate_system, fence_id, polygon)
