'use strict';
const $=id=>document.getElementById(id), esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let settings,scene=null,sceneId=null,runId=null,result=null,currentDay=0,selectedOrder=null,running=false,paused=false,pollTimer=null,playTimer=null,dirty=false;
let fixedRoutes=[],schedules=[];
let algorithmProjects=[],selectedAlgorithm=null,algorithmReady=false,parameterProfiles={};
try{parameterProfiles=JSON.parse(localStorage.getItem('tianjin-sim-parameters')||'{}')||{}}catch(e){}
let polygon=[],fixed=[],drawPoints=[],mode=null,busMarkers=new Map(),currentFrame=null;
let traces={},motionOffset=0,liveFrames=[],liveOrders=null,displayTime=null,liveTarget=null,animationMode=null;
let selectedBusId=null,lastAnimationWall=null,lastDetailWall=0,lastFollowWall=0,autoPlayRun=false,restoringRun=false;
const names={future:'尚未下单',pending:'待分配',assigned:'已分配',onboard:'已上车',completed:'已完成',failed:'未分配失败'};
const numberFields=['bus_count','capacity','random_stations','seed','max_passengers','max_walk','speed','stop_seconds','max_wait','vehicle_wait','order_count','express_share'];
const textFields=['simulation_date','start_time','end_time','arrival_pattern'];
const map=L.map('map',{preferCanvas:true}).setView([39.117,117.203],14);
const tiles=L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}).addTo(map);
let tileErrors=0;tiles.on('tileerror',()=>{if(++tileErrors===4)notice('地图底图加载较慢。请检查网络/代理；已生成场景的道路和站点仍可显示。')});
const regionLayer=L.layerGroup().addTo(map),fixedLayer=L.layerGroup().addTo(map),roadLayer=L.layerGroup().addTo(map),stationLayer=L.layerGroup().addTo(map),routeLayer=L.layerGroup().addTo(map),busLayer=L.layerGroup().addTo(map),lineLayer=L.layerGroup().addTo(map);
const driveLayer=L.layerGroup().addTo(map);
// Leaflet 默认将位置取整到像素。车辆保留小数像素，低速时也能连续滑动。
const SlidingBusMarker=L.Marker.extend({update(){
  if(this._icon&&this._map){this._setPos(this._map.project(this._latlng).subtract(this._map.getPixelOrigin()));this._zIndex=Math.round(this._zIndex);this._resetZIndex()}
  return this;
}});
const ll=pos=>[pos[1],pos[0]], time=m=>{if(m==null)return '—';const seconds=Math.floor(m*60+1e-6);return `${String(Math.floor(seconds/3600)).padStart(2,'0')}:${String(Math.floor(seconds/60)%60).padStart(2,'0')}:${String(seconds%60).padStart(2,'0')}`};
const runtimeSeconds=ms=>ms==null?'—':(ms/1000).toFixed(3);
const fmt=n=>n==null?'—':n.toFixed(1), percent=n=>n==null?'—':(n*100).toFixed(1)+'%';
function notice(s,error=false){$('notice').textContent=s;$('notice').className=error?'error':''}
async function api(url,method='GET',body){
  const r=await fetch(url,{method,headers:body?{'Content-Type':'application/json'}:{},body:body?JSON.stringify(body):undefined});
  const text=await r.text(), context=`${url}（HTTP ${r.status}）`;
  if(!text.trim())throw Error(`${context} 返回空内容，请查看服务器对应请求的日志。`);
  let v;
  try{v=JSON.parse(text)}catch(e){throw Error(`${context} 返回的内容不是完整 JSON，请查看服务器对应请求的日志。`)}
  if(!r.ok)throw Error(Array.isArray(v?.detail)?v.detail.map(e=>e.loc.join('.')+': '+e.msg).join('；'):v?.detail||`${context} 请求失败`);
  return v;
}

