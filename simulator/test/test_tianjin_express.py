"""固定快线的输入、锁定边界、站序、路径执行和混合统计。"""
import unittest
from copy import deepcopy
from pydantic import ValidationError
from tianjin_sim.scenario import Settings,generate,validate_import
from tianjin_sim.engine import Simulator
from test_tianjin_sim import tiny_scene,SimpleAlgorithm,order


class CruiseAlgorithm(SimpleAlgorithm):
    def choose(self,o):
        for v in self.e.buses.values():
            if self.e.can_cruise(v) and self.e.reserved(v)+o['passengers']<=v['capacity']:return v['id'],'巡游已分配'
        return None,'无巡游可用车辆'


def express_scene(orders=None,start='08:00',end='08:10',lock=0,cycle='once',direction='forward',share=0):
    raw=tiny_scene()['graph'];points=list(raw['nodes'].values())
    cfg=Settings(simulation_date='2026-09-21',start_time='08:00',end_time='08:20',order_count=len(orders or []),
        bus_count=1,capacity=2,random_stations=0,fixed_stations=[{'name':f'固定站 {i+1}','pos':p} for i,p in enumerate(points)],
        fixed_routes=[{'id':1,'name':'测试快线','stations':[1,2,3]}],express_share=share,
        vehicle_schedules=[dict(vehicle_id=1,route_id=1,start=start,end=end,lock_minutes=lock,direction=direction,cycle=cycle)],
        speed=30,stop_seconds=0,max_walk=0,max_wait=15)
    scene=generate(cfg.model_dump(mode='json'),raw)
    scene['days'][0]['buses'][0]['node']=1
    if orders is not None:scene['days'][0]['orders']=deepcopy(orders)
    return scene


def fast_order(oid=1,request=480.1,pickup=2,dropoff=3,direction='forward',passengers=1):
    return {**order(oid,request,pickup,dropoff,passengers), 'order_Type':'3','route_id':1,'direction':direction}


def engine(scene):return Simulator(scene,scene['days'][0],algorithm_factory=CruiseAlgorithm)


