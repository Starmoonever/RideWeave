"""Resumable local cruise-only fleet/demand experiment. No database writes."""
import argparse
import csv
import gzip
import hashlib
import json
import os
import random
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from pathlib import Path

from . import engine, scenario, route_report
from .algorithm_source import source_info
from .batch_roads import TargetRoadGraph
from .report import build_report
from .worker import atomic_json


def now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')


def make_scene(master, buses, orders):
    day = master['days'][0]
    sequence = list(day['orders'])
    random.Random(master['settings']['seed'] + 41011).shuffle(sequence)
    selected = sorted(sequence[:orders], key=lambda o: (o['request'], o['id']))
    selected = [{**row, 'sample_order_id': row['id'], 'id': index+1} for index, row in enumerate(selected)]
    settings = {**master['settings'], 'bus_count': buses, 'capacity': 20, 'capacities': [],
                'order_count': orders, 'express_share': 0, 'fixed_routes': [], 'vehicle_schedules': []}
    result = {**master, 'settings': settings,
              'days': [{**day, 'orders': selected, 'buses': day['buses'][:buses]}]}
    result['fingerprint'] = hashlib.sha256(json.dumps({k:v for k,v in result.items() if k!='fingerprint'}, sort_keys=True).encode()).hexdigest()[:16]
    return result


def install_graph(master):
    graph = TargetRoadGraph(master['graph'])
    # Exactly the same directed road graph and edge lengths. Precompute outside
    # dispatch timing, independently of the model, vehicle count or assignment.
    for station in master['days'][0]['stations']:
        graph.distances_to(station['node'])
    engine.RoadGraph = lambda raw: graph
    scenario.RoadGraph = lambda raw: graph
    route_report.RoadGraph = lambda raw: graph
    engine.Simulator.travel = lambda sim, a, b: graph.distance(a,b)/sim.settings['speed']*60
    return graph


def execute_one(root, master, buses, orders, expected_source, workers=1):
    if source_info()['files'] != expected_source['files']:
        raise RuntimeError('算法文件在批量实验中发生变化，已停止以避免混用版本')
    tag = f'公交{buses:02d}_订单{orders:03d}'
    report_path = root/'逐组仿真报告'/f'公交{buses:02d}辆'/f'{tag}.html'
    stat_path = root/'实验数据'/'各组指标'/f'{tag}.json'
    if report_path.exists() and stat_path.exists():
        prior=json.loads(stat_path.read_text(encoding='utf-8'))
        if prior.get('execution_workers')==workers:
            return prior
    report_path.parent.mkdir(parents=True, exist_ok=True)
    stat_path.parent.mkdir(parents=True, exist_ok=True)
    scene = make_scene(master, buses, orders)
    started = time.perf_counter()
    progress_path=root/'实验数据'/'各组进度'/f'{tag}.json'
    progress_path.parent.mkdir(parents=True,exist_ok=True)
    last_progress=[0.]
    def control(sim_time):
        wall=time.perf_counter()
        if wall-last_progress[0]>=10:
            atomic_json(progress_path,{'status':'running','buses':buses,'orders':orders,'sim_minute':sim_time,
                                      'wall_seconds':wall-started,'updated_at':now()})
            last_progress[0]=wall
    result = engine.run_scenario(scene, control=control, record_frames=False)
    elapsed = time.perf_counter()-started
    result['batch_protocol'] = {'mode': 'cruise_only', 'seed': 42, 'replicates': 1,
                                'road_cache': 'directed destination shortest paths precomputed',
                                'animation_frames': False, 'operating_minutes': 720, 'execution_workers':workers}
    result['algorithm_sources']['tianjin_sim/batch_roads.py'] = hashlib.sha256(Path(__file__).with_name('batch_roads.py').read_bytes()).hexdigest()[:16]
    day = result['days'][0]
    summary = result['summary']
    row = {'buses': buses, 'orders': orders, 'capacity':20, **summary,
           'average_km_per_hour': summary['average_distance_km']/12,
           'waiting_samples': summary['waited_orders'], 'delay_samples':summary['completed_passengers'],
           'simulation_wall_seconds': elapsed, 'fingerprint':scene['fingerprint'],'execution_workers':workers,
           'report': report_path.relative_to(root).as_posix(), 'finished_at':now()}
    archive = root/'实验数据'/'逐组原始结果'/f'{tag}.json.gz'
    archive.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(archive,'wt',encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, separators=(',',':'), allow_nan=False)
    html = build_report(scene,result)
    method = f'<p class="note">本组属于 500 组巡游对比：固定随机种子 42，各参数组合仅运行一次。相同订单量复用相同订单和车辆起点序列。道路最短路已预计算；批次最多 {workers} 组同时运行。算法耗时为该并行批量模式下的本机墙钟时间，受 CPU 竞争影响，不含道路缓存准备、报告生成或真实网络请求，不能当作独占机器或生产接口响应时间。</p>'
    html = html.replace('<section class="section"><h2>01', method+'<section class="section"><h2>01',1)
    temporary = report_path.with_suffix('.html.tmp')
    temporary.write_text(html,encoding='utf-8');temporary.replace(report_path)
    row['report_bytes'] = report_path.stat().st_size
    atomic_json(stat_path,row)
    atomic_json(progress_path,{'status':'complete','buses':buses,'orders':orders,'sim_minute':1140,'updated_at':now()})
    return row