function inputSettings(){let s=structuredClone(settings);for(const k of numberFields)s[k]=+$(k).value;for(const k of textFields)s[k]=$(k).value;s.fixed_routes=fixedRoutes.map(r=>({...r,name:document.querySelector('[data-route="'+r.id+'"][data-route-field="name"]')?.value??r.name,stations:(document.querySelector('[data-route="'+r.id+'"][data-route-field="stations"]')?.value??r.stations.join(',')).split(/[,，\s]+/).filter(Boolean).map(Number)}));s.vehicle_schedules=schedules.map(v=>{const out={...v};for(const key of ['route_id','start','end','lock_minutes','direction','cycle']){const el=document.querySelector('[data-vehicle="'+v.vehicle_id+'"][data-schedule-field="'+key+'"]');if(el)out[key]=['route_id','lock_minutes'].includes(key)?+el.value:el.value}return out});s.fixed_stations=fixed.map((station,i)=>({...station,name:document.querySelector('[data-fixed="'+i+'"]')?.value??station.name}));s.polygon=structuredClone(polygon);s.capacities=$('capacities').value.trim()?$('capacities').value.split(/[,，\s]+/).filter(Boolean).map(Number):[];return s}
function singleDaySettings(s,d){const out=Object.fromEntries(Object.keys(d).map(k=>[k,s[k]??d[k]]));out.simulation_date=s.simulation_date||s.start_date||d.simulation_date;const weekday=(new Date(out.simulation_date+'T12:00:00').getDay()+6)%7;out.order_count=s.order_count??s.weekday_orders?.[weekday]??d.order_count;return out}
function writeSettings(s){s={express_share:0,fixed_routes:[],vehicle_schedules:[],station_source:null,...s};settings=structuredClone(s);fixedRoutes=structuredClone(s.fixed_routes);schedules=structuredClone(s.vehicle_schedules);for(const k of numberFields)$(k).value=s[k];for(const k of textFields)$(k).value=s[k];$('capacities').value=s.capacities.join(', ');fixed=structuredClone(s.fixed_stations);polygon=structuredClone(s.polygon);drawRegion();renderFixed();renderRoutes();renderSchedules();document.querySelectorAll('aside input:not([data-fixed]):not([data-route-field]):not([data-schedule-field]):not([data-db-control]):not([data-algorithm-param]):not(#custom-algorithm),aside select:not([data-schedule-field]):not([data-db-control])').forEach(el=>el.onchange=markDirty);if(typeof renderStationSource==='function')renderStationSource();updateCapacityNote()}
function markDirty(){updateCapacityNote();if(schedules.length!==0&&schedules.some(s=>s.vehicle_id>+$('bus_count').value)){schedules=schedules.filter(s=>s.vehicle_id<=+$('bus_count').value)}if(document.querySelectorAll('.schedule-editor').length!==+$('bus_count').value)renderSchedules();dirty=true;$('start').disabled=true;stopPlayback();notice('设置已修改，请点击“生成场景”更新。已有结果仍属于上一次场景。');try{localStorage.setItem('tianjin-sim-settings',JSON.stringify(inputSettings()))}catch(e){}}
function drawRegion(){regionLayer.clearLayers();if(polygon.length>=3)L.polygon(polygon.map(ll),{color:'#2b829e',weight:2,fillOpacity:.055}).addTo(regionLayer)}
function renderFixed(){fixedLayer.clearLayers();$('fixed-list').innerHTML=fixed.map((s,i)=>`<div class="fixed-row" data-station="${i+1}"><span class="station-id" title="场景编号 ${i+1}${s.source_station_id?' / 数据库 ID '+esc(s.source_station_id):''}">${i+1}${s.source_station_id?'<small>库 '+esc(s.source_station_id)+'</small>':''}</span><input data-fixed="${i}" value="${esc(s.name)}" ${s.source_station_id?'readonly':''} aria-label="固定站点 ${i+1} 名称"><button data-delete="${i}" aria-label="删除固定站点 ${i+1}">×</button></div>`).join('');fixed.forEach((s,i)=>{let marker=L.marker(ll(s.pos),{draggable:!running&&!s.source_station_id,icon:L.divIcon({className:'',html:'<div class="pin-icon"></div>',iconSize:[15,15],iconAnchor:[7,7]})}).addTo(fixedLayer).bindTooltip(esc(stationLabel(s)));marker.on('dragend',()=>{let p=marker.getLatLng();fixed[i].pos=[p.lng,p.lat];markDirty()})});$('fixed-list').querySelectorAll('[data-fixed]').forEach(el=>{el.oninput=()=>{fixed[+el.dataset.fixed].name=el.value;markDirty()};el.onchange=()=>{fixed[+el.dataset.fixed].name=el.value;renderFixed();renderRoutes();markDirty()}});$('fixed-list').querySelectorAll('[data-delete]').forEach(el=>el.onclick=()=>{removeFixed(+el.dataset.delete);if(typeof renderStationSource==='function')renderStationSource()})}
map.on('click',e=>{if(running)return;const p=[+e.latlng.lng.toFixed(6),+e.latlng.lat.toFixed(6)];if(mode==='region'){drawPoints.push(p);regionLayer.clearLayers();L.polyline(drawPoints.map(ll),{color:'#2b829e',dashArray:'6 5'}).addTo(regionLayer);drawPoints.forEach(p=>L.circleMarker(ll(p),{radius:4,color:'#2b829e'}).addTo(regionLayer));$('draw-help').textContent=`已选择 ${drawPoints.length} 个点，点击“完成选区”闭合区域。`}else if(mode==='station'){fixed.push({name:'固定站 '+(fixed.length+1),pos:p});renderFixed();markDirty();notice('固定站点已添加。可继续点选，拖动标记调整位置，或在左侧改名。')}});
$('draw').onclick=()=>{mode='region';drawPoints=[];$('finish').hidden=false;notice('在地图上依次点击边界点，完成后点击“完成选区”。')};
$('finish').onclick=()=>{if(drawPoints.length<3)return notice('请至少选择 3 个点。',true);polygon=drawPoints;mode=null;$('finish').hidden=true;drawRegion();markDirty()};
$('pin').onclick=()=>{mode=mode==='station'?null:'station';$('pin').textContent=mode==='station'?'完成添加固定站点':'＋ 在地图上添加固定站点';notice(mode==='station'?'点击道路附近添加固定站点；再次点击按钮结束。':'已结束添加站点。')};
$('default-region').onclick=async()=>{const defaults=await api('/api/defaults');polygon=defaults.polygon;mode=null;drawRegion();map.fitBounds(L.latLngBounds(polygon.map(ll)));markDirty()};
function setBusy(b){$('algorithm-project').disabled=b||!algorithmProjects.length;document.querySelectorAll('aside input,aside button,aside select,#import').forEach(el=>el.disabled=b);$('start').disabled=b||!scene||dirty||!algorithmReady;$('pause').disabled=!b||!running;$('cancel').disabled=!b||!running;if(!b&&typeof renderStationSource==='function')renderStationSource();syncParameterDisabled(b)}
async function generateScene(){try{settings=inputSettings();setBusy(true);mode=null;$('finish').hidden=true;notice('正在下载或读取所选区域的道路数据，并生成站点、车队与当天订单…');const generated=await api('/api/generate','POST',settings);scene=generated.scenario;sceneId=generated.id;runId=null;result=null;dirty=false;selectedOrder=null;stopPlayback();currentDay=0;try{localStorage.setItem('tianjin-sim-scene',sceneId);localStorage.removeItem('tianjin-sim-run')}catch(e){}showScene();notice('场景已生成。你可以预览当天的订单，再点击“开始仿真”。')}catch(e){notice(e.message,true)}finally{setBusy(false)}}
$('generate').onclick=generateScene;$('new-seed').onclick=()=>{$('seed').value=Math.floor(Math.random()*2147483647);markDirty();generateScene()};
function showScene(){
  if(!runId){showRunAlgorithm(null);showRunParameters(null);}
  stopPlayback();resetMotion();lineLayer.clearLayers();roadLayer.clearLayers();fixedLayer.clearLayers();routeLayer.clearLayers();stationLayer.clearLayers();busLayer.clearLayers();busMarkers.clear();currentFrame=null;
  $('export').disabled=false;$('scene-status').textContent=`${scene.days[0].date} · 单日仿真 · ${scene.days[0].orders.length} 笔订单 · 场景 ${scene.fingerprint.slice(0,8)}`;
  for(const id of ['report','report-html','report-preview','csv','playback','timeline','view-result'])$(id).disabled=!result;
  resetHourlyChart();for(const [id,n] of [['type-report',7],['daily',9],['utilization-rows',4]])$(id).innerHTML=`<tr><td colspan="${n}" class="empty">仿真结束后显示</td></tr>`;
  const g=scene.graph,unique=new Set(),lines=[];g.edges.forEach(([a,b])=>{let key=[a,b].sort((a,b)=>a-b).join(':');if(!unique.has(key)){unique.add(key);lines.push([ll(g.nodes[a]),ll(g.nodes[b])])}});
  L.polyline(lines,{color:'#7799a6',weight:1.5,opacity:.32,interactive:false}).addTo(roadLayer);drawRegion();map.fitBounds(L.latLngBounds(scene.settings.polygon.map(ll)));
  renderBusPicker();
  $('utilization-bus').innerHTML='<option value="">全部车辆（逐车展示）</option>'+scene.days[0].buses.map(v=>`<option value="${v.id}">公交 ${v.id}</option>`).join('');
  previewDay();
}
function stationLabel(s){return s?s.name+(s.source_station_id?' [库 '+s.source_station_id+']':''):'—'}
function showStations(day){drawFixedRoutes(day);stationLayer.clearLayers();day.stations.forEach(s=>{const position=s.source_station_id?s.requested_pos:s.pos;let marker=L.circleMarker(ll(position),{radius:s.fixed?6:4,color:'white',weight:1.5,fillColor:s.fixed?'#c77b3c':'#238398',fillOpacity:1}).addTo(stationLayer);marker.bindTooltip(`${esc(stationLabel(s))} · 场景 #${s.id}`);marker.bindPopup(`<b>${esc(stationLabel(s))}</b><br>${s.source_station_id?'数据库真实站点':s.fixed?'固定站点':'随机站点'}<br>地图经度 ${position[0].toFixed(6)}<br>地图纬度 ${position[1].toFixed(6)}${s.source_station_id?'<br>原始坐标 '+esc(s.source_location.join(','))+'（'+esc(s.source_coordinate_system)+'）<br>与模拟道路偏差 '+fmt(s.road_offset_m)+' 米':''}`);if(s.source_station_id&&s.road_offset_m>2)L.polyline([ll(position),ll(s.pos)],{color:'#c77b3c',weight:1,dashArray:'3 4',interactive:false}).addTo(stationLayer)});const real=day.stations.filter(s=>s.source_station_id).length;$('map-count').textContent=real?`${real} 个数据库站点 · ${day.stations.length-real} 个其他站点`:`${day.stations.filter(s=>s.fixed).length} 固定 + ${day.stations.filter(s=>!s.fixed).length} 随机站点`}
function previewDay(){if(!result)$('order-wait-chart').innerHTML='<div class="empty">仿真结束后显示</div>';const day=scene.days[currentDay];showStations(day);$('date-label').textContent=day.date;$('phase').textContent='场景预览';
  const t=timeMinute(scene.settings.start_time);displayTime=t;
  const frame={date:day.date,time:t,metrics:BusMotion.metrics(day.orders,t,t,day.buses,[]),counts:{future:day.orders.length},buses:day.buses.map(v=>({...v,pos:scene.graph.nodes[v.node],onboard:0,reserved:0,tasks:[],leg:null,next_path:[]}))};
  showFrame(frame);renderOrders();$('timeline').min=t;$('timeline').max=timeMinute(scene.settings.end_time);$('timeline').value=t;
}
function timeMinute(s){let [h,m]=s.split(':').map(Number);return h*60+m}

