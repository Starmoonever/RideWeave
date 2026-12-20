"""独立 HTML 实验报告：内嵌 SVG、全量订单和已记录的拒单证据，无外部资源。"""
import math
from collections import Counter
from datetime import datetime
from html import escape

from .metrics import metrics, occupancy_report, runtime_metrics, station_arrival, assignment_wait, METRIC_VERSION
from .scenario import minute
from .diagnostics import LABELS
from .route_report import journey_sections
from .parameters import parameter_model


def esc(value):
    return escape(str(value if value is not None else '—'), quote=True)


def number(value, digits=2):
    return '—' if value is None else f'{value:.{digits}f}'


def runtime_seconds(value):
    return number(None if value is None else value / 1000, digits=3)


def clock(value):
    if value is None:return '—'
    seconds=round(value*60)
    return f'{seconds//3600:02d}:{seconds//60%60:02d}:{seconds%60:02d}'


def percent(value):
    return '—' if value is None else f'{100*value:.1f}%'


def table(headers, rows, css=''):
    body=''.join('<tr>'+''.join(f'<td>{cell}</td>' for cell in row)+'</tr>' for row in rows)
    if not body:body=f'<tr><td colspan="{len(headers)}" class="empty">无符合条件的记录</td></tr>'
    return f'<div class="table-wrap"><table class="{css}"><thead><tr>'+''.join(f'<th>{esc(h)}</th>' for h in headers)+'</tr></thead><tbody>'+body+'</tbody></table></div>'


def order_rows(scene, day):
    stations={s['id']:s['name']+(f" [库 {s['source_station_id']}]" if s.get('source_station_id') else '') for s in scene['days'][0]['stations']}
    rows=[]
    for o in sorted(day['orders'],key=lambda x:(x['request'],x['id'])):
        accepted=o.get('assigned_at') is not None
        boarded=o.get('pickup_at') is not None
        completed=o.get('dropoff_at') is not None and boarded
        state='已完成' if completed else '已接未送达' if boarded else '已接未上车' if accepted else '未接单'
        ride=o['dropoff_at']-o['pickup_at'] if completed else None
        wait=assignment_wait(o)
        rows.append(dict(order=o, state=state, accepted=accepted, completed=completed,
                         kind='快线' if str(o.get('order_Type','1'))=='3' else '巡游',
                         pickup=stations.get(o['pickup'],str(o['pickup'])),
                         dropoff=stations.get(o['dropoff'],str(o['dropoff'])),
                         ride=ride, wait=wait, delay=max(0,ride-o['direct']) if ride is not None else None))
    return rows