class ExpressTests(unittest.TestCase):
    def test_generation_has_exact_type_count_and_valid_fixed_station_order(self):
        base=express_scene();cfg=Settings.model_validate({**base['settings'],'order_count':10,'express_share':40})
        a=generate(cfg.model_dump(mode='json'),base['graph']);b=generate(cfg.model_dump(mode='json'),base['graph'])
        self.assertEqual(a,b);fast=[o for o in a['days'][0]['orders'] if o['order_Type']=='3']
        self.assertEqual(4,len(fast));self.assertTrue(all(o['pickup']<o['dropoff'] for o in fast))
        self.assertEqual(a,validate_import(a))
        corrupted=deepcopy(a);corrupted['days'][0]['stations'][0]['fixed']=False
        with self.assertRaises(ValueError):validate_import(corrupted)
        a['days'][0]['routes'][0]['paths']['forward'][0]=[1,3]
        with self.assertRaises(ValueError):validate_import(a)

    def test_invalid_station_schedule_and_order_share_rejected(self):
        base=express_scene()['settings']
        changes=[{'express_share':30,'vehicle_schedules':[]},
                 {'fixed_routes':[{'id':1,'name':'非法','stations':[1,4]}]},
                 {'vehicle_schedules':[{**base['vehicle_schedules'][0],'end':'09:00'}]},
                 {'vehicle_schedules':base['vehicle_schedules']*2}]
        for change in changes:
            with self.assertRaises(ValidationError):Settings.model_validate({**base,**change})

    def test_lock_interval_is_inclusive_at_start_exclusive_at_shift_start(self):
        e=engine(express_scene(start='08:10',end='08:15',lock=5));v=e.buses[1]
        e.now=484.99;self.assertTrue(e.can_cruise(v));self.assertFalse(e.locked(v))
        e.now=485;self.assertFalse(e.can_cruise(v));self.assertTrue(e.locked(v))
        e.now=490;self.assertFalse(e.locked(v));self.assertFalse(e.can_cruise(v))

    def test_direction_passed_pickup_capacity_and_shift_end_filter(self):
        e=engine(express_scene());v=e.buses[1];v.update(mode='express',route_index=1,direction='forward',trip=1)
        o={**fast_order(),'ready_at':480.1};e.now=481
        self.assertEqual(1,e.choose_express(o)[0])
        self.assertIsNone(e.choose_express({**o,'pickup':1})[0])
        self.assertIsNone(e.choose_express({**o,'direction':'reverse'})[0])
        self.assertIsNone(e.choose_express({**o,'route_id':2})[0])
        self.assertIsNone(e.choose_express({**o,'passengers':3})[0])
        v['mode']='positioning';self.assertIsNone(e.choose_express(o)[0])
        v['mode']='express';e.now=490;self.assertIsNone(e.choose_express(o)[0])

    def test_express_uses_fixed_sequence_and_records_type_statistics(self):
        r=engine(express_scene([fast_order()])).run();o=r['orders'][0]
        self.assertEqual('completed',o['state'])
        self.assertLess(o['assigned_at'],o['pickup_at']);self.assertLess(o['pickup_at'],o['dropoff_at'])
        self.assertEqual([1,2,3],[p['station'] for p in r['buses'][0]['station_visits']])
        self.assertEqual(1,r['by_type']['express']['completed']);self.assertEqual(0,r['by_type']['cruise']['total'])

    def test_neither_order_type_assigned_during_lock_then_express_can_board(self):
        r=engine(express_scene([fast_order(pickup=1),{**order(2,request=481),'order_Type':'1'}],start='08:05',lock=5)).run()
        fast,cruise=r['orders']
        self.assertGreaterEqual(fast['assigned_at'],485)
        self.assertTrue(cruise['assigned_at'] is None or cruise['assigned_at']>=490)
        self.assertTrue(all(o['assigned_at'] is None or not 480<=o['assigned_at']<485 for o in r['orders']))

    def test_old_cruise_order_finishes_before_vehicle_switches_without_teleport(self):
        r=engine(express_scene([{**order(request=480),'order_Type':'1'}],start='08:01',lock=0)).run()
        self.assertEqual('completed',r['orders'][0]['state'])
        self.assertGreater(r['buses'][0]['actual_express_start'],r['orders'][0]['dropoff_at'])

    def test_shuttle_reverses_at_terminal_and_loop_deadheads_to_origin(self):
        shuttle=engine(express_scene(cycle='shuttle')).run()
        visits=shuttle['buses'][0]['station_visits']
        self.assertEqual([1,2,3,3,2,1],[v['station'] for v in visits[:6]])
        self.assertEqual(['forward']*3+['reverse']*3,[v['direction'] for v in visits[:6]])
        loop=engine(express_scene(cycle='loop')).run()
        self.assertEqual([1,2,3,1,2,3],[v['station'] for v in loop['buses'][0]['station_visits'][:6]])

    def test_once_waits_until_end_then_returns_to_cruise(self):
        r=engine(express_scene([{**order(request=491),'order_Type':'2'}])).run()
        self.assertEqual('completed',r['orders'][0]['state']);self.assertGreaterEqual(r['orders'][0]['assigned_at'],490)
        self.assertEqual(3,len(r['buses'][0]['station_visits']))

    def test_shift_end_stops_new_orders_but_daily_end_is_hard_stop(self):
        scene=express_scene([fast_order(request=480,pickup=1,dropoff=3)],end='08:01')
        r=engine(scene).run();self.assertEqual('completed',r['orders'][0]['state'])
        scene['settings']['end_time']='08:01'
        r=engine(scene).run();self.assertEqual('onboard',r['orders'][0]['state'])
        self.assertEqual(481,r['frames'][-1]['time'])


if __name__=='__main__':unittest.main()