function showFrame(frame){
  currentFrame=frame;renderMileage();const m=frame.metrics;$('date-label').textContent=frame.date;$('time-label').textContent=time(frame.time);
  $('m-total').textContent=m.total;$('m-accepted').textContent=m.accepted??0;$('m-complete').textContent=m.completed;
  $('m-unfinished').textContent=m.accepted_unfinished??0;$('m-rate').textContent=percent(m.acceptance_rate);
  $('m-delay').textContent=m.average_delay==null?'—':fmt(m.average_delay)+' 分';
  renderPerBus(m.onboard_by_bus||BusMotion.occupancyByBus(ordersForDay(),frame.time,timeMinute(scene.settings.start_time),scene.days[currentDay].buses),frame.time);$('m-runtime').textContent=m.average_runtime_ms==null?'—':runtimeSeconds(m.average_runtime_ms)+' s';
  $('delay-sample').textContent=`已完成 ${m.completed_passengers||0} 位乘客 · 按人数加权`;
  $('runtime-sample').textContent=`已尝试 ${m.dispatch_calls||0} 次 · 包含匹配失败`;
  $('states').innerHTML=Object.entries(names).map(([key,label])=>`<span>${label} <b>${frame.counts[key]||0}</b></span>`).join('');
  const day=scene.days[currentDay],stations=new Map(day.stations.map(s=>[s.id,s]));
  frame.buses.forEach(v=>{let marker=busMarkers.get(v.id);if(!marker){marker=new SlidingBusMarker(ll(v.pos),{icon:L.divIcon({className:'sliding-bus-marker',html:`<div class="bus-icon">${v.id}</div>`,iconSize:[25,19],iconAnchor:[12,9]})}).addTo(busLayer);busMarkers.set(v.id,marker);marker.on('click',()=>selectBus(v.id))}marker.bindTooltip(`公交 ${v.id} · ${v.onboard}/${v.capacity} 人 · 预占 ${v.reserved}`)});
  $('bus-count-label').textContent=frame.buses.length+' 辆';
  $('bus-list').innerHTML=frame.buses.map(v=>`<div class="bus-card ${selectedBusId===v.id?'selected':''}" data-bus="${v.id}"><b>公交 ${String(v.id).padStart(2,'0')}</b><span>当前 ${v.onboard}/${v.capacity} 人</span><div class="loadbar"><i style="width:${v.onboard/v.capacity*100}%"></i></div><div class="bus-mode">${esc(v.mode||'巡游')}${v.schedule?' · '+esc(lineName(v.schedule.route_id))+' · '+(v.direction==='reverse'?'反向':'正向'):''}</div><div>本车平均在车 ${fmt(m.onboard_by_bus?.find(b=>b.id===v.id)?.average_onboard)} 人</div><div>预占 ${v.reserved} 人 · ${v.tasks.length} 个订单任务</div><div class="help">${v.tasks.length?'下一任务站：'+esc(stations.get(v.tasks[0].station)?.name):v.leg?'沿道路行驶中':'停靠 / 等待任务'}</div></div>`).join('');
  $('bus-list').querySelectorAll('[data-bus]').forEach(el=>el.onclick=()=>selectBus(+el.dataset.bus));updateBusPickerSelection();drawDrivePath();
}
function ordersForDay(){return result?result.days[currentDay].orders:(liveOrders||scene.days[currentDay].orders)}
function orderState(o){return BusMotion.state(o,currentFrame?.time??timeMinute(scene.settings.start_time),scene.settings.max_wait,timeMinute(scene.settings.end_time))}
function renderOrders(){if(!scene)return;const stations=new Map(scene.days[currentDay].stations.map(s=>[s.id,s])),filter=$('order-filter').value;
  const rows=ordersForDay().filter(o=>filter==='all'||(filter==='express'?o.order_Type==='3':filter==='cruise'?o.order_Type!=='3':orderState(o)===filter));
  $('order-rows').innerHTML=rows.slice(0,250).map(o=>{const state=orderState(o),boarded=o.pickup_at!=null&&o.pickup_at<=currentFrame.time;return `<tr data-order="${o.id}" class="${o.id===selectedOrder?'selected':''}"><td>#${o.id}</td><td><button class="order-route-button" data-order-route="${o.id}" aria-label="查看订单 ${o.id} 的路线对比">查看路线</button></td><td>${o.order_Type==='3'?'快线 · '+esc(lineName(o.route_id)):'巡游'}</td><td>${time(o.request)}</td><td>${esc(stationLabel(stations.get(o.pickup)))} → ${esc(stationLabel(stations.get(o.dropoff)))}</td><td>${o.passengers}</td><td class="state-${state}">${names[state]}</td><td>${o.assigned_at!=null&&o.assigned_at<=currentFrame.time?o.vehicle:'—'}</td><td>${state==='completed'?fmt(Math.max(0,o.dropoff_at-o.pickup_at-o.direct))+' 分':'—'}</td><td>${boarded?fmt(BusMotion.assignmentWait(o))+' 分':'—'}</td></tr>`}).join('')||'<tr><td colspan="10" class="empty">没有符合条件的订单</td></tr>';
  $('order-rows').querySelectorAll('[data-order]').forEach(el=>el.onclick=()=>selectOrder(+el.dataset.order));
  $('order-rows').querySelectorAll('[data-order-route]').forEach(el=>el.onclick=e=>{e.stopPropagation();selectOrder(+el.dataset.orderRoute)});
  refreshOrderPicker();drawOrderRoute();if(!selectedOrder)resetDetailComparison();
  if(selectedOrder)orderDetail(selectedOrder);else $('order-detail').textContent='点击订单查看下单、匹配、上车与下车时间。候车平均值每单等权，乘车延迟按乘客人数加权；未发生的时间留空。最多显示 250 行，完整数据请导出 CSV。';
}
function orderDetail(id){
  const o=ordersForDay().find(o=>o.id===id);if(!o)return;const t=currentFrame.time,shown=k=>o[k]!=null&&o[k]<=t?o[k]:null,done=shown('dropoff_at')!=null;
  $('order-detail').textContent=`订单 #${o.id} · ${o.order_Type==='3'?'快线 / '+lineName(o.route_id):'巡游'} · ${o.passengers} 人 | 下单 ${time(o.request)} | 匹配 ${time(shown('assigned_at'))} | 乘客到站 ${time(BusMotion.stationArrival(o)<=t?BusMotion.stationArrival(o):null)} | 上车 ${time(shown('pickup_at'))} | 下车 ${time(shown('dropoff_at'))} | 直达 ${fmt(o.direct)} 分钟${done?' | 乘车延迟 = max(0, '+fmt(o.dropoff_at-o.pickup_at)+' − '+fmt(o.direct)+') = '+fmt(Math.max(0,o.dropoff_at-o.pickup_at-o.direct))+' 分钟':' | 尚未下车，延迟留空'}${shown('pickup_at')!=null?' | 匹配后候车 = max(0, 上车 − 匹配成功) = '+fmt(BusMotion.assignmentWait(o))+' 分钟':''}。地图黄色为道路直达基准，绿色为上车后实际乘车路线。${o.assigned_at==null&&o.failed_at!=null&&t>=o.failed_at?' 未接说明：'+(o.reason||'未记录')+'。':''}`;
}
function selectOrder(id){chooseOrderRoute(id)}
function stopPlayback(){playTimer=null;animationMode=null;$('playback').textContent='播放动画'}
function setReplay(t){displayTime=Math.max(+$('timeline').min,Math.min(t,+$('timeline').max));$('timeline').value=displayTime;renderAt(displayTime);$('phase').textContent='历史回放'}
$('timeline').oninput=()=>{stopPlayback();setReplay(+$('timeline').value)};
$('playback').onclick=()=>{
  if(playTimer){stopPlayback();$('phase').textContent='动画已暂停';return}
  if(!running&&!result?.days[currentDay].trajectories)return notice('旧结果没有道路轨迹，请重新运行一次仿真。');
  if(result&&displayTime>=timeMinute(scene.settings.end_time))setReplay(timeMinute(scene.settings.start_time));
  playTimer=true;animationMode=running?'live':'replay';lastAnimationWall=null;$('playback').textContent='暂停动画';
  $('phase').textContent=running?(paused?'计算已暂停':'车辆动画播放中'):'车辆动画播放中';
};
$('view-result').onclick=()=>{if(!result)return;stopPlayback();setReplay(timeMinute(scene.settings.end_time));$('phase').textContent='最终结果'};
$('replay-speed').onchange=()=>{lastAnimationWall=null;updateAnimationLabel()};

