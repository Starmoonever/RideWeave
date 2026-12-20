"""离散事件执行器：真实记录上/下车时间，车辆沿有向道路逐边移动。"""
import contextlib
import heapq
import io
import math
import socket
import hashlib
import time
from pathlib import Path
from copy import deepcopy

from .scenario import RoadGraph, minute, km
from .express import ExpressOperations
from .metrics import metrics, occupancy, occupancy_report, runtime_metrics, assignment_wait, METRIC_VERSION, WAIT_BASIS
from .journeys import mileage_report
from .diagnostics import rejection, describe, remember, close_unassigned
from .algorithm_source import load_algorithm, source_info
from .parameters import resolve_parameters


class Algorithm:
    def __init__(self,engine):
        # 配置导入时阻止数据库连接，后续算法计算也不允许联网。
        def blocked(*args,**kwargs):raise OSError('仿真计算进程不连接外部业务服务')
        socket.socket.connect=blocked;socket.socket.connect_ex=blocked;socket.create_connection=blocked
        self.engine=engine;self.positions={};self.cruise=None
        if source_info()['engine']=='cruise_solver':
            from .cruise_adapter import CruiseAlgorithm
            self.cruise=CruiseAlgorithm(engine,self)
            self.source=self.cruise.source
            self.parameters=self.cruise.parameters
            return
        optimizer,detour_calculator,self.source=load_algorithm()
        self.opt=optimizer;self.engine=engine
        self.opt.calc_tau=self.opt.eta_to_o=detour_calculator.calc_tau=self.tau
        self.opt.amap_driving_route=self.driving
        self.opt.amap_distance_matrix=self.matrix
        s=resolve_parameters('optimizer',engine.parameter_overrides,settings=engine.settings)
        self.parameters=s
        self.opt.DIRECTION_PENALTY_WEIGHT=s['direction_weight']
        self.opt.LOAD_BALANCE_WEIGHT=s['load_weight']
        self.opt.VEHICLE_WAIT_TOLERANCE=s['vehicle_wait']
        self.opt.ENABLE_DETOUR_CHECK=s['enable_detour_check']
        detour_calculator.MAX_DETOUR_TIME=s['detour_limit']
        self.detour_results={}
        def record_detours(orders, vehicles):
            self.detour_results=detour_calculator.calculate_detour_impact_matrix(orders, vehicles)
            return self.detour_results
        self.opt.calculate_detour_impact_matrix=record_detours
        self.positions={}
        self.validated_routes={}

    @staticmethod
    def key(p):return tuple(round(float(v),8) for v in p)

    def refresh_positions(self):
        self.positions={self.key(self.engine.graph.nodes[v['node']]):(v['node'],0) for v in self.engine.buses.values() if v['leg'] is None}
        for v in self.engine.buses.values():
            if v['leg']:
                self.positions[self.key(self.engine.position(v))]=(v['leg']['b'],max(0,v['leg']['end']-self.engine.now))

    def tau(self,a,b):
        graph=self.engine.graph
        origin,remainder=self.positions.get(self.key(a),(None,0))
        if origin is None:origin=graph.nearest(a)
        destination=graph.nearest(b)
        return remainder+self.engine.travel(origin,destination)

    def driving(self,origin,destination,waypoints=None,**kwargs):
        points=[origin]+(waypoints or [])+[destination]
        return {'paths':[{'duration':60*sum(self.tau(a,b) for a,b in zip(points,points[1:]))}]}

    def matrix(self,origins,destinations):
        return {(i,j):{'duration':self.tau(a,b)*60} for i,a in enumerate(origins) for j,b in enumerate(destinations)}

    def vehicle_input(self,v):
        e=self.engine;old=[];reserved=0
        for oid in v['orders']:
            o=e.orders[oid]
            if o['state'] not in ('assigned','onboard'):continue
            reserved+=o['passengers']
            for kind in (['dropoff'] if o['state']=='onboard' else ['pickup','dropoff']):
                s=e.stations[o[kind]]
                old.append(dict(order_id=oid,passenger_id=oid,passenger_count=o['passengers'],
                    is_onboard=o['state']=='onboard',is_pickup=kind=='pickup',d=s['pos'],
                    dropoff_station_id=s['id'],old_eta=self.tau(e.position(v),s['pos'])))
        next_pos=e.stations[v['tasks'][0]['station']]['pos'] if v['tasks'] else None
        return dict(id=v['id'],real_car_id=v['id'],pos=e.position(v),eta_base=0,
                    onboard=old,reserved_passenger_count=reserved,active_order_count=len(v['orders']),
                    capacity=v['capacity'],detour_old=0,current_stations=[],next_station=next_pos,
                    planned_route_stops=[{'location':e.stations[t['station']]['pos']} for t in v['tasks']])

    def choose(self,o):
        if self.cruise is not None:return self.cruise.choose(o)
        import numpy as np
        e=self.engine;self.refresh_positions()
        vehicles=[]
        for v in e.buses.values():
            if e.locked(v):
                e.reject_vehicle(v, 'locked', '已进入该车快线排班的提前锁定窗口');continue
            if not e.can_cruise(v):
                e.reject_vehicle(v, 'cruise_unavailable', '车辆状态：'+e.service_label(v));continue
            if o['passengers']>v['capacity']:
                e.reject_vehicle(v, 'capacity', f"本单 {o['passengers']} 人 > 容量 {v['capacity']} 人");continue
            vehicles.append(self.vehicle_input(v))
        if not vehicles:return None,describe(e.attempt_rejections)
        start,end=e.stations[o['pickup']],e.stations[o['dropoff']]
        row=dict(id=o['id'],o=np.array(start['pos']),d=np.array(end['pos']),r=o['request']-e.now,
                 u_to=max(0,o['ready_at']-e.now),direct=o['direct'],passenger_count=o['passengers'],
                 pickup_station={'id':start['id'],'coordinates':start['pos'],'name':start['name']},
                 dropoff_station={'id':end['id'],'coordinates':end['pos'],'name':end['name']})
        vp,pairs,directions,etas=self.opt.screen_V_prime([row],vehicles)
        for v in vehicles:
            if pairs.get((o['id'],v['id'])):continue
            eta=etas.get((o['id'],v['id']))
            if eta is not None and row['u_to']-eta>self.opt.VEHICLE_WAIT_TOLERANCE:
                e.reject_vehicle(v,'vehicle_wait',f"预计车等人 {row['u_to']-eta:.2f} 分钟 > 上限 {self.opt.VEHICLE_WAIT_TOLERANCE:.2f} 分钟")
            else:e.reject_vehicle(v,'screen_rejected','screen_V_prime 返回该订单-车辆组合不可行')
        if not vp:return None,describe(e.attempt_rejections)
        self.detour_results={}
        status,matches=self.opt.optimize_batch([row],vp,pairs,directions,etas)
        e.solve_calls+=1
        if o['id'] not in matches:
            for v in vp:
                info=self.detour_results.get((o['id'],v['id']),{})
                if not info.get('is_acceptable',True):
                    e.reject_vehicle(v,'detour',f"旧任务最大新增绕行 {info.get('max_detour_time',0):.2f} 分钟 > 上限 {e.settings['detour_limit']:.2f} 分钟")
                else:
                    code='model_unassigned' if status=='Optimal' else 'solver_failure'
                    detail=f'求解状态 {status}；模型允许不派单，本次未选择该车' if code=='model_unassigned' else f'求解状态 {status}；未返回可用匹配，未推断为某一单独约束'
                    e.reject_vehicle(v,code,detail)
            return None,describe(e.attempt_rejections)
        vid=matches[o['id']]['vehicle']
        route=getattr(matches,'vehicle_routes',{}).get(vid)
        if route is not None:
            self.validated_routes[vid]=(e.now,route)
        return vid,'已分配'

    def reorder(self,v):
        if self.cruise is not None:return self.cruise.reorder(v)
        cached=self.validated_routes.pop(v['id'],None)
        if cached is not None and cached[0]==self.engine.now:
            return [{'order':r['order_id'],'kind':r['type'],'station':r['station_id']}
                    for r in cached[1]['steps']]
        e=self.engine;events=[];self.refresh_positions()
        for oid in v['orders']:
            o=e.orders[oid]
            for kind in (['dropoff'] if o['state']=='onboard' else ['pickup','dropoff']):
                s=e.stations[o[kind]]
                events.append(dict(order_id=oid,type=kind,station_id=s['id'],location=s['pos'],
                                   ready_time=max(0,o['ready_at']-e.now) if kind=='pickup' else 0))
        def lookup(a,b):
            start=e.position(v) if a is None else e.stations[int(a[1])]['pos']
            return self.tau(start,e.stations[int(b[1])]['pos'])
        arranged=self.opt.order_route_events(events,e.position(v),travel_time_lookup=lookup,use_distance_matrix=False)
        return [{'order':r['order_id'],'kind':r['type'],'station':r['station_id']} for r in arranged]