def scatter_svg(rows):
    points=[r for r in rows if r['completed']]
    if not points:return '<div class="empty">本轮没有已完成订单，无法绘制乘车时间对比图。</div>'
    maximum=max(1,max(max(r['order']['direct'],r['ride']) for r in points))
    step=10**math.floor(math.log10(maximum/5))
    step=next(v*step for v in (1,2,5,10) if v*step>=maximum/5)
    upper=math.ceil(maximum/step)*step
    x0,y0,size=76,36,480
    x=lambda value:x0+value/upper*size
    y=lambda value:y0+size-value/upper*size
    parts=['<svg class="scatter" viewBox="0 0 620 610" role="img" aria-label="网约车直达时间与网约公交实际乘车时间散点图">',
           '<title>已完成订单乘车时间对比；横纵坐标均为分钟，使用相同刻度</title>']
    for index in range(round(upper/step)+1):
        value=index*step
        parts.append(f'<path d="M{x0} {y(value):.2f}H{x0+size} M{x(value):.2f} {y0}V{y0+size}" class="grid"/>')
        parts.append(f'<text x="{x(value):.2f}" y="{y0+size+24}" text-anchor="middle">{value:g}</text><text x="{x0-12}" y="{y(value)+4:.2f}" text-anchor="end">{value:g}</text>')
    parts.append(f'<line id="equality-line" x1="{x0}" y1="{y0+size}" x2="{x0+size}" y2="{y0}" stroke="#526573" stroke-width="2" stroke-dasharray="7 5"/><text x="{x0+size-65}" y="{y0+22}">x = y</text>')
    for row in points:
        o=row['order'];color='#ce8744' if row['kind']=='快线' else '#197e86'
        title=f"订单 {o['id']} · {row['kind']} · {o['passengers']} 人 · 公交 {o.get('vehicle')}；直达 {o['direct']:.2f} 分钟，公交 {row['ride']:.2f} 分钟，乘车延迟 {row['delay']:.2f} 分钟"
        parts.append(f'<circle class="trip-point" data-order-id="{esc(o["id"])}" cx="{x(o["direct"]):.2f}" cy="{y(row["ride"]):.2f}" r="{3+math.sqrt(o["passengers"]):.2f}" fill="{color}" fill-opacity=".64" stroke="white" stroke-width=".6"><title>{esc(title)}</title></circle>')
    parts.append(f'<text x="{x0+size/2}" y="574" text-anchor="middle">网约车直达时间 / 分钟（仿真基准）</text><text transform="translate(22 {y0+size/2}) rotate(-90)" text-anchor="middle">网约公交实际上车至下车时间 / 分钟</text></svg>')
    return ''.join(parts)


