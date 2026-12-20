"""新指标的统计边界、实际道路轨迹、增量传输及暂停/变速。"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tianjin_sim.metrics import metrics, occupancy_report, runtime_metrics, station_wait, assignment_wait, refresh_wait_metrics
from tianjin_sim.server import read_motion
from tianjin_sim.worker import Pacer, read_json
from test_tianjin_sim import tiny_scene, order, simulate, Simulator, SimpleAlgorithm
from test_tianjin_express import engine, express_scene


class MetricContractTests(unittest.TestCase):
    def test_weighted_ride_delay_excludes_preassignment_and_wait(self):
        orders=[dict(request=0,ready_at=16,assigned_at=10,pickup_at=20,dropoff_at=34,direct=10,passengers=3),
                dict(request=0,ready_at=1,assigned_at=1,pickup_at=3,dropoff_at=11,direct=10,passengers=1),
                dict(request=0,assigned_at=2,pickup_at=None,dropoff_at=None,direct=10,passengers=8),
                dict(request=0,assigned_at=None,pickup_at=None,dropoff_at=None,direct=10,passengers=6)]
        m=metrics(orders)
        self.assertEqual(3,m['average_delay'])
        self.assertEqual(6,m['average_order_wait']);self.assertNotIn('average_wait',m)
        self.assertEqual(2,m['waited_orders'])
        self.assertEqual(.75,m['acceptance_rate'])
        self.assertEqual(1,m['accepted_unfinished'])
        self.assertEqual(.5,m['completion_rate'])
        self.assertEqual(.5,metrics(orders,at=5)['acceptance_rate'])
        self.assertEqual(2,metrics(orders,at=5)['average_order_wait'])
        self.assertIsNone(metrics(orders,at=5)['average_delay'])

    def test_boarded_unfinished_passengers_count_for_wait_not_delay(self):
        o=dict(request=0,walk=5,assigned_at=3,pickup_at=8,dropoff_at=None,passengers=2,direct=5)
        m=metrics([o]);self.assertEqual(5,m['average_order_wait']);self.assertIsNone(m['average_delay'])
        self.assertEqual(1,m['acceptance_rate']);self.assertEqual(0,m['completion_rate'])
        self.assertIsNone(metrics([])['acceptance_rate'])
        self.assertIsNone(metrics([o],at=4)['average_order_wait'])

    def test_station_wait_remains_separate_from_assignment_wait(self):
        rows=[dict(ready_at=10,pickup_at=15,assigned_at=12,passengers=2),
              dict(ready_at=10,pickup_at=9,assigned_at=8,passengers=3),
              dict(ready_at=10,pickup_at=10,assigned_at=0,passengers=1),
              dict(ready_at=1,pickup_at=None,assigned_at=0,passengers=20)]
        m=metrics(rows)
        self.assertEqual(14/3,m['average_order_wait'])
        self.assertEqual([5,0,0,None],[station_wait(o) for o in rows])
        rows[0]['assigned_at']=1
        self.assertEqual(25/3,metrics(rows)['average_order_wait'])

    def test_assignment_wait_does_not_require_station_arrival(self):
        self.assertEqual(3,station_wait(dict(request=0,walk=5,pickup_at=8)))
        self.assertEqual(2,station_wait(dict(request=0,walk=5,ready_at=6,pickup_at=8)))
        row=dict(assigned_at=3,pickup_at=8,passengers=2)
        self.assertIsNone(station_wait(row))
        self.assertEqual(5,metrics([row])['average_order_wait'])
        self.assertEqual(1,metrics([row])['waited_orders'])
        self.assertEqual(2,metrics([row])['boarded_passengers'])

    def test_old_result_waits_are_recomputed_at_each_replay_time(self):
        o=dict(request=0,walk=4,assigned_at=2,pickup_at=10,dropoff_at=None,
               direct=2,passengers=3,order_Type='1',wait=8)
        old={'metric_version':3,'summary':{'average_wait':8},'algorithm_sources':{'optimizer.py':'unchanged'},
             'days':[{'orders':[o],'final':{'average_wait':8},'cutoff':{'average_wait':8},
                      'by_type':{'cruise':{},'express':{}},'trajectories':{1:[[1,4,5,1,2]]},
                      'frames':[{'time':9,'metrics':{},'within_hours':{}},{'time':10,'metrics':{}}]}]}
        result=refresh_wait_metrics(old);day=result['days'][0]
        self.assertEqual(6,result['metric_version']);self.assertEqual(3,result['source_metric_version'])
        self.assertNotIn('average_wait',result['summary']);self.assertNotIn('average_wait',day['final'])
        self.assertEqual(8,o['wait']);self.assertEqual(8,result['summary']['average_order_wait'])
        self.assertEqual(8,day['final']['average_order_wait']);self.assertEqual(8,day['cutoff']['average_order_wait'])
        self.assertEqual(8,day['by_type']['cruise']['average_order_wait'])
        self.assertIsNone(day['by_type']['express']['average_order_wait'])
        self.assertIsNone(day['frames'][0]['metrics']['average_order_wait'])
        self.assertIsNone(day['frames'][0]['within_hours']['average_order_wait'])
        self.assertEqual(8,day['frames'][1]['metrics']['average_order_wait'])
        self.assertEqual({1:[[1,4,5,1,2]]},day['trajectories'])
        self.assertEqual('unchanged',result['algorithm_sources']['optimizer.py'])

    def test_hourly_integral_includes_empty_bus_partial_hours_and_unfinished_rides(self):
        orders=[dict(vehicle=1,pickup_at=495,dropoff_at=525,passengers=4),
                dict(vehicle=1,pickup_at=535,dropoff_at=None,passengers=2)]
        buses=[dict(id=1,capacity=4),dict(id=2,capacity=8)]
        r=occupancy_report(orders,buses,490,550)
        self.assertEqual(150,r['passenger_minutes']);self.assertEqual(120,r['vehicle_minutes'])
        self.assertEqual(1.25,r['average_onboard']);self.assertAlmostEqual(150/720,r['seat_utilization'])
        self.assertEqual([(490,540),(540,550)],[(h['start'],h['end']) for h in r['hourly']])
        self.assertEqual([1.3,1.0],[h['average_onboard'] for h in r['hourly']])
        self.assertEqual([2.5,0],[v['average_onboard'] for v in r['buses']])
        self.assertIsNone(occupancy_report(orders,buses,490,490)['average_onboard'])

    def test_runtime_average_includes_failed_attempts_and_no_call_is_null(self):
        r=runtime_metrics([dict(elapsed_ms=10,matched=True),dict(elapsed_ms=30,matched=False)])
        self.assertEqual(20,r['average_runtime_ms']);self.assertEqual(2,r['dispatch_calls'])
        self.assertIsNone(runtime_metrics([])['average_runtime_ms'])

    def test_dispatch_timing_is_around_actual_attempts(self):
        s=tiny_scene([order(1),order(2,request=480.5,passengers=10)],end='08:03')
        clock=iter(n*.01 for n in range(1000))
        with patch('tianjin_sim.engine.time.perf_counter',side_effect=lambda:next(clock)):
            r=simulate(s)
        self.assertTrue(any(a['matched'] for a in r['dispatch_attempts']))
        self.assertTrue(any(not a['matched'] for a in r['dispatch_attempts']))
        self.assertAlmostEqual(10,r['final']['average_runtime_ms'])
        self.assertEqual(sum(o['dispatch_calls'] for o in r['orders']),r['final']['dispatch_calls'])


class MotionTests(unittest.TestCase):
    def check_road_segments(self,s,r):
        edges={tuple(pair) for pair in s['graph']['edges']}
        for rows in r['trajectories'].values():
            for seg in rows:
                self.assertIn(tuple(seg[3:5]),edges)
                self.assertLess(seg[1],seg[2])
            for a,b in zip(rows,rows[1:]):
                self.assertEqual(a[4],b[3]);self.assertGreaterEqual(b[1],a[2]-1e-8)

    def test_cruise_new_order_does_not_interrupt_current_road_edge(self):
        s=tiny_scene([order(pickup=3,dropoff=1),order(2,request=480.5,pickup=2)],end='08:10')
        r=simulate(s);self.check_road_segments(s,r)
        self.assertEqual([1,2],r['trajectories'][1][0][3:])
        self.assertLess(480.5,r['trajectories'][1][0][2])

    def test_express_shuttle_records_actual_road_edges(self):
        s=express_scene(cycle='shuttle');r=engine(s).run();self.check_road_segments(s,r)
        rows=r['trajectories'][1];self.assertTrue(any(a[3:]==[3,2] for a in rows))

    def test_mid_edge_closing_preserves_original_duration_for_interpolation(self):
        s=tiny_scene([order(request=480.8)],end='08:01');r=simulate(s)
        leg=r['trajectories'][1][-1]
        self.assertGreater(leg[2],481)
        self.assertLess(r['frames'][-1]['buses'][0]['pos'][0],s['graph']['nodes']['2'][0])

    def test_published_segments_are_lossless_and_not_duplicated(self):
        s=tiny_scene([order()],end='08:05');published=[]
        r=Simulator(s,s['days'][0],algorithm_factory=SimpleAlgorithm,emit=lambda f:published.extend(f['motion_segments'])).run()
        self.assertEqual(r['trajectories'][1],published)

    def test_incremental_cursor_handles_partial_last_line(self):
        with TemporaryDirectory() as folder:
            p=Path(folder)/'motion.jsonl'
            self.assertEqual(([],0),read_motion(p,0))
            first=b'[1,480,481,1,2]\n';second=b'[1,481,482,2,3]\n'
            p.write_bytes(first+second[:8]);rows,cursor=read_motion(p,0)
            self.assertEqual([[1,480,481,1,2]],rows);self.assertEqual(len(first),cursor)
            self.assertEqual(([],cursor),read_motion(p,cursor))
            p.write_bytes(first+second);self.assertEqual(([[1,481,482,2,3]],len(first+second)),read_motion(p,cursor))

    @unittest.skipUnless(shutil.which('node'),'Node is needed for the browser calculation module')
    def test_browser_interpolation_and_metrics(self):
        root=Path(__file__).resolve().parents[1]
        subprocess.run([shutil.which('node'),str(root/'test/tianjin_motion_checks.cjs')],cwd=root,check=True,capture_output=True)


class PacerTests(unittest.TestCase):
    def test_windows_reader_retries_only_transient_file_lock(self):
        with patch.object(Path,'read_text',side_effect=[PermissionError(),'{"time": 480}']),patch('tianjin_sim.worker.time.sleep') as sleep:
            self.assertEqual({'time':480},read_json(Path('state.json')))
            sleep.assert_called_once_with(.01)

    def test_pause_and_speed_change_preserve_elapsed_position(self):
        with TemporaryDirectory() as folder:
            folder=Path(folder);command=folder/'control.json';wall=[0.0];clocks=[]
            command.write_text(json.dumps(dict(speed=60,paused=False)),encoding='utf-8')
            def sleep(seconds):
                wall[0]+=seconds
                self.assertLess(wall[0],10,'Pacer did not reach the requested time')
                command.write_text(json.dumps(dict(speed=30 if wall[0]>=1 else 60,paused=.25<=wall[0]<.75)),encoding='utf-8')
            with patch('tianjin_sim.worker.time.monotonic',side_effect=lambda:wall[0]),patch('tianjin_sim.worker.time.sleep',side_effect=sleep),patch('tianjin_sim.worker.atomic_json',side_effect=lambda p,v:clocks.append((wall[0],v['time']))):
                pacer=Pacer(folder);pacer(480);pacer(482)
            self.assertAlmostEqual(482,pacer.current)
            self.assertGreater(wall[0],3)
            frozen=[value for t,value in clocks if .4<t<.7]
            self.assertTrue(frozen);self.assertAlmostEqual(min(frozen),max(frozen))
            self.assertTrue(all(480<=value<=482 for _,value in clocks))

    def test_cancel_interrupts_paused_clock(self):
        with TemporaryDirectory() as folder:
            folder=Path(folder);(folder/'control.json').write_text('{"paused":true,"cancel":true,"speed":60}',encoding='utf-8')
            with self.assertRaises(InterruptedError):Pacer(folder)(480)
