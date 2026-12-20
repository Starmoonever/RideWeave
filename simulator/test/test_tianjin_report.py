"""离线报告与拒单证据：检验真实口径、终态留痕、图表和下载内容。"""
import csv
import io
import json
import re
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET

from fastapi import HTTPException
from tianjin_sim.engine import Algorithm, Simulator
from tianjin_sim.diagnostics import remember, rejection, close_unassigned
from tianjin_sim.report import build_report, scatter_svg, order_rows
from tianjin_sim import server
from test_tianjin_sim import tiny_scene, order, SimpleAlgorithm, simulate
from test_tianjin_express import express_scene, fast_order, engine


def report_fixture():
    scene=tiny_scene([order(),order(2,passengers=3)],end='08:30')
    day=simulate(scene)
    return scene,{'days':[day],'fingerprint':'test','algorithm_sources':{'optimizer.py':'version'},'summary':day['final']}


class EvidenceTests(unittest.TestCase):
    def test_timeout_keeps_last_rejection_and_aggregates_retries(self):
        scene=tiny_scene([order(passengers=3)])
        result=simulate(scene);o=result['orders'][0]
        self.assertEqual('wait_timeout',o['failure_code'])
        self.assertIn('无容量',o['rejection_history'][0]['detail'])
        self.assertGreater(o['rejection_history'][0]['count'],1)
        self.assertEqual(1,len(o['rejection_history']))
        self.assertIn('最后一次筛选',o['reason'])
        self.assertTrue(all('reason' in a for a in result['dispatch_attempts']))

    def test_closing_without_attempt_is_not_invented_as_capacity_failure(self):
        scene=tiny_scene([order(request=481)],end='08:01')
        o=simulate(scene)['orders'][0]
        self.assertEqual('workday_closed',o['failure_code'])
        self.assertIn('未进行派单尝试',o['reason'])
        self.assertNotIn('capacity',{x['code'] for x in o.get('last_rejection',[])})

    def test_latest_reason_differs_from_historical_reason(self):
        o={}
        remember(o,[rejection(1,'locked','锁定')],480)
        remember(o,[rejection(1,'capacity','已预占 2 + 本单 1 > 容量 2')],481)
        close_unassigned(o,'wait_timeout',482)
        self.assertEqual(['capacity'],[r['code'] for r in o['last_rejection']])
        self.assertEqual(2,len(o['rejection_history']))
        self.assertIn('容量不足',o['reason'])
        self.assertNotIn('锁定',o['reason'])

    def adapter(self,scene):
        e=Simulator(scene,scene['days'][0],algorithm_factory=SimpleAlgorithm)
        a=Algorithm.__new__(Algorithm);a.engine=e;a.positions={};a.detour_results={};a.cruise=None
        return e,a,next(iter(e.orders.values()))

    def test_cruise_locked_is_not_reported_as_capacity(self):
        scene=express_scene(start='08:05',lock=5,orders=[order()])
        e,a,o=self.adapter(scene)
        self.assertIsNone(a.choose(o)[0])
        self.assertEqual('locked',e.attempt_rejections[0]['code'])

    def test_cruise_capacity_records_actual_numbers(self):
        e,a,o=self.adapter(tiny_scene([order(passengers=3)],capacity=2))
        self.assertIsNone(a.choose(o)[0])
        self.assertEqual('capacity',e.attempt_rejections[0]['code'])
        self.assertIn('本单 3 人 > 容量 2 人',e.attempt_rejections[0]['detail'])

    def test_cruise_wait_uses_the_eta_returned_by_screen(self):
        e,a,o=self.adapter(tiny_scene([order(walk=3)]))
        a.opt=SimpleNamespace(VEHICLE_WAIT_TOLERANCE=1,screen_V_prime=lambda orders,vs:([],{(1,1):False},{},{(1,1):.5}))
        self.assertIsNone(a.choose(o)[0])
        self.assertEqual('vehicle_wait',e.attempt_rejections[0]['code'])
        self.assertIn('2.50 分钟 > 上限 1.00',e.attempt_rejections[0]['detail'])

    def test_detour_and_solver_causes_are_not_conflated(self):
        for detour,status,expected in [(False,'Optimal','detour'),(True,'Infeasible','solver_failure'),(True,'Optimal','model_unassigned')]:
            e,a,o=self.adapter(tiny_scene([order()]))
            def solve(*args):
                a.detour_results={(1,1):dict(is_acceptable=detour,max_detour_time=21)}
                return status,{}
            a.opt=SimpleNamespace(VEHICLE_WAIT_TOLERANCE=10,
                screen_V_prime=lambda orders,vs:(vs,{(1,1):True},{},{(1,1):0}),optimize_batch=solve)
            self.assertIsNone(a.choose(o)[0])
            self.assertEqual(expected,e.attempt_rejections[0]['code'])

    def test_express_rejection_records_direction_and_passed_station(self):
        e=engine(express_scene(orders=[]));v=e.buses[1]
        v.update(mode='express',direction='forward',route_index=0)
        e.choose_express(fast_order(direction='reverse'))
        self.assertEqual('direction_mismatch',e.attempt_rejections[-1]['code'])
        v['route_index']=2;e.attempt_rejections=[]
        e.choose_express(fast_order(pickup=2,dropoff=3))
        self.assertEqual('pickup_passed',e.attempt_rejections[-1]['code'])