def hourly_svg(bus, hours, upper):
    width=max(560,len(hours)*40+65);height=220;left=44;top=20;plot=126
    slot=(width-left-16)/max(1,len(hours))
    parts=[f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="公交 {esc(bus["id"])} 每小时平均在车人数"><title>公交 {esc(bus["id"])} 每小时平均在车人数</title>']
    for k in range(4):
        value=upper*k/3;y=top+plot*(1-value/upper)
        parts.append(f'<path d="M{left} {y:.2f}H{width-16}" class="grid"/><text x="{left-8}" y="{y+4:.2f}" text-anchor="end">{value:.1f}</text>')
    for i,h in enumerate(hours):
        value=next((v['average_onboard'] for v in h['buses'] if v['id']==bus['id']),0)
        x=left+(i+.5)*slot;bar=plot*value/upper;y=top+plot-bar
        title=f"公交 {bus['id']} · {clock(h['start'])[:5]}–{clock(h['end'])[:5]} · 平均 {value:.2f} 人 · 统计 {h['end']-h['start']:.0f} 分钟"
        parts.append(f'<rect data-hour-start="{h["start"]}" data-average="{value:.8f}" x="{x-slot*.30:.2f}" y="{y:.2f}" width="{slot*.60:.2f}" height="{max(.7,bar):.2f}" rx="2" fill="#237d88"><title>{esc(title)}</title></rect><text x="{x:.2f}" y="{y-5:.2f}" text-anchor="middle" class="value">{value:.1f}</text><text transform="translate({x+7:.2f} {top+plot+18}) rotate(-38)" text-anchor="end">{clock(h["start"])[:5]}–{clock(h["end"])[:5]}</text>')
    parts.append('</svg>')
    return ''.join(parts)


def rejection_sections(rows, diagnostic_version):
    failed=[r for r in rows if not r['accepted']]
    if not failed:return '<p class="empty">本轮全部订单均已接单，没有未接订单。</p>'
    counts=Counter(); details=[]
    for row in failed:
        o=row['order'];last=o.get('last_rejection',[])
        if last:
            counts.update({x['label'] for x in last})
        elif diagnostic_version:
            counts.update([LABELS.get(o.get('failure_code'),'未记录派单尝试')])
        else:counts.update(['旧结果未记录逐车原因'])
        latest='；'.join(f"公交 {r['vehicle_id'] if r['vehicle_id'] is not None else '—'}：{r['detail']}" for r in last)
        history=o.get('rejection_history',[])
        detail_rows=[[esc(x.get('vehicle_id')),esc(x['label']),esc(x['detail']),clock(x['first_at']),clock(x['last_at']),str(x['count'])] for x in history]
        history_html=table(['车辆','拦截因素','最近一次观测值','首次出现','最近出现','出现次数'],detail_rows) if history else '<p class="muted">没有逐车历史证据；不根据终态推测原因。</p>'
        missing='本单未记录逐车派单尝试' if diagnostic_version else '旧结果未记录具体原因；需重新运行仿真'
        details.append(f'<details class="rejection-detail"><summary>订单 #{esc(o["id"])} · {esc(row["kind"])} · {esc(row["pickup"])} → {esc(row["dropoff"])} · {esc(o["passengers"])} 人</summary><p><b>最终状态：</b>{esc(o.get("reason","未记录"))}</p><p><b>最后尝试：</b>{clock(o.get("last_rejected_at"))} · {esc(latest or missing)}</p>{history_html}</details>')
    summary=table(['最后一次尝试的拦截因素','涉及未接订单数'],[[esc(k),str(v)] for k,v in counts.most_common()])
    return '<p class="muted">按最终未接订单统计；同一订单可被不同车辆因不同因素拒绝，因此各原因数量可重叠。每辆车记录实际筛选时最先未通过的条件。历史按车辆和原因聚合，保留首次、最近出现时刻及次数。</p>'+summary+''.join(details)


CSS='''
:root{--ink:#18323e;--muted:#617985;--line:#dce6eb;--teal:#197e86}*{box-sizing:border-box}body{margin:0;background:#edf3f5;color:var(--ink);font:14px/1.65 "Microsoft YaHei",system-ui,sans-serif}.wrap{max-width:1260px;margin:auto;padding:28px}.masthead{background:#153e50;color:white;padding:30px 34px;border-radius:16px;margin-bottom:22px}.eyebrow{font-size:11px;letter-spacing:3px;color:#a9d5d7}h1{margin:6px 0;font-size:30px}h2{font-size:21px;margin:0 0 12px}h3{font-size:16px;margin:0 0 8px}p{margin:8px 0}.masthead p{color:#d9e9ee}.section{padding:24px;background:white;border:1px solid var(--line);border-radius:12px;margin:18px 0}.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}.card{background:#f1f7f7;border:1px solid #dceaea;border-radius:9px;padding:16px}.card b{font-size:28px;display:block;color:#155568}.card span,.muted{color:var(--muted);font-size:12px}.grid-two{display:grid;grid-template-columns:1fr 1fr;gap:18px}.chart-card{padding:16px;border:1px solid var(--line);border-radius:9px;break-inside:avoid}.chart-card svg{display:block;width:100%;height:auto}svg text{font:11px "Microsoft YaHei",sans-serif;fill:#55717e}svg .value{font-size:10px;fill:#155568}svg .grid{fill:none;stroke:#e5edef;stroke-width:1}.scatter{width:100%;max-width:700px;display:block;margin:auto}.trip-point:hover{fill-opacity:1;stroke:#122f3c;stroke-width:2}.legend{display:flex;gap:20px;flex-wrap:wrap;font-size:12px}.legend i{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:5px}.table-wrap{overflow:auto}table{width:100%;border-collapse:collapse;font-size:12px}th{background:#eff5f7;color:#466573;text-align:left;white-space:nowrap}td,th{padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top}tbody tr:hover{background:#f5fafb}.all-orders td{white-space:nowrap}.all-orders td:last-child{white-space:normal;min-width:260px}.empty{padding:22px;color:var(--muted);text-align:center}.rejection-detail{margin:12px 0;padding:12px;border:1px solid var(--line);border-radius:8px}.rejection-detail summary{cursor:pointer;font-weight:bold}.actions{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:12px 0}button,input,select{font:inherit;border:1px solid #bcd0d9;background:white;color:var(--ink);border-radius:6px;padding:7px 12px}button{cursor:pointer}button.primary{background:var(--teal);color:white}.note{background:#fff6e8;border-left:3px solid #d7994a;padding:12px 16px;font-size:12px}.jump{color:#155568}.footer{color:var(--muted);font-size:11px;padding:12px 0}.meta td:first-child{white-space:nowrap;color:var(--muted)}@media(max-width:800px){.wrap{padding:12px}.section{padding:15px}.cards{grid-template-columns:1fr 1fr}.grid-two{grid-template-columns:1fr}h1{font-size:24px}}@media print{body{background:white;font-size:10px}.wrap{padding:0;max-width:none}.masthead{border-radius:0}.section{padding:12px;border-radius:0}.actions,.no-print{display:none!important}.table-wrap{overflow:visible}table{font-size:8px}td,th{padding:4px}.all-orders{table-layout:fixed}.all-orders td,.all-orders th{white-space:normal;overflow-wrap:anywhere}.all-orders td:last-child{min-width:0}.grid-two{grid-template-columns:1fr 1fr}.section{break-inside:auto}.chart-card,svg{break-inside:avoid}thead{display:table-header-group}tr{break-inside:avoid}.filtered-out{display:table-row!important}}
'''


SCRIPT='''
const rows=[...document.querySelectorAll('#orders tbody tr')].filter(row=>row.cells.length===18);
function filterOrders(){const term=document.querySelector('#search').value.trim().toLowerCase(),state=document.querySelector('#state').value;let count=0;for(const row of rows){const visible=row.textContent.toLowerCase().includes(term)&&(!state||row.cells[3]?.textContent===state);row.hidden=!visible;row.classList.toggle('filtered-out',!visible);if(visible)count++}document.querySelector('#shown').textContent=count+' 条 / 共 '+rows.length+' 条'}
document.querySelector('#search').addEventListener('input',filterOrders);document.querySelector('#state').addEventListener('change',filterOrders);
document.querySelector('#print').onclick=()=>window.print();document.querySelector('#expand').onclick=()=>document.querySelectorAll('.rejection-detail').forEach(e=>e.open=true);
let beforePrint;window.addEventListener('beforeprint',()=>{beforePrint=[...document.querySelectorAll('.rejection-detail')].map(e=>[e,e.open]);beforePrint.forEach(([e])=>e.open=true);rows.forEach(e=>e.hidden=false)});window.addEventListener('afterprint',()=>{(beforePrint||[]).forEach(([e,open])=>e.open=open);filterOrders()});filterOrders();
'''


def build_report(scene, result):
    day=result['days'][0];settings=scene['settings'];fleet=scene['days'][0]['buses']
    start,end=minute(settings['start_time']),minute(settings['end_time'])
    rows=order_rows(scene,day);m=metrics(day['orders'],end)
    runtime=runtime_metrics(day.get('dispatch_attempts',[]));util=occupancy_report(day['orders'],fleet,start,end)
    completed=[r for r in rows if r['completed']];people=sum(r['order']['passengers'] for r in completed)
    mean_direct=sum(r['order']['passengers']*r['order']['direct'] for r in completed)/people if people else None
    mean_ride=sum(r['order']['passengers']*r['ride'] for r in completed)/people if people else None
    cards=[('乘客平均乘车延迟',number(m['average_delay'])+' 分',f"已完成 {m['delay_passengers']} 位乘客 · 人数加权"),
           ('订单平均候车时间',number(m['average_order_wait'])+' 分',f"已上车且有匹配记录 {m['waited_orders']} 单 · 每单等权"),
           ('接单率',percent(m['acceptance_rate']),f"{m['accepted']} / {m['total']} 单 · 不要求已送达"),
           ('算法平均运行时间',runtime_seconds(runtime['average_runtime_ms'])+' s',f"{runtime['dispatch_calls']} 次尝试 · P95 {runtime_seconds(runtime['p95_runtime_ms'])} s")]
    card_html=''.join(f'<div class="card">{esc(a)}<b>{esc(b)}</b><span>{esc(c)}</span></div>' for a,b,c in cards)
    upper=max(1,math.ceil(max((b['average_onboard'] for h in util['hourly'] for b in h['buses']),default=0)))
    charts=''.join(f'<article class="chart-card"><h3>公交 {esc(v["id"])} <span class="muted">· {v["capacity"]} 座</span></h3><p>全天平均 <b>{number(v["average_onboard"])} 人</b> · 累计 {number(v["passenger_minutes"])} 人·分钟</p>{hourly_svg(v,util["hourly"],upper)}</article>' for v in util['buses'])
    hour_rows=[[esc(v['id']),clock(h['start'])[:5]+'–'+clock(h['end'])[:5],number(h['end']-h['start'],0),number(v['average_onboard'])] for h in util['hourly'] for v in h['buses']]
    type_rows=[]
    for kind in ('巡游','快线'):
        subset=[r['order'] for r in rows if r['kind']==kind];tm=metrics(subset,end)
        type_rows.append([kind,str(tm['total']),str(tm['accepted']),str(tm['completed']),percent(tm['acceptance_rate']),number(tm['average_delay']),number(tm['average_order_wait'])])
    details=[]
    for row in rows:
        o=row['order'];note=o.get('reason','未记录')
        if row['accepted'] and not row['completed']:
            note='营业结束时已上车，尚未送达；乘车延迟暂不计入' if o.get('pickup_at') is not None else '营业结束时已接单，尚未上车；候车及乘车延迟暂不计入'
        details.append([esc(o['id']),f'<button class="no-print" data-report-route="{esc(o["id"])}">查看路线</button>',esc(row['kind']),esc(row['state']),esc(o['passengers']),esc(o.get('vehicle')),
                        esc(row['pickup'])+' → '+esc(row['dropoff']),clock(o['request']),clock(o.get('assigned_at')),
                        clock(station_arrival(o)),clock(o.get('pickup_at')),clock(o.get('dropoff_at')),number(o['direct']),number(row['ride']),
                        number(row['delay']),number(row['wait']),str(o.get('dispatch_calls','—')),esc(note)])
    diagnostic_version=day.get('rejection_diagnostics_version',0)
    legacy='' if diagnostic_version else '<p class="note">这是旧版结果，未保存逐车拒单证据。可以查看已有统计和订单终态；要获得具体拒单原因，请用同一场景重新运行。</p>'
    meta=[['日期 / 营业时间',esc(day['date'])+' / '+esc(settings['start_time'])+'–'+esc(settings['end_time'])],
          ['订单 / 车队 / 随机种子',f"{len(rows)} 单 / {len(fleet)} 辆 / {esc(settings.get('seed'))}"],
          ['场景指纹',esc(result.get('fingerprint',scene.get('fingerprint')))],
          ['候车统计口径',f'版本 {METRIC_VERSION}：max(0, 实际上车时间 − 匹配成功时间)，每单等权'],
          ['参数',f"恒速 {settings['speed']} km/h；停站 {settings['stop_seconds']} 秒；未分配等待上限 {settings['max_wait']} 分钟；快线候客上限 {settings['vehicle_wait']} 分钟"],
          ['实验方法',esc(result.get('method','本地单日仿真'))]]
    snapshot=result.get('algorithm_parameters',{})
    if snapshot.get('values'):
        labels=parameter_model(snapshot['engine']).model_json_schema()['properties']
        meta.append(['本轮算法参数','<br>'.join(esc(labels.get(k,{}).get('title',k))+': '+esc(('开启' if v else '关闭') if isinstance(v,bool) else v) for k,v in snapshot['values'].items())])
    meta.append(['车辆容量（CP 巡游不作硬限制）' if result.get('algorithm_source',{}).get('method')=='cp_sat' else '实际核载上限',' / '.join(str(v['capacity']) for v in scene['days'][0]['buses'])+' 人（逐车）'])
    source=result.get('algorithm_source',{})
    station_source=settings.get('station_source')
    station_details=''
    if station_source:
        real_stations=[s for s in scene['days'][0]['stations'] if s.get('source_station_id')]
        meta.extend([['站点来源',f"bus_station · status=0 · 本轮 {len(real_stations)} 站"],
                     ['站点快照',esc(station_source['loaded_at'])+' · '+esc(station_source['snapshot_hash'])],
                     ['站点坐标',esc(station_source['coordinate_system'])+' → WGS84；坐标近似转换后匹配到模拟道路']])
        station_details='<details><summary>数据库站点清单与道路匹配偏差</summary>'+table(
            ['场景编号','数据库 ID','站名','数据库原坐标','道路匹配偏差 / 米'],
            [[str(s['id']),esc(s['source_station_id']),esc(s['name']),esc(','.join(map(str,s['source_location']))),
              number(s.get('road_offset_m'))] for s in real_stations])+'</details>'
        station_details+='<p class="muted">保留同名及上下行站点；道路匹配只表示几何距离最近，不等于已核验站台车道方向。订单量、乘客人数、车辆与快线排班仍由本轮仿真配置生成，bus_station 本身不提供线路站序。</p>'
    if source:
        meta.extend([['算法目录',esc(source.get('directory'))],
                     ['算法分支 / 提交',esc(source.get('branch') or '未知')+' / '+esc(source.get('commit') or '未知')]])
    hashes=table(['算法文件','内容摘要'],[[esc(k),esc(v)] for k,v in result.get('algorithm_sources',{}).items()])
    states=Counter(r['state'] for r in rows)
    state_text=' · '.join(f'{name} {states[name]} 单' for name in ('已完成','已接未送达','已接未上车','未接单'))
    html=f'''<!doctype html><html lang="zh-CN"><head><link rel="icon" href="data:,"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>天津公交算法报告 · {esc(day['date'])}</title><style>{CSS}</style></head><body><main class="wrap">
<header class="masthead"><div class="eyebrow">TIANJIN · ALGORITHM EXPERIMENT</div><h1>公交算法单日实验报告</h1><p>{esc(day['date'])}　{esc(settings['start_time'])}—{esc(settings['end_time'])}　{len(fleet)} 辆公交 · {len(rows)} 笔请求</p><p>报告生成：{datetime.now():%Y-%m-%d %H:%M:%S}（本机时间）</p></header>
<div class="actions"><button id="print" class="primary">打印 / 保存为 PDF</button><a class="jump" href="#occupancy">逐车载客图</a><a class="jump" href="#delay">乘车时间对比</a><a class="jump" href="#mileage">车辆里程</a><a class="jump" href="#order-routes">订单路线</a><a class="jump" href="#rejections">未接单原因</a><a class="jump" href="#orders">全部订单</a></div>
<section class="section"><h2>01　当天结果</h2><div class="cards">{card_html}</div><p><b>{esc(state_text)}</b></p><p class="muted">每辆车平均在车人数在下方逐车展示。接单率统计成功匹配，不等于完成率；本轮当天完成率为 {percent(m['completion_rate'])}。</p>{table(['类型','请求数','已接单','已完成','接单率','平均乘车延迟 / 分','订单平均候车 / 分'],type_rows)}</section>
<section class="section" id="occupancy"><h2>02　每辆公交每小时平均在车人数</h2><p class="muted">每辆车：人数 × 在车时长之和 ÷ 该时段实际营业分钟数。空车、停站、锁定都计入分母；已分配未上车乘客不计入人数。各图纵轴采用相同刻度；悬停柱子查看精确值。</p><div class="grid-two">{charts}</div><details><summary>展开逐车逐小时数值明细</summary>{table(['公交','时段','营业分钟','平均在车人数'],hour_rows)}</details></section>
<section class="section" id="delay"><h2>03　网约车直达与网约公交乘车时间对比</h2><p>已完成 {len(completed)} 单 / {people} 位乘客；人数加权平均直达 <b>{number(mean_direct)} 分钟</b>，平均公交乘车 <b>{number(mean_ride)} 分钟</b>，平均乘车延迟 <b>{number(m['average_delay'])} 分钟</b>。</p><div class="legend"><span><i style="background:#197e86"></i>巡游</span><span><i style="background:#ce8744"></i>快线</span><span>虚线：x = y</span></div>{scatter_svg(rows)}<p class="muted">每个点代表一笔已完成订单，点大小反映乘客人数，悬停可看明细。横轴为上车站到下车站的直达时间，纵轴为实际上车到下车的公交时间。线上方表示车内额外耗时；平均延迟按每单 max(0, 公交时间 − 直达时间) 再按人数加权，不包含候车。未下车订单没有完整乘车时间，不绘入散点图。</p><p class="note">“网约车时间”采用同一 OSM 路网、同一恒定车速的直达基准，不是高德实时路况，也不是实际网约车订单观测。</p></section>
{journey_sections(scene,day)}
<section class="section" id="rejections"><h2>04　未接订单与具体拒单原因</h2>{legacy}<div class="actions"><button id="expand">展开全部拒单证据</button></div>{rejection_sections(rows,diagnostic_version)}</section>
<section class="section" id="orders"><h2>05　全部订单完成信息</h2><p class="muted">共 {len(rows)} 条，包含已完成、已接未完成和未接订单；不截断行数。所有时长单位为分钟。上车前的候车和上车后的乘车延迟分别计算。</p><div class="actions"><label>查找 <input id="search" placeholder="订单号、车号、站点或原因"></label><label>状态 <select id="state"><option value="">全部状态</option><option>已完成</option><option>已接未送达</option><option>已接未上车</option><option>未接单</option></select></label><span id="shown"></span></div>{table(['订单','路线对比','类型','最终状态','人数','公交','起点 → 终点','下单','匹配','乘客到站','上车','下车','直达','公交乘车','乘车延迟','匹配后候车','尝试次数','完成说明 / 未接原因'],details,'all-orders')}</section>
<section class="section"><h2>06　实验配置与统计口径</h2>{table(['项目','设置'],meta,'meta')}<p class="muted">候车 = max(0, 实际上车时间 − 匹配成功时间)，负值按 0 计。订单候车平均值每单等权；只统计已上车且有匹配记录的订单，未上车或缺少匹配记录时留空。延迟均值样本为已完成乘客；无样本显示“—”。旧结果按已有时间记录重算候车，派单结果和车辆轨迹保持原样。派单耗时使用真实计算时间，含失败和重试，含筛选、匹配、接单后路线生成，不含模拟行驶和动画；不是生产 API 的网络响应耗时。当前算法巡游新单在本轮无合格方案时即最终拒单，候车和乘车超时只计软成本；其他流程及历史结果以本轮参数、版本和拒单记录为准。固定线路排班和锁定规则采用本地模拟。</p><details><summary>算法版本摘要（用于同场景对比）</summary>{hashes}</details></section>
<footer class="footer">此文件包含完整图表与订单数据，可离线打开。报告使用营业结束后的最终结果，与动画播放进度无关；未修改生产数据库。打印会包含所有订单，并展开拒单证据。</footer>
</main><script>{SCRIPT}</script></body></html>'''
    full_html = html.replace('<details><summary>算法版本摘要（用于同场景对比）</summary>',station_details+'<details><summary>算法版本摘要（用于同场景对比）</summary>')
    from .executive_reports import simplify_report
    return simplify_report(full_html, scene, result)
