'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {Model,RoadLayer,paintRoad,roadPolygon}=require('../mod/ui/modules/apps/UniversalMinimap/core.js');

function canvasFactory(){
  const canvases=[];
  function create(){
    const calls=[];
    const context={calls};
    for(const method of ['setTransform','beginPath','moveTo','lineTo','closePath','stroke','fill'])context[method]=(...args)=>calls.push([method,...args]);
    const canvas={width:0,height:0,getContext:()=>context,calls};canvases.push(canvas);return canvas;
  }
  return {create,canvases};
}
function makeModel(count=100){
  const model=new Model();const roads=Array.from({length:count},(_,i)=>[i%20*3-30,Math.floor(i/20)*3-30,i%20*3-27,Math.floor(i/20)*3-30,8,1,0,0,8,1]);
  model.acceptMap({level:'test',revision:1,part:1,parts:1,roads});return model;
}
const position={x:0,y:0,dx:0,dy:1,id:1};
function complete(layer,model,p=position){for(let i=0;i<1000;i++){const entry=layer.update(model,p,0.5,340,260,1,16,1000);if(entry&&!layer.job)return entry;}throw new Error('road cache never completed');}

test('road cache builds progressively and publishes only complete layers',()=>{
  const factory=canvasFactory(),layer=new RoadLayer(factory.create),model=makeModel();
  assert.equal(layer.update(model,position,0.5,340,260,1,16,1000),null);
  assert.ok(layer.segmentsPainted<=16);assert.ok(layer.job);
  const entry=complete(layer,model);assert.equal(entry.ready,true);
  assert.equal(layer.segmentsPainted,model.roads.length*2,'every original segment receives outline and fill');
});

test('camera turns and nearby movement reuse exact road geometry without another query or paint',()=>{
  const factory=canvasFactory(),layer=new RoadLayer(factory.create),model=makeModel();
  let queries=0;const query=model.index.query.bind(model.index);model.index.query=(...args)=>{queries++;return query(...args);};
  const entry=complete(layer,model),painted=layer.segmentsPainted;
  for(let i=0;i<120;i++)assert.equal(layer.update(model,{...position,x:i/20,cameraDx:Math.sin(i/10),cameraDy:Math.cos(i/10)},0.5,340,260,1),entry);
  assert.equal(queries,1);assert.equal(layer.builds,1);assert.equal(layer.segmentsPainted,painted);
});

test('replacement source removes the previous map immediately and releases both cache canvases',()=>{
  const factory=canvasFactory(),layer=new RoadLayer(factory.create),model=makeModel();
  const old=complete(layer,model);model.acceptMap({level:'second',revision:2,roads:makeModel(200).roads});
  assert.equal(layer.update(model,position,0.5,340,260,1,1,1000),null);
  assert.equal(old.image.width,0);assert.equal(old.image.height,0);
  const pending=layer.job.image;layer.destroy();assert.equal(pending.width,0);assert.equal(layer.entry,null);
});

test('cached roads retain native asymmetric boundary coordinates and transparent separation',()=>{
  const edge=[0,0,10,0,8,1,2,2,12,1,-2,5,1,-4,12,8,11,-6];
  const factory=canvasFactory(),canvas=factory.create(),context=canvas.getContext('2d');
  const identity=(x,y)=>({x,y});paintRoad(context,edge,roadPolygon(edge),identity,1,false);
  assert.deepEqual(context.calls.filter(c=>c[0]==='moveTo'||c[0]==='lineTo').map(c=>c.slice(1)),[[-2,5],[12,8],[11,-6],[1,-4]]);
  assert.ok(!context.calls.some(c=>c[0]==='clearRect'||c[0]==='fillRect'),'cache must not conceal terrain behind the road');
});

test('roadless maps allocate no road texture',()=>{
  const factory=canvasFactory(),layer=new RoadLayer(factory.create),model=makeModel(0);
  assert.equal(layer.update(model,position,1,340,260,1),null);assert.equal(factory.canvases.length,0);
});

function frame(time,x,extra={}){return {level:'test',revision:1,player:{x,y:0,z:0,dx:0,dy:1,cameraDx:0,cameraDy:1,id:1,mode:'vehicle',speed:30},...extra};}
test('30Hz pose interpolation is bounded to one packet and never extrapolates',()=>{
  const model=makeModel(0);model.acceptFrame(frame(1000,0),1000);model.acceptFrame(frame(1033,10),1033);
  assert.equal(model.renderPlayer(1033).x,0);assert.ok(Math.abs(model.renderPlayer(1049.5).x-5)<1e-8);
  assert.equal(model.renderPlayer(5000).x,10);assert.equal(model.player.x,10,'authoritative pose stays current');
});

test('teleports, vehicle changes and missing players do not animate through stale positions',()=>{
  const model=makeModel(0);model.acceptFrame(frame(1000,0),1000);model.acceptFrame(frame(1033,10000),1033);
  assert.equal(model.renderPlayer(1033).x,10000);
  model.acceptFrame(frame(1066,20000,{player:{...position,x:20000,y:0,id:2}}),1066);
  assert.equal(model.renderPlayer(1066).x,20000);model.acceptFrame(frame(1100,0,{player:null,route:[],vehicles:[]}),1100);
  assert.equal(model.renderPlayer(1100),null);
});

test('camera interpolation crosses the north seam by the shortest angle',()=>{
  const model=makeModel(0),radians=angle=>angle*Math.PI/180;
  const pose=angle=>({...frame(0,0).player,cameraDx:Math.sin(radians(angle)),cameraDy:Math.cos(radians(angle))});
  model.acceptFrame(frame(1000,0,{player:pose(179)}),1000);model.acceptFrame(frame(1033,0,{player:pose(-179)}),1033);
  const halfway=model.renderPlayer(1049.5);assert.ok(Math.abs(halfway.cameraDx)<1e-8);assert.ok(halfway.cameraDy<-.999);
});

test('pose-only packets preserve route and traffic while explicit empty metadata clears them',()=>{
  const model=makeModel(0);model.acceptFrame(frame(1000,0,{route:[[0,0],[10,10]],routeDistance:50,vehicles:[{x:2,y:3,id:2}]}),1000);
  model.acceptFrame(frame(1033,1),1033);assert.equal(model.route.length,2);assert.equal(model.routeDistance,50);assert.equal(model.vehicles.length,1);
  model.acceptFrame(frame(1100,2,{route:{},vehicles:{}}),1100);assert.equal(model.route.length,0);assert.equal(model.routeDistance,null);assert.equal(model.vehicles.length,0);
});

test('measured terrain is the default and authored imagery remains an explicit option',()=>{
  assert.equal(new Model().settings.imagery,false);assert.equal(new Model({imagery:true}).settings.imagery,true);
});
