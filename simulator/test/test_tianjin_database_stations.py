"""Database station snapshots, read-only access, coordinate alignment and road connectivity."""
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock, patch

import pymysql

from tianjin_sim.database_stations import station_snapshot, gcj02_to_wgs84, wgs84_to_gcj02, load_stations, connection_options
from tianjin_sim.scenario import Settings, generate, validate_import, RoadGraph, km
from tianjin_sim.station_roads import attach_stations
from tianjin_sim.server import StationRequest, database_stations
from tianjin_sim.report import build_report
from test_tianjin_sim import tiny_scene, simulate


def rows():
    return [dict(id=20,name='同名站',location='117.202,39.1201',fence_id=1,status=0),
            dict(id=33,name='同名站',location='117.2021,39.1201',fence_id=1,status=0),
            dict(id=31,name='终点站',location='117.211,39.1201',fence_id=1,status=0)]


def settings():
    snapshot=station_snapshot(rows(), 'WGS84')
    return Settings(polygon=snapshot['polygon'], random_stations=0, fixed_stations=snapshot['stations'],
                    station_source=snapshot['source'], order_count=12, bus_count=1,
                    simulation_date='2026-10-10', start_time='08:00', end_time='09:00')


class DatabaseStationTests(unittest.TestCase):
    def test_only_active_valid_stations_and_preserve_duplicate_names(self):
        data=rows()+[dict(id=77,name='删除',location='117.20,39.12',status=1),
                     dict(id=78,name='损坏',location='nan,39.12',status=0)]
        snapshot=station_snapshot(data,'WGS84')
        self.assertEqual(['20','31','33'],[s['source_station_id'] for s in snapshot['stations']])
        self.assertEqual(1,len(snapshot['excluded']))
        self.assertEqual(2,sum(s['name']=='同名站' for s in snapshot['stations']))
        self.assertNotIn('password',json.dumps(snapshot))

    def test_fence_and_polygon_filters(self):
        data=rows()+[dict(id=50,name='其他区域',location='117.20,39.12',fence_id=2,status=0)]
        self.assertEqual(3,len(station_snapshot(data,'WGS84',fence_id=1)['stations']))
        polygon=[[117.201,39.119],[117.204,39.119],[117.204,39.122],[117.201,39.122]]
        self.assertEqual(['20','33'],[s['source_station_id'] for s in station_snapshot(data,'WGS84',polygon=polygon)['stations']])
        with self.assertRaisesRegex(ValueError,'至少需要两个'):
            station_snapshot(data,'WGS84',fence_id=2)

    def test_gcj_shift_and_inverse_roundtrip(self):
        point=[117.20464,39.162594]
        transformed=gcj02_to_wgs84(point)
        self.assertGreater(km(point,transformed),.3)
        for a,b in zip(wgs84_to_gcj02(transformed),point):self.assertAlmostEqual(a,b,places=8)
        raw=rows();snapshot=station_snapshot(raw)
        self.assertEqual([117.202,39.1201],snapshot['stations'][0]['source_location'])
        self.assertNotEqual(snapshot['stations'][0]['pos'],snapshot['stations'][0]['source_location'])

    def test_no_silent_truncation(self):
        data=[{**rows()[0],'id':i} for i in range(61)]
        with self.assertRaisesRegex(ValueError,'60'):station_snapshot(data,'WGS84')

    def test_config_not_executed(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder);cfg=path/'config.py'
            cfg.write_text("raise RuntimeError('must not execute')\nMYSQL_HOST='local'\nMYSQL_PORT=3306\nMYSQL_DB='bus'\nMYSQL_USER='x'\nMYSQL_PASSWORD='secret'",encoding='utf-8')
            source=path/'source.json';source.write_text(json.dumps({'config_path':str(cfg)}),encoding='utf-8')
            with patch('tianjin_sim.database_stations.SOURCE_CONFIG',source):
                self.assertEqual('bus',connection_options()['database'])

    def test_query_read_only_parameterized_and_closed(self):
        connection=MagicMock();cursor=connection.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value=rows()
        with patch('tianjin_sim.database_stations.connection_options',return_value={}),patch('tianjin_sim.database_stations.pymysql.connect',return_value=connection):
            load_stations('WGS84',fence_id=1)
        calls=cursor.execute.call_args_list
        self.assertEqual('START TRANSACTION READ ONLY',calls[0].args[0])
        self.assertIn('fence_id = %s',calls[1].args[0]);self.assertEqual((1,),calls[1].args[1])
        connection.rollback.assert_called_once();connection.close.assert_called_once()

    def test_database_failure_sanitized_no_random_fallback(self):
        with patch('tianjin_sim.database_stations.connection_options',return_value={}),patch('tianjin_sim.database_stations.pymysql.connect',side_effect=pymysql.OperationalError(1045,'secret credential')):
            with self.assertRaisesRegex(ValueError,'未改用随机站点') as failure:load_stations()
        self.assertNotIn('secret',str(failure.exception))

    def test_database_mode_rejects_random_stations(self):
        cfg=settings().model_dump(mode='json');cfg['random_stations']=1
        with self.assertRaisesRegex(ValueError,'只使用导入的真实站点'):Settings.model_validate(cfg)

    def test_segment_snap_preserves_distance_and_nearby_stations(self):
        raw=tiny_scene()['graph'];before=deepcopy(raw);cfg=settings()
        attached,links=attach_stations(raw,cfg.fixed_stations,cfg.polygon)
        self.assertEqual(before,raw)
        graph=RoadGraph(attached)
        self.assertEqual(3,len({link[0] for link in links.values()}))
        self.assertAlmostEqual(RoadGraph(raw).shortest(1,3)[0],graph.shortest(1,3)[0])
        self.assertLess(max(v[1] for v in links.values()),12)
        self.assertGreater(graph.shortest(links[0][0],links[2][0])[0],0)

    def test_one_way_segment_still_one_way(self):
        raw=tiny_scene()['graph'];raw['edges']=[[1,2],[2,3]];cfg=settings()
        attached,links=attach_stations(raw,cfg.fixed_stations,cfg.polygon)
        graph=RoadGraph(attached)
        graph.shortest(links[0][0],links[1][0])
        with self.assertRaises(ValueError):graph.shortest(links[1][0],links[0][0])

    def test_far_station_fails_without_silently_dropping(self):
        cfg=settings();cfg.fixed_stations[0].pos=[117.20,39.1229]
        with self.assertRaisesRegex(ValueError,'250 米'):attach_stations(tiny_scene()['graph'],cfg.fixed_stations,cfg.polygon)

    def test_import_and_run_offline_preserves_station_ids_and_report(self):
        cfg=settings().model_dump(mode='json');scene=generate(cfg,tiny_scene()['graph'])
        self.assertEqual(scene,validate_import(scene))
        self.assertEqual(scene,generate(cfg,tiny_scene()['graph']))
        self.assertEqual({'20','31','33'},{s['source_station_id'] for s in scene['days'][0]['stations']})
        self.assertTrue(all(o['direct']>0 for o in scene['days'][0]['orders']))
        day=simulate(scene)
        report=build_report(scene,{'days':[day],'summary':day['final']})
        for text in ('bus_station','数据库站点清单','道路匹配偏差','[库 33]'):self.assertIn(text,report)
        bad=deepcopy(scene);bad['days'][0]['stations'][0]['source_station_id']='999'
        with self.assertRaisesRegex(ValueError,'来源'):validate_import(bad)

    def test_api_returns_snapshot_without_credentials(self):
        with patch('tianjin_sim.server.load_stations',return_value=station_snapshot(rows(),'WGS84')):
            response=database_stations(StationRequest(coordinate_system='WGS84'))
        self.assertEqual(3,len(response['stations']))
        self.assertNotIn('MYSQL_',json.dumps(response))


if __name__=='__main__':unittest.main()