$('order-filter').onchange=renderOrders;
$('bus-select').onchange=()=>selectBus(+$('bus-select').value||null);
$('utilization-bus').onchange=renderUtilization;
async function start(){try{if(!algorithmReady||!selectedAlgorithm)throw Error('请先选择可用的算法项目');const parameters=readAlgorithmParameters();setBusy(true);stopPlayback();resetMotion();clearTimeout(pollTimer);const r=await api('/api/run','POST',{scene_id:sceneId,speed:+$('run-speed').value,algorithm_project:selectedAlgorithm.project,algorithm_parameters:parameters});runId=r.id;showRunAlgorithm(r.algorithm_source);showRunParameters({engine:r.algorithm_source.engine,values:r.algorithm_parameters});result=null;running=true;paused=false;autoPlayRun=true;previewDay();animationMode='live';playTimer=true;lastAnimationWall=null;setBusy(true);$('pause').textContent='暂停';for(const id of ['timeline','csv','report','report-html','report-preview','view-result'])$(id).disabled=true;$('playback').disabled=false;$('playback').textContent='暂停动画';
  resetHourlyChart();for(const [id,n] of [['type-report',7],['daily',9],['utilization-rows',4]])$(id).innerHTML=`<tr><td colspan="${n}" class="empty">本轮完成后显示</td></tr>`;
  rememberRun();updateAnimationLabel();notice('仿真已启动。计算速度与车辆动画速度独立；车辆会沿道路连续滑动。可在地图下方调整动画速度，计算结束后可点击“查看最终结果”。');poll()}catch(e){notice(e.message,true);setBusy(running)}}
$('start').onclick=start;
async function command(cancel=false){try{await api(`/api/runs/${runId}/control`,'POST',{paused,speed:+$('run-speed').value,cancel});if(cancel)notice('取消请求已发送，等待当前求解结束…')}catch(e){notice(e.message,true)}}
$('pause').onclick=()=>{paused=!paused;$('pause').textContent=paused?'继续':'暂停';command()};$('cancel').onclick=()=>command(true);$('run-speed').onchange=()=>{if(running)command()};
async function poll(){try{
  const state=await api('/api/runs/'+runId+'?motion_offset='+motionOffset);motionOffset=state.motion_offset??motionOffset;if(state.algorithm_source)showRunAlgorithm(state.algorithm_source);showRunParameters(state.algorithm_parameters);
  if(restoringRun){restoringRun=false;autoPlayRun=['running','starting'].includes(state.status);playTimer=autoPlayRun;animationMode=autoPlayRun?'live':null;$('playback').disabled=!autoPlayRun;$('playback').textContent=autoPlayRun?'暂停动画':'播放动画'}
  for(const segment of state.motion_segments||[])(traces[segment[0]]??=[]).push(segment);
  paused=!!state.control?.paused;$('pause').textContent=paused?'继续':'暂停';if(state.control)$('run-speed').value=state.control.speed;
  if(state.frame){const f=state.frame;if(f.orders)liveOrders=f.orders;
    if(!liveFrames.length||f.time>liveFrames[liveFrames.length-1].time)liveFrames.push(f);else if(f.time===liveFrames[liveFrames.length-1].time)liveFrames[liveFrames.length-1]=f;
    liveTarget=Math.max(f.time,state.clock?.time??f.time);if(displayTime==null)displayTime=timeMinute(scene.settings.start_time);
    if(autoPlayRun&&playTimer)animationMode='live';
    $('phase').textContent=paused?'计算已暂停':playTimer?'车辆动画播放中':'动画已暂停';updateAnimationLabel();
  }
  if(state.status==='complete'){
    result=await api(`/api/runs/${runId}/result`);running=false;paused=false;setBusy(false);
    traces=result.days[currentDay].trajectories||{};liveTarget=timeMinute(scene.settings.end_time);
    $('timeline').min=timeMinute(scene.settings.start_time);$('timeline').max=liveTarget;$('timeline').disabled=false;
    $('playback').disabled=!result.days[currentDay].trajectories;$('report').disabled=false;$('report-html').disabled=false;$('report-preview').disabled=false;$('csv').disabled=false;
    const continueAnimation=autoPlayRun&&!!result.days[currentDay].trajectories&&displayTime<liveTarget;
    if(continueAnimation){animationMode=playTimer?'replay':null;$('phase').textContent=playTimer?'计算完成 · 动画继续':'计算完成 · 动画已暂停'}
    else{stopPlayback();displayTime=liveTarget;$('phase').textContent='已完成'}
    autoPlayRun=false;$('view-result').disabled=false;renderAt(displayTime);renderReport();updateAnimationLabel();
    const m=BusMotion.metrics(result.days[currentDay].orders,liveTarget,timeMinute(scene.settings.start_time),scene.days[currentDay].buses,result.days[currentDay].dispatch_attempts);
    notice(`计算完成：接受 ${m.accepted}/${m.total} 单，接单率 ${percent(m.acceptance_rate)}；送达 ${m.completed} 单。${result.days[currentDay].trajectories?'车辆动画按独立速度沿道路播放；也可点击“查看最终结果”。':'旧结果未记录道路轨迹，请重新运行以观看滑动动画。'}`);return;
  }
  if(['failed','cancelled'].includes(state.status)){running=false;stopPlayback();setBusy(false);notice(state.message||'运行结束',state.status==='failed');return}
  pollTimer=setTimeout(poll,350);
}catch(e){running=false;stopPlayback();setBusy(false);notice('获取运行状态失败：'+e.message+'。刷新页面可以重新连接。',true)}}
function renderReport(){renderWaitingChart();renderTypes();renderUtilization();$('daily').innerHTML=result.days.map(d=>{const m=BusMotion.metrics(d.orders,timeMinute(scene.settings.end_time),timeMinute(scene.settings.start_time),scene.days[0].buses,d.dispatch_attempts);return `<tr><td>${d.date}</td><td>${m.total}</td><td>${m.accepted}</td><td>${m.completed}</td><td>${percent(m.acceptance_rate)}</td><td>${fmt(m.average_delay)} 分</td><td>${fmt(m.average_order_wait)} 分</td><td>${m.onboard_by_bus.map(v=>`公交 ${v.id}：${fmt(v.average_onboard)} 人`).join("<br>")}</td><td>${runtimeSeconds(m.average_runtime_ms)} s</td></tr>`}).join('')}
function renderUtilization(){if(!result)return;const report=result.days[currentDay].utilization,id=+$('utilization-bus').value||null;
  if(!report){$('utilization-rows').innerHTML='<tr><td colspan="4" class="empty">旧报告未记录小时统计，请重新运行</td></tr>';$('hourly-chart').innerHTML='<div class="empty">旧报告未记录小时统计，请重新运行</div>';return}
  const fleet=scene.days[currentDay].buses;
  renderHourlyChart(report.hourly,fleet.filter(v=>id==null||v.id===id));
  $('utilization-rows').innerHTML=report.hourly.flatMap(h=>h.buses.filter(v=>id==null||v.id===id).map(v=>{
    const capacity=fleet.find(b=>b.id===v.id)?.capacity;
    return `<tr><td>公交 ${v.id}</td><td>${time(h.start).slice(0,5)}–${time(h.end).slice(0,5)}</td><td>${fmt(v.average_onboard)} 人</td><td>${percent(capacity?v.average_onboard/capacity:null)}</td></tr>`;
  })).join('');
}
function renderHourlyChart(hours,fleet){
  const palette=['#247b91','#d39344','#7464aa','#32927a','#c56c72','#5685ba','#9a8055','#55817b'];
  const color=id=>palette[scene.days[currentDay].buses.findIndex(v=>v.id===id)%palette.length];
  $('hourly-chart-legend').innerHTML=fleet.map(v=>`<span><i style="background:${color(v.id)}"></i>公交 ${v.id}</span>`).join('');
  $('hourly-chart-detail').textContent='悬停或选中柱子可查看车号、时段和平均人数；点击柱子可在地图定位该车。';
  if(!hours.length||!fleet.length){$('hourly-chart').innerHTML='<div class="empty">尚无已运行时段</div>';return}
  const left=54,top=30,height=210,bottom=58,groupWidth=Math.max(124,fleet.length*38+28);
  const width=Math.max(540,left+hours.length*groupWidth+20),plotWidth=width-left-20,slot=plotWidth/hours.length;
  const barWidth=Math.min(38,(slot-28)/fleet.length),gap=Math.min(5,barWidth*.18);
  const maximum=Math.max(1,...hours.flatMap(h=>fleet.map(v=>h.buses.find(b=>b.id===v.id)?.average_onboard||0)));
  const upper=maximum<=1?1:Math.ceil(maximum),y=value=>top+height-value/upper*height;
  let svg=`<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${top+height+bottom}" viewBox="0 0 ${width} ${top+height+bottom}" role="img" aria-label="每辆公交每小时平均在车人数柱状图"><title>每辆公交每小时平均在车人数</title><text x="${left}" y="15" class="chart-axis-title">平均在车人数 / 人</text>`;
  for(let k=0;k<=4;k++){const value=upper*k/4,at=y(value);svg+=`<line x1="${left}" y1="${at}" x2="${width-20}" y2="${at}" class="chart-grid"/><text x="${left-9}" y="${at+4}" text-anchor="end" class="chart-tick">${Number(value.toFixed(2))}</text>`}
  hours.forEach((h,hi)=>{
    const center=left+slot*(hi+.5),start=center-fleet.length*barWidth/2,label=`${time(h.start).slice(0,5)}–${time(h.end).slice(0,5)}`;
    fleet.forEach((v,vi)=>{const value=h.buses.find(b=>b.id===v.id)?.average_onboard??0,x=start+vi*barWidth+gap/2,barHeight=height*value/upper;
      const description=`公交 ${v.id} · ${label} · 平均在车 ${value.toFixed(2)} 人`;
      svg+=`<g class="hourly-bar" data-chart-bus="${v.id}" data-description="${esc(description)}" tabindex="0" role="button" aria-label="${esc(description)}"><title>${esc(description)}</title><rect x="${x}" y="${y(value)}" width="${barWidth-gap}" height="${Math.max(1,barHeight)}" rx="2" fill="${color(v.id)}"/><text x="${x+(barWidth-gap)/2}" y="${y(value)-7}" text-anchor="middle" class="chart-bar-value">${value.toFixed(1)}</text>${fleet.length>1?`<text x="${x+(barWidth-gap)/2}" y="${top+height+16}" text-anchor="middle" class="chart-tick">${v.id}号</text>`:''}</g>`;
    });
    svg+=`<text x="${center}" y="${top+height+36}" text-anchor="middle" class="chart-tick">${label}</text>`;
  });
  $('hourly-chart').innerHTML=svg+'</svg>';
  $('hourly-chart').querySelectorAll('[data-chart-bus]').forEach(el=>{const describe=()=>$('hourly-chart-detail').textContent=el.dataset.description;el.onmouseenter=describe;el.onfocus=describe;el.onclick=()=>{describe();selectBus(+el.dataset.chartBus)};el.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();el.click()}}});
}
function renderPerBus(rows,t){
  $('m-onboard').innerHTML=rows.map(v=>`<div><span>公交 ${v.id}</span><b>${fmt(v.average_onboard)} 人</b></div>`).join('')||'—';
  $('per-bus-time').textContent=`统计截至 ${time(t)}，每辆车分别计算，含空驶、停站和锁定时间。`;
  $('per-bus-rows').innerHTML=rows.map(v=>`<tr data-occupancy-bus="${v.id}"><td>公交 ${v.id}</td><td>${v.capacity} 人</td><td>${fmt(v.passenger_minutes)} 人·分钟</td><td>${fmt(v.vehicle_minutes)} 分钟</td><td><b>${fmt(v.average_onboard)} 人</b></td><td>${percent(v.seat_utilization)}</td></tr>`).join('')||'<tr><td colspan="6" class="empty">生成场景后显示每辆车的统计</td></tr>';
  $('per-bus-rows').querySelectorAll('[data-occupancy-bus]').forEach(el=>el.onclick=()=>selectBus(+el.dataset.occupancyBus));
}

