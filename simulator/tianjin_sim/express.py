"""本地快线执行规则：排班、锁定、固定路径、站序和接客资格。"""
from .scenario import minute, km
from .diagnostics import describe


class ExpressOperations:
    def setup_express(self):
        self.routes={r['id']:r for r in self.day.get('routes',[])}
        schedules={s['vehicle_id']:s for s in self.settings.get('vehicle_schedules',[])}
        for v in self.buses.values():
            v.update(mode='cruise',schedule=schedules.get(v['id']),express_path=[],at_stop=False,
                     route_index=0,trip=0,station_visits=[],actual_express_start=None)
            if v['schedule']:
                s=v['schedule'];v['direction']=s['direction']
                for t in (minute(s['start'])-s['lock_minutes'],minute(s['start']),minute(s['end'])):
                    self.push(max(self.start,t),'schedule',v['id'])

    def locked(self,v):
        s=v.get('schedule')
        return bool(s and minute(s['start'])-s['lock_minutes']<=self.now<minute(s['start']))

    def can_cruise(self,v):
        s=v.get('schedule')
        return v.get('mode','cruise')=='cruise' and not self.locked(v) and not (
            s and minute(s['start'])<=self.now<minute(s['end']))

    def sequence(self,v):
        seq=self.routes[v['schedule']['route_id']]['stations']
        return seq if v['direction']=='forward' else seq[::-1]

    def update_express_modes(self):
        for v in self.buses.values():
            s=v.get('schedule')
            if not s:continue
            begin,end=minute(s['start']),minute(s['end'])
            if self.now>=end:
                if v['mode']!='cruise' and not v['orders'] and not v['leg']:
                    v.update(mode='cruise',tasks=[],express_path=[],at_stop=False)
                continue
            if self.now>=begin-s['lock_minutes'] and v['mode']=='cruise' and not v['orders'] and not v['leg']:
                self.begin_positioning(v)

    def begin_positioning(self,v):
        v.update(mode='positioning',route_index=0,at_stop=False)
        target=self.stations[self.sequence(v)[0]]['node']
        v['express_path']=self.graph.shortest(v['node'],target)[1][1:]
        self.fixed_tasks(v)
        self.advance_express(v)

    def fixed_tasks(self,v):
        v['tasks']=[{'kind':'fixed_stop','station':s} for s in self.sequence(v)[v['route_index']:]]

    def express_eta(self,v,index):
        """到本趟未经过站点的行驶与停站时间；不预测下一趟。"""
        t=max(0,v['dwell_until']-self.now)
        node=v['node'];path=v['express_path']
        if v['leg']:
            t=max(t,v['leg']['end']-self.now);node=v['leg']['b']
        for nxt in path:
            t+=km(self.graph.nodes[node],self.graph.nodes[nxt])/self.settings['speed']*60;node=nxt
        routes=self.routes[v['schedule']['route_id']]['paths'][v['direction']]
        for segment in routes[v['route_index']:index]:
            t+=sum(km(self.graph.nodes[a],self.graph.nodes[b]) for a,b in zip(segment,segment[1:]))/self.settings['speed']*60
            t+=self.settings['stop_seconds']/60
        return t

    def choose_express(self,o):
        candidates=[]
        for v in self.buses.values():
            s=v.get('schedule')
            if not s:
                self.reject_vehicle(v,'no_express_schedule','该车当天未配置快线排班');continue
            if self.locked(v):
                self.reject_vehicle(v,'locked',f"快线 {s['start']} 开始，提前锁定 {s['lock_minutes']} 分钟");continue
            if v['mode']!='express':
                self.reject_vehicle(v,'express_not_departed','车辆状态：'+self.service_label(v));continue
            if not minute(s['start'])<=self.now<minute(s['end']):
                self.reject_vehicle(v,'express_inactive',f"当前不在 {s['start']}–{s['end']} 快线接单时段内");continue
            if s['route_id']!=o.get('route_id'):
                self.reject_vehicle(v,'route_mismatch',f"车辆线路 {s['route_id']}，订单线路 {o.get('route_id')}");continue
            if v['direction']!=o.get('direction'):
                self.reject_vehicle(v,'direction_mismatch',f"车辆方向 {v['direction']}，订单方向 {o.get('direction')}");continue
            seq=self.sequence(v)
            if o['pickup'] not in seq or o['dropoff'] not in seq:
                self.reject_vehicle(v,'stations_missing','本趟固定站序中缺少上车站或下车站');continue
            pickup,dropoff=seq.index(o['pickup']),seq.index(o['dropoff'])
            if pickup>=dropoff:
                self.reject_vehicle(v,'station_order',f'上车站序 {pickup+1}，下车站序 {dropoff+1}，本趟不能先上后下');continue
            if v['route_index']>pickup:
                self.reject_vehicle(v,'pickup_passed',f"本趟已行至第 {v['route_index']+1} 站，上车站为第 {pickup+1} 站");continue
            if self.reserved(v)+o['passengers']>v['capacity']:
                self.reject_vehicle(v,'capacity',f"已预占 {self.reserved(v)} 人 + 本单 {o['passengers']} 人 > 容量 {v['capacity']} 人");continue
            eta=self.express_eta(v,pickup)
            if o['ready_at']-(self.now+eta)>self.settings['vehicle_wait']:
                self.reject_vehicle(v,'vehicle_wait',f"预计车等人 {o['ready_at']-self.now-eta:.2f} 分钟 > 上限 {self.settings['vehicle_wait']:.2f} 分钟");continue
            if self.now+eta>=minute(s['end']):
                self.reject_vehicle(v,'express_pickup_after_end',f"预计 {eta:.2f} 分钟后到上车站，届时已达到快线结束时间 {s['end']}");continue
            candidates.append((max(self.now+eta,o['ready_at']),v['id']))
        if not candidates:return None,describe(self.attempt_rejections)
        return min(candidates)[1],'快线已分配'

    def express_service(self,v):
        station=self.sequence(v)[v['route_index']];changed=False
        for kind in ('dropoff','pickup'):
            for oid in list(v['orders']):
                o=self.orders[oid]
                if o[kind]!=station:continue
                if kind=='dropoff' and o['state']=='onboard':
                    o.update(state='completed',dropoff_at=self.now,reason='快线已抵达终点',delay=max(0,self.now-o['pickup_at']-o['direct']))
                    v['onboard']-=o['passengers'];v['orders'].remove(oid);changed=True
                elif kind=='pickup' and o['state']=='assigned' and o['ready_at']<=self.now+1e-8:
                    if v['onboard']+o['passengers']>v['capacity']:raise RuntimeError('快线执行检测到超载')
                    o.update(state='onboard',pickup_at=self.now,reason='快线已上车')
                    v['onboard']+=o['passengers'];changed=True
        return changed

    def advance_express(self,v):
        if v['leg']:return
        s=v['schedule'];begin,end=minute(s['start']),minute(s['end'])
        if self.now>=end and not v['orders']:
            v.update(mode='cruise',tasks=[],express_path=[],at_stop=False);return
        if v['mode']=='express_idle':return
        if v['dwell_until']>self.now+1e-8:
            self.push(v['dwell_until'],'service',v['id']);return
        if v['express_path']:
            a=v['node'];b=v['express_path'].pop(0)
            distance=km(self.graph.nodes[a],self.graph.nodes[b])
            self.start_leg(v,a,b,distance/self.settings['speed']*60,distance);return
        if v['mode']=='positioning':
            if self.now<begin:
                self.push(begin,'service',v['id']);return
            v['mode']='express';v['trip']+=1
            if v['actual_express_start'] is None:v['actual_express_start']=self.now
            self.push(self.now,'dispatch',None)
        if not v['at_stop']:
            v['at_stop']=True
            v['station_visits'].append({'time':self.now,'station':self.sequence(v)[v['route_index']],
                                        'trip':v['trip'],'direction':v['direction']})
            self.express_service(v)
            # 预留一个正的站点服务事件，确保零停站设置也不会在同一时刻无限折返。
            v['dwell_until']=self.now+max(self.settings['stop_seconds']/60,1e-6)
            self.push(v['dwell_until'],'service',v['id']);self.push(self.now,'dispatch',None);return
        changed=self.express_service(v)
        ready=[self.orders[i]['ready_at'] for i in v['orders'] if self.orders[i]['state']=='assigned'
               and self.orders[i]['pickup']==self.sequence(v)[v['route_index']]]
        if ready or changed:
            v['dwell_until']=max([self.now+max(self.settings['stop_seconds']/60,1e-6)]+ready)
            self.push(v['dwell_until'],'service',v['id']);self.push(self.now,'dispatch',None);return
        if self.now>=end and not v['orders']:
            v.update(mode='cruise',tasks=[],at_stop=False);self.push(self.now,'dispatch',None);return
        seq=self.sequence(v)
        if v['route_index']==len(seq)-1:
            if v['orders']:raise RuntimeError('快线到达终点时仍有未执行订单，站序异常')
            if s['cycle']=='once':v.update(mode='express_idle',tasks=[]);return
            if s['cycle']=='shuttle':v['direction']='reverse' if v['direction']=='forward' else 'forward'
            self.begin_positioning(v);return
        paths=self.routes[s['route_id']]['paths'][v['direction']]
        v['express_path']=list(paths[v['route_index']][1:]);v['route_index']+=1;v['at_stop']=False
        self.fixed_tasks(v);self.advance_express(v)

    def service_label(self,v):
        if self.locked(v):return '运力锁定'
        labels={'cruise':'巡游','positioning':'前往快线起点','express':'快线运行','express_idle':'快线本趟已结束'}
        if v.get('schedule') and minute(v['schedule']['start'])<=self.now<minute(v['schedule']['end']) and v['mode']=='cruise':
            return '完成旧任务后转快线'
        if v['mode']=='express' and self.now>=minute(v['schedule']['end']):return '快线停止接单，完成已接任务'
        return labels.get(v['mode'],v['mode'])