def initialize_worker(root, workers):
    global WORK_ROOT, MASTER, SOURCE, WORKERS
    WORK_ROOT=Path(root)
    MASTER=json.loads((WORK_ROOT/'实验数据'/'统一场景.json').read_text(encoding='utf-8'))
    SOURCE=json.loads((WORK_ROOT/'实验数据'/'实验配置.json').read_text(encoding='utf-8'))['algorithm_source']
    WORKERS=workers
    install_graph(MASTER)


def execute_job(job):
    return execute_one(WORK_ROOT, MASTER, *job, SOURCE, WORKERS)


def run(root, jobs=None, workers=1):
    root = Path(root).resolve()
    master = json.loads((root/'实验数据'/'统一场景.json').read_text(encoding='utf-8'))
    source = json.loads((root/'实验数据'/'实验配置.json').read_text(encoding='utf-8'))['algorithm_source']
    jobs = jobs or [(b,o) for b in range(1,51) for o in range(50,951,100)]
    started = time.perf_counter()
    complete=0;failed=[]
    atomic_json(root/'实验数据'/'运行进度.json', {'status':'running','complete':0,'total':len(jobs),'workers':workers,'updated_at':now()})
    with ProcessPoolExecutor(max_workers=workers,initializer=initialize_worker,initargs=(str(root),workers)) as pool:
        futures={pool.submit(execute_job,job):job for job in jobs}
        for future in as_completed(futures):
            buses,orders=futures[future];tag=f'公交{buses:02d}_订单{orders:03d}'
            try:
                row=future.result();complete+=1
                print(json.dumps({'status':'complete','buses':buses,'orders':orders,
                                  'simulation_seconds':round(row['simulation_wall_seconds'],2),
                                  'accepted':row['accepted'],'completed':row['completed'],
                                  'complete':complete,'total':len(jobs),
                                  'elapsed_seconds':round(time.perf_counter()-started,1)},ensure_ascii=False),flush=True)
            except Exception:
                failed.append(tag)
                (root/'实验数据'/f'失败_{tag}.log').write_text(traceback.format_exc(),encoding='utf-8')
                print(json.dumps({'status':'failed','job':tag},ensure_ascii=False),flush=True)
            atomic_json(root/'实验数据'/'运行进度.json', {'status':'running','complete':complete,'total':len(jobs),
                        'failed':failed,'workers':workers,'elapsed_seconds':time.perf_counter()-started,'updated_at':now()})
    atomic_json(root/'实验数据'/'运行进度.json', {'status':'finished' if not failed else 'incomplete','complete':complete,
                'total':len(jobs),'failed':failed,'workers':workers,'elapsed_seconds':time.perf_counter()-started,'updated_at':now()})
    if failed:raise RuntimeError('部分组运行失败，请查看实验数据内的失败日志')


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('root');parser.add_argument('--pilot',nargs=2,type=int);parser.add_argument('--workers',type=int,default=1)
    args=parser.parse_args();run(args.root,[tuple(args.pilot)] if args.pilot else None,args.workers)
