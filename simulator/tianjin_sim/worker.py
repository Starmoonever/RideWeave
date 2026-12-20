"""独立仿真进程；用本地控制文件暂停、恢复和取消。"""
import json
import sys
import time
import traceback
import uuid
from pathlib import Path

from .engine import run_scenario


def read_json(path):
    # Windows 上原子替换与另一个进程打开文件可能短暂冲突。
    for attempt in range(20):
        try:return json.loads(path.read_text(encoding='utf-8'))
        except PermissionError:
            if attempt==19:raise
            time.sleep(.01)


def atomic_json(path,value):
    temp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        temp.write_text(json.dumps(value,ensure_ascii=False,allow_nan=False),encoding='utf-8')
        for attempt in range(20):
            try:
                temp.replace(path)
                break
            except PermissionError:
                if attempt==19:raise
                time.sleep(.01)
    finally:
        temp.unlink(missing_ok=True)


class Pacer:
    """连续发布模拟时钟；暂停/变速保留已走时间，不跳到下一个事件。"""
    def __init__(self, folder):
        self.command_path=folder/'control.json';self.clock_path=folder/'clock.json'
        self.current=None;self.wall=time.monotonic();self.published=-float('inf')
        self.command=read_json(self.command_path)

    def __call__(self, target):
        if self.current is None:self.current=target
        while True:
            wall=time.monotonic();elapsed=max(0,wall-self.wall);self.wall=wall
            if not self.command.get('paused'):
                speed=self.command.get('speed',0)
                self.current=target if speed==0 else min(target,self.current+elapsed*speed/60)
            self.command=read_json(self.command_path)
            if self.command.get('cancel'):raise InterruptedError('已取消本轮仿真')
            if wall-self.published>=.15:
                atomic_json(self.clock_path,{'time':self.current})
                self.published=wall
            if not self.command.get('paused') and self.current>=target:return
            time.sleep(.05)


def main(folder):
    folder=Path(folder);scene=json.loads((folder/'scenario.json').read_text(encoding='utf-8'))
    state_path=folder/'state.json';command_path=folder/'control.json'
    control=Pacer(folder)
    last_publish=0.
    motion_path=folder/'motion.jsonl'
    def emit(frame):
        nonlocal last_publish
        value=dict(frame);segments=value.pop('motion_segments',[])
        if segments:
            with motion_path.open('a',encoding='utf-8',newline='\n') as stream:
                stream.writelines(json.dumps(s,separators=(',',':'))+'\n' for s in segments)
        wall=time.monotonic()
        if segments or wall-last_publish>=.12 or frame['time']>=sum(int(v)*m for v,m in zip(scene['settings']['end_time'].split(':'),(60,1))):
            atomic_json(state_path,{'status':'running','frame':value})
            last_publish=wall
    try:
        parameters=read_json(folder/'parameters.json')['values'] if (folder/'parameters.json').exists() else None
        result=run_scenario(scene,emit=emit,control=control,algorithm_parameters=parameters)
        atomic_json(folder/'result.json',result)
        atomic_json(state_path,{'status':'complete','summary':result['summary'],'frame':result['days'][-1]['frames'][-1]})
    except InterruptedError:
        atomic_json(state_path,{'status':'cancelled','message':'本轮已取消，不纳入完成率对比'})
    except Exception:
        (folder/'error.log').write_text(traceback.format_exc(),encoding='utf-8')
        atomic_json(state_path,{'status':'failed','message':'仿真执行失败，请查看本轮 error.log'})
        raise


if __name__=='__main__':main(sys.argv[1])