class ReportTests(unittest.TestCase):
    def test_html_csv_and_json_use_assignment_wait_without_changing_saved_result(self):
        scene=tiny_scene([order(walk=2)],end='08:30')
        day=simulate(scene);o=day['orders'][0]
        o.update(pickup_at=485,dropoff_at=490,wait=5)
        result={'metric_version':3,'days':[day],'summary':{'average_wait':5}}
        self.assertEqual(5,order_rows(scene,day)[0]['wait'])
        html=build_report(scene,result)
        self.assertIn('乘客到站',html);self.assertIn('匹配后候车',html)
        self.assertIn('max(0, 实际上车时间 − 匹配成功时间)',html)
        self.assertIn('5.00 分',html)
        self.assertNotIn('乘客平均候车时间',html)
        self.assertIn('订单平均候车时间',html)
        identifier='b'*32
        with TemporaryDirectory() as folder,patch.object(server,'RUNTIME',Path(folder)):
            run=Path(folder)/('run_'+identifier);run.mkdir()
            saved=run/'result.json';saved.write_text(json.dumps(result),encoding='utf-8')
            (run/'scenario.json').write_text(json.dumps(scene),encoding='utf-8')
            before=saved.read_bytes()
            exported=list(csv.DictReader(io.StringIO(server.orders_csv(identifier).body.decode('utf-8-sig'))))[0]
            self.assertEqual('5',exported['匹配后候车分钟'])
            self.assertEqual('482',exported['乘客到站分钟'])
            current=json.loads(server.result(identifier).body)
            self.assertEqual(5,current['summary']['average_order_wait'])
            self.assertNotIn('average_wait',current['summary'])
            self.assertEqual(5,current['days'][0]['orders'][0]['wait'])
            self.assertEqual(6,current['metric_version'])
            self.assertEqual(before,saved.read_bytes())
            o['assigned_at']=486
            self.assertEqual(0,order_rows(scene,day)[0]['wait'])
            saved.write_text(json.dumps(result),encoding='utf-8')
            exported=list(csv.DictReader(io.StringIO(server.orders_csv(identifier).body.decode('utf-8-sig'))))[0]
            self.assertEqual('0',exported['匹配后候车分钟'])

    def test_report_includes_graphs_all_states_and_specific_failure(self):
        scene,result=report_fixture();html=build_report(scene,result)
        self.assertIn('id="equality-line"',html)
        self.assertIn('公交 1 每小时平均在车人数',html)
        self.assertIn('已完成',html);self.assertIn('未接单',html)
        self.assertIn('无容量',html)
        self.assertIn('本机时间',html)
        self.assertIn('不是高德实时路况',html)
        self.assertNotIn('<script src=',html)
        self.assertNotIn('<link rel="stylesheet"',html)  # data: favicon 不依赖外部资源

    def test_scatter_axes_share_scale_and_show_raw_ride_time(self):
        rows=[dict(order={'id':1,'direct':10,'passengers':1,'vehicle':1},ride=20,delay=10,completed=True,kind='巡游')]
        svg=ET.fromstring(scatter_svg(rows))
        point=svg.find('circle');line=svg.find('line')
        self.assertAlmostEqual(float(point.attrib['cx']),76+240)
        self.assertAlmostEqual(float(point.attrib['cy']),36)
        self.assertEqual('516',line.attrib['y1']);self.assertEqual('556',line.attrib['x2'])

    def test_unfinished_orders_are_not_plotted_or_counted_as_rejections(self):
        scene=tiny_scene([order(request=480.8)],end='08:01')
        day=simulate(scene);html=build_report(scene,{'days':[day]})
        self.assertIn('已接未送达',html)
        self.assertIn('没有已完成订单',html)
        self.assertIn('没有未接订单',html)
        self.assertNotIn('class="trip-point"',html)

    def test_legacy_reports_do_not_claim_precise_rejection_reasons(self):
        scene,result=report_fixture();day=result['days'][0]
        day.pop('rejection_diagnostics_version')
        for o in day['orders']:
            for key in ('last_rejection','rejection_history'):o.pop(key,None)
        html=build_report(scene,result)
        self.assertIn('旧版结果',html)
        self.assertIn('旧结果未记录逐车原因',html)

    def test_all_order_rows_are_exported_without_250_row_limit(self):
        scene,result=report_fixture();template=result['days'][0]['orders'][0]
        result['days'][0]['orders']=[{**template,'id':n} for n in range(1,302)]
        html=build_report(scene,result)
        body=html.split('<table class="all-orders">')[1].split('</table>')[0]
        self.assertEqual(301,body.count('<tr>')-1)
        self.assertIn('<td>301</td>',body)

    def test_names_and_reasons_are_escaped(self):
        scene,result=report_fixture();scene['days'][0]['stations'][0]['name']='<script>alert(1)</script>'
        result['days'][0]['orders'][0]['reason']='<img src=x onerror=alert(1)>'
        html=build_report(scene,result)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;',html)
        self.assertNotIn('<img src=x',html)
        self.assertEqual(2,html.count('<script>'))

    def test_empty_report_has_no_fake_zero_time_metrics(self):
        scene=tiny_scene();day=simulate(scene);html=build_report(scene,{'days':[day]})
        self.assertRegex(html,r'data-metric="average_order_wait">.*?<b>—</b>')
        self.assertIn('没有已完成订单',html)

    def test_report_endpoint_and_csv_include_downloadable_evidence(self):
        scene,result=report_fixture();identifier='a'*32
        with TemporaryDirectory() as folder,patch.object(server,'RUNTIME',Path(folder)):
            run=Path(folder)/('run_'+identifier);run.mkdir()
            (run/'scenario.json').write_text(json.dumps(scene),encoding='utf-8')
            with self.assertRaises(HTTPException) as error:server.algorithm_report(identifier)
            self.assertEqual(409,error.exception.status_code)
            (run/'result.json').write_text(json.dumps(result),encoding='utf-8')
            response=server.algorithm_report(identifier,download=True)
            self.assertIn('attachment',response.headers['content-disposition'])
            self.assertIn('text/html',response.headers['content-type'])
            csv=server.orders_csv(identifier).body.decode('utf-8-sig')
            self.assertIn('历次拦截汇总JSON',csv)
            self.assertIn('无容量',csv)
            self.assertNotIn('content-disposition',server.algorithm_report(identifier).headers)


if __name__=='__main__':unittest.main()
