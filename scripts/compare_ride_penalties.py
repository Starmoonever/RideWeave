"""离线对比旧线性与二次绕行罚分，默认生成可复现的演示场景。

从根目录运行：uv run python scripts/compare_ride_penalties.py
也可使用网页导出的场景：--scenario /path/to/scenario.json
结果默认保存在 .local-reports/，不调用生产接口、数据库或地图服务。
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def demo_scene(seed=20261118):
    sys.path.insert(0, str(ROOT / 'simulator'))
    from tianjin_sim.scenario import Settings, RoadGraph
    rng = random.Random(seed)
    nodes = {str(i+1): [117.20+(i % 3)*.005, 39.12+(i//3)*.005] for i in range(6)}
    edges = []
    for a, b in ((1,2), (2,3), (4,5), (5,6), (1,4), (2,5), (3,6)):
        edges.extend([[a,b], [b,a]])
    graph = dict(nodes=nodes, edges=edges, stop_nodes=list(range(1,7)))
    roads = RoadGraph(graph)
    settings = Settings(simulation_date='2026-11-17', start_time='08:00', end_time='09:00',
                        order_count=24, bus_count=2, capacity=6, random_stations=6,
                        speed=30, stop_seconds=30, max_wait=30, seed=seed).model_dump(mode='json')
    orders = []
    for i in range(24):
        pickup = rng.choice((1,2)); dropoff = rng.choice((3,5,6))
        orders.append(dict(id=i+1, request=480+rng.uniform(0,10), pickup=pickup, dropoff=dropoff,
                           passengers=rng.choice((1,1,2)), walk=0,
                           direct=roads.shortest(pickup, dropoff)[0]/30*60))
    day = dict(date=settings['simulation_date'],
               stations=[dict(id=i, node=i, pos=nodes[str(i)], name=f'演示站{i}', fixed=False) for i in range(1,7)],
               buses=[dict(id=1,node=1,capacity=6),dict(id=2,node=3,capacity=6)], orders=orders)
    scene = dict(version=2, settings=settings, graph=graph, days=[day])
    scene['fingerprint'] = hashlib.sha256(json.dumps(scene, sort_keys=True).encode()).hexdigest()[:16]
    return scene


def worker(args):
    os.environ['TIANJIN_ALGORITHM_DIR'] = str(ROOT / 'algorithms/current')
    sys.path.insert(0, str(ROOT / 'simulator'))
    from tianjin_sim.engine import run_scenario
    from tianjin_sim.report import build_report
    scene = json.loads(args.scenario.read_text(encoding='utf-8-sig'))
    parameters = dict(ride_penalty_mode=args.worker, ride_weight=2 if args.worker == 'linear' else 1)
    result = run_scenario(scene, record_frames=False, algorithm_parameters=parameters)
    (args.output / (args.worker+'.json')).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    (args.output / (args.worker+'.html')).write_text(build_report(scene, result), encoding='utf-8')


def summarize(results):
    # Compare passenger time on the same completed orders to avoid rewarding
    # policies just for refusing difficult customers.
    days = {mode: result['days'][0] for mode, result in results.items()}
    done = {mode: {o['id']: o for o in day['orders'] if o['dropoff_at'] is not None}
            for mode, day in days.items()}
    common = set.intersection(*(set(rows) for rows in done.values()))
    return {mode: dict(completed=len(done[mode]), total=len(day['orders']),
                       common_completed=len(common),
                       common_passenger_minutes=sum((done[mode][i]['dropoff_at']-done[mode][i]['request'])
                                                    * done[mode][i]['passengers'] for i in common),
                       last_dropoff=max((o['dropoff_at'] for o in done[mode].values()), default=None),
                       driving_minutes=sum(v['busy_minutes'] for v in day['buses']),
                       distance_km=day['mileage']['total_distance_km'])
            for mode, day in days.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--scenario', type=Path, help='网页导出的单日场景JSON；省略时使用离线演示场景')
    parser.add_argument('--output', type=Path, help='输出目录，默认 .local-reports/ride-penalty-日期时间')
    parser.add_argument('--seed', type=int, default=20261118, help='演示场景随机种子；不修改导入场景')
    parser.add_argument('--worker', choices=('linear','quadratic'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        worker(args)
        return 0
    output = (args.output or ROOT / '.local-reports' / ('ride-penalty-'+datetime.now().strftime('%Y%m%d-%H%M%S'))).resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any((output / name).exists() for name in ('scenario.json','linear.json','quadratic.json')):
        parser.error('输出目录已有场景或结果，请换一个目录，避免覆盖原始实验')
    scene = json.loads(args.scenario.read_text(encoding='utf-8-sig')) if args.scenario else demo_scene(args.seed)
    if len(scene.get('days', [])) != 1:
        parser.error('仅支持单日场景，请从网页导出单日场景')
    source = output / 'scenario.json'
    source.write_text(json.dumps(scene, ensure_ascii=False, indent=2), encoding='utf-8')
    for mode in ('linear','quadratic'):
        command = [sys.executable, str(Path(__file__).resolve()), '--worker', mode,
                   '--scenario', str(source), '--output', str(output)]
        print(f'运行 {mode}：相同场景、相同搜索预算', flush=True)
        with (output / (mode+'.log')).open('w', encoding='utf-8') as log:
            process = subprocess.run(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        if process.returncode:
            print(f'{mode} 未成功完成，日志：{output / (mode+".log")}', file=sys.stderr)
            return process.returncode
    results = {mode: json.loads((output / (mode+'.json')).read_text(encoding='utf-8')) for mode in ('linear','quadratic')}
    summary = summarize(results)
    (output / 'comparison.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    for mode, row in summary.items():
        print(f"{mode}: 完成 {row['completed']}/{row['total']} 单；共同完成订单的乘客总耗时 "
              f"{row['common_passenger_minutes']:.2f} 人分钟；行驶 {row['driving_minutes']:.2f} 分钟；"
              f"里程 {row['distance_km']:.2f} 公里")
    print(f'结果目录：{output}')
    print('网页可导入该目录的 scenario.json 复测；linear.html、quadratic.html 可直接打开查看报告。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
