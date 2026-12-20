"""天津仿真网页服务：计算、场景和结果保存在服务端，浏览器通过 HTTP 使用。"""
import csv
import hashlib
import io
import json
import logging
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from .scenario import Settings, generate, validate_import
from .worker import atomic_json, read_json
from .report import build_report
from .metrics import station_arrival, assignment_wait, refresh_wait_metrics
from .journeys import direct_route, order_route, refresh_mileage
from .algorithm_source import source_info, source_directory, project_catalog
from .database_stations import load_stations
from .parameters import resolve_parameters

ROOT=Path(__file__).resolve().parent
RUNTIME=ROOT/'runtime';RUNTIME.mkdir(exist_ok=True)
app=FastAPI(title='天津公交仿真',docs_url=None,redoc_url=None)
app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')
processes={};guard=threading.Lock()


def safe_path(identifier,prefix):
    if len(identifier)!=32 or any(c not in '0123456789abcdef' for c in identifier):raise HTTPException(404,'记录不存在')
    p=RUNTIME/(prefix+identifier)
    if not p.exists():raise HTTPException(404,'记录不存在')
    return p


def load_scene(identifier):return json.loads((safe_path(identifier,'scene_')/'scenario.json').read_text(encoding='utf-8'))


@app.get('/')
def index():return FileResponse(ROOT/'static/index.html')


@app.get('/api/defaults')
def defaults():return Settings().model_dump(mode='json')


class StationRequest(BaseModel):
    coordinate_system: str = Field(default='GCJ-02', pattern='^(GCJ-02|WGS84)$')
    fence_id: int | None = Field(default=None, ge=1)
    polygon: list[list[float]] | None = Field(default=None, min_length=3, max_length=30)


@app.post('/api/stations/database')
def database_stations(request: StationRequest):
    try:
        if request.polygon:
            Settings(polygon=request.polygon)
        snapshot = load_stations(request.coordinate_system, request.fence_id, request.polygon)
        Settings(polygon=snapshot['polygon'], fixed_stations=snapshot['stations'], random_stations=0,
                 station_source=snapshot['source'])
        return snapshot
    except ValueError as exc:
        detail = ('；'.join(error['msg'] for error in exc.errors())
                  if isinstance(exc, ValidationError) else str(exc))
        logging.getLogger('uvicorn.error').warning(
            '站点加载失败 fence_id=%s coordinate_system=%s: %s',
            request.fence_id, request.coordinate_system, detail)
        raise HTTPException(400, detail) from None


@app.get('/api/algorithms')
def algorithms():
    return project_catalog()


@app.get('/api/algorithm')
def algorithm():
    try:return source_info()
    except (ValueError, OSError, KeyError) as exc:raise HTTPException(400,str(exc))


def save_scene(scene):
    identifier=uuid.uuid4().hex;folder=RUNTIME/('scene_'+identifier);folder.mkdir()
    atomic_json(folder/'scenario.json',scene)
    return {'id':identifier,'scenario':scene}


@app.post('/api/generate')
def generate_scene(settings:Settings):
    try:return save_scene(generate(settings.model_dump(mode='json')))
    except ValueError as exc:raise HTTPException(400,str(exc))


@app.post('/api/import')
def import_scene(scene:dict):
    try:
        validate_import(scene)
        without_id={k:v for k,v in scene.items() if k!='fingerprint'}
        scene['fingerprint']=hashlib.sha256(json.dumps(without_id,sort_keys=True).encode()).hexdigest()[:16]
        return save_scene(scene)
    except (ValueError,KeyError,TypeError,OverflowError) as exc:raise HTTPException(400,'场景文件无效：'+str(exc))


@app.get('/api/scenes/{identifier}')
def scene(identifier:str):return load_scene(identifier)


@app.get('/api/scenes/{identifier}/orders/{order_id}/direct-route')
def order_direct_route(identifier:str, order_id:int):
    scene=load_scene(identifier)
    order=next((o for o in scene['days'][0]['orders'] if o['id']==order_id),None)
    if order is None:raise HTTPException(404,'订单不存在')
    return direct_route(scene,order)


class RunRequest(BaseModel):
    scene_id:str
    algorithm_project:Literal['xiaotang', 'xiaotang2'] | None = None
    algorithm_parameters:dict | None = None
    speed:int=Field(default=0,ge=0,le=3600)


