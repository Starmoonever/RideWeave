"""离线报告里的逐车里程和可切换订单的道路轨迹图。"""
import json
from html import escape
from .journeys import mileage_report, order_route
from .scenario import RoadGraph, minute


def journey_sections(scene, day):
    start, end = (minute(scene['settings'][k]) for k in ('start_time', 'end_time'))
    mileage = mileage_report(scene['days'][0]['buses'], day.get('trajectories', {}), scene['graph']['nodes'], start, end)
    num = lambda x: '—' if x is None else f'{x:.2f}'
    rows = ''.join(f'<tr><td>公交 {escape(str(v["id"]))}</td><td>{num(v["distance_km"])}</td>'
                   f'<td>{num(v["average_km_per_hour"])}</td></tr>' for v in mileage['buses'])
    graph = RoadGraph(scene['graph'])
    routes = [order_route(scene, day, order, graph=graph) for order in day['orders']]
    payload = json.dumps(routes, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c')
    options = ''.join(f'<option value="{i}">订单 #{escape(str(row["order_id"]))}</option>' for i, row in enumerate(routes))
    return f'''<section class="section" id="mileage"><h2>车辆总里程与平均里程</h2>
<p>车队总里程 <b>{num(mileage['total_distance_km'])} km</b> · 车均总里程 <b>{num(mileage['average_distance_km'])} km</b></p>
<div class="table-wrap"><table><thead><tr><th>公交</th><th>总里程 / km</th><th>平均每小时里程 / km</th></tr></thead><tbody>{rows}</tbody></table></div>
<p class="muted">按实际行驶道路累计，含空驶、调位与结束时只走了一部分的道路边。车均总里程的分母包含全部配置车辆。
每车每小时平均里程 = 本车总里程 ÷ 营业小时，包含空闲和停站时间。旧结果缺少轨迹时显示“—”。</p></section>
<section class="section" id="order-routes"><h2>逐订单：直达路线与实际乘车路线</h2>
<label>选择订单 <select id="report-route-order">{options}</select></label>
<p><b style="color:#9a7100">黄色：网约车直达基准</b>　<b style="color:#16803d">绿色：实际上车后的乘车路线</b></p>
<p id="report-route-summary"></p><svg id="report-route-map" role="img" aria-label="订单直达路线和实际乘车路线" viewBox="0 0 900 430" style="width:100%;max-height:430px;background:#f6f8fa;border:1px solid #dde5eb;border-radius:8px"></svg>
<p class="muted">按真实道路节点投影绘制，北向上，无需联网加载底图。黄色是 OSM 模拟路网的最短直达路线，并非高德实时路线；
绿色从上车时刻截取到下车或营业结束，未上车不绘制。两条路线重合时，黄色宽线的边缘仍可见。打印保留当前选中订单，离线 HTML 可切换全部订单。</p>
<script type="application/json" id="report-route-data">{payload}</script><script>{ROUTE_SCRIPT}</script></section>'''


ROUTE_SCRIPT = r'''(()=>{
const data=JSON.parse(document.getElementById('report-route-data').textContent),select=document.getElementById('report-route-order'),svg=document.getElementById('report-route-map'),summary=document.getElementById('report-route-summary');
function draw(){
 svg.replaceChildren();const row=data[+select.value];if(!row){summary.textContent='本轮没有订单';return}
 const actual=row.actual_segments,all=[...row.direct.points,...actual.flat()],lat=all.reduce((s,p)=>s+p[1],0)/all.length*Math.PI/180;
 const xy=all.map(p=>[p[0]*Math.cos(lat),p[1]]),xs=xy.map(p=>p[0]),ys=xy.map(p=>p[1]),xmin=Math.min(...xs),xmax=Math.max(...xs),ymin=Math.min(...ys),ymax=Math.max(...ys);
 const scale=Math.min(800/Math.max(xmax-xmin,1e-8),330/Math.max(ymax-ymin,1e-8)),cx=(xmin+xmax)/2,cy=(ymin+ymax)/2;
 const project=p=>[450+(p[0]*Math.cos(lat)-cx)*scale,215-(p[1]-cy)*scale];
 function element(name,attrs){const e=document.createElementNS('http://www.w3.org/2000/svg',name);for(const [k,v] of Object.entries(attrs))e.setAttribute(k,v);svg.append(e);return e}
 function line(points,color,width){element('polyline',{points:points.map(p=>project(p).join(',')).join(' '),fill:'none',stroke:color,'stroke-width':width,'stroke-linecap':'round','stroke-linejoin':'round'})}
 line(row.direct.points,'#eab308',9);for(const segment of actual)line(segment,'#16a34a',4);
 for(const [p,label] of [[row.direct.points[0],'上车站'],[row.direct.points.at(-1),'下车站']]){const [x,y]=project(p);element('circle',{cx:x,cy:y,r:6,fill:'white',stroke:'#334155','stroke-width':2});const t=element('text',{x:x+10,y:y-10,fill:'#334155','font-size':13});t.textContent=label}
 const status={not_boarded:'尚未上车，暂无实际路线',unavailable:'历史轨迹缺失',partial:'尚未送达，仅显示已走部分',completed:'已送达，完整乘车路线'}[row.actual_status];
 summary.textContent=`订单 #${row.order_id} · 直达 ${row.direct.distance_km.toFixed(2)} km · 实际 ${row.actual_distance_km==null?'—':row.actual_distance_km.toFixed(2)+' km'} · ${status}`;
}select.onchange=draw;
document.addEventListener('click',event=>{
 const button=event.target.closest('[data-report-route]');if(!button)return;
 const index=data.findIndex(r=>String(r.order_id)===button.dataset.reportRoute);if(index<0)return;
 select.value=String(index);draw();document.getElementById('order-routes').scrollIntoView({behavior:'smooth',block:'start'});
});draw();})();'''
