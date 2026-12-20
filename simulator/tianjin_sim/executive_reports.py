"""Concise, metrics-first views of recorded results; no dispatch or simulation changes."""
import json
import math
import re
from collections import Counter
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import quote


PRESENTATION_CSS = '''
.executive .sheet{padding-top:11mm;padding-bottom:11mm}.executive h1{font-size:23pt}.executive h2{font-size:15pt}
.executive .kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:18px 0}
.kpi{border:1px solid #dce5e9;border-top:3px solid #21798a;border-radius:5px;padding:11px 9px;background:#f7fafb;min-width:0}
.kpi .label{min-height:2.7em;line-height:1.35;display:block}.kpi b{display:block;font-size:23pt;line-height:1.3;white-space:nowrap;color:#174f64;margin:5px 0}
.kpi .unit{color:#627783}.kpi.outcome{border-top-color:#c89637}.kpi.outcome b{color:#966919}
.status-stack{display:flex;height:15px;border-radius:5px;overflow:hidden;background:#e9eef1;margin:12px 0}
.status-legend{display:flex;gap:9px 20px;flex-wrap:wrap}.status-legend i{display:inline-block;width:9px;height:9px;margin-right:6px;border-radius:2px}
.executive .scatter{display:block;width:120mm;max-width:100%;height:auto;margin:0 auto}
.executive svg{max-width:100%;height:auto}.executive svg text{font:12px "Microsoft YaHei",sans-serif;fill:#48636e}
.executive svg .grid{fill:none;stroke:#e5edef;stroke-width:1}.executive svg .value{fill:#155568;font-size:11px}
.executive .scatter text{font-size:20px}
.executive .legend{display:flex;gap:15px;justify-content:center;flex-wrap:wrap}.legend i{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px}
.compact-note{color:#627783;margin:9px 0;font-size:11pt}.rank-row{display:grid;grid-template-columns:150px 1fr 50px;align-items:center;gap:12px;margin:9px 0}
.rank-track{height:13px;background:#edf2f4;border-radius:3px;overflow:hidden}.rank-fill{display:block;height:100%;background:#c89637}.rank-count{text-align:right;font-variant-numeric:tabular-nums}
.fold{background:white;border:1px solid #dce5e9;margin:14px 0;padding:16px 20px;border-radius:5px;min-width:0}.fold>summary{cursor:pointer;font-weight:600;color:#1a6174}
.fold>summary::marker{color:#21798a}.fold .section{margin-top:20px}.fold .table-wrap{overflow-x:auto}.fold table{table-layout:auto}
.fold th{white-space:nowrap}.fold td{overflow-wrap:anywhere}.fold .all-orders td{white-space:nowrap}.fold .all-orders td:last-child{white-space:normal;min-width:220px}
.fold .grid-two{display:grid;grid-template-columns:1fr;gap:14px}.fold .chart-card{padding:12px;border:1px solid #dce5e9}.fold .meta td:last-child{word-break:break-all}
.fold .rejection-detail{padding:10px 0;border-bottom:1px solid #dce5e9}.fold .rejection-detail summary{cursor:pointer}.fold .note{color:#627783}
#selected-vehicle-chart .chart-card{padding:0;border:none}#selected-vehicle-chart .chart-card h3{display:none}#selected-vehicle-chart .chart-card p{margin-top:0}
#selected-vehicle-chart svg{display:block;width:100%;height:auto}.bus-stats{padding:8px 12px;background:#f0f6f8;border-radius:4px;margin:12px 0}
.headline-strip{display:flex;gap:12px;flex-wrap:wrap;color:#627783}.cover-table td{font-variant-numeric:tabular-nums;white-space:nowrap;text-align:center}
.cover-table th{text-align:center}.cover-table th:first-child{width:12%}.cover-table .arrow{color:#627783;padding:0 3px}.cover-table .after{font-weight:600;color:#176e7d}
.summary-index table{min-width:920px}.summary-index .table{overflow-x:auto}.summary-index th{white-space:nowrap}.empty{padding:12px;color:#627783}
@media(max-width:650px){.executive .kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.kpi b{font-size:21pt}.rank-row{grid-template-columns:100px 1fr 40px;gap:6px}.cover-table{min-width:620px}.fold{padding:15px}.executive .sheet{padding:20px 16px}}
@media print{
 .executive .sheet{padding:0}.no-print,.fold,.executive .chart-links{display:none!important}.executive .kpis{grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin:13px 0}
 .executive .kpi{padding:8px}.kpi b{font-size:22pt}.kpi .label{min-height:2.7em}.executive .scatter{width:105mm;max-height:105mm}
 .report-page{break-before:page;page-break-before:always}.report-page:first-child{break-before:auto;page-break-before:auto}.executive .cover-table{min-width:0}
 .executive .cover-table td{padding:8px 4px}.vehicle-controls{display:none!important}.rank-row{break-inside:avoid}
 .executive #selected-vehicle-chart{break-inside:avoid}.summary-cover .cards{margin:15px 0}.report-page h2{margin-top:18px;margin-bottom:10px}
}
'''


