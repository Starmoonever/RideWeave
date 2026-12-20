/* 订单道路对比与逐车里程。使用与动画相同的时间截取，避免提前显示未来轨迹。 */
const directRouteCache=new Map();
let routeRequest=0;
let detailRouteMap=null,detailRouteLayer=null,detailRouteKey=null;
function resetDetailComparison(message='点击上方订单的“查看路线”，两条路线会直接显示在这里。'){
  detailRouteLayer?.clearLayers();detailRouteKey=null;
  $('order-comparison-map').hidden=true;$('detail-fit-route').disabled=true;
  $('order-comparison-title').textContent=selectedOrder?`订单 #${selectedOrder} · 路线对比`:'该订单的路线对比';
  $('order-comparison-summary').textContent=message;
}
function drawDetailComparison(order,direct,parts,caption,fit){
  $('order-comparison-map').hidden=false;
  if(!detailRouteMap){
    detailRouteMap=L.map('order-comparison-map',{preferCanvas:true,scrollWheelZoom:false});
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap contributors'}).addTo(detailRouteMap);
    detailRouteLayer=L.layerGroup().addTo(detailRouteMap);
  }
  detailRouteMap.invalidateSize({pan:false});detailRouteLayer.clearLayers();
  L.polyline(direct.points.map(ll),{color:'#eab308',weight:9,opacity:.95,interactive:false}).addTo(detailRouteLayer);
  if(parts.length)L.polyline(parts.map(r=>r.points.map(ll)),{color:'#16a34a',weight:4,opacity:1,interactive:false}).addTo(detailRouteLayer);
  for(const [field,label] of [['pickup','上车站'],['dropoff','下车站']]){
    const s=scene.days[currentDay].stations.find(s=>s.id===order[field]);
    L.circleMarker(ll(s.pos),{radius:6,color:'#334155',fillColor:'white',fillOpacity:1,weight:2}).addTo(detailRouteLayer)
      .bindTooltip(label+'：'+esc(s.name),{permanent:true,direction:field==='pickup'?'left':'right'});
  }
  const key=sceneId+':'+order.id;
  if(fit||detailRouteKey!==key){detailRouteMap.fitBounds(L.latLngBounds([...direct.points,...parts.flatMap(r=>r.points)].map(ll)).pad(.3),{animate:false,maxZoom:17});detailRouteKey=key}
  $('detail-fit-route').disabled=false;
  $('order-comparison-title').textContent=`订单 #${order.id} · 路线对比`;
  $('order-comparison-summary').textContent=caption;
}
function refreshOrderPicker(){
  const orders=ordersForDay(),key=sceneId+':'+orders.length;
  if($('route-order').dataset.scene!==key){
    $('route-order').innerHTML='<option value="">选择订单查看两条路线</option>'+orders.map(o=>`<option value="${o.id}">订单 #${o.id} · 站 ${o.pickup} → ${o.dropoff}</option>`).join('');
    $('route-order').dataset.scene=key;
  }
  $('route-order').value=selectedOrder??'';
}
async function chooseOrderRoute(id){
  const token=++routeRequest;
  selectedOrder=id||null;driveLayer.clearLayers();selectedBusId=null;updateBusPickerSelection();routeLayer.clearLayers();
  resetDetailComparison(id?'正在读取该订单路线…':undefined);
  $('order-rows').querySelectorAll('[data-order]').forEach(el=>el.classList.toggle('selected',+el.dataset.order===id));
  refreshOrderPicker();
  if(!id){$('order-route-status').textContent='请选择订单，或点击下方订单明细。';return}
  orderDetail(id);
  const key=sceneId+':'+id;
  $('order-route-status').textContent='正在读取道路直达路线…';
  try{
    if(!directRouteCache.has(key))directRouteCache.set(key,await api(`/api/scenes/${sceneId}/orders/${id}/direct-route`));
    if(token!==routeRequest||selectedOrder!==id)return;
    drawOrderRoute(true);
  }catch(e){if(token===routeRequest){$('order-route-status').textContent='路线读取失败：'+e.message;resetDetailComparison('路线读取失败：'+e.message)}}
}
function drawOrderRoute(fit=false){
  if(!scene||selectedOrder==null)return;
  const order=ordersForDay().find(o=>o.id===selectedOrder),direct=directRouteCache.get(sceneId+':'+selectedOrder);
  if(!order||!direct)return;
  const at=currentFrame?.time??timeMinute(scene.settings.start_time),rows=traces[order.vehicle];
  routeLayer.clearLayers();
  // 黄色宽线作底，绿色窄线在上；重合路段也能同时看到两种颜色。
  L.polyline(direct.points.map(ll),{color:'#eab308',weight:9,opacity:.9,interactive:false}).addTo(routeLayer);
  let note='尚未上车，暂无实际乘车路线',actual=[],parts=[];
  if(order.pickup_at!=null&&order.pickup_at<=at){
    if(rows==null)note='本结果没有该车道路轨迹，无法还原实际路线';
    else{
      const end=Math.min(at,order.dropoff_at??at);parts=BusMotion.clippedSegments(rows,order.pickup_at,end,scene.graph.nodes);
      actual=parts.flatMap(r=>r.points);
      if(parts.length)L.polyline(parts.map(r=>r.points.map(ll)),{color:'#16a34a',weight:4,opacity:1,interactive:false}).addTo(routeLayer);
      const distance=parts.reduce((s,r)=>s+r.distance_km,0);
      note=`实际已乘 ${distance.toFixed(2)} km · ${order.dropoff_at!=null&&order.dropoff_at<=at?'已送达，完整乘车路线':'尚未送达，仅显示已走部分'}`;
    }
  }
  const stations=scene.days[currentDay].stations;
  for(const [field,label] of [['pickup','上车站'],['dropoff','下车站']]){
    const station=stations.find(s=>s.id===order[field]);
    L.circleMarker(ll(station.pos),{radius:7,color:'#334155',fillColor:'white',fillOpacity:1,weight:2}).addTo(routeLayer).bindTooltip(label+'：'+esc(station.name));
  }
  $('order-route-status').textContent=`订单 #${order.id} · 直达 ${direct.distance_km.toFixed(2)} km / ${fmt(direct.minutes)} 分 · ${note}`;
  drawDetailComparison(order,direct,parts,$('order-route-status').textContent,fit);
  if(fit)map.fitBounds(L.latLngBounds([...direct.points,...actual].map(ll)).pad(.15));
  routeLayer.bringToFront?.();
}
function renderMileage(){
  if(!scene||!currentFrame)return;
  const day=scene.days[currentDay],start=timeMinute(scene.settings.start_time),end=Math.min(currentFrame.time,timeMinute(scene.settings.end_time));
  const trajectories=result?(result.days[currentDay].trajectories||{}):Object.fromEntries(day.buses.map(v=>[v.id,traces[v.id]||[]]));
  const rows=BusMotion.mileageByBus(day.buses,trajectories||{},scene.graph.nodes,start,end);
  const total=rows.every(v=>v.distance_km!=null)?rows.reduce((s,v)=>s+v.distance_km,0):null;
  const avg=total!=null&&rows.length?total/rows.length:null;
  $('m-mileage').textContent=fmt(total)+' km';$('m-average-mileage').textContent=fmt(avg)+' km';
  $('m-order-wait').textContent=fmt(currentFrame.metrics.average_order_wait)+' 分';
  $('order-wait-sample').textContent=`已上车且有匹配记录 ${currentFrame.metrics.waited_orders||0} 单 · 每单等权`;
  $('mileage-time').textContent=`统计至 ${time(end)} · 全部配置车辆 · 含空驶、快线调位和营业截止时未走完路段的已行驶部分`;
  $('mileage-rows').innerHTML=rows.map(v=>`<tr data-mileage-bus="${v.id}"><td>公交 ${v.id}</td><td>${fmt(v.distance_km)} km</td><td>${fmt(v.average_km_per_hour)} km/h</td><td>${fmt(Math.max(0,end-start)/60)} 小时</td></tr>`).join('');
  $('mileage-rows').querySelectorAll('[data-mileage-bus]').forEach(el=>el.onclick=()=>selectBus(+el.dataset.mileageBus));
  $('mileage-csv').disabled=!result;
}
$('route-order').onchange=()=>chooseOrderRoute(+$('route-order').value||null);
$('fit-order-route').onclick=()=>drawOrderRoute(true);
$('mileage-csv').onclick=()=>{if(runId&&result)window.location.href=`/api/runs/${runId}/mileage.csv`};
$('detail-fit-route').onclick=()=>drawOrderRoute(true);