function download(name,data){const a=document.createElement('a'),url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)}
$('report-html').onclick=()=>{const a=document.createElement('a');a.href=`/api/runs/${runId}/report.html?download=true`;a.download='天津公交算法报告.html';a.click()};
$('report-preview').onclick=()=>window.open(`/api/runs/${runId}/report.html`,'_blank','noopener');
$('export').onclick=()=>download('天津公交场景-'+scene.fingerprint+'.json',scene);$('report').onclick=()=>download('天津公交仿真报告.json',result);$('csv').onclick=()=>{const a=document.createElement('a');a.href=`/api/runs/${runId}/orders.csv`;a.download='订单结果.csv';a.click()};$('import').onclick=()=>$('file').click();$('file').onchange=async e=>{const file=e.target.files[0];if(!file)return;try{if(file.size>25000000)throw Error('场景文件不能超过 25MB');setBusy(true);notice('正在校验场景文件…');const r=await api('/api/import','POST',JSON.parse(await file.text()));scene=r.scenario;sceneId=r.id;result=null;runId=null;dirty=false;currentDay=0;selectedOrder=null;writeSettings(scene.settings);showScene();localStorage.setItem('tianjin-sim-scene',sceneId);localStorage.removeItem('tianjin-sim-run');notice('原场景已导入，站点、车辆与每笔订单均保持不变。')}catch(e){notice(e.message,true)}finally{setBusy(false);e.target.value=''}};
$('guide').onclick=()=>$('help-dialog').showModal();$('close-help').onclick=()=>$('help-dialog').close();
(async()=>{try{const defaults=await api('/api/defaults');let saved;try{saved=JSON.parse(localStorage.getItem('tianjin-sim-settings'))}catch(e){}writeSettings(singleDaySettings(saved||{},defaults));const query=new URLSearchParams(location.search);const id=query.get('scene')||localStorage.getItem('tianjin-sim-scene');if(id){try{scene=await api('/api/scenes/'+id);if(scene.version!==2||scene.days.length!==1)throw Error('旧版场景');sceneId=id;writeSettings(scene.settings);showScene();$('start').disabled=!algorithmReady;const previous=query.get('run')||(!query.has('scene')?localStorage.getItem('tianjin-sim-run'):null);if(previous){runId=previous;running=true;restoringRun=true;lastAnimationWall=null;setBusy(true);poll()}}catch(e){scene=null;sceneId=null;runId=null;$('start').disabled=true;notice('已切换为单日仿真，请点击“生成场景”。旧场景和结果文件仍保留。')}}else map.fitBounds(L.latLngBounds(polygon.map(ll)))}catch(e){notice('本地服务启动失败：'+e.message,true)}})();

