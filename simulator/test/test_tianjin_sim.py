"""天津仿真：数据可复现、真实事件时间、完成率分母和人数加权。全部离线。"""
import json
import unittest
from copy import deepcopy
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic import ValidationError
from tianjin_sim.scenario import Settings,RoadGraph,generate,build_graph,inside,validate_import
from tianjin_sim.engine import Simulator,metrics,run_scenario


def tiny_scene(orders=None,end='09:00',capacity=2,stop=0):
    nodes={'1':[117.20,39.12],'2':[117.21,39.12],'3':[117.215,39.12]}
    graph={'nodes':nodes,'edges':[[1,2],[2,1],[2,3],[3,2]],'stop_nodes':[1,2,3]}
    cfg=Settings(simulation_date='2026-09-21',start_time='08:00',end_time=end,
                 order_count=len(orders or []),bus_count=1,capacity=capacity,random_stations=3,
                 speed=30,stop_seconds=stop,max_wait=30).model_dump(mode='json')
    stations=[{'id':n,'node':n,'pos':nodes[str(n)],'name':f'站{n}','fixed':False} for n in (1,2,3)]
    day={'date':'2026-09-21','stations':stations,'buses':[{'id':1,'node':1,'capacity':capacity}],'orders':orders or []}
    return {'version':2,'fingerprint':'test','settings':cfg,'graph':graph,'days':[day]}


class SimpleAlgorithm:
    """执行器测试专用，确定性分配；生产适配器另用真实 worker 做集成验证。"""
    def __init__(self,e):self.e=e
    def choose(self,o):
        for v in self.e.buses.values():
            if self.e.reserved(v)+o['passengers']<=v['capacity']:return v['id'],'已分配'
        return None,'无容量'
    def reorder(self,v):
        tasks=[]
        for oid in v['orders']:
            o=self.e.orders[oid]
            for kind in (['dropoff'] if o['state']=='onboard' else ['pickup','dropoff']):
                tasks.append({'order':oid,'kind':kind,'station':o[kind]})
        return tasks


def order(oid=1,request=480,pickup=1,dropoff=3,passengers=1,walk=0):
    graph=RoadGraph(tiny_scene()['graph'])
    return {'id':oid,'request':request,'pickup':pickup,'dropoff':dropoff,'passengers':passengers,
            'walk':walk,'direct':graph.shortest(pickup,dropoff)[0]/30*60}


def simulate(scene):
    return Simulator(scene,scene['days'][0],algorithm_factory=SimpleAlgorithm).run()


class MetricTests(unittest.TestCase):
    def test_actual_elapsed_clamped_and_passenger_weighted(self):
        rows=[dict(request=0,assigned_at=0,pickup_at=0,dropoff_at=8,direct=10,passengers=1),
              dict(request=0,assigned_at=0,pickup_at=0,dropoff_at=14,direct=10,passengers=3),
              dict(request=0,dropoff_at=None,direct=10,passengers=8)]
        m=metrics(rows)
        self.assertEqual(2/3,m['completion_rate']);self.assertEqual(3,m['average_delay'])
        self.assertEqual(4,m['completed_passengers'])
    def test_no_completed_customers_is_not_zero_delay(self):
        m=metrics([dict(dropoff_at=None,passengers=3)])
        self.assertIsNone(m['average_delay']);self.assertEqual(0,m['completion_rate'])
        self.assertIsNone(metrics([])['completion_rate'])
    def test_cutoff_excludes_later_completed_orders(self):
        self.assertEqual(0,metrics([dict(request=0,dropoff_at=15,direct=10,passengers=1)],at=10)['completed'])
    def test_end_time_inclusive_and_unmatched_requests_in_denominator(self):
        rows=[dict(request=0,dropoff_at=10,direct=5,passengers=1),
              dict(request=0,dropoff_at=10.01,direct=5,passengers=1),
              dict(request=0,dropoff_at=None,direct=5,passengers=3)]
        self.assertEqual(1/3,metrics(rows,at=10)['completion_rate'])
    def test_summary_and_live_metric_stop_at_end_time(self):
        scene=tiny_scene([order(request=480.8),order(2,passengers=3)],end='08:01')
        def factory(s,d,**kwargs):return Simulator(s,d,algorithm_factory=SimpleAlgorithm,**kwargs)
        with patch('tianjin_sim.engine.Simulator',side_effect=factory):
            result=run_scenario(scene)
        self.assertEqual(2,result['summary']['total'])
        self.assertEqual(0,result['summary']['completed'])
        self.assertEqual(0,result['summary']['completion_rate'])
        self.assertEqual(0,result['summary']['final_completed'])
        self.assertEqual(0,result['days'][0]['frames'][-1]['within_hours']['completed'])
        self.assertEqual(0,result['days'][0]['frames'][-1]['metrics']['completed'])
        self.assertEqual(481,result['days'][0]['frames'][-1]['time'])
        self.assertIsNone(result['days'][0]['orders'][0]['dropoff_at'])


