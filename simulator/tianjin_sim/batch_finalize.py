"""Complete the desktop deliverable after all batch workers finish, including restartable validation."""
import argparse
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path


def finalize(root, plot_deps):
    root=Path(root);progress=root/'实验数据'/'运行进度.json'
    while True:
        try:state=json.loads(progress.read_text(encoding='utf-8'))
        except (OSError,ValueError):state={}
        if state.get('status')=='incomplete':
            raise RuntimeError('批量实验存在失败组，暂不生成总结')
        if state.get('status')=='finished' and state.get('complete')==500:
            break
        time.sleep(20)
    command=[sys.executable,'-X','utf8','-m','tianjin_sim.batch_summary',str(root),'--plot-deps',str(plot_deps)]
    subprocess.run(command,check=True)
    reports=sorted((root/'逐组仿真报告').glob('*/*.html'))
    data=sorted((root/'实验数据'/'各组指标').glob('*.json'))
    archives=sorted((root/'实验数据'/'逐组原始结果').glob('*.json.gz'))
    figures=sorted((root/'图表').glob('订单*_指标对比.png'))
    if not (len(reports)==len(data)==len(archives)==500 and len(figures)==10):
        raise RuntimeError('交付文件数量不符合要求')
    manifest={'complete':True,'group_reports':500,'summary_reports':1,'order_level_chart_sets':10,
              'charts_per_order_level':8,'report_sha256':{p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in reports},
              'summary_sha256':hashlib.sha256((root/'00_总结报告.html').read_bytes()).hexdigest()}
    (root/'实验数据'/'交付校验.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    print('DELIVERABLE_COMPLETE',flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('root');parser.add_argument('plot_deps');args=parser.parse_args()
    finalize(args.root,args.plot_deps)
