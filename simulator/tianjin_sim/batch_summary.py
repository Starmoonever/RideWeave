"""Build one offline experiment summary and standard Matplotlib bar-chart assets."""
import argparse
import csv
import hashlib
import io
import json
import math
import statistics
import sys
from datetime import datetime, timezone, timedelta
from html import escape
from pathlib import Path
from urllib.parse import quote


METRICS = [
    ('average_order_wait','订单平均候车时间','分钟',1,'低值较好'),
    ('average_delay','乘客平均乘车延迟','分钟',1,'低值较好'),
    ('acceptance_rate','接单率','%',100,'高值较好'),
    ('completion_rate','当天完成率','%',100,'高值较好'),
    ('average_onboard','每车平均在车人数','人 / 车',1,'需结合候车、延迟判断'),
    ('average_distance_km','车均总里程','km / 车',1,'衡量车辆投入与工作量'),
    ('average_km_per_hour','每车每小时平均里程','km / 车·小时',1,'分母含停站与空闲'),
    ('average_runtime_ms','算法平均运行时间','s',.001,'批量并行实测，非独占基准'),
]


def esc(value):
    return escape(str(value),quote=True)


def number(value,digits=2):
    return '—' if value is None else f'{value:.{digits}f}'


def load_rows(root, require_complete=True):
    rows=[json.loads(p.read_text(encoding='utf-8')) for p in (root/'实验数据'/'各组指标').glob('*.json')]
    rows=[r for r in rows if r.get('execution_workers')==8]
    rows.sort(key=lambda r:(r['buses'],r['orders']))
    wanted={(b,o) for b in range(1,51) for o in range(50,951,100)}
    actual={(r['buses'],r['orders']) for r in rows}
    if require_complete and (actual!=wanted or len(rows)!=500):
        raise ValueError(f'实验尚未完成：{len(actual&wanted)} / 500 组；不生成完整性结论')
    for r in rows:
        if not (root/r['report']).is_file():raise ValueError('缺少逐组报告：'+r['report'])
        if not (0<=r['completed']<=r['accepted']<=r['orders']):raise ValueError('订单统计不一致')
        if not math.isclose(r['acceptance_rate'],r['accepted']/r['orders']):raise ValueError('接单率口径不一致')
        if r['capacity']!=20:raise ValueError('车辆容量不一致')
    return rows


def plot_figures(root, rows, master, order_counts=None):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.font_manager import FontProperties
    from matplotlib.collections import LineCollection
    import numpy as np
    font=FontProperties(fname='C:/Windows/Fonts/msyh.ttc')
    plt.rcParams.update({'font.family':font.get_name(),'axes.unicode_minus':False,
                         'font.size':10,'axes.spines.top':False,'axes.spines.right':False,
                         'axes.edgecolor':'#cad5df','axes.labelcolor':'#314757','xtick.color':'#617385',
                         'ytick.color':'#617385','figure.facecolor':'#ffffff','savefig.facecolor':'#ffffff'})
    folder=root/'图表';folder.mkdir(exist_ok=True)
    for order_count in (order_counts if order_counts is not None else range(50,951,100)):
        selected={r['buses']:r for r in rows if r['orders']==order_count}
        fig,axes=plt.subplots(4,2,figsize=(19,15),layout='constrained')
        fig.suptitle(f'固定 {order_count} 单｜公交数量从 1 增至 50 辆',fontsize=21,fontweight='bold',color='#17394c')
        for ax,(key,title,unit,multiplier,note) in zip(axes.flat,METRICS):
            x=list(range(1,51));values=[selected.get(n,{}).get(key) for n in x]
            visible=[i for i,v in enumerate(values) if v is not None]
            ax.bar([x[i] for i in visible],[values[i]*multiplier for i in visible],width=.78,
                   color='#267f91' if key not in ('acceptance_rate','completion_rate') else '#d49c36',zorder=3)
            missing=[x[i] for i,v in enumerate(values) if v is None]
            if missing:ax.scatter(missing,[0]*len(missing),marker='x',s=16,color='#a44838',zorder=4,label='无样本 / 缺结果')
            ax.set_title(title+'  ·  '+note,loc='left',fontsize=12,pad=11)
            ax.set_ylabel(unit);ax.set_xlabel('公交数量 / 辆')
            ax.set_xlim(.2,50.8);ax.set_xticks([1,5,10,15,20,25,30,35,40,45,50]);ax.set_ylim(bottom=0)
            if multiplier==100:ax.set_ylim(0,105)
            ax.grid(axis='y',color='#e5ecf1',linewidth=.7,zorder=0)
            if missing:ax.legend(frameon=False,fontsize=8)
        fig.get_layout_engine().set(h_pad=.12,w_pad=.10)
        fig.savefig(folder/f'订单{order_count:03d}_指标对比.png',dpi=145)
        fig.savefig(folder/f'订单{order_count:03d}_指标对比.svg')
        plt.close(fig)
    fig,ax=plt.subplots(figsize=(9,9),layout='constrained')
    polygon=master['operation_area']['polygon'];closed=polygon+[polygon[0]]
    ax.fill([p[0] for p in closed],[p[1] for p in closed],facecolor='#e5f2f2',edgecolor='#1b798d',linewidth=1.6,zorder=1)
    raw=master['graph'];nodes=raw['nodes'];done=set();lines=[]
    for a,b in raw['edges']:
        edge=tuple(sorted((a,b)))
        if edge not in done:done.add(edge);lines.append([nodes[str(a)],nodes[str(b)]])
    ax.add_collection(LineCollection(lines,colors='#bdcbd1',linewidths=.3,zorder=2))
    stations=master['days'][0]['stations']
    ax.scatter([s['requested_pos'][0] for s in stations],[s['requested_pos'][1] for s in stations],s=19,color='#bb7b27',edgecolors='white',linewidth=.5,zorder=4)
    xs=[p[0] for p in polygon];ys=[p[1] for p in polygon]
    ax.set_xlim(min(xs)-.002,max(xs)+.002);ax.set_ylim(min(ys)-.002,max(ys)+.002)
    ax.set_aspect(1/math.cos(math.radians(sum(ys)/len(ys))))
    ax.set_title(f"河北区运营区（数据库 ID 1） · {len(stations)} 个真实站点",fontsize=15,pad=15)
    ax.set_xlabel('经度 / WGS84');ax.set_ylabel('纬度 / WGS84');ax.ticklabel_format(useOffset=False,style='plain')
    fig.supxlabel('道路数据 © OpenStreetMap contributors；运营区与站点来自本轮数据库快照',fontsize=8,color='#617385')
    fig.savefig(folder/'运营区与站点.png',dpi=150);plt.close(fig)
    plot_paper_figures(root, rows, order_counts)


