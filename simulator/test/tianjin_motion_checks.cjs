'use strict';
const assert=require('node:assert/strict');
const M=require('../tianjin_sim/static/motion.js');
const nodes={1:[0,0],2:[1,0],3:[1,1]},rows=[[1,0,1,1,2],[1,1,2,2,3],[1,5,6,3,2]];
assert.deepEqual(M.position(rows,.5,nodes,nodes[1]),[.5,0]);
assert.deepEqual(M.position(rows,1.5,nodes,nodes[1]),[1,.5]); // Turn at the road corner, not diagonal.
assert.deepEqual(M.position(rows,4,nodes,nodes[1]),[1,1]); // Stop holds position.
assert.deepEqual(M.position(rows,-1,nodes,nodes[1]),[0,0]);
assert.deepEqual(M.trail(rows,1.5,nodes,nodes[1]),[[0,0],[1,0],[1,.5]]);
const orders=[{request:0,ready_at:16,assigned_at:10,pickup_at:20,dropoff_at:34,direct:10,passengers:3},
  {request:0,ready_at:1,assigned_at:1,pickup_at:3,dropoff_at:11,direct:10,passengers:1},
  {request:0,assigned_at:2,pickup_at:null,dropoff_at:null,direct:10,passengers:8},
  {request:0,assigned_at:null,pickup_at:null,dropoff_at:null,direct:10,passengers:6}];
const m=M.metrics(orders,40,0,[{id:1},{id:2}],[{time:2,elapsed_ms:10},{time:12,elapsed_ms:30}]);
assert.equal(m.average_delay,3);assert.equal(m.average_order_wait,6);assert.equal('average_wait' in m,false);assert.equal(m.acceptance_rate,.75);
assert.equal(m.waited_orders,2);
assert.equal(M.metrics(orders,5,0,[],[]).average_order_wait,2);
assert.equal(M.stationWait({request:0,walk:5,pickup_at:8}),3);
assert.equal(M.stationWait({request:0,walk:5,ready_at:6,pickup_at:8}),2);
assert.equal(M.stationWait({ready_at:10,pickup_at:9}),0);
assert.equal(M.stationWait({ready_at:10,pickup_at:10}),0);
assert.equal(M.stationWait({ready_at:10,pickup_at:null}),null);
assert.equal(M.stationWait({assigned_at:3,pickup_at:8}),null);
const waitRows=[{ready_at:10,pickup_at:15,assigned_at:12,passengers:2},
  {ready_at:10,pickup_at:9,assigned_at:8,passengers:3},
  {ready_at:10,pickup_at:10,assigned_at:0,passengers:1},
  {ready_at:1,pickup_at:null,assigned_at:0,passengers:20}];
assert.equal(M.metrics(waitRows,20,0,[],[]).average_order_wait,14/3);
waitRows[0].assigned_at=1;
assert.equal(M.metrics(waitRows,20,0,[],[]).average_order_wait,25/3);
assert.equal(m.average_onboard,50/80);assert.equal(m.average_runtime_ms,20);
assert.equal(M.metrics(orders,5,0,[{id:1}],[]).average_delay,null);
assert.equal(M.state(orders[0],15,10,40),'assigned');
assert.equal(M.state({...orders[3],state:'failed',failed_at:11},10,10,40),'pending');
assert.equal(M.state({...orders[3],state:'failed',failed_at:11},11,10,40),'failed');
// Each vehicle uses its own operating time, including an entirely empty vehicle.
const perBusOrders=[{vehicle:1,pickup_at:480,dropoff_at:510,passengers:4}];
const perBusFleet=[{id:1,capacity:8},{id:2,capacity:4}];
const perBus=M.occupancyByBus(perBusOrders,540,480,perBusFleet);
assert.deepEqual(perBus.map(v=>v.average_onboard),[2,0]);
assert.deepEqual(perBus.map(v=>v.vehicle_minutes),[60,60]);
assert.deepEqual(perBus.map(v=>v.seat_utilization),[.25,0]);
assert.deepEqual(M.occupancyByBus(perBusOrders,495,480,perBusFleet).map(v=>v.average_onboard),[4,0]);
assert.deepEqual(M.occupancyByBus(perBusOrders,480,480,perBusFleet).map(v=>v.average_onboard),[null,null]);
assert.equal(M.occupancyByBus([{vehicle:2,pickup_at:535,dropoff_at:null,passengers:3}],550,530,perBusFleet)[1].average_onboard,2.25);
// A completed/fast calculation may buffer the whole day without jumping the picture.
assert.ok(M.advancePlayback(480,1140,1/60,15,{})<480.005);
assert.equal(M.advancePlayback(480,480,1/60,15,{}),480);
assert.equal(M.advancePlayback(480,1140,1/60,0,{}),480);
// Returning from a background tab must not jump several minutes on the first frame.
assert.ok(M.advancePlayback(480,1140,30,60,{})<=480.05);
// No corner cutting: a frame stops at a road vertex even if its requested step passes it.
const bendRows=[[1,480,480.005,1,2],[1,480.005,480.01,2,3]];
const corner=M.advancePlayback(480,481,.016,60,{1:bendRows});
assert.equal(corner,480.005);
assert.deepEqual(M.position(bendRows,corner,nodes,nodes[1]),[1,0]);
assert.equal(M.advancePlayback(corner,481,.016,60,{1:bendRows}),480.01);
// The bus stays at its stop until departure, including when a frame spans departure.
assert.equal(M.advancePlayback(4.999,10,.05,60,{1:rows}),5);
assert.deepEqual(M.position(rows,5,nodes,nodes[1]),[1,1]);

assert.equal(M.assignmentWait({assigned_at:3,pickup_at:8}),5);
assert.equal(M.assignmentWait({assigned_at:10,pickup_at:9}),0);
assert.equal(M.assignmentWait({pickup_at:8}),null);
assert.equal(m.average_order_wait,6);
const segmentMileage=M.mileageByBus([{id:1},{id:2}],{1:[[1,0,10,1,2]],2:[]},nodes,0,5);
assert.equal(segmentMileage[0].distance_km,55.66);
assert.equal(segmentMileage[1].distance_km,0);
assert.equal(M.clippedSegments([[1,0,10,1,2]],2,5,nodes)[0].points[0][0],.2);