def esc(value):
    return escape(str(value if value is not None else '—'), quote=True)


def num(value, digits=2):
    return '—' if value is None else f'{value:.{digits}f}'


def runtime_seconds(value):
    return num(None if value is None else value / 1000, digits=3)


def pct(value):
    return '—' if value is None else f'{100*value:.1f}'


METRIC_CARDS = [
    ('average_order_wait', '订单平均候车时间', '分钟'),
    ('average_delay', '乘客平均乘车延迟', '分钟'),
    ('acceptance_rate', '接单率', '%'),
    ('completion_rate', '当天完成率', '%'),
    ('average_onboard', '每车平均在车人数', '人 / 车'),
    ('average_distance_km', '车均总里程', 'km / 车'),
    ('average_km_per_hour', '每车每小时平均里程', 'km / 车·小时'),
    ('average_runtime_ms', '算法平均运行时间', 's'),
]


def cards(values):
    return '<div class="kpis">'+''.join(
        f'<div class="kpi {"outcome" if unit == "%" else ""}" data-metric="{key}">'
        f'<span class="label">{label}</span><b>{pct(values.get(key)) if unit == "%" else runtime_seconds(values.get(key)) if key == "average_runtime_ms" else num(values.get(key))}</b>'
        f'<span class="unit">{unit}</span></div>' for key, label, unit in METRIC_CARDS)+'</div>'


