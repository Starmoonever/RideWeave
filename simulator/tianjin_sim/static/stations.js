'use strict';
function renderStationSource(){
  if(!settings)return;
  const source=settings.station_source;
  $('random_stations').disabled=Boolean(source)||running;
  $('pin').disabled=Boolean(source)||running;
  $('custom-stations').hidden=!source;
  $('station-source-status').textContent=source
    ?`bus_station · 已选 ${fixed.length} 站 · ${source.coordinate_system} → WGS84 · 读取时间 ${source.loaded_at.replace('T',' ')}`
    :'当前为自定义站点。加载后，订单只在数据库真实站点之间生成。';
}
$('load-db-stations').onclick=async()=>{
  try{
    const current=inputSettings();setBusy(true);mode=null;
    notice('正在读取 bus_station 的正常站点，并转换到仿真地图坐标…');
    const fence=$('db-fence').value.trim();
    const snapshot=await api('/api/stations/database','POST',{
      coordinate_system:$('db-coordinate').value,fence_id:fence?Number(fence):null,
      polygon:$('db-scope').value==='region'?polygon:null
    });
    writeSettings({...current,polygon:snapshot.polygon,fixed_stations:snapshot.stations,
      station_source:snapshot.source,random_stations:0,fixed_routes:[],vehicle_schedules:[],express_share:0});
    $('finish').hidden=true;markDirty();
    map.fitBounds(L.latLngBounds(polygon.map(ll)));
    notice(`已加载 ${fixed.length} 个真实站点。原场景结果仍保留；请点击“生成场景”。原线路与排班已清空，请按新站点编号重新设置快线。${snapshot.excluded.length?'另有 '+snapshot.excluded.length+' 个无效坐标站点未导入。':''}`);
  }catch(e){notice(e.message,true)}finally{setBusy(false)}
};
$('custom-stations').onclick=()=>{
  const current=inputSettings();
  writeSettings({...current,station_source:null,fixed_stations:[],random_stations:16,
    fixed_routes:[],vehicle_schedules:[],express_share:0});
  mode=null;markDirty();notice('已切换为自定义站点，请添加站点或生成随机站点。');
};
renderStationSource();
