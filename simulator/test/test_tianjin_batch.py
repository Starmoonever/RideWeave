"""Batch experiment pairing and simulation-only acceleration preserve the contract."""
import unittest
from copy import deepcopy
from unittest.mock import patch

from tianjin_sim import engine
from tianjin_sim.batch import make_scene
from tianjin_sim.batch_roads import TargetRoadGraph
from tianjin_sim.scenario import RoadGraph, Settings
from test_tianjin_sim import tiny_scene, SimpleAlgorithm, order


class BatchTests(unittest.TestCase):
    def test_fifty_vehicles_and_capacities_are_accepted(self):
        self.assertEqual(50, Settings(bus_count=50,capacities=[20]*50).bus_count)
        with self.assertRaises(ValueError):Settings(bus_count=51)

    def test_shared_orders_and_nested_fleet(self):
        master=tiny_scene([order(i+1,request=480+i) for i in range(12)])
        master['days'][0]['buses']=[dict(id=i+1,capacity=20,node=i%3+1) for i in range(50)]
        before=deepcopy(master)
        a,b=make_scene(master,1,8),make_scene(master,50,8)
        self.assertEqual(a['days'][0]['orders'],b['days'][0]['orders'])
        self.assertEqual(a['days'][0]['buses'],b['days'][0]['buses'][:1])
        c=make_scene(master,1,12)
        self.assertLessEqual({o['sample_order_id'] for o in a['days'][0]['orders']},
                             {o['sample_order_id'] for o in c['days'][0]['orders']})
        self.assertEqual(before,master)

    def test_target_cache_keeps_directed_distances_and_valid_paths(self):
        raw=tiny_scene()['graph'];raw['edges']=[[1,2],[2,3],[3,1]]
        slow,fast=RoadGraph(raw),TargetRoadGraph(raw)
        for a in (1,2,3):
            for b in (1,2,3):
                x,path=fast.shortest(a,b)
                self.assertAlmostEqual(slow.shortest(a,b)[0],x,places=12)
                self.assertEqual(a,path[0]);self.assertEqual(b,path[-1])
                self.assertTrue(all([p,q] in raw['edges'] for p,q in zip(path,path[1:])))
        for node,pos in slow.nodes.items():self.assertEqual(node,fast.nearest(pos))

    def test_headless_keeps_order_outcomes_and_trajectories(self):
        scene=tiny_scene([order(),order(2,request=481,pickup=2,dropoff=3)],end='08:20')
        normal=engine.Simulator(scene,scene['days'][0],algorithm_factory=SimpleAlgorithm).run()
        with patch.object(engine,'RoadGraph',TargetRoadGraph):
            headless=engine.Simulator(scene,scene['days'][0],algorithm_factory=SimpleAlgorithm,record_frames=False).run()
        for a,b in zip(normal['orders'],headless['orders']):
            for key in ('assigned_at','pickup_at','dropoff_at','vehicle','state','delay','wait'):
                self.assertEqual(a[key],b[key])
        self.assertEqual(normal['trajectories'],headless['trajectories'])
        self.assertEqual(1,len(headless['frames']))
        self.assertGreater(len(normal['frames']),1)


if __name__=='__main__':unittest.main()