class Simulator(ExpressOperations):
    def __init__(self,scenario,day,algorithm_factory=Algorithm,emit=None,control=None,record_frames=True,algorithm_parameters=None):
        self.parameter_overrides=algorithm_parameters
        self.settings=scenario['settings'];self.graph=RoadGraph(scenario['graph']);self.day=day
        self.stations={s['id']:s for s in day['stations']}
        self.start=minute(self.settings['start_time']);self.end=minute(self.settings['end_time'])
        self.limit=self.end  # 每轮严格在当天营业结束时停止，不延长、不进入次日。
        self.now=self.start;self.orders={};self.buses={};self.queue=[];self.serial=0;self.solve_calls=0
        self.dispatch_attempts=[];self.trajectories={};self.pending_motion=[];self.last_emit_wall=0;self.attempt_rejections=[]
        self.emit=emit or (lambda frame:None);self.control=control or (lambda t:None)
        self.frames=[];self.cutoff=None
        self.record_frames=record_frames
        for original in day['orders']:
            o=deepcopy(original);o.update(state='future',assigned_at=None,pickup_at=None,dropoff_at=None,
                                         ready_at=o['request']+o['walk'],vehicle=None,reason='尚未下单')
            self.orders[o['id']]=o
            self.push(o['request'],'order',o['id'])
        for original in day['buses']:
            v=deepcopy(original);v.update(orders=[],tasks=[],leg=None,onboard=0,generation=0,
                                         dwell_until=self.start,distance=0.,busy_minutes=0.)
            self.buses[v['id']]=v
            self.trajectories[v['id']]=[]
        self.algorithm=algorithm_factory(self)
        self.setup_express()
        for t in range(math.ceil(self.start),math.floor(self.limit)+1):self.push(t,'tick',None)
        self.push(self.end,'cutoff',None)
        self.push(self.limit,'end',None)

    def push(self,t,kind,value):
        self.serial+=1
        # 同一时刻到站/下车先于新单与统计，截止事件晚于正常业务事件。
        priority={'schedule':-1,'edge':0,'service':1,'dispatch':2,'order':2,'tick':3,'cutoff':4,'end':5}[kind]
        heapq.heappush(self.queue,(max(t,self.now),priority,self.serial,kind,value))

    def travel(self,a,b):return self.graph.shortest(a,b)[0]/self.settings['speed']*60

    def reserved(self,v):return sum(self.orders[i]['passengers'] for i in v['orders'] if self.orders[i]['state'] in ('assigned','onboard'))

    def reject_vehicle(self,v,code,detail):
        self.attempt_rejections.append(rejection(v['id'],code,detail))

    def position(self,v):
        if not v['leg']:return self.graph.nodes[v['node']]
        leg=v['leg'];a,b=self.graph.nodes[leg['a']],self.graph.nodes[leg['b']]
        ratio=min(1,max(0,(self.now-leg['start'])/(leg['end']-leg['start'])))
        return [a[0]+(b[0]-a[0])*ratio,a[1]+(b[1]-a[1])*ratio]

    def assign_pending(self):
        self.update_express_modes()
        if self.now>=self.end:return
        waiting=sorted((o for o in self.orders.values() if o['state']=='pending'),key=lambda o:(o['request'],o['id']))
        for o in waiting:
            self.control(self.now)
            if self.now-o['request']>=self.settings['max_wait']:
                close_unassigned(o,'wait_timeout',self.now);continue
            started=time.perf_counter()
            self.attempt_rejections=[]
            vid,reason=self.choose_express(o) if o.get('order_Type')=='3' else self.algorithm.choose(o)
            if vid is not None and o.get('order_Type')!='3' and not self.can_cruise(self.buses[vid]):
                self.reject_vehicle(self.buses[vid],'cruise_unavailable','车辆已锁定或正在执行快线');vid=None;reason=describe(self.attempt_rejections)
            o['reason']=reason
            if vid is not None:
                o.update(state='assigned',assigned_at=self.now,vehicle=vid)
                v=self.buses[vid];v['orders'].append(o['id'])
                if o.get('order_Type')=='3':o['express_trip']=v['trip']
                else:v['tasks']=self.algorithm.reorder(v)
            elapsed=(time.perf_counter()-started)*1000
            if vid is None:
                rows=self.attempt_rejections or [rejection(None,'adapter_rejected' if self.buses else 'no_vehicles',reason)]
                remember(o,rows,self.now)
                # The guarded cruise admission is a final decision for this
                # new order, not a retry that silently extends the search budget.
                if o.get('order_Type')!='3' and getattr(self.algorithm,'cruise',None) is not None:
                    close_unassigned(o,'cruise_admission_rejected',self.now)
            self.dispatch_attempts.append(dict(time=self.now,order_id=o['id'],order_type=o.get('order_Type','1'),
                                              matched=vid is not None,elapsed_ms=elapsed,reason=reason))
            o['dispatch_calls']=o.get('dispatch_calls',0)+1
            o['dispatch_total_ms']=o.get('dispatch_total_ms',0)+elapsed
            if vid is not None:
                # 保留正在行驶的道路边；抵达下一个道路节点后再规划，避免位置跳变。
                if not v['leg']:self.advance(v)

    def start_leg(self,v,a,b,duration,distance):
        """记录实际驶入的有向道路边；前端按这些边回放，不连接站点直线。"""
        v['generation']+=1
        v['leg']={'a':a,'b':b,'start':self.now,'end':self.now+duration,'distance':distance}
        segment=[v['id'],self.now,self.now+duration,a,b]
        self.trajectories[v['id']].append(segment)
        self.pending_motion.append(segment)
        self.push(self.now+duration,'edge',(v['id'],v['generation']))

    def advance(self,v):
        if v.get('mode','cruise')!='cruise':return self.advance_express(v)
        if v['leg'] or not v['tasks']:return
        if v['dwell_until']>self.now+1e-8:
            self.push(v['dwell_until'],'service',v['id']);return
        target=self.stations[v['tasks'][0]['station']]['node']
        if target==v['node']:
            self.service(v);return
        _,path=self.graph.shortest(v['node'],target)
        a,b=path[0:2];distance=km(self.graph.nodes[a],self.graph.nodes[b]);duration=distance/self.settings['speed']*60
        self.start_leg(v,a,b,duration,distance)

    def service(self,v):
        if v['leg'] or not v['tasks']:return
        if getattr(self.algorithm, 'cruise', None) is not None:
            return self.algorithm.cruise.service(v)
        here=[t for t in v['tasks'] if self.stations[t['station']]['node']==v['node']]
        changed=False
        # 先下车，后上车；相同站点的所有可执行动作一次处理。
        for kind in ('dropoff','pickup'):
            for task in list(here):
                o=self.orders[task['order']]
                if task['kind']!=kind:continue
                if kind=='dropoff' and o['state']=='onboard':
                    o.update(state='completed',dropoff_at=self.now,reason='已抵达终点')
                    o['delay']=max(0,self.now-o['pickup_at']-o['direct'])
                    v['onboard']-=o['passengers'];v['orders'].remove(o['id']);v['tasks'].remove(task);changed=True
                elif kind=='pickup' and o['state']=='assigned' and o['ready_at']<=self.now+1e-8:
                    if v['onboard']+o['passengers']>v['capacity']:raise RuntimeError('仿真检测到超载')
                    o.update(state='onboard',pickup_at=self.now,reason='已上车')
                    v['onboard']+=o['passengers'];v['tasks'].remove(task);changed=True
        future=[self.orders[t['order']]['ready_at'] for t in v['tasks'] if t['kind']=='pickup'
                and self.stations[t['station']]['node']==v['node'] and self.orders[t['order']]['ready_at']>self.now]
        if changed:v['dwell_until']=self.now+self.settings['stop_seconds']/60
        if future:
            v['dwell_until']=max(v['dwell_until'],min(future));self.push(v['dwell_until'],'service',v['id'])
        elif v['tasks']:
            if not changed:
                # 第一任务不是这里，或者上车前置未满足；按当前任务状态重新排序。
                v['tasks']=self.algorithm.reorder(v)
                if v['tasks'] and self.stations[v['tasks'][0]['station']]['node']==v['node']:
                    raise RuntimeError('任务顺序无法执行，已停止仿真以避免错误统计')
            if v['dwell_until']>self.now:self.push(v['dwell_until'],'service',v['id'])
            else:self.advance(v)

    def next_path(self,v):
        points=[self.position(v)]
        node=v['node']
        if v['leg']:
            node=v['leg']['b'];points.append(self.graph.nodes[node])
        if v.get('mode','cruise')!='cruise':
            points.extend(self.graph.nodes[n] for n in v.get('express_path',[]))
        elif v['tasks']:
            target=self.stations[v['tasks'][0]['station']]['node']
            points.extend(self.graph.nodes[n] for n in self.graph.shortest(node,target)[1][1:])
        return points

    def snapshot(self):
        orders=list(self.orders.values());summary=metrics(orders,self.now)
        summary.update(occupancy(orders,list(self.buses.values()),self.start,min(self.now,self.end)))
        summary.update(runtime_metrics(self.dispatch_attempts))
        counts={s:sum(o['state']==s for o in orders) for s in ('future','pending','assigned','onboard','completed','failed')}
        return {'date':self.day['date'],'time':self.now,'metrics':summary,'metric_version':METRIC_VERSION,
                'within_hours':metrics(orders,min(self.now,self.end)),'counts':counts,
                'buses':[{'id':v['id'],'pos':self.position(v),'onboard':v['onboard'],'reserved':self.reserved(v),
                          'mode':self.service_label(v),'locked':self.locked(v),'schedule':v['schedule'],
                          'direction':v.get('direction'),'trip':v['trip'],'route_index':v['route_index'],
                          'capacity':v['capacity'],'tasks':deepcopy(v['tasks']),
                          'leg':deepcopy(v['leg']),'next_path':self.next_path(v)} for v in self.buses.values()],
                'stations':self.day['stations']}

    def publish(self,frame=None):
        if not self.record_frames:
            self.pending_motion.clear();self.last_emit_wall=time.monotonic();return
        frame=frame or self.snapshot()
        self.emit({**frame,'orders':list(self.orders.values()),'motion_segments':list(self.pending_motion)})
        self.pending_motion.clear();self.last_emit_wall=time.monotonic()

    def run(self):
        self.publish()
        while self.queue:
            t,_,_,kind,value=heapq.heappop(self.queue)
            if t>self.limit:break
            self.control(t);self.now=t
            if kind in ('schedule','dispatch'):
                self.assign_pending()
            elif kind=='order':
                self.orders[value].update(state='pending',reason='等待分配');self.assign_pending()
            elif kind=='edge':
                vid,generation=value;v=self.buses[vid]
                if generation!=v['generation'] or v['leg'] is None:continue
                leg=v['leg'];v['node']=leg['b'];v['distance']+=leg['distance'];v['busy_minutes']+=leg['end']-leg['start'];v['leg']=None
                before=len(v['orders']);self.advance(v)
                if len(v['orders'])<before:self.assign_pending()
            elif kind=='service':
                v=self.buses[value]
                if v['dwell_until']<=self.now+1e-8:
                    before=len(v['orders']);self.advance(v)
                    if len(v['orders'])<before:self.assign_pending()
            elif kind=='tick':
                self.assign_pending()
                if self.record_frames:
                    frame=self.snapshot();self.frames.append(frame)
                    self.publish(frame)
            elif kind=='cutoff':
                self.cutoff=metrics(list(self.orders.values()),self.end)
                for o in self.orders.values():
                    if o['state']=='pending':close_unassigned(o,'workday_closed',self.now)
            elif kind=='end':break
            if kind!='tick' and (self.pending_motion or time.monotonic()-self.last_emit_wall>=.12):self.publish()
        final=self.snapshot();self.publish(final)
        orders=list(self.orders.values())
        for o in orders:
            if o['dropoff_at'] is None:o['delay']=None
            o['wait']=assignment_wait(o)
            o['elapsed_at_end']=max(0,self.now-o['request'])
        mileage=mileage_report(list(self.buses.values()),self.trajectories,self.graph.raw['nodes'],self.start,self.end)
        mileage_by_id={b['id']:b for b in mileage['buses']}
        final['metrics'].update({k:mileage[k] for k in ('total_distance_km','average_distance_km')})
        return {'date':self.day['date'],'cutoff':self.cutoff or metrics(orders,self.end),
                'final':final['metrics'],'orders':orders,'frames':self.frames+[final],'metric_version':METRIC_VERSION,
                'trajectories':self.trajectories,'dispatch_attempts':self.dispatch_attempts,'rejection_diagnostics_version':1,
                'mileage':mileage,
                'utilization':occupancy_report(orders,list(self.buses.values()),self.start,self.end),
                'by_type':{kind:{**metrics([o for o in orders if (o.get('order_Type')=='3')==(kind=='express')]),
                                 **runtime_metrics([a for a in self.dispatch_attempts if (a['order_type']=='3')==(kind=='express')])}
                           for kind in ('cruise','express')},
                'buses':[{**mileage_by_id[v['id']],'busy_minutes':v['busy_minutes'],
                          'actual_express_start':v['actual_express_start'],'station_visits':v['station_visits']} for v in self.buses.values()],
                'solve_calls':self.solve_calls}


