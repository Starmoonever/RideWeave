"""场景输入、单日订单生成与可重复的道路数据。坐标统一使用 WGS84。"""
import hashlib
import heapq
import json
import math
import random
from datetime import date
from pathlib import Path

import requests
from pydantic import BaseModel, ConfigDict, Field, model_validator

CACHE = Path(__file__).parent / 'cache'
DEFAULT_POLYGON = [[117.189,39.109],[117.216,39.109],[117.216,39.127],[117.189,39.127]]


def km(a, b):
    return math.hypot((a[0]-b[0])*111.32*math.cos(math.radians((a[1]+b[1])/2)), (a[1]-b[1])*110.54)


def inside(p, polygon):
    x, y = p
    hit = False
    for a,b in zip(polygon, polygon[1:]+polygon[:1]):
        if ((a[1]>y)!=(b[1]>y)) and x < (b[0]-a[0])*(y-a[1])/(b[1]-a[1])+a[0]:
            hit = not hit
    return hit


def minute(value):
    h,m = map(int,value.split(':'))
    return h*60+m


class FixedStation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1,max_length=30)
    pos: list[float] = Field(min_length=2,max_length=2)
    source_station_id: str | None = Field(default=None, pattern=r'^\d+$', max_length=32)
    source_location: list[float] | None = Field(default=None, min_length=2, max_length=2)
    source_coordinate_system: str | None = Field(default=None, pattern='^(GCJ-02|WGS84)$')
    source_fence_id: str | None = None


class StationSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    table: str = Field(default='bus_station', pattern='^bus_station$')
    status: int = Field(default=0, ge=0, le=0)
    coordinate_system: str = Field(pattern='^(GCJ-02|WGS84)$')
    fence_id: int | None = None
    count: int = Field(ge=2, le=60)
    loaded_at: str
    snapshot_hash: str