function lineName(id){return (scene?.days[0].routes||[]).find(r=>r.id===id)?.name||fixedRoutes.find(r=>r.id===id)?.name||('线路 '+id)}
function renderRoutes(){
  $('fixed-routes').innerHTML=fixedRoutes.map(r=>`<div class="route-editor"><div class="route-title"><input data-route="${r.id}" data-route-field="name" aria-label="线路 ${r.id} 名称" value="${esc(r.name)}"><button data-remove-route="${r.id}" aria-label="删除线路 ${r.id}">×</button></div><label>固定站编号顺序<input data-route="${r.id}" data-route-field="stations" aria-label="线路 ${r.id} 站序" placeholder="例如 1,3,2" value="${r.stations.join(', ')}"></label><div class="help">${r.stations.map(n=>esc(fixed[n-1]?.name||('站点 '+n+' 不存在'))).join(' → ')}</div></div>`).join('');
  $('fixed-routes').querySelectorAll('[data-route-field]').forEach(el=>{el.oninput=()=>{const r=fixedRoutes.find(r=>r.id===+el.dataset.route);r[el.dataset.routeField]=el.dataset.routeField==='stations'?el.value.split(/[,，\s]+/).filter(Boolean).map(Number):el.value;markDirty()};el.onchange=()=>{renderRoutes();renderSchedules();markDirty()}});
  $('fixed-routes').querySelectorAll('[data-remove-route]').forEach(el=>el.onclick=()=>{fixedRoutes=fixedRoutes.filter(r=>r.id!==+el.dataset.removeRoute);schedules=schedules.filter(s=>s.route_id!==+el.dataset.removeRoute);renderRoutes();renderSchedules();markDirty()});
}
$('add-route').onclick=()=>{if(fixed.length<2)return notice('请先在地图上添加至少两个固定站点。',true);const id=Math.max(0,...fixedRoutes.map(r=>r.id))+1;fixedRoutes.push({id,name:'快线 '+id,stations:fixed.map((_,i)=>i+1)});renderRoutes();renderSchedules();markDirty()};
function removeFixed(index){fixed.splice(index,1);fixedRoutes.forEach(r=>r.stations=r.stations.filter(n=>n!==index+1).map(n=>n>index+1?n-1:n));renderFixed();renderRoutes();markDirty();if(fixedRoutes.some(r=>r.stations.length<2))notice('删除后有线路不足两个固定站，请补充站点或删除该线路。',true)}
function renderSchedules(){
 const count=+$('bus_count').value||0;
 $('vehicle-schedules').innerHTML=Array.from({length:count},(_,i)=>{const id=i+1,s=schedules.find(s=>s.vehicle_id===id);return `<div class="schedule-editor"><label class="check"><input type="checkbox" data-schedule-field="enabled" data-vehicle="${id}" aria-label="公交 ${id} 启用快线" ${s?'checked':''}>公交 ${id} · 启用指定时段快线</label>${s?`<div class="schedule-body"><label>负责线路<select data-schedule-field="route_id" data-vehicle="${id}" aria-label="公交 ${id} 线路">${fixedRoutes.map(r=>`<option value="${r.id}" ${s.route_id===r.id?'selected':''}>${esc(r.name)}</option>`).join('')}</select></label><div class="pair"><label>快线开始时间<input type="time" data-schedule-field="start" data-vehicle="${id}" aria-label="公交 ${id} 快线开始" value="${s.start}"></label><label>快线结束时间<input type="time" data-schedule-field="end" data-vehicle="${id}" aria-label="公交 ${id} 快线结束" value="${s.end}"></label></div><label>提前锁定 / 分钟<input type="number" min="0" max="240" data-schedule-field="lock_minutes" data-vehicle="${id}" aria-label="公交 ${id} 锁定分钟" value="${s.lock_minutes}"></label><label>首趟方向<select data-schedule-field="direction" data-vehicle="${id}" aria-label="公交 ${id} 首趟方向"><option value="forward" ${s.direction==='forward'?'selected':''}>按填写站序正向</option><option value="reverse" ${s.direction==='reverse'?'selected':''}>按填写站序反向</option></select></label><label>到终点后<select data-schedule-field="cycle" data-vehicle="${id}" aria-label="公交 ${id} 终点运行方式"><option value="shuttle" ${s.cycle==='shuttle'?'selected':''}>沿线路往返运行</option><option value="loop" ${s.cycle==='loop'?'selected':''}>空驶回起点，单向循环</option><option value="once" ${s.cycle==='once'?'selected':''}>只跑一趟，等待时段结束</option></select></label></div>`:`<div class="help">尚未设置快线时段，当前全天巡游。</div><button type="button" class="wide" data-setup-schedule="${id}">设置快线时段</button>`}</div>`}).join('');
 $('vehicle-schedules').querySelectorAll('[data-setup-schedule]').forEach(button=>button.onclick=()=>{const box=document.querySelector('[data-vehicle="'+button.dataset.setupSchedule+'"][data-schedule-field="enabled"]');box.click();if(box.checked)document.querySelector('[data-vehicle="'+button.dataset.setupSchedule+'"][data-schedule-field="start"]')?.focus()});
 $('vehicle-schedules').querySelectorAll('[data-schedule-field]').forEach(el=>{el.onchange=()=>{const id=+el.dataset.vehicle,field=el.dataset.scheduleField;if(field==='enabled'){if(el.checked){if(!fixedRoutes.length){el.checked=false;return notice('请先添加一条固定线路。',true)}let a=timeMinute($('start_time').value),b=timeMinute($('end_time').value);schedules.push({vehicle_id:id,route_id:fixedRoutes[0].id,start:time(a+Math.min(60,Math.floor((b-a)/3))).slice(0,5),end:$('end_time').value,lock_minutes:30,direction:'forward',cycle:'shuttle'})}else schedules=schedules.filter(s=>s.vehicle_id!==id);renderSchedules()}else{const s=schedules.find(s=>s.vehicle_id===id);s[field]=['route_id','lock_minutes'].includes(field)?+el.value:el.value}markDirty()};el.oninput=()=>{if(el.dataset.scheduleField!=='enabled')el.onchange()}});
}
function drawFixedRoutes(day){lineLayer.clearLayers();(day.routes||[]).forEach((r,i)=>{const color=['#9364af','#ce8744','#247a81','#4f74b1'][i%4];for(const [direction,paths] of Object.entries(r.paths)){L.polyline(paths.map(path=>path.map(n=>ll(scene.graph.nodes[n]))),{color,weight:3,opacity:.7,dashArray:direction==='reverse'?'4 7':undefined}).addTo(lineLayer).bindTooltip(esc(r.name)+' · '+(direction==='forward'?'正向':'反向'))}})}
function renderTypes(){const day=result.days[0];$('type-report').innerHTML=['cruise','express'].map(kind=>{const orders=day.orders.filter(o=>(o.order_Type==='3')===(kind==='express')),attempts=(day.dispatch_attempts||[]).filter(a=>(a.order_type==='3')===(kind==='express'));const m=BusMotion.metrics(orders,timeMinute(scene.settings.end_time),timeMinute(scene.settings.start_time),scene.days[0].buses,attempts);return `<tr><td>${kind==='express'?'快线':'巡游'}</td><td>${m.total}</td><td>${m.accepted}</td><td>${percent(m.acceptance_rate)}</td><td>${fmt(m.average_delay)} 分</td><td>${fmt(m.average_order_wait)} 分</td><td>${runtimeSeconds(m.average_runtime_ms)} s</td></tr>`}).join('')}

$('jump-schedules').onclick=()=>$('schedule-section').scrollIntoView({behavior:'smooth',block:'start'});

