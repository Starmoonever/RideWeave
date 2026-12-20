/* 实际道路边轨迹与指标；不在两个站点或两张快照间插直线。 */
(function(root){
  'use strict';
  function lastAt(rows,t,key){let lo=0,hi=rows.length;while(lo<hi){const mid=(lo+hi)>>1;if(key(rows[mid])<=t)lo=mid+1;else hi=mid}return lo-1}
  function position(rows,t,nodes,initial){
    const index=lastAt(rows,t,r=>r[1]);if(index<0)return initial;
    const r=rows[index],a=nodes[r[3]],b=nodes[r[4]];
    const fraction=r[2]<=r[1]?1:Math.max(0,Math.min(1,(t-r[1])/(r[2]-r[1])));
    return [a[0]+(b[0]-a[0])*fraction,a[1]+(b[1]-a[1])*fraction];
  }
  function advancePlayback(at,limit,elapsedSeconds,speed,trajectories){
    // 计算进度仅作为已缓冲时间上限，绝不能直接覆盖画面时钟。
    // 页面卡顿或恢复前台后也只走一小步，并至少绘制一次每个道路拐点。
    if(limit==null||limit<=at||speed<=0||elapsedSeconds<=0)return at;
    let next=Math.min(limit,at+Math.min(.05,elapsedSeconds)*speed/60);
    for(const rows of Object.values(trajectories||{})){
      const index=lastAt(rows,at,r=>r[1]),current=rows[index],following=rows[index+1];
      if(current&&current[2]>at+1e-9)next=Math.min(next,current[2]);
      if(following&&following[1]>at+1e-9)next=Math.min(next,following[1]);
    }
    return next;
  }
  function trail(rows,t,nodes,initial){
    const end=lastAt(rows,t,r=>r[1]);if(end<0)return [];
    const begin=Math.max(0,lastAt(rows,t-30,r=>r[1]));const points=[nodes[rows[begin][3]]];
    for(let i=begin;i<=end;i++){const r=rows[i];if(r[2]<=t)points.push(nodes[r[4]]);else points.push(position(rows,t,nodes,initial))}
    return points;
  }
  function state(o,t,maxWait,end){
    if(o.request>t)return 'future';
    if(o.dropoff_at!=null&&o.dropoff_at<=t)return 'completed';
    if(o.pickup_at!=null&&o.pickup_at<=t)return 'onboard';
    if(o.assigned_at!=null&&o.assigned_at<=t)return 'assigned';
    if(o.state==='failed'&&t>=(o.failed_at??Math.min(o.request+maxWait,end)))return 'failed';
    return 'pending';
  }
  function occupancyByBus(orders,t,start,buses){
    const duration=Math.max(0,t-start),carried=new Map(buses.map(v=>[v.id,0]));
    for(const o of orders){
      if(o.pickup_at==null||!carried.has(o.vehicle))continue;
      const minutes=Math.max(0,Math.min(t,o.dropoff_at??t)-Math.max(start,o.pickup_at));
      carried.set(o.vehicle,carried.get(o.vehicle)+o.passengers*minutes);
    }
    return buses.map(v=>({id:v.id,capacity:v.capacity,passenger_minutes:carried.get(v.id),vehicle_minutes:duration,
      average_onboard:duration?carried.get(v.id)/duration:null,
      seat_utilization:duration&&v.capacity?carried.get(v.id)/(duration*v.capacity):null}));
  }
  function stationArrival(o){return o.ready_at??(o.request!=null&&o.walk!=null?o.request+o.walk:null)}
  function stationWait(o){const ready=stationArrival(o);return o.pickup_at!=null&&ready!=null?Math.max(0,o.pickup_at-ready):null}
  function assignmentWait(o){return o.pickup_at!=null&&o.assigned_at!=null?Math.max(0,o.pickup_at-o.assigned_at):null}
  function roadKm(a,b){const lat=(a[1]+b[1])/2*Math.PI/180;return Math.hypot((a[0]-b[0])*111.32*Math.cos(lat),(a[1]-b[1])*110.54)}
  function clippedSegments(rows,start,end,nodes){
    const out=[];
    for(const r of rows){const lo=Math.max(start,r[1]),hi=Math.min(end,r[2]);if(hi<=lo||r[2]<=r[1])continue;
      const a=nodes[r[3]],b=nodes[r[4]],f0=(lo-r[1])/(r[2]-r[1]),f1=(hi-r[1])/(r[2]-r[1]);
      const point=f=>[a[0]+(b[0]-a[0])*f,a[1]+(b[1]-a[1])*f];
      out.push({points:[point(f0),point(f1)],distance_km:roadKm(a,b)*(f1-f0)});
    }return out;
  }
  function mileageByBus(buses,trajectories,nodes,start,end){
    const hours=Math.max(0,end-start)/60;
    return buses.map(v=>{const rows=trajectories[v.id],distance=rows==null?null:clippedSegments(rows,start,end,nodes).reduce((s,r)=>s+r.distance_km,0);
      return {id:v.id,distance_km:distance,average_km_per_hour:distance!=null&&hours?distance/hours:null};});
  }
  function metrics(orders,t,start,buses,attempts){
    let accepted=0,completed=0,people=0,boarded=0,delay=0,carried=0,waitedOrders=0,orderWait=0;
    for(const o of orders){
      if(o.assigned_at!=null&&o.assigned_at<=t)accepted++;
      if(o.pickup_at!=null&&o.pickup_at<=t){
        carried+=o.passengers*Math.max(0,Math.min(t,o.dropoff_at??t)-Math.max(start,o.pickup_at));
        boarded+=o.passengers;
        const duration=assignmentWait(o);if(duration!=null){waitedOrders++;orderWait+=duration}
      }
      if(o.dropoff_at!=null&&o.dropoff_at<=t){completed++;if(o.pickup_at!=null){people+=o.passengers;delay+=o.passengers*Math.max(0,o.dropoff_at-o.pickup_at-o.direct)}}
    }
    const measured=(attempts||[]).filter(a=>a.time<=t),vehicleMinutes=buses.length*Math.max(0,t-start);
    return {total:orders.length,accepted,completed,accepted_unfinished:accepted-completed,unfinished:orders.length-completed,
      acceptance_rate:orders.length?accepted/orders.length:null,completion_rate:orders.length?completed/orders.length:null,
      average_delay:people?delay/people:null,completed_passengers:people,boarded_passengers:boarded,
      average_order_wait:waitedOrders?orderWait/waitedOrders:null,waited_orders:waitedOrders,
      average_onboard:vehicleMinutes?carried/vehicleMinutes:null,onboard_by_bus:occupancyByBus(orders,t,start,buses),dispatch_calls:measured.length,
      average_runtime_ms:measured.length?measured.reduce((s,a)=>s+a.elapsed_ms,0)/measured.length:null};
  }
  const api={lastAt,position,advancePlayback,trail,state,metrics,occupancyByBus,stationArrival,stationWait,assignmentWait,roadKm,clippedSegments,mileageByBus};
  if(typeof module!=='undefined'&&module.exports)module.exports=api;
  else root.BusMotion=api;
})(typeof window!=='undefined'?window:globalThis);