class FixedRoute(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: int = Field(ge=1)
    name: str = Field(min_length=1,max_length=30)
    stations: list[int] = Field(min_length=2,max_length=60)


class VehicleSchedule(BaseModel):
    model_config = ConfigDict(extra='forbid')
    vehicle_id: int = Field(ge=1,le=50)
    route_id: int = Field(ge=1)
    start: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    end: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    lock_minutes: int = Field(default=30,ge=0,le=240)
    direction: str = Field(default='forward',pattern='^(forward|reverse)$')
    cycle: str = Field(default='shuttle',pattern='^(shuttle|loop|once)$')


class Settings(BaseModel):
    model_config = ConfigDict(extra='forbid',allow_inf_nan=False)
    polygon: list[list[float]] = Field(default_factory=lambda: DEFAULT_POLYGON,min_length=3,max_length=30)
    simulation_date: date = Field(default_factory=date.today)
    start_time: str = Field(default='07:00',pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    end_time: str = Field(default='19:00',pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    order_count: int = Field(default=100,ge=0,le=1500)
    bus_count: int = Field(default=8,ge=1,le=50)
    capacity: int = Field(default=8,ge=1,le=60)
    capacities: list[int] = Field(default_factory=list,max_length=50)
    random_stations: int = Field(default=16,ge=0,le=60)
    fixed_stations: list[FixedStation] = Field(default_factory=list,max_length=60)
    station_source: StationSource | None = None
    fixed_routes: list[FixedRoute] = Field(default_factory=list,max_length=20)
    vehicle_schedules: list[VehicleSchedule] = Field(default_factory=list,max_length=50)
    express_share: int = Field(default=0,ge=0,le=100)
    seed: int = Field(default=42,ge=0,le=2147483647)
    max_passengers: int = Field(default=3,ge=1,le=10)
    arrival_pattern: str = Field(default='uniform',pattern='^(uniform|peaks)$')
    speed: float = Field(default=25,ge=5,le=60)
    stop_seconds: float = Field(default=20,ge=0,le=180)
    max_wait: float = Field(default=30,ge=1,le=180)
    max_walk: float = Field(default=3,ge=0,le=15)
    direction_weight: float = Field(default=5,ge=0,le=100)
    load_weight: float = Field(default=.5,ge=0,le=10)
    detour_limit: float = Field(default=20,ge=0,le=120)
    vehicle_wait: float = Field(default=10,ge=0,le=60)

    @model_validator(mode='after')
    def validate_all(self):
        if minute(self.start_time)>=minute(self.end_time):
            raise ValueError('结束时间必须晚于开始时间，当前不支持跨午夜')
        if not 2<=self.random_stations+len(self.fixed_stations)<=80:
            raise ValueError('固定站点和随机站点总数需为 2–80')
        database_stations = [s for s in self.fixed_stations if s.source_station_id is not None]
        if database_stations:
            if len({s.source_station_id for s in database_stations}) != len(database_stations):
                raise ValueError('数据库站点 ID 不能重复')
            if any(s.source_location is None or s.source_coordinate_system is None for s in database_stations):
                raise ValueError('数据库站点缺少原始坐标或坐标系')
        if self.station_source:
            if self.random_stations or len(database_stations) != len(self.fixed_stations):
                raise ValueError('数据库站点模式只使用导入的真实站点，请将随机站点数设为 0')
        if self.capacities and (len(self.capacities)!=self.bus_count or any(c<1 or c>60 for c in self.capacities)):
            raise ValueError('单车容量需与车数一致，并在 1–60 之间')
        routes={r.id:r for r in self.fixed_routes}
        if len(routes)!=len(self.fixed_routes):raise ValueError('固定线路编号不能重复')
        for r in self.fixed_routes:
            if len(set(r.stations))!=len(r.stations) or any(n<1 or n>len(self.fixed_stations) for n in r.stations):
                raise ValueError(f'线路“{r.name}”必须使用不重复的固定站编号，且至少含两个站')
        if len({s.vehicle_id for s in self.vehicle_schedules})!=len(self.vehicle_schedules):
            raise ValueError('每辆车只设置一个当天快线时段')
        for s in self.vehicle_schedules:
            if s.vehicle_id>self.bus_count or s.route_id not in routes:raise ValueError('快线排班引用了不存在的车辆或线路')
            if not minute(self.start_time)<=minute(s.start)<minute(s.end)<=minute(self.end_time):
                raise ValueError('快线时段必须在当天运营时段内，结束晚于开始')
        if self.express_share and not self.vehicle_schedules:raise ValueError('生成快线订单前，请至少配置一条线路和一辆车的快线时段')
        for p in self.polygon+[s.pos for s in self.fixed_stations]:
            if len(p)!=2 or not all(math.isfinite(x) for x in p) or not (116.65<=p[0]<=118.1 and 38.55<=p[1]<=40.3):
                raise ValueError('请在天津范围内选择有效经纬度')
        width=km([min(p[0] for p in self.polygon),self.polygon[0][1]],[max(p[0] for p in self.polygon),self.polygon[0][1]])
        height=(max(p[1] for p in self.polygon)-min(p[1] for p in self.polygon))*110.54
        if not .02<=width*height<=100:
            raise ValueError('区域过小或过大，请选择约 0.02–100 平方公里的片区')
        for s in self.fixed_stations:
            if not inside(s.pos,self.polygon):
                raise ValueError('固定站点必须在所选区域内')
        # 拒绝交叉多边形，避免区域判断有歧义。
        def cross(a,b,c):return (b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0])
        edges=list(zip(self.polygon,self.polygon[1:]+self.polygon[:1]))
        for i,(a,b) in enumerate(edges):
            for j,(c,d) in enumerate(edges):
                if abs(i-j)>1 and {i,j}!={0,len(edges)-1} and cross(a,b,c)*cross(a,b,d)<0 and cross(c,d,a)*cross(c,d,b)<0:
                    raise ValueError('区域边界不能相交，请重新绘制')
        return self


class RoadGraph:
    def __init__(self, raw):
        self.raw=raw
        self.nodes={int(k):v for k,v in raw['nodes'].items()}
        self.coordinate_nodes={}
        for node, position in self.nodes.items():
            self.coordinate_nodes.setdefault(tuple(position), node)
        self.adj={n:[] for n in self.nodes}
        for a,b in raw['edges']:
            self.adj[a].append((b,km(self.nodes[a],self.nodes[b])))
        self.cache={}

    def shortest(self,start,end):
        if start not in self.cache:
            distances={start:0.}; parents={}; queue=[(0.,start)]
            while queue:
                distance,node=heapq.heappop(queue)
                if distance!=distances[node]:continue
                for other,cost in self.adj[node]:
                    new=distance+cost
                    if new<distances.get(other,float('inf')):
                        distances[other]=new;parents[other]=node;heapq.heappush(queue,(new,other))
            if len(self.cache)>180:self.cache.clear()
            self.cache[start]=(distances,parents)
        distances,parents=self.cache[start]
        if end not in distances:raise ValueError('站点之间没有可行道路')
        path=[end]
        while path[-1]!=start:path.append(parents[path[-1]])
        return distances[end],list(reversed(path))

    def nearest(self,pos,candidates=None):
        if candidates is None and tuple(pos) in self.coordinate_nodes:
            return self.coordinate_nodes[tuple(pos)]
        return min(candidates if candidates is not None else self.nodes,key=lambda n:km(pos,self.nodes[n]))


def build_graph(elements):
    coords={e['id']:[e['lon'],e['lat']] for e in elements if e['type']=='node'}
    adj={}; reverse={}; stops=set()
    for way in elements:
        if way['type']!='way':continue
        tags=way.get('tags',{})
        if any(tags.get(k) in ('no','private') for k in ('access','motor_vehicle','motorcar','vehicle')):continue
        nodes=way['nodes']
        if tags.get('highway') in ('secondary','tertiary','residential','unclassified','living_street','service'):
            stops.update(nodes)
        one=tags.get('oneway','yes' if tags.get('junction')=='roundabout' else 'no')
        for a,b in zip(nodes,nodes[1:]):
            if a not in coords or b not in coords or km(coords[a],coords[b])<.000001:continue
            pairs=[(b,a)] if one=='-1' else [(a,b)] if one in ('yes','1','true') else [(a,b),(b,a)]
            for x,y in pairs:adj.setdefault(x,set()).add(y);adj.setdefault(y,set());reverse.setdefault(y,set()).add(x);reverse.setdefault(x,set())
    # 最大强连通分量：任何生成站点之间都有往返可达道路。
    visited=set();ordered=[]
    for n in sorted(adj):
        if n in visited:continue
        stack=[(n,False)]
        while stack:
            v,exit_node=stack.pop()
            if exit_node:ordered.append(v);continue
            if v in visited:continue
            visited.add(v);stack.append((v,True));stack.extend((w,False) for w in sorted(adj[v],reverse=True) if w not in visited)
    visited=set();components=[]
    for n in reversed(ordered):
        if n in visited:continue
        group=set();stack=[n];visited.add(n)
        while stack:
            v=stack.pop();group.add(v)
            for w in reverse[v]:
                if w not in visited:visited.add(w);stack.append(w)
        components.append(group)
    if not components:raise ValueError('所选区域没有可通行道路，请扩大区域')
    keep=max(components,key=len)
    if len(keep)>30000:raise ValueError('道路节点过多，请缩小片区')
    return {'nodes':{str(n):coords[n] for n in sorted(keep)},
            'edges':[[a,b] for a in sorted(keep) for b in sorted(adj[a]) if b in keep],
            'stop_nodes':sorted(stops&keep),'source':'OpenStreetMap / Overpass','version':1}


def load_roads(polygon):
    west,east=min(p[0] for p in polygon)-.008,max(p[0] for p in polygon)+.008
    south,north=min(p[1] for p in polygon)-.006,max(p[1] for p in polygon)+.006
    bbox=','.join(f'{x:.5f}' for x in (south,west,north,east))
    token=hashlib.sha256(('v1:'+bbox).encode()).hexdigest()[:20]
    CACHE.mkdir(exist_ok=True)
    path=CACHE/(token+'.json')
    if path.exists():return json.loads(path.read_text(encoding='utf-8'))
    query=f'[out:json][timeout:30];way["highway"~"^(primary|secondary|tertiary|unclassified|residential|living_street|service|primary_link|secondary_link|tertiary_link)$"]({bbox});(._;>;);out body;'
    try:
        response=requests.get('https://overpass-api.de/api/interpreter',params={'data':query},
            headers={'User-Agent':'TianjinBusSimulation/1.0 (local research tool)'},timeout=(10,45))
        response.raise_for_status();data=response.json()
        if data.get('remark'):raise ValueError('道路服务未能完整返回数据，请稍后重试或缩小区域')
        graph=build_graph(data['elements'])
        graph['bbox']=bbox
        path.write_text(json.dumps(graph),encoding='utf-8')
        return graph
    except (requests.RequestException,KeyError,json.JSONDecodeError) as exc:
        raise ValueError('天津道路数据暂时无法下载。请检查网络或代理后重试；已缓存的区域仍可使用。') from exc


def generate(settings, raw=None):
    settings=Settings.model_validate(settings)
    raw=raw or load_roads(settings.polygon)
    attachments = {}
    if any(s.source_station_id is not None for s in settings.fixed_stations):
        from .station_roads import attach_stations
        raw, attachments = attach_stations(raw, settings.fixed_stations, settings.polygon)
    graph=RoadGraph(raw)
    candidates=[n for n in raw['stop_nodes'] if inside(graph.nodes[n],settings.polygon)]
    if len(candidates)<2:raise ValueError('区域内没有足够的可停靠道路节点，请扩大区域')
    def stations_for(seed):
        rng=random.Random(seed);points=[];used=set()
        for i,s in enumerate(settings.fixed_stations):
            if i in attachments:
                node, offset = attachments[i]
                used.add(node)
                points.append({'id':i+1, 'name':s.name, 'node':node, 'pos':graph.nodes[node], 'fixed':True,
                               'requested_pos':s.pos, 'source_station_id':s.source_station_id,
                               'source_location':s.source_location, 'source_coordinate_system':s.source_coordinate_system,
                               'source_fence_id':s.source_fence_id, 'road_offset_m':offset})
                continue
            node=graph.nearest(s.pos,candidates)
            if km(s.pos,graph.nodes[node])>.25:raise ValueError(f'固定站点“{s.name}”距可停靠道路超过 250 米，请移动到道路附近')
            if node in used:raise ValueError('两个固定站点吸附到了同一位置，请拉开距离')
            used.add(node);points.append({'id':i+1,'name':s.name,'node':node,'pos':graph.nodes[node],'fixed':True,'requested_pos':s.pos})
        shuffled=sorted(candidates);rng.shuffle(shuffled)
        for node in shuffled:
            if len(points)>=len(settings.fixed_stations)+settings.random_stations:break
            if node not in used and all(km(graph.nodes[node],p['pos'])>=.15 for p in points):
                used.add(node);points.append({'id':len(points)+1,'name':f'随机站 {len(points)-len(settings.fixed_stations)+1:02}',
                                           'node':node,'pos':graph.nodes[node],'fixed':False})
        if len(points)!=len(settings.fixed_stations)+settings.random_stations:
            raise ValueError('区域内无法生成指定数量且间隔 150 米的站点，请减少站点或扩大范围')
        return points
    points=stations_for(settings.seed);start=minute(settings.start_time);end=minute(settings.end_time)
    if len({s['node'] for s in points}) < 2:
        raise ValueError('所选站点全部对应同一道路位置，无法生成不同起终点的订单')
    rng=random.Random(settings.seed+10007);orders=[];count=settings.order_count
    routes=[]
    for route in settings.fixed_routes:
        routes.append({**route.model_dump(), 'paths':route_paths(route.stations,points,graph)})
    routes_by_id={r['id']:r for r in routes}
    express_count=int(count*settings.express_share/100+.5)
    express_indices=set(random.Random(settings.seed+20011).sample(range(count),express_count))
    for i in range(count):
        a,b=rng.sample(points,2)
        if a['node'] == b['node']:
            b = rng.choice([p for p in points if p['node'] != a['node']])
        route_id=None;direction=None
        if i in express_indices:
            schedule=rng.choice(settings.vehicle_schedules)
            route_id=schedule.route_id
            direction=rng.choice(['forward','reverse']) if schedule.cycle=='shuttle' else schedule.direction
            seq=routes_by_id[route_id]['stations'][::1 if direction=='forward' else -1]
            first,last=sorted(rng.sample(range(len(seq)),2))
            if points[seq[first]-1]['node'] == points[seq[last]-1]['node']:
                pairs = [(i,j) for i in range(len(seq)) for j in range(i+1,len(seq))
                         if points[seq[i]-1]['node'] != points[seq[j]-1]['node']]
                if not pairs:raise ValueError('快线的站点全部对应同一道路位置，请调整线路')
                first,last=rng.choice(pairs)
            a,b=points[seq[first]-1],points[seq[last]-1]
        if settings.arrival_pattern=='peaks' and rng.random()<.65:
            centre=start+(end-start)*rng.choice([.15,.8]);t=max(start,min(end-1/60,rng.gauss(centre,(end-start)*.075)))
        else:t=rng.uniform(start,end-1/60)
        direct=graph.shortest(a['node'],b['node'])[0]/settings.speed*60
        orders.append({'id':i+1,'request':round(t,4),'pickup':a['id'],'dropoff':b['id'],
                       'order_Type':'3' if i in express_indices else '1','route_id':route_id,'direction':direction,
                       'passengers':rng.randint(1,settings.max_passengers),'walk':round(rng.uniform(0,settings.max_walk),2),
                       'direct':direct})
    orders.sort(key=lambda o:(o['request'],o['id']))
    for i,o in enumerate(orders):o['id']=i+1
    buses=[{'id':i+1,'capacity':settings.capacities[i] if settings.capacities else settings.capacity,
            'node':rng.choice(points)['node']} for i in range(settings.bus_count)]
    days=[{'date':settings.simulation_date.isoformat(),'stations':points,'orders':orders,'buses':buses,'routes':routes}]
    scenario={'version':2,'settings':settings.model_dump(mode='json'),'graph':raw,'days':days}
    scenario['fingerprint']=hashlib.sha256(json.dumps(scenario,sort_keys=True).encode()).hexdigest()[:16]
    return scenario


def route_paths(sequence,stations,graph):
    """生成时固定道路路径；运行时快线沿已保存的站间路径行驶。"""
    nodes={s['id']:s['node'] for s in stations}
    return {direction:[graph.shortest(nodes[a],nodes[b])[1] for a,b in zip(seq,seq[1:])]
            for direction,seq in [('forward',sequence),('reverse',sequence[::-1])]}


def validate_import(s):
    """场景导入保留所有原始订单/车队；只校验，不重新随机生成。"""
    if s.get('version')!=2:raise ValueError('这是旧版场景，请在单日模式下重新生成；原文件仍保留')
    cfg=Settings.model_validate(s['settings']);raw=s['graph']
    if not 2<=len(raw['nodes'])<=30000 or len(raw['edges'])>100000:raise ValueError('道路图规模无效')
    nodes={int(n) for n in raw['nodes']}
    for p in raw['nodes'].values():
        if len(p)!=2 or not all(isinstance(v,(int,float)) and math.isfinite(v) for v in p) or not(116.5<=p[0]<=118.3 and 38.4<=p[1]<=40.5):raise ValueError('道路坐标无效')
    if any(len(e)!=2 or e[0] not in nodes or e[1] not in nodes for e in raw['edges']):raise ValueError('道路边无效')
    expected=[cfg.simulation_date.isoformat()]
    if [d['date'] for d in s['days']]!=expected:raise ValueError('日期与设置不一致')
    graph=RoadGraph(raw)
    for d in s['days']:
        stations={p['id']:p for p in d['stations']}
        if len(stations)!=len(d['stations']) or len(stations)<2 or len(stations)>80:raise ValueError('站点数量或 ID 无效')
        for p in stations.values():
            if p['node'] not in nodes or p['pos']!=graph.nodes[p['node']] or not inside(p['pos'],cfg.polygon):raise ValueError('站点位置无效')
        for index, fixed in enumerate(cfg.fixed_stations, 1):
            if fixed.source_station_id is not None:
                actual = stations.get(index, {})
                if any(actual.get(key) != getattr(fixed, key) for key in
                       ('source_station_id','source_location','source_coordinate_system','source_fence_id')):
                    raise ValueError('数据库站点来源与场景设置不一致')
                if actual.get('requested_pos') != fixed.pos or actual.get('name') != fixed.name:
                    raise ValueError('数据库站点名称或原始位置与场景设置不一致')
        expected_routes=[{**r.model_dump(),'paths':route_paths(r.stations,d['stations'],graph)} for r in cfg.fixed_routes]
        if any(not stations[n].get('fixed') for r in cfg.fixed_routes for n in r.stations):
            raise ValueError('固定线路只能使用固定站点')
        if d.get('routes',[])!=expected_routes:raise ValueError('固定线路或道路路径与设置不一致')
        if len(d['orders'])!=cfg.order_count:raise ValueError('订单数量与设置不一致')
        if len({o['id'] for o in d['orders']})!=len(d['orders']):raise ValueError('订单 ID 重复')
        for o in d['orders']:
            if o.get('order_Type','1') not in ('1','2','3'):raise ValueError('订单类型必须为 1、2 或 3')
            if o.get('order_Type')=='3':
                route=next((r for r in cfg.fixed_routes if r.id==o.get('route_id')),None)
                if route is None or o.get('direction') not in ('forward','reverse'):raise ValueError('快线订单关联的线路或方向无效')
                seq=route.stations[::1 if o['direction']=='forward' else -1]
                if o['pickup'] not in seq or o['dropoff'] not in seq or seq.index(o['pickup'])>=seq.index(o['dropoff']):raise ValueError('快线订单上下车站序无效')
            if o['pickup'] not in stations or o['dropoff'] not in stations or o['pickup']==o['dropoff']:raise ValueError('订单站点无效')
            if not isinstance(o['passengers'],int) or not 1<=o['passengers']<=60 or not 0<=o['walk']<=15:raise ValueError('人数/步行时间无效')
            if not minute(cfg.start_time)<=o['request']<minute(cfg.end_time):raise ValueError('下单时间不在工作时段')
            expected_direct=graph.shortest(stations[o['pickup']]['node'],stations[o['dropoff']]['node'])[0]/cfg.speed*60
            if not math.isfinite(o['direct']) or abs(o['direct']-expected_direct)>1e-5:raise ValueError('直达时间与路网不一致')
        if len(d['buses'])!=cfg.bus_count or len({v['id'] for v in d['buses']})!=cfg.bus_count:raise ValueError('车辆数量/ID 无效')
        if any(v['node'] not in nodes or not isinstance(v['capacity'],int) or not 1<=v['capacity']<=60 for v in d['buses']):raise ValueError('车辆数据无效')
    return s