// 位置按实际驶入的道路边连续插值；业务计数按事件时间回放。
function resetMotion(){autoPlayRun=false;restoringRun=false;lastAnimationWall=null;$('bus-select').value='';traces={};motionOffset=0;liveFrames=[];liveOrders=null;displayTime=null;liveTarget=null;selectedBusId=null;driveLayer.clearLayers();updateBusPickerSelection()}
function busPosition(v,t){const initial=scene.graph.nodes[scene.days[currentDay].buses.find(b=>b.id===v.id).node];return (traces[v.id]?.length)?BusMotion.position(traces[v.id],t,scene.graph.nodes,initial):(result&&!result.days[currentDay].trajectories?v.pos:initial)}
function renderAt(t){
  if(!scene)return;const frames=result?result.days[currentDay].frames:liveFrames,idx=BusMotion.lastAt(frames,t,f=>f.time),base=frames[Math.max(0,idx)]||currentFrame;if(!base)return;
  const orders=ordersForDay(),day=scene.days[currentDay],counts={};orders.forEach(o=>{const key=BusMotion.state(o,t,scene.settings.max_wait,timeMinute(scene.settings.end_time));counts[key]=(counts[key]||0)+1});
  const m=BusMotion.metrics(orders,t,timeMinute(scene.settings.start_time),day.buses,result?.days[currentDay].dispatch_attempts);
  if(!result){m.average_runtime_ms=base.metrics.average_runtime_ms;m.dispatch_calls=base.metrics.dispatch_calls}
  const buses=base.buses.map(v=>({...v,pos:busPosition(v,t),onboard:orders.filter(o=>o.vehicle===v.id&&o.pickup_at!=null&&o.pickup_at<=t&&(o.dropoff_at==null||o.dropoff_at>t)).reduce((n,o)=>n+o.passengers,0),reserved:orders.filter(o=>o.vehicle===v.id&&o.assigned_at!=null&&o.assigned_at<=t&&(o.dropoff_at==null||o.dropoff_at>t)).reduce((n,o)=>n+o.passengers,0)}));
  showFrame({...base,time:t,counts,metrics:m,buses});paintBusPositions(t);renderOrders();$('timeline').value=t;
}
function renderBusPicker(){
  const fleet=scene?.days[currentDay]?.buses||[];
  $('bus-select').disabled=!fleet.length;
  $('bus-select').innerHTML=`<option value="">${fleet.length?'请选择车辆，也可点击下方车号':'请先生成或导入场景'}</option>`+fleet.map(v=>`<option value="${v.id}">公交 ${v.id} · ${v.capacity} 座</option>`).join('');
  $('bus-picker-buttons').innerHTML=fleet.map(v=>`<button type="button" data-pick-bus="${v.id}" aria-label="查看公交 ${v.id} 的路径" aria-pressed="false">公交 ${String(v.id).padStart(2,'0')}</button>`).join('');
  $('bus-picker-buttons').querySelectorAll('[data-pick-bus]').forEach(button=>button.onclick=()=>selectBus(+button.dataset.pickBus));
  $('bus-picker-help').textContent=fleet.length?`当前场景共 ${fleet.length} 辆车，直接点击上方车号即可选中。运行或回放时可查看该车的道路轨迹。`:'先点击左侧“生成场景”，车队生成后，这里会显示可选车号。';
  updateBusPickerSelection();
}
function updateBusPickerSelection(){
  $('bus-select').value=selectedBusId??'';
  $('bus-picker-buttons').querySelectorAll('[data-pick-bus]').forEach(button=>button.setAttribute('aria-pressed',String(+button.dataset.pickBus===selectedBusId)));
  $('bus-list').querySelectorAll('[data-bus]').forEach(card=>card.classList.toggle('selected',+card.dataset.bus===selectedBusId));
  const detail=result&&!result.days[currentDay].trajectories?'当前是旧版结果，未记录道路轨迹，请点击“开始仿真”重新运行。':traces[selectedBusId]?.length?'青绿色轨迹显示该车已走过的道路。':result?'该车本轮没有行驶记录，地图显示其停靠位置。':running?'该车尚未开始行驶，行驶后会显示道路轨迹。':'当前是场景预览，开始仿真后可查看道路轨迹。';
  const message=selectedBusId==null?'':`已选中公交 ${selectedBusId}。${detail}`;
  if($('bus-path-status').textContent!==message)$('bus-path-status').textContent=message;
}
function selectBus(id){selectedOrder=null;$('route-order').value='';$('order-route-status').textContent='请选择订单，或点击下方订单明细。';selectedBusId=id;updateBusPickerSelection();routeLayer.clearLayers();if(id){const v=currentFrame?.buses.find(v=>v.id===id);if(v)map.panTo(ll(busPosition(v,displayTime)));}drawDrivePath()}
function drawDrivePath(){
  driveLayer.clearLayers();const v=currentFrame?.buses.find(v=>v.id===selectedBusId);if(!v)return;
  const pos=busPosition(v,displayTime),rows=traces[v.id]||[],past=BusMotion.trail(rows,displayTime,scene.graph.nodes,pos);
  if(past.length>1)L.polyline(past.map(ll),{color:'#258a80',weight:5,opacity:.8,interactive:false}).addTo(driveLayer);
  // 优先使用回放中已记录的下一段轨迹，避免分钟快照的旧任务路径从车后方画起。
  const index=BusMotion.lastAt(rows,displayTime,r=>r[1]),points=[pos];
  if(index>=0&&rows[index][2]>displayTime)points.push(scene.graph.nodes[rows[index][4]]);
  for(let i=Math.max(0,index+1);i<rows.length&&points.length<500;i++){
    if(i>0&&rows[i][1]-rows[i-1][2]>1e-7)break;
    points.push(scene.graph.nodes[rows[i][4]]);
    if(scene.days[currentDay].stations.some(s=>s.node===rows[i][4]))break;
  }
  // 实时仅知道当前边时，使用本次事件发布的下一任务站道路路径。
  if(!result&&v.next_path?.length>1&&index>=0&&rows[index][2]>displayTime){const end=scene.graph.nodes[rows[index][4]],next=v.next_path,at=next.findIndex(p=>Math.abs(p[0]-end[0])<1e-9&&Math.abs(p[1]-end[1])<1e-9);if(at>=0)points.splice(1,points.length-1,...next.slice(at));}
  if(points.length>1)L.polyline(points.map(ll),{color:'#d18a3d',weight:4,opacity:.85,interactive:false}).addTo(driveLayer);
}
function paintBusPositions(t){
  if(!currentFrame)return;
  for(const v of currentFrame.buses)busMarkers.get(v.id)?.setLatLng(ll(busPosition(v,t)));
}
function updateAnimationLabel(){
  const speed=+$('replay-speed').value;
  $('animation-status').textContent=`车辆平滑动画：${speed} 倍速${running&&liveTarget!=null?' · 已计算至 '+time(liveTarget):''}`;
}
function animate(wall){
  requestAnimationFrame(animate);
  const delta=lastAnimationWall==null?0:Math.max(0,(wall-lastAnimationWall)/1000);lastAnimationWall=wall;
  if(!scene||!animationMode||!playTimer||displayTime==null)return;
  const limit=animationMode==='live'?liveTarget:timeMinute(scene.settings.end_time);
  if(!(animationMode==='live'&&paused))displayTime=BusMotion.advancePlayback(displayTime,limit,delta,+$('replay-speed').value,traces);
  // 车辆位置每个动画帧更新；表格和统计低频更新，避免重建 DOM 卡住移动。
  paintBusPositions(displayTime);
  $('time-label').textContent=time(displayTime);$('timeline').value=displayTime;
  if(wall-lastDetailWall>750){renderAt(displayTime);lastDetailWall=wall}
  if($('follow-bus').checked&&selectedBusId&&wall-lastFollowWall>1000){const marker=busMarkers.get(selectedBusId);if(marker)map.panTo(marker.getLatLng(),{animate:true,duration:.4});lastFollowWall=wall}
  if(animationMode==='replay'&&displayTime>=timeMinute(scene.settings.end_time)){stopPlayback();renderAt(displayTime);$('phase').textContent='播放结束'}
}
requestAnimationFrame(animate);

function rememberRun(){
  // 从结果链接打开的独立实验不覆盖用户上次保存的场景。
  if(new URLSearchParams(location.search).has('scene'))history.replaceState(null,'','?scene='+sceneId+'&run='+runId);
  else localStorage.setItem('tianjin-sim-run',runId);
}

function resetHourlyChart(){
  $('hourly-chart').innerHTML='<div class="empty">仿真结束后显示逐车、逐小时柱状图</div>';
  $('hourly-chart-legend').innerHTML='';$('hourly-chart-detail').textContent='每辆车单独统计，空车时段计为 0 人。';
}