class EventTests(unittest.TestCase):
    def test_single_order_direct_trip_has_zero_delay(self):
        r=simulate(tiny_scene([order()]))
        o=r['orders'][0]
        self.assertAlmostEqual(480+o['direct'],o['dropoff_at'])
        self.assertAlmostEqual(0,o['delay']);self.assertEqual('completed',o['state'])
    def test_wait_is_separate_from_ride_delay_and_onboard_stop_is_included(self):
        o=simulate(tiny_scene([order(walk=2)],stop=30))['orders'][0]
        self.assertEqual(482,o['pickup_at']);self.assertAlmostEqual(.5,o['delay'])
        self.assertEqual(482,o['ready_at']);self.assertEqual(2,o['wait'])
    def test_cutoff_keeps_onboard_order_in_denominator(self):
        r=simulate(tiny_scene([order(request=480.8)],end='08:01'))
        self.assertEqual(1,r['final']['total']);self.assertEqual(0,r['final']['completed'])
        self.assertEqual('onboard',r['orders'][0]['state']);self.assertIsNone(r['orders'][0]['delay'])
    def test_does_not_continue_serving_after_closing(self):
        r=simulate(tiny_scene([order(request=480.8)],end='08:01'))
        self.assertEqual(0,r['cutoff']['completed']);self.assertEqual(0,r['final']['completed'])
        self.assertEqual(481,r['frames'][-1]['time'])
        self.assertEqual('onboard',r['orders'][0]['state'])
    def test_capacity_released_before_reassignment(self):
        r=simulate(tiny_scene([order(1,passengers=2),order(2,request=480.1,passengers=2)],capacity=2))
        a,b=r['orders'];self.assertEqual(2,r['final']['completed'])
        self.assertGreaterEqual(b['assigned_at'],a['dropoff_at'])
        self.assertTrue(all(v['onboard']<=v['capacity'] and v['reserved']<=v['capacity']
                            for f in r['frames'] for v in f['buses']))
    def test_unassignable_order_times_out(self):
        s=tiny_scene([order(passengers=3)],capacity=2);s['settings']['max_wait']=2
        o=simulate(s)['orders'][0];self.assertEqual('failed',o['state']);self.assertIsNone(o['assigned_at'])
    def test_mid_edge_position_not_teleported_by_new_order(self):
        s=tiny_scene([order(pickup=3,dropoff=1),order(2,request=480.5,pickup=2,dropoff=3)],capacity=2)
        r=simulate(s)
        frame=next(f for f in r['frames'] if f['time']==481)
        pos=frame['buses'][0]['pos'];self.assertGreater(pos[0],117.20);self.assertLess(pos[0],117.21)
        for o in r['orders']:
            if o['dropoff_at'] is not None:self.assertGreaterEqual(o['dropoff_at'],o['pickup_at'])
    def test_zero_orders_and_input_not_mutated(self):
        s=tiny_scene([]);before=deepcopy(s);r=simulate(s)
        self.assertEqual(s,before);self.assertEqual(0,r['final']['total'])


class ScenarioTests(unittest.TestCase):
    def test_single_day_exact_counts_reproducible_including_weekends(self):
        for day in ('2026-09-21','2026-09-26','2026-09-27'):
            cfg=Settings(simulation_date=day,order_count=7,random_stations=3,bus_count=2)
            a=generate(cfg.model_dump(mode='json'),tiny_scene()['graph']);b=generate(cfg.model_dump(mode='json'),tiny_scene()['graph'])
            self.assertEqual(a,b);self.assertEqual(1,len(a['days']))
            self.assertEqual(day,a['days'][0]['date']);self.assertEqual(7,len(a['days'][0]['orders']))
            self.assertEqual(a,validate_import(a))
    def test_multi_day_scene_rejected_before_execution(self):
        scene=tiny_scene([order()]);scene['days'].append(deepcopy(scene['days'][0]))
        with self.assertRaises(ValueError):run_scenario(scene)
        with self.assertRaises(ValueError):validate_import(scene)
    def test_legacy_scene_rejected_without_deleting_it(self):
        scene=tiny_scene([order()]);scene['version']=1;before=deepcopy(scene)
        with self.assertRaises(ValueError):validate_import(scene)
        self.assertEqual(before,scene)
    def test_fixed_station_snapped_and_capacity_override(self):
        cfg=Settings(simulation_date='2026-09-21',order_count=2,
                     random_stations=1,bus_count=2,capacities=[4,8],fixed_stations=[{'name':'我的站','pos':[117.2001,39.1201]}])
        s=generate(cfg.model_dump(mode='json'),tiny_scene()['graph'])
        p=s['days'][0]['stations'][0];self.assertTrue(p['fixed']);self.assertEqual(1,p['node'])
        self.assertEqual([4,8],[v['capacity'] for v in s['days'][0]['buses']])
    def test_non_tianjin_or_cross_midnight_or_wrong_capacity_rejected(self):
        for change in [dict(start_time='19:00',end_time='07:00'),dict(capacities=[1]),
                       dict(polygon=[[0,0],[1,0],[1,1]]),dict(order_count=-1),dict(order_count=1501),dict(drain=True),dict(end_date='2026-09-27')]:
            with self.assertRaises(ValidationError):Settings(**change)
    def test_import_wrong_direct_time_or_count_rejected(self):
        s=generate(Settings(simulation_date='2026-09-21',order_count=2,random_stations=3).model_dump(mode='json'),tiny_scene()['graph'])
        s['days'][0]['orders'][0]['direct']+=5
        with self.assertRaises(ValueError):validate_import(s)
    def test_one_way_routing_and_disconnected_component(self):
        elements=[{'type':'node','id':i,'lon':117.20+i*.001,'lat':39.12} for i in (1,2,3,4)]
        elements += [{'type':'way','id':8,'nodes':[1,2,3,1],'tags':{'highway':'residential','oneway':'yes'}},
                     {'type':'way','id':9,'nodes':[3,4],'tags':{'highway':'residential','oneway':'yes'}}]
        raw=build_graph(elements);self.assertNotIn('4',raw['nodes'])
        self.assertEqual([2,3,1],RoadGraph(raw).shortest(2,1)[1])


if __name__=='__main__':unittest.main()