def plot_paper_figures(root, rows, order_counts=None):
    """Four charts per A4 page, using the same recorded metrics as the overview."""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.font_manager import FontProperties
    folder = root / '图表' / '分页图表'
    folder.mkdir(exist_ok=True)
    font = FontProperties(fname='C:/Windows/Fonts/msyh.ttc')
    style = {'font.family': font.get_name(), 'font.size': 10.5,
             'axes.unicode_minus': False, 'axes.spines.top': False,
             'axes.spines.right': False, 'axes.edgecolor': '#cad5df',
             'axes.labelcolor': '#314757', 'xtick.color': '#617385',
             'ytick.color': '#617385', 'figure.facecolor': 'white',
             'savefig.facecolor': 'white', 'svg.fonttype': 'path'}
    with plt.rc_context(style):
        for count in (order_counts if order_counts is not None else range(50, 951, 100)):
            selected = {r['buses']: r for r in rows if r['orders'] == count}
            for part in range(2):
                # 180 x 205 mm leaves room for a heading and notes on A4.
                fig, axes = plt.subplots(2, 2, figsize=(180 / 25.4, 205 / 25.4), layout='constrained')
                for ax, (key, title, unit, multiplier, note) in zip(axes.flat, METRICS[part * 4:part * 4 + 4]):
                    x = list(range(1, 51))
                    values = [selected.get(n, {}).get(key) for n in x]
                    valid = [i for i, value in enumerate(values) if value is not None]
                    ax.bar([x[i] for i in valid], [values[i] * multiplier for i in valid],
                           width=.76, color='#267f91' if multiplier != 100 else '#c89637', zorder=3)
                    missing = [x[i] for i, value in enumerate(values) if value is None]
                    if missing:
                        ax.scatter(missing, [0] * len(missing), marker='x', s=18, color='#a44838', zorder=4)
                    ax.set_title(title, loc='left', fontsize=11, fontweight='bold', color='#203d4b', pad=14)
                    ax.set_ylabel(unit, fontsize=10.5)
                    ax.set_xlabel('公交数量 / 辆', fontsize=10.5, labelpad=8)
                    ax.set_xlim(.1, 50.9)
                    ax.set_xticks([1, 10, 20, 30, 40, 50])
                    ax.set_ylim(0, 105 if multiplier == 100 else None)
                    ax.tick_params(labelsize=10.5, length=3)
                    ax.grid(axis='y', color='#e5ecf1', linewidth=.7, zorder=0)
                    ax.text(0, -.25, note, transform=ax.transAxes, fontsize=10.5, color='#627783', va='top', wrap=True)
                fig.get_layout_engine().set(h_pad=.12, w_pad=.06, hspace=.15, wspace=.13)
                for suffix in ('png', 'svg'):
                    fig.savefig(folder / f'订单{count:03d}_第{part + 1}页.{suffix}', dpi=190)
                plt.close(fig)