class DiscardLog(io.TextIOBase):
    def write(self,s):return len(s)
    def flush(self):pass


def run_scenario(scenario,emit=None,control=None,record_frames=True,algorithm_parameters=None):
    if len(scenario['days'])!=1:raise ValueError('每轮仿真只能包含一天，请重新生成单日场景')
    root=Path(__file__).resolve().parent.parent
    algorithm_source=source_info()
    sources=['tianjin_sim/engine.py','tianjin_sim/express.py','tianjin_sim/metrics.py','tianjin_sim/journeys.py','tianjin_sim/diagnostics.py','tianjin_sim/algorithm_source.py','tianjin_sim/cruise_adapter.py','tianjin_sim/parameters.py']
    source_hashes=dict(algorithm_source['files'])
    source_hashes.update({name:hashlib.sha256((root/name).read_bytes()).hexdigest()[:16] for name in sources})
    results=[]
    for day in scenario['days']:
        with contextlib.redirect_stdout(DiscardLog()),contextlib.redirect_stderr(DiscardLog()):
            sim=Simulator(scenario,day,emit=emit,control=control,record_frames=record_frames,algorithm_parameters=algorithm_parameters)
            result=sim.run()
        results.append(result)
    return {'days':results,'summary':{**results[0]['final'],
            'final_completed':results[0]['final']['completed'],
            'acceptance_basis':'已成功分配的去重订单数 / 当天全部请求订单数；不要求已送达',
            'delay_basis':'按人数加权的 max(0, 实际下车 - 实际上车 - 上下车站直达时间)，仅已完成顾客',
            'wait_basis':WAIT_BASIS,
            'occupancy_basis':'逐车统计：本车乘客在车分钟 / 本车营业分钟，包含空车、停站和锁定时间',
            'runtime_basis':'每次实际派单尝试的筛选、匹配及接单后路线生成耗时；包含未匹配尝试，排除动画、暂停、数据生成及模拟行驶'},
            'metric_version':METRIC_VERSION,
            'fingerprint':scenario['fingerprint'],
            'algorithm_sources':source_hashes,
            'algorithm_source':algorithm_source,
            'algorithm_parameters':dict(engine=algorithm_source['engine'],values=getattr(sim.algorithm,'parameters',{})),
            'method':('巡游调用 当前算法的 cruise_solver.solve_route 三算子启发式，按综合成本增量选车；候车和乘车超时计软成本，保留实际容量限制；' if algorithm_source['engine']=='cruise_solver' else '巡游调用 optimizer 与 order_route_events；')+'快线按本地排班、锁定、已出车方向站序和容量匹配，沿保存路径运行。OSM 恒速行驶，计算阶段只使用本地场景快照。'}