@app.post('/api/run')
def run(request:RunRequest):
    with guard:
        if any(p.poll() is None for p in processes.values()):raise HTTPException(409,'服务器已有仿真运行，请等待结束或取消正在运行的仿真')
        scenario=load_scene(request.scene_id)
        try:validate_import(scenario)
        except (ValueError,KeyError,TypeError,OverflowError) as exc:raise HTTPException(400,str(exc))
        try:algorithm=source_info(source_directory(request.algorithm_project))
        except (ValueError,OSError,KeyError) as exc:raise HTTPException(400,str(exc))
        try:
            parameters=resolve_parameters(algorithm['engine'],request.algorithm_parameters,
                                          root=algorithm['directory'],settings=scenario['settings'])
        except (ValueError,TypeError,OSError) as exc:raise HTTPException(400,'算法参数无效：'+str(exc))
        identifier=uuid.uuid4().hex;folder=RUNTIME/('run_'+identifier);folder.mkdir()
        atomic_json(folder/'scenario.json',scenario)
        atomic_json(folder/'control.json',{'speed':request.speed,'paused':False,'cancel':False})
        atomic_json(folder/'state.json',{'status':'starting'})
        atomic_json(folder/'algorithm.json',algorithm)
        atomic_json(folder/'parameters.json',dict(engine=algorithm['engine'],values=parameters))
        worker_env=dict(os.environ,TIANJIN_ALGORITHM_DIR=algorithm['directory'])
        with (folder/'process.log').open('w',encoding='utf-8') as log:
            processes[identifier]=subprocess.Popen([sys.executable,'-m','tianjin_sim.worker',str(folder)],
                cwd=ROOT.parent,env=worker_env,stdout=log,stderr=log,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        return {'id':identifier, 'algorithm_source':algorithm, 'algorithm_parameters':parameters}


def read_motion(path, offset):
    if not path.exists():return [],offset
    with path.open('rb') as stream:
        stream.seek(offset);chunk=stream.read(2_000_000)
    last_newline=chunk.rfind(b'\n')
    if last_newline<0:return [],offset
    complete=chunk[:last_newline+1]
    return [json.loads(line) for line in complete.splitlines()],offset+len(complete)


@app.get('/api/runs/{identifier}')
def run_state(identifier:str,motion_offset:int=Query(default=0,ge=0)):
    folder=safe_path(identifier,'run_');state=read_json(folder/'state.json')
    process=processes.get(identifier)
    if state['status'] in ('running','starting') and (process is None or process.poll() is not None):
        state.update(status='failed',message='仿真进程已停止，请重新运行')
    state['control']=read_json(folder/'control.json')
    if (folder/'algorithm.json').exists():state['algorithm_source']=read_json(folder/'algorithm.json')
    if (folder/'parameters.json').exists():state['algorithm_parameters']=read_json(folder/'parameters.json')
    state['motion_segments'],state['motion_offset']=read_motion(folder/'motion.jsonl',motion_offset)
    if (folder/'clock.json').exists():state['clock']=read_json(folder/'clock.json')
    return state


class Control(BaseModel):
    paused:bool=False
    cancel:bool=False
    speed:int=Field(default=0,ge=0,le=3600)


@app.post('/api/runs/{identifier}/control')
def control(identifier:str,command:Control):
    folder=safe_path(identifier,'run_')
    atomic_json(folder/'control.json',command.model_dump())
    return {'ok':True}


@app.get('/api/runs/{identifier}/result')
def result(identifier:str):
    path=safe_path(identifier,'run_')/'result.json'
    if not path.exists():raise HTTPException(409,'结果尚未生成')
    result=refresh_mileage(read_json(path.parent/'scenario.json'),refresh_wait_metrics(read_json(path)))
    return JSONResponse(result,headers={
        'Content-Disposition':'attachment; filename="tianjin-simulation-result.json"',
        'Cache-Control':'no-store'})


@app.get('/api/runs/{identifier}/orders.csv')
def orders_csv(identifier:str):
    path=safe_path(identifier,'run_')/'result.json'
    if not path.exists():raise HTTPException(409,'结果尚未生成')
    result=json.loads(path.read_text(encoding='utf-8'));stream=io.StringIO();writer=csv.writer(stream)
    writer.writerow(['日期','订单ID','order_Type','线路ID','方向','人数','上车站ID','下车站ID','状态','车辆ID','下单分钟','分配分钟','上车分钟','下车分钟','直达分钟','乘车延迟分钟','匹配后候车分钟','派单尝试次数','派单总耗时毫秒','原因','最后未匹配分钟','最后一次逐车拦截原因','历次拦截汇总JSON','乘客到站分钟','上车站数据库ID','下车站数据库ID'])
    source_scene=read_json(path.parent/'scenario.json')
    station_ids={p['id']:p.get('source_station_id','') for p in source_scene['days'][0]['stations']}
    for day in result['days']:
        for o in day['orders']:
            delay=max(0,o['dropoff_at']-o['pickup_at']-o['direct']) if o.get('dropoff_at') is not None and o.get('pickup_at') is not None else None
            wait=assignment_wait(o)
            rejected='；'.join(f"公交 {x.get('vehicle_id')}：{x['detail']}" for x in o.get('last_rejection',[]))
            writer.writerow([day['date'],o['id'],o.get('order_Type','1'),o.get('route_id'),o.get('direction'),o['passengers'],o['pickup'],o['dropoff'],o['state'],o['vehicle'],o['request'],o['assigned_at'],o['pickup_at'],o['dropoff_at'],o['direct'],delay,wait,o.get('dispatch_calls'),o.get('dispatch_total_ms'),o['reason'],o.get('last_rejected_at'),rejected,json.dumps(o.get('rejection_history',[]),ensure_ascii=False),station_arrival(o),station_ids.get(o['pickup'],''),station_ids.get(o['dropoff'],'')])
    return Response('\ufeff'+stream.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="simulation-orders.csv"'})


@app.get('/api/runs/{identifier}/mileage.csv')
def mileage_csv(identifier:str):
    folder=safe_path(identifier,'run_')
    if not (folder/'result.json').exists():raise HTTPException(409,'结果尚未生成')
    result=refresh_mileage(read_json(folder/'scenario.json'),read_json(folder/'result.json'))
    stream=io.StringIO();writer=csv.writer(stream)
    writer.writerow(['日期','公交ID','总里程公里','平均每小时里程公里','营业小时','车均总里程公里'])
    for day in result['days']:
        for bus in day['mileage']['buses']:
            writer.writerow([day['date'],bus['id'],bus['distance_km'],bus['average_km_per_hour'],
                             day['mileage']['operating_hours'],day['mileage']['average_distance_km']])
    return Response('\ufeff'+stream.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="simulation-mileage.csv"'})


@app.get('/api/runs/{identifier}/orders/{order_id}/route')
def order_route_result(identifier:str,order_id:int):
    folder=safe_path(identifier,'run_')
    if not (folder/'result.json').exists():raise HTTPException(409,'结果尚未生成')
    day=read_json(folder/'result.json')['days'][0]
    order=next((o for o in day['orders'] if o['id']==order_id),None)
    if order is None:raise HTTPException(404,'订单不存在')
    return order_route(read_json(folder/'scenario.json'),day,order)


@app.get('/api/runs/{identifier}/report.html')
def algorithm_report(identifier:str,download:bool=False):
    folder=safe_path(identifier,'run_')
    if not (folder/'result.json').exists():raise HTTPException(409,'仿真完成后才能导出报告')
    result=read_json(folder/'result.json');scene=read_json(folder/'scenario.json')
    if len(result['days'])!=1:raise HTTPException(409,'旧版多日结果请重新运行单日仿真')
    headers={'Cache-Control':'no-store'}
    if download:headers['Content-Disposition']='attachment; filename="tianjin-algorithm-report.html"'
    return Response(build_report(scene,result),media_type='text/html',headers=headers)


if __name__=='__main__':
    import argparse
    import uvicorn

    parser=argparse.ArgumentParser(description='天津公交仿真网页服务')
    parser.add_argument('--host',default='127.0.0.1',help='监听地址，默认仅本机访问')
    parser.add_argument('--port',type=int,default=8765,help='网页和 API 共用端口')
    parser.add_argument('--open',action='store_true',help='在运行服务的电脑上打开浏览器')
    args=parser.parse_args()
    if args.open:
        import webbrowser
        address='127.0.0.1' if args.host=='0.0.0.0' else args.host
        threading.Timer(1.5,lambda:webbrowser.open(f'http://{address}:{args.port}')).start()
    address='127.0.0.1' if args.host=='0.0.0.0' else args.host
    print(f'天津公交仿真监听 {args.host}:{args.port}；浏览器访问 http://{address}:{args.port}',flush=True)
    # 运行进程和控制状态在当前服务进程内管理，只启动一个 Web worker。
    uvicorn.run(app,host=args.host,port=args.port,log_level='info')