CSS='''
:root{--ink:#203d4b;--muted:#627783;--line:#dce5e9;--teal:#21798a;--body:11pt}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:#e9eef1;color:var(--ink);font:var(--body)/1.65 "Microsoft YaHei",system-ui,sans-serif}
.wrap{width:210mm;max-width:100%;margin:24px auto}
.sheet{width:100%;padding:14mm 15mm;margin:0 0 20px;background:white;border:1px solid var(--line);box-shadow:0 5px 22px #223d4b0b}
header{border-top:5px solid var(--teal);padding:14px 0 15px;border-bottom:1px solid var(--line)}
header small{color:var(--teal);letter-spacing:1px}small,.muted,code,footer{font-size:inherit}
h1{font-size:24pt;line-height:1.3;letter-spacing:-.5px;margin:12px 0;color:#163d4e}
h2{font-size:16pt;line-height:1.4;margin:0 0 16px;padding-bottom:9px;border-bottom:2px solid var(--line)}
h3{font-size:12pt;line-height:1.5;margin:18px 0 10px}p{margin:10px 0;text-align:justify}
section{min-width:0}.intro-section{margin-top:24px}.cards{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:18px 0}
.card{padding:10px;border:1px solid var(--line);border-radius:6px;background:#f6f9fa;line-height:1.5}
.card b{display:block;font-size:21pt;line-height:1.4;white-space:nowrap;margin:5px 0;color:#1b6376}
.card small{display:block;color:var(--muted)}.muted{color:var(--muted)}
.notice{padding:12px 15px;background:#f4f8fa;border-left:3px solid var(--teal);margin:16px 0}
.columns{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:20px;align-items:start}
.columns>div{min-width:0}.columns p:first-child{margin-top:0}.scene-map{margin:0;min-width:0}
.scene-map img{display:block;width:100%;height:auto}.scene-map figcaption{color:var(--muted);margin-top:10px}
img,svg{max-width:100%;height:auto}figure{break-inside:avoid}
.table{max-width:100%;overflow-x:auto;margin:12px 0}
table{width:100%;border-collapse:collapse;font:inherit;table-layout:fixed}
th,td{padding:9px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top;overflow-wrap:anywhere;word-break:normal}
th{background:#eef4f6;font-weight:600;line-height:1.45}tbody tr:nth-child(even){background:#fafcfd}
tbody tr:hover{background:#f1f7f8}.numeric th,.numeric td{text-align:center;font-variant-numeric:tabular-nums}
.numeric td{padding:6px 5px;white-space:nowrap}.numeric th:first-child{width:12%}
.definitions th:first-child{width:22%}.definitions th:nth-child(2){width:43%}
a{color:#167083;text-underline-offset:3px}button,select,input{font:inherit;padding:7px 11px;border:1px solid #bccfd8;border-radius:5px;background:white;color:var(--ink);max-width:100%}button{cursor:pointer}button:hover{background:#eaf3f5}
.actions{display:flex;gap:10px 16px;flex-wrap:wrap;align-items:center;margin:0 0 20px;padding:13px 18px;background:white;border:1px solid var(--line);border-radius:6px}
.sheet .actions{padding:12px;margin:12px 0}.chart[hidden]{display:none}.chart-sheet h3{margin:0 0 9px;font-size:16pt}
.chart-caption{margin:0 0 12px}.chart-figure{margin:0}.chart-figure img{display:block;width:180mm;max-width:100%;height:auto;margin:auto;object-fit:contain}
.chart-note{margin:12px 0 0;color:var(--muted)}.chart-links{margin:10px 0 0}.chart-toolbar{margin-bottom:20px}.chart-toolbar h2{margin-bottom:12px}
code{font-family:Consolas,"Microsoft YaHei",monospace;overflow-wrap:anywhere}.report-index table{min-width:960px;table-layout:auto}
footer{padding:18px 0 0;color:var(--muted);border-top:1px solid var(--line);margin-top:20px}
@page{size:A4 portrait;margin:15mm;@bottom-center{content:counter(page) " / " counter(pages);font:9pt "Microsoft YaHei",sans-serif;color:#627783}}
@media(max-width:650px){.wrap{margin:12px auto;padding:0 10px}.sheet{padding:22px 18px}.columns{grid-template-columns:1fr}.scene-map{max-width:320px;margin:auto}.cards{grid-template-columns:repeat(2,minmax(0,1fr))}h1{font-size:21pt}.numeric{min-width:570px}h2,.chart-sheet h3{font-size:15pt}}
@media print{
 html{scroll-behavior:auto}body{background:white;font-size:11pt;-webkit-print-color-adjust:exact;print-color-adjust:exact}
 .wrap{width:180mm;max-width:100%;padding:0;margin:0}.sheet{padding:0;margin:0;border:0;box-shadow:none;break-before:page;page-break-before:always}.intro-sheet{break-before:auto;page-break-before:auto}
 .actions,.report-index,.chart-toolbar,.chart-links{display:none!important}.chart[hidden]{display:block!important}
 .chart-sheet{break-before:page!important;page-break-before:always!important;break-inside:avoid;page-break-inside:avoid}
 .chart-figure img{width:180mm;max-width:100%;max-height:213mm;object-fit:contain}
 .chart-sheet h3{font-size:16pt}.chart-caption{margin-bottom:8px}.chart-note{margin-top:8px}
 .table{overflow:visible;margin:9px 0}table{min-width:0!important;width:100%;font-size:11pt}th,td{padding:7px 6px}
 .numeric td{padding:5px}.definitions td{padding:9px 7px}.columns{grid-template-columns:minmax(0,1.3fr) minmax(0,1fr)}
 .intro-section{margin-top:18px}.cards{grid-template-columns:repeat(4,minmax(0,1fr));margin:13px 0}
 .card{padding:8px}.card b{font-size:20pt}.notice{padding:9px 12px;margin:12px 0}
 h2,h3{break-after:avoid;page-break-after:avoid}p{orphans:3;widows:3}thead{display:table-header-group}tr{break-inside:avoid;page-break-inside:avoid}
 a{color:inherit;text-decoration:none}footer{margin-top:16px;padding-top:14px}
}
'''