// The selection belongs to the next run; existing results keep their own source.
function algorithmLabel(source){return source?.method==='cp_sat'?'CP-SAT · 旧客保护可行性搜索':source?.method==='heuristic'?'三算子启发式 · 统一软约束':source?.engine==='cruise_solver'?'统一软约束模型':'原派车模型';}
function showRunAlgorithm(source){
  $('run-algorithm').textContent=source?`当前运行 / 结果：${source.display_name||source.project||source.directory} · ${algorithmLabel(source)} · 本轮项目已固定`:'';
}
function selectAlgorithm(project){
  selectedAlgorithm=algorithmProjects.find(a=>a.project===project)||null;
  algorithmReady=!!selectedAlgorithm?.available;
  $('algorithm-project').value=project;
  const a=selectedAlgorithm;
  $('algorithm-source').textContent=algorithmReady?`下一轮使用：${a.display_name||a.project} · ${algorithmLabel(a)} · ${a.directory} · ${a.branch||'未知分支'} · ${(a.commit||'').slice(0,7)}（记录实际文件摘要）`:'算法来源不可用：'+(a?.error||'请选择项目');
  renderAlgorithmParameters();
  $('start').disabled=running||!scene||dirty||!algorithmReady;
  try{localStorage.setItem('tianjin-sim-algorithm',project)}catch(e){}
}
$('algorithm-project').onchange=()=>{
  if(running)return;
  selectAlgorithm($('algorithm-project').value);
  notice(algorithmReady?`已切换为 ${selectedAlgorithm.display_name||selectedAlgorithm.project}。当前场景保持不变，点击“开始仿真”运行对比。`:'所选项目不可用，请检查算法目录。',!algorithmReady);
};
(async()=>{try{
  const catalog=await api('/api/algorithms');algorithmProjects=catalog.projects;
  $('algorithm-project').innerHTML=algorithmProjects.map(a=>`<option value="${esc(a.project)}" ${a.available?'':'disabled'}>${esc(a.display_name||a.project)} · ${a.available?(algorithmLabel(a)):'不可用'}</option>`).join('');
  let saved;try{saved=localStorage.getItem('tianjin-sim-algorithm')}catch(e){}
  selectAlgorithm(algorithmProjects.some(a=>a.project===saved)?saved:catalog.selected_project);
  $('algorithm-project').disabled=running;
}catch(e){$('algorithm-source').textContent='算法来源错误：'+e.message;algorithmReady=false;$('start').disabled=true;}})();

function profileForCurrent(){
  if(!selectedAlgorithm?.parameters)return null;
  const name=selectedAlgorithm.project, defaults=selectedAlgorithm.parameters.defaults;
  const saved=parameterProfiles[name]||{};
  parameterProfiles[name]={custom:!!saved.custom,values:Object.fromEntries(Object.keys(defaults).map(k=>[k,saved.values?.[k]??defaults[k]]))};
  return parameterProfiles[name];
}
function persistParameters(){try{localStorage.setItem('tianjin-sim-parameters',JSON.stringify(parameterProfiles))}catch(e){}}
function syncParameterDisabled(busy=running){
  const custom=$('custom-algorithm').checked;
  $('custom-algorithm').disabled=busy||!algorithmReady;
  $('reset-algorithm-parameters').disabled=busy||!algorithmReady;
  document.querySelectorAll('[data-algorithm-param]').forEach(el=>el.disabled=busy||!custom);
  const detour=$('algorithm-enable_detour_check');
  if(detour)$('algorithm-detour_limit').disabled=busy||!custom||!detour.checked;
}
function renderAlgorithmParameters(){
  const p=profileForCurrent();if(!p)return;
  $('parameter-project').textContent=selectedAlgorithm.display_name||selectedAlgorithm.project;
  $('custom-algorithm').checked=p.custom;
  const values=p.custom?p.values:selectedAlgorithm.parameters.defaults;
  $('algorithm-parameter-fields').innerHTML=Object.entries(selectedAlgorithm.parameters.fields).map(([key,f])=>{
    const id='algorithm-'+key;
    if(f.type==='boolean')return `<label class="check parameter-check"><input type="checkbox" id="${id}" data-algorithm-param="${key}" ${values[key]?'checked':''}>${esc(f.title)}</label>`;
    if(f.enum)return `<label>${esc(f.title)}<select id="${id}" data-algorithm-param="${key}">${f.enum.map(v=>`<option value="${esc(v)}" ${values[key]===v?'selected':''}>${esc(v==='quadratic'?'二次罚分':v==='linear'?'旧线性罚分':v)}</option>`).join('')}</select></label>`;
    return `<label>${esc(f.title)}<input id="${id}" data-algorithm-param="${key}" type="number" required ${f.minimum==null?'':`min="${f.minimum}"`} ${f.maximum==null?'':`max="${f.maximum}"`} step="${f.type==='integer'?'1':'any'}" value="${esc(values[key])}"></label>`;
  }).join('');
  $('algorithm-parameters').textContent=selectedAlgorithm.engine==='cruise_solver'?'默认使用二次绕行罚分：小幅绕行轻罚，较大绕行逐渐加重。切换旧线性罚分并将绕行权重设为2，可复用同一场景对照。接单保留候车20分钟、乘车2.5倍直达的体验保护，实际容量仍是硬限制。候选车共用总预算，数据准备耗时另计。':'方向和负载权重影响选车；候客上限及启用时的旧客绕行检查用于可行性筛选。与快线候客参数独立。';
  document.querySelectorAll('[data-algorithm-param]').forEach(el=>el.oninput=()=>{
    const profile=profileForCurrent();profile.values[el.dataset.algorithmParam]=el.type==='checkbox'?el.checked:(el.tagName==='SELECT'?el.value:(el.value===''?'':Number(el.value)));
    persistParameters();syncParameterDisabled();updateCapacityNote();
    $('parameter-status').textContent='自定义参数已记住，下一轮生效；当前场景及已有结果保持不变。';
  });
  $('custom-algorithm').onchange=()=>{profileForCurrent().custom=$('custom-algorithm').checked;persistParameters();renderAlgorithmParameters();};
  $('reset-algorithm-parameters').onclick=()=>{parameterProfiles[selectedAlgorithm.project]={custom:false,values:{...selectedAlgorithm.parameters.defaults}};persistParameters();renderAlgorithmParameters();};
  $('parameter-status').textContent=p.custom?'正在使用自定义参数。修改后可直接开始下一轮。':'正在使用默认参数。开启上方开关后可调整，仅影响当前算法。';
  syncParameterDisabled();updateCapacityNote();
}
function readAlgorithmParameters(){
  const p=profileForCurrent();if(!p)throw Error('算法参数尚未加载');
  if(!p.custom)return {...selectedAlgorithm.parameters.defaults};
  for(const input of document.querySelectorAll('[data-algorithm-param]')){
    if(!input.disabled&&!input.reportValidity())throw Error('请检查算法参数的范围与必填项');
  }
  return {...p.values};
}
function updateCapacityNote(){
  const target=$('capacity-threshold-note');if(!target)return;
  if(selectedAlgorithm?.engine!=='cruise_solver'){target.textContent='实际核载上限在上方“公交车队”统一设置。';return;}
  const profile=profileForCurrent();if(!profile)return;
  const threshold=(profile.custom?profile.values:selectedAlgorithm.parameters.defaults).occupancy_threshold;
  target.textContent=`运营软阈值为 ${threshold} 人，超过时计罚；实际容量以上方车队设置为准，超过实际容量会拒绝。`;
}
function showRunParameters(snapshot){
  $('run-parameter-details').hidden=!snapshot?.values;
  if(!snapshot?.values){$('run-parameter-values').textContent='';return;}
  const fields={...(algorithmProjects.find(p=>p.engine===snapshot.engine)?.parameters?.fields||{})};
  $('run-parameter-values').innerHTML=Object.entries(snapshot.values).map(([k,v])=>`<div><span>${esc(fields[k]?.title||k)}</span><b>${esc(typeof v==='boolean'?(v?'开启':'关闭'):v)}</b></div>`).join('');
}

function renderWaitingChart(){
  if(!result)return;
  $('order-wait-chart').innerHTML=BusWaitChart.render(result.days[currentDay].orders,timeMinute(scene.settings.end_time));
}