def safe_json(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c')


def simplify_report(full_html, scene, result):
    """Reuse recorded plots and route payloads, keeping detailed evidence folded."""
    from .batch_summary import CSS
    from .metrics import metrics, runtime_metrics, occupancy_report
    from .journeys import mileage_report
    from .scenario import minute
    from .diagnostics import LABELS

    day=result['days'][0]; settings=scene['settings']; fleet=scene['days'][0]['buses']
    start,end=(minute(settings[k]) for k in ('start_time','end_time'))
    m=metrics(day['orders'],end); runtime=runtime_metrics(day.get('dispatch_attempts',[]))
    util=occupancy_report(day['orders'],fleet,start,end)
    mileage=day.get('mileage') or mileage_report(fleet,day.get('trajectories',{}),scene['graph']['nodes'],start,end)
    values={**m,**runtime,'average_onboard':util['average_onboard'],
            'average_distance_km':mileage['average_distance_km'],
            'average_km_per_hour':mileage['average_distance_km']/((end-start)/60) if mileage['average_distance_km'] is not None and end>start else None}
    sections=re.findall(r'<section\b[^>]*>.*?</section>',full_html,re.S)
    indexed={re.search(r'\bid="([^"]+)"',s.split('>',1)[0]).group(1):s for s in sections if re.search(r'\bid="([^"]+)"',s.split('>',1)[0])}
    if not all(key in indexed for key in ('occupancy','delay','mileage','order-routes','rejections','orders')):
        raise ValueError('The detailed report is missing required sections')
    chart_sources=re.findall(r'<article class="chart-card">.*?</article>',indexed['occupancy'],re.S)
    first_chart=chart_sources[0] if chart_sources else '<p>本轮没有车辆。</p>'
    scatter=re.search(r'<svg class="scatter".*?</svg>',indexed['delay'],re.S)
    scatter=scatter.group(0) if scatter else '<p class="empty">本轮没有已完成订单，无法绘制乘车时间对比图。</p>'
    scatter=scatter.replace('网约车直达时间 / 分钟（仿真基准）','直达时间 / 分钟').replace('网约公交实际上车至下车时间 / 分钟','公交乘车时间 / 分钟')
    boarded_unfinished=sum(o.get('pickup_at') is not None and o.get('dropoff_at') is None for o in day['orders'])
    states=[('已完成',m['completed'],'#21798a'),('已接未送达',boarded_unfinished,'#80aeba'),
            ('已接未上车',m['accepted_unfinished']-boarded_unfinished,'#d3ad5b'),('未接单',m['total']-m['accepted'],'#ad7061')]
    stack='<div class="status-stack">'+''.join(f'<span style="flex:{n};background:{color}" title="{label} {n} 单"></span>' for label,n,color in states if n)+'</div>'
    stack+='<div class="status-legend">'+''.join(f'<span><i style="background:{color}"></i>{label} <b>{n}</b> 单</span>' for label,n,color in states)+'</div>'
    counts=Counter()
    for o in day['orders']:
        if o.get('assigned_at') is None:
            counts.update({r['label'] for r in o.get('last_rejection',[])} or {LABELS.get(o.get('failure_code'),'未记录具体原因')})
    maximum=max(counts.values(),default=1)
    rejected='<div class="rejection-ranking">'+''.join(f'<div class="rank-row"><span>{esc(label)}</span><span class="rank-track"><i class="rank-fill" style="width:{count/maximum*100:.2f}%"></i></span><b class="rank-count">{count} 单</b></div>' for label,count in counts.most_common())+'</div>'
    if not counts: rejected='<p class="bus-stats">未接单 <b>0 单</b> · 本轮全部订单均已接单。</p>'
    else: rejected+='<p class="compact-note">按最后一次尝试统计；同一未接订单可能涉及多个原因。</p>'
    mileage_by_id={str(v['id']):v for v in mileage['buses']}
    choices=''.join(f'<option value="{i}">公交 {esc(v["id"])}</option>' for i,v in enumerate(util['buses']))
    bus_data=[{'id':v['id'],'distance':mileage_by_id[str(v['id'])]['distance_km'],
               'hourly':mileage_by_id[str(v['id'])]['average_km_per_hour']} for v in util['buses']]
    old_script=re.findall(r'<script>(.*?)</script>',full_html,re.S)[-1]
    # Main view also includes the order waiting chart; detail tables stay folded.
    old_script=old_script.split('let beforePrint;')[0]+'filterOrders();'
    script=old_script+'''
const busData=JSON.parse(document.getElementById('vehicle-values').textContent);
const sourceCharts=[...document.querySelectorAll('#occupancy-details .chart-card')];
const vehicleSelect=document.getElementById('vehicle-select');
function selectVehicle(){const i=Number(vehicleSelect.value),v=busData[i];if(!v)return;document.getElementById('selected-vehicle-chart').replaceChildren(sourceCharts[i].cloneNode(true));const n=x=>x==null?'—':x.toFixed(2);document.getElementById('selected-vehicle-caption').textContent=`公交 ${v.id} · 总里程 ${n(v.distance)} km · 平均每小时 ${n(v.hourly)} km`;}
vehicleSelect.onchange=selectVehicle;selectVehicle();
document.addEventListener('click',event=>{const a=event.target.closest('a[href^="#"]');if(!a)return;const e=document.getElementById(a.getAttribute('href').slice(1));if(e){for(let p=e;p;p=p.parentElement)if(p.tagName==='DETAILS')p.open=true;}});
'''
    detail_meta=next((s for s in sections if '实验配置与统计口径' in s),'')
    from .wait_chart import waiting_chart
    waiting_plot = waiting_chart(day['orders'], end)
    capacities=sorted({v['capacity'] for v in fleet})
    capacity_text='/'.join(map(str,capacities)) or '—'
    batch=result.get('batch_protocol',{})
    runtime_note=f'并行 {batch["execution_workers"]} 组环境下的计算耗时。' if batch.get('execution_workers') else '计算耗时含失败与重试。'
    html=f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="icon" href="data:,"><title>{len(fleet)} 辆公交 · {m['total']} 单 | 仿真指标报告</title><style>{CSS}{PRESENTATION_CSS}</style></head><body class="executive"><main class="wrap">
<article class="sheet report-page intro-sheet"><header><small>天津公交 · 单日仿真指标</small><h1>{len(fleet)} 辆公交 · {m['total']} 单</h1><p>{esc(day['date'])}　{esc(settings['start_time'])}–{esc(settings['end_time'])}　每车 {capacity_text} 座</p></header>
<div class="actions no-print"><button id="print">打印指标页</button><a href="#fleet-overview">车辆与拒单</a><a href="#orders">订单明细</a><a href="#order-routes">路线对比</a></div>
{cards(values)}{stack}
<h2>乘车时间对比</h2>{scatter}<p class="compact-note">每点为一笔已完成订单，虚线为 x=y；直达为模拟路网基准，不是高德实时路况。</p></article>
<article class="sheet report-page" id="fleet-overview"><h2>每辆公交每小时平均在车人数</h2><div class="actions vehicle-controls"><label>选择公交 <select id="vehicle-select">{choices}</select></label></div><div id="selected-vehicle-chart">{first_chart}</div><p class="bus-stats" id="selected-vehicle-caption"></p><p class="compact-note">人数按时间加权，包含空车时段。车队总里程 <b>{num(mileage['total_distance_km'])} km</b>。</p>
<h2>未接订单原因</h2>{rejected}<footer>候车：匹配成功到上车，每单等权。延迟：实际乘车减直达，负值记 0，按人数加权。{runtime_note}<br>报告生成：{datetime.now():%Y-%m-%d %H:%M}（本机时间）</footer></article>
<article class="sheet report-page" id="order-wait-chart"><h2>订单候车时间</h2>{waiting_plot}</article>
<details class="fold" id="vehicle-details"><summary>展开全部车辆的载客与里程明细</summary>{indexed['occupancy'].replace('id="occupancy"','id="occupancy-details"',1)}{indexed['mileage']}</details>
<details class="fold" id="order-details"><summary>展开 {m['total']} 笔订单明细与路线对比</summary>{indexed['orders']}{indexed['order-routes']}</details>
<details class="fold"><summary>展开未接订单的具体原因与记录</summary>{indexed['rejections']}</details>
<details class="fold"><summary>统计口径与实验配置</summary>{detail_meta}</details>
</main><script type="application/json" id="vehicle-values">{safe_json(bus_data)}</script><script>{script}</script></body></html>'''
    return html


def summary_html(root, rows):
    from .batch_summary import CSS
    first=rows[0]
    overview=[]
    for demand in range(50,951,100):
        one=next(r for r in rows if r['buses']==1 and r['orders']==demand)
        fifty=next(r for r in rows if r['buses']==50 and r['orders']==demand)
        cells=[]
        for key in ('average_order_wait','average_delay','acceptance_rate','completion_rate'):
            formatter=pct if key.endswith('rate') else num
            cells.append(f'<td>{formatter(one[key])}<span class="arrow">→</span><span class="after">{formatter(fifty[key])}</span></td>')
        overview.append(f'<tr><td><a class="demand-jump" data-demand="{demand}" href="#charts">{demand}</a></td>{"".join(cells)}</tr>')
    charts=''.join(f'<div class="chart" data-orders="{demand}" {"hidden" if demand!=50 else ""}>'+''.join(f'''
<article class="sheet chart-sheet"><h3>{demand} 单 / 天 · {'乘客体验与服务结果' if part==1 else '车辆利用与算法效率'}</h3><p class="chart-caption">横轴：公交数量（1–50 辆）　每车 20 座　07:00–19:00</p><figure class="chart-figure"><a href="图表/分页图表/订单{demand:03d}_第{part}页.svg" target="_blank"><img src="图表/分页图表/订单{demand:03d}_第{part}页.svg" alt="{demand} 单的第 {part} 页指标图"></a></figure><p class="chart-note">每根柱对应一个车数方案。单组合运行 1 次。</p></article>''' for part in (1,2))+'</div>' for demand in range(50,951,100))
    report_rows=''.join(f'<tr data-buses="{r["buses"]}" data-orders="{r["orders"]}"><td>{r["buses"]}</td><td>{r["orders"]}</td><td>{pct(r["acceptance_rate"])}%</td><td>{pct(r["completion_rate"])}%</td><td>{num(r["average_order_wait"])}</td><td>{num(r["average_delay"])}</td><td>{num(r["average_onboard"])}</td><td>{num(r["average_distance_km"])}</td><td>{runtime_seconds(r["average_runtime_ms"])}</td><td><a href="{quote(r["report"],safe="/")}" target="_blank">查看</a></td></tr>' for r in rows)
    values=[{k:r.get(k) for k in ['buses','orders',*[m[0] for m in METRIC_CARDS]]} for r in rows]
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="icon" href="data:,"><title>公交仿真 · 500 组指标总览</title><style>{CSS}{PRESENTATION_CSS}</style></head><body class="executive"><main class="wrap">
<article class="sheet intro-sheet summary-cover"><header><small>天津 · 河北区 / 巡游公交</small><h1>500 组仿真 · 指标总览</h1><p>1–50 辆公交 × 50–950 单　每车 20 座　07:00–19:00</p></header>
<div class="actions no-print"><button onclick="window.print()">打印完整指标报告</button><a href="#lookup">方案指标速查</a><a href="#charts">车数变化图</a><a href="#index">500 份报告</a><a href="实验数据/500组指标汇总.csv">下载指标数据</a></div>
<h2 style="margin-top:22px">从 1 辆增加到 50 辆，指标如何变化</h2><p class="compact-note">表内数值：<b>1 辆车 → 50 辆车</b>。点击订单数查看完整车数曲线。</p>
<div class="table"><table class="cover-table"><thead><tr><th>订单数</th><th>平均候车<br>分钟</th><th>平均延迟<br>分钟</th><th>接单率<br>%</th><th>当天完成率<br>%</th></tr></thead><tbody>{''.join(overview)}</tbody></table></div>
<footer>候车：匹配成功至上车，每单等权。延迟：乘车时间减直达时间，负值记 0，按人数加权。<br>同一订单量共用订单样本；各组合运行 1 次。直达为模拟路网基准，计算耗时为并行实验记录。</footer></article>
<section class="sheet no-print" id="lookup"><h2>方案指标速查</h2><div class="actions"><label>公交数 <select id="lookup-bus">{''.join(f'<option>{i}</option>' for i in range(1,51))}</select></label><label>订单数 <select id="lookup-demand">{''.join(f'<option>{i}</option>' for i in range(50,951,100))}</select></label><a id="lookup-report" target="_blank" href="{quote(first['report'],safe='/')}">查看本组报告</a></div><p id="lookup-title">当前方案：1 辆公交 · 50 单</p><div id="lookup-cards">{cards(first)}</div></section>
<section id="charts"><div class="sheet chart-toolbar"><h2>固定订单量，看车数变化</h2><div class="actions"><label>订单数 <select id="demand">{''.join(f'<option value="{n}">{n} 单 / 天</option>' for n in range(50,951,100))}</select></label><button id="all-charts">显示全部 10 组</button></div></div>{charts}</section>
<details class="fold report-index summary-index" id="index"><summary>500 份仿真报告 · 按车数和订单数查询</summary><div class="actions"><label>公交数 <select id="filter-bus"><option value="">全部</option>{''.join(f'<option>{n}</option>' for n in range(1,51))}</select></label><label>订单数 <select id="filter-orders"><option value="">全部</option>{''.join(f'<option>{n}</option>' for n in range(50,951,100))}</select></label><span id="count">500 / 500 组</span></div><div class="table"><table><thead><tr><th>公交数</th><th>订单数</th><th>接单率</th><th>完成率</th><th>候车 / 分</th><th>延迟 / 分</th><th>在车 / 人</th><th>车均里程 / km</th><th>耗时 / s</th><th>报告</th></tr></thead><tbody id="results">{report_rows}</tbody></table></div></details>
</main><script type="application/json" id="summary-values">{safe_json(values)}</script><script>
const charts=[...document.querySelectorAll('.chart')];const demand=document.getElementById('demand');
function chooseDemand(value){{demand.value=value;charts.forEach(c=>c.hidden=c.dataset.orders!==String(value));}}
demand.onchange=e=>chooseDemand(e.target.value);document.getElementById('all-charts').onclick=()=>charts.forEach(c=>c.hidden=false);
document.querySelectorAll('.demand-jump').forEach(a=>a.onclick=()=>chooseDemand(a.dataset.demand));
function filter(){{let shown=0;const b=document.getElementById('filter-bus').value,o=document.getElementById('filter-orders').value;document.querySelectorAll('#results tr').forEach(r=>{{r.hidden=Boolean((b&&r.dataset.buses!==b)||(o&&r.dataset.orders!==o));if(!r.hidden)shown++}});document.getElementById('count').textContent=shown+' / 500 组'}}document.getElementById('filter-bus').onchange=filter;document.getElementById('filter-orders').onchange=filter;
const values=JSON.parse(document.getElementById('summary-values').textContent);function lookup(){{const b=Number(document.getElementById('lookup-bus').value),o=Number(document.getElementById('lookup-demand').value),r=values.find(v=>v.buses===b&&v.orders===o);document.getElementById('lookup-title').textContent=`当前方案：${{b}} 辆公交 · ${{o}} 单`;document.querySelectorAll('#lookup-cards [data-metric]').forEach(c=>{{const k=c.dataset.metric,v=r[k];c.querySelector('b').textContent=v==null?'—':k.endsWith('rate')?(v*100).toFixed(1):k==='average_runtime_ms'?(v/1000).toFixed(3):v.toFixed(2)}});document.getElementById('lookup-report').href=`逐组仿真报告/公交${{String(b).padStart(2,'0')}}辆/公交${{String(b).padStart(2,'0')}}_订单${{String(o).padStart(3,'0')}}.html`;}}document.getElementById('lookup-bus').onchange=lookup;document.getElementById('lookup-demand').onchange=lookup;
document.querySelectorAll('a[href="#index"]').forEach(a=>a.onclick=()=>document.getElementById('index').open=true);
</script></body></html>'''