def build(root, plot=True):
    root=Path(root)
    rows=load_rows(root)
    config=json.loads((root/'实验数据'/'实验配置.json').read_text(encoding='utf-8'))
    master=json.loads((root/'实验数据'/'统一场景.json').read_text(encoding='utf-8'))
    if plot:plot_figures(root,rows,master)
    csv_fields=[('buses','公交数'),('orders','订单数'),('capacity','容量'),('accepted','接单数'),('completed','当天完成数'),
                ('acceptance_rate','接单率'),('completion_rate','当天完成率'),('average_order_wait','订单平均候车分钟'),
                ('average_delay','乘客平均乘车延迟分钟'),('average_onboard','每车平均在车人数'),
                ('total_distance_km','车队总里程公里'),('average_distance_km','车均总里程公里'),
                ('average_km_per_hour','每车每小时平均里程'),('average_runtime_ms','算法平均运行毫秒'),
                ('p95_runtime_ms','算法P95运行毫秒'),('waited_orders','候车样本订单数'),('completed_passengers','延迟样本乘客数'),
                ('dispatch_calls','派单尝试次数'),('simulation_wall_seconds','单组运行秒数'),('fingerprint','场景指纹'),('report','报告位置')]
    with (root/'实验数据'/'500组指标汇总.csv').open('w',encoding='utf-8-sig',newline='') as stream:
        writer=csv.writer(stream);writer.writerow([v for _,v in csv_fields]);writer.writerows([[r.get(k) for k,_ in csv_fields] for r in rows])
    atomic_output=root/'实验数据'/'500组指标汇总.json'
    atomic_output.write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
    from .executive_reports import summary_html
    html = summary_html(root, rows)
    (root/'00_总结报告.html').write_text(html, encoding='utf-8')
    (root/'使用说明.txt').write_text(
        '先双击 00_总结报告.html 查看指标总览。\n'
        '总结可按车数、订单数速查8项指标，并打开对应仿真报告。\n'
        '每份仿真报告优先显示指标、完成情况、乘车对比、车辆载客及未接原因。\n'
        '全部订单、逐车数据、路线和拒单记录在报告下方展开查看。\n'
        '打印采用A4纵向，正文11磅，图表每页4项。逐组报告默认只打印指标页。\n'
        '实验数据包含原始结果和全部指标CSV。请整体保留文件夹结构。\n', encoding='utf-8')
    print(json.dumps({'reports':len(rows),'summary':str(root/'00_总结报告.html'),'charts':len(METRICS)*10},ensure_ascii=False),flush=True)



if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('root');parser.add_argument('--plot-deps');args=parser.parse_args()
    if args.plot_deps:sys.path.insert(0,args.plot_deps)
    build(Path(args.root))
