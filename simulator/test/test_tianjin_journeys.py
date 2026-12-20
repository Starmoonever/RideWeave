"""里程及逐订单路线测试，覆盖营业截止、未接订单和回放截断。"""
import csv
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from tianjin_sim.journeys import clip_segments, mileage_report, order_route, refresh_mileage
from tianjin_sim.metrics import assignment_wait, metrics
from tianjin_sim.scenario import km
from tianjin_sim import server
from test_tianjin_sim import tiny_scene, order, simulate


class JourneyTests(unittest.TestCase):
    def test_mileage_counts_repeated_edges_and_partial_cutoff(self):
        nodes={'1':[117,39],'2':[117.01,39]}
        segments=[[1,480,481,1,2],[1,482,483,2,1],[1,484,486,1,2]]
        fleet=[{'id':1},{'id':2}]
        result=mileage_report(fleet,{'1':segments,'2':[]},nodes,480,485)
        edge=km(nodes['1'],nodes['2'])
        self.assertAlmostEqual(edge*2.5,result['total_distance_km'])
        self.assertAlmostEqual(edge*1.25,result['average_distance_km'])
        self.assertAlmostEqual(edge*30,result['buses'][0]['average_km_per_hour'])
        self.assertEqual(0,result['buses'][1]['distance_km'])
        self.assertIsNone(mileage_report(fleet,{},nodes,480,485)['total_distance_km'])

    def test_zero_duration_has_no_average_rate(self):
        result=mileage_report([{'id':1}],{1:[]},{},480,480)
        self.assertEqual(0,result['total_distance_km'])
        self.assertIsNone(result['buses'][0]['average_km_per_hour'])

    def test_actual_route_excludes_pickup_drive_and_after_dropoff(self):
        scene=tiny_scene([order()]);nodes=scene['graph']['nodes']
        o=dict(scene['days'][0]['orders'][0],assigned_at=480,pickup_at=481,dropoff_at=484,vehicle=1)
        day={'trajectories':{'1':[[1,480,482,1,2],[1,482,483,2,3],[1,483,485,3,2]]}}
        result=order_route(scene,day,o)
        self.assertEqual('completed',result['actual_status'])
        self.assertEqual([nodes['1'],nodes['2'],nodes['3']],result['direct']['points'])
        self.assertEqual(3,len(result['actual_segments']))
        self.assertAlmostEqual((nodes['1'][0]+nodes['2'][0])/2,result['actual_segments'][0][0][0])
        self.assertAlmostEqual((nodes['3'][0]+nodes['2'][0])/2,result['actual_segments'][-1][-1][0])
        replay=order_route(scene,day,o,at=482.5)
        self.assertEqual('partial',replay['actual_status'])
        self.assertEqual(2,len(replay['actual_segments']))
        self.assertLess(replay['actual_distance_km'],result['actual_distance_km'])
        before=order_route(scene,day,o,at=480.5)
        self.assertEqual('not_boarded',before['actual_status'])
        self.assertEqual([],before['actual_segments'])

    def test_unaccepted_and_old_missing_trajectory_never_fabricate_green_route(self):
        scene=tiny_scene([order()]);o=scene['days'][0]['orders'][0]
        result=order_route(scene,{},o)
        self.assertEqual('not_boarded',result['actual_status'])
        self.assertIsNone(result['actual_distance_km'])
        result=order_route(scene,{},dict(o,pickup_at=480,vehicle=1))
        self.assertEqual('unavailable',result['actual_status'])

    def test_end_of_day_includes_unfinished_current_edge(self):
        scene=tiny_scene([order()],end='08:01')
        day=simulate(scene)
        # 本车从营业开始一直行驶，速度 30km/h，截止一分钟应为 0.5km。
        self.assertAlmostEqual(.5,day['buses'][0]['distance_km'])
        self.assertEqual('onboard',day['orders'][0]['state'])
        result={'days':[day]};refresh_mileage(scene,result)
        self.assertAlmostEqual(.5,result['summary']['total_distance_km'])
        route=order_route(scene,day,day['orders'][0])
        self.assertEqual('partial',route['actual_status'])
        self.assertAlmostEqual(.5,route['actual_distance_km'])

    def test_assignment_wait_nonnegative_missing_and_order_average(self):
        rows=[dict(assigned_at=1,pickup_at=7,passengers=3),
              dict(assigned_at=3,pickup_at=5,passengers=1),
              dict(assigned_at=1,pickup_at=None,passengers=99)]
        m=metrics(rows)
        self.assertNotIn('average_wait',m)
        self.assertEqual(4,m['average_order_wait'])
        self.assertEqual(2,m['waited_orders'])
        self.assertIsNone(assignment_wait(dict(pickup_at=4)))
        self.assertEqual(0,assignment_wait(dict(assigned_at=5,pickup_at=4)))

    def test_route_and_mileage_download_endpoints(self):
        scene=tiny_scene([order()],end='08:01');day=simulate(scene);identifier='d'*32
        with TemporaryDirectory() as tmp,patch.object(server,'RUNTIME',Path(tmp)):
            folder=Path(tmp)/('run_'+identifier);folder.mkdir()
            (folder/'scenario.json').write_text(json.dumps(scene),encoding='utf-8')
            (folder/'result.json').write_text(json.dumps({'days':[day]}),encoding='utf-8')
            result=server.order_route_result(identifier,1)
            self.assertAlmostEqual(.5,result['actual_distance_km'])
            rows=list(csv.DictReader(io.StringIO(server.mileage_csv(identifier).body.decode('utf-8-sig'))))
            self.assertAlmostEqual(.5,float(rows[0]['总里程公里']))
            self.assertAlmostEqual(30,float(rows[0]['平均每小时里程公里']))


if __name__=='__main__':unittest.main()
