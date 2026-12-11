(function () {
  'use strict';
  window.__bngHttpBase = '/preview/fixtures';
  var revision=0,t=0.45,level='preview_curves',scenario='roads',motion='moving',camera='follow',cameraAngle=0,offset=0;
  var view=new UniversalMinimap.View(document.getElementById('map'),{onRefresh:load});
  var online=false;
  view.drift=new UniversalMinimapDrift.Editor(view,{publish:function(_model,markers){
    document.getElementById('drift-preview-status').textContent=markers.length ?
      markers.length+' road markers in the saved route' : 'No saved road markers';
  }});
  var renderSamples=[],lastStats=0,originalRender=view.render;
  view.render=function(){
    var start=performance.now();originalRender.call(view);
    renderSamples.push(performance.now()-start);if(renderSamples.length>120)renderSamples.shift();
    if(start-lastStats>500){
      var sorted=renderSamples.slice().sort(function(a,b){return a-b;});
      document.getElementById('render-stats').textContent='Preview render: '+sorted[Math.floor(sorted.length/2)].toFixed(2)+' ms median / '+sorted[Math.floor(sorted.length*0.95)].toFixed(2)+' ms p95 (CPU submission, not game FPS).';
      lastStats=start;
    }
  };
  function coast(u){return {x:-600+u*1200,y:120*Math.sin(u*Math.PI*3),z:24,w:11+4*Math.sin(u*Math.PI)};}
  function ribbon(fn,count,kind){
    var result=[];
    function sample(u){var p=fn(u),before=fn(u-0.00001),after=fn(u+0.00001),dx=after.x-before.x,dy=after.y-before.y,length=Math.hypot(dx,dy);p.lx=p.x-dy/length*p.w/2;p.ly=p.y+dx/length*p.w/2;p.rx=p.x+dy/length*p.w/2;p.ry=p.y-dx/length*p.w/2;return p;}
    for(var i=0;i<count;i++){var a=sample(i/count),b=sample((i+1)/count);result.push([a.x,a.y,b.x,b.y,a.w,1,a.z,b.z,b.w,kind||1,a.lx,a.ly,a.rx,a.ry,b.lx,b.ly,b.rx,b.ry]);}
    return result;
  }
  function roads(large){
    if(large){var out=[];for(var x=-56;x<56;x++)for(var y=-56;y<56;y++){if(out.length>=25000)return out;out.push([x*35,y*35,(x+1)*35,y*35,7,1,0,0,7,0]);if(out.length<25000)out.push([x*35,y*35,x*35,(y+1)*35,7,1,0,0,7,0]);}return out;}
    return ribbon(coast,240,1)
      .concat(ribbon(function(u){return{x:-180+75*Math.cos(u*Math.PI*2),y:-210+75*Math.sin(u*Math.PI*2),z:24,w:9};},120,1))
      .concat(ribbon(function(u){return{x:120,y:-550+u*1100,z:40,w:16};},100,2))
      .concat(ribbon(function(u){return{x:270+120*Math.sin(u*Math.PI),y:-320+240*u,z:24,w:8};},120,1));
  }
  function details(){
    if(scenario==='imagery')return{tiles:[{file:'/levels/universal_minimap_preview/tile.png',xMin:-700,yMin:-700,xMax:700,yMax:700}],pois:[{x:-180,y:-210,label:'Roundabout',kind:'spawn'},{x:120,y:260,label:'Bridge approach',kind:'spawn'}]};
    var terrain={xMin:-1000,yMin:-1000,xMax:1000,yMax:1000,cols:65,rows:65,heights:[],waterLevel:0};
    for(var y=0;y<65;y++)for(var x=0;x<65;x++){var wx=-1000+x*2000/64,wy=-1000+y*2000/64;terrain.heights.push(65+75*Math.sin(wx/330)*Math.cos(wy/380)-Math.max(0,wy-260)*0.45);}
    return{terrain:terrain,pois:[{x:-180,y:-210,label:'Hillside junction',kind:'spawn'},{x:120,y:300,label:'Coast bridge',kind:'spawn'},{x:390,y:-180,label:'Hairpin lookout',kind:'spawn'}]};
  }
  function load(){
    revision++;t=0.45;offset=0;
    var graph=scenario==='empty'||scenario==='waiting'?[]:roads(scenario==='large'),activeLevel=scenario==='waiting'?'':level;
    var parts=Math.max(1,Math.ceil(graph.length/2000));
    for(var part=1;part<=parts;part++)view.model.acceptMap({level:activeLevel,revision:revision,label:scenario==='empty'?'Terrain sandbox':scenario==='large'?'25,000-edge stress map':'Curved coast · demo',source:graph.length?'hybrid':'none',part:part,parts:parts,roads:graph.slice((part-1)*2000,part*2000)});
    if(scenario!=='waiting'&&scenario!=='large')view.model.acceptDetails({level:activeLevel,revision:revision,details:details()});
    document.getElementById('scenario-status').textContent=graph.length?graph.length.toLocaleString()+' sample segments. Includes curved ribbons, changing road widths and a raised bridge.':'Roadless terrain retains shaded relief, contours, locations, coordinates and trail.';
    if(scenario==='waiting')document.getElementById('scenario-status').textContent='No stale roads, scenery or player marker should remain.';
    frame();
  }
  function frame(){
    if(motion==='moving')t+=0.0007/3;if(t>0.85)t=0.15;
    var p=coast(t),next=coast(t+0.0001),dx=next.x-p.x,dy=next.y-p.y,length=Math.hypot(dx,dy);
    var player=scenario==='waiting'?null:{id:1,x:p.x+offset,y:p.y+offset,z:p.z,dx:dx/length,dy:dy/length,speed:motion==='moving'?12:0,mode:'vehicle'};
    if(player){
      cameraAngle+=0.012;
      player.cameraDx=camera==='east'?1:camera==='orbit'?Math.sin(cameraAngle):player.dx;
      player.cameraDy=camera==='east'?0:camera==='orbit'?Math.cos(cameraAngle):player.dy;
    }
    var route=[];if(scenario==='roads')for(var u=t;u<0.85;u+=0.01){var rp=coast(u);route.push([rp.x,rp.y]);}
    view.model.acceptFrame({level:scenario==='waiting'?'':level,revision:revision,player:player,vehicles:[{id:2,x:120,y:120,dx:0,dy:1},{id:3,x:-160,y:-135,dx:1,dy:0}],route:route,routeDistance:route.length?480:null,driftAvailable:!online},Date.now());
  }
  document.getElementById('scenario').addEventListener('change',function(event){scenario=event.target.value;level='preview_'+scenario;load();});
  document.getElementById('motion').addEventListener('change',function(event){motion=event.target.value;if(motion==='teleport')offset+=3000;frame();});
  document.getElementById('switch').addEventListener('click',function(){scenario=scenario==='empty'?'roads':'empty';level='preview_'+scenario;document.getElementById('scenario').value=scenario;load();});
  document.getElementById('camera').addEventListener('change',function(event){camera=event.target.value;frame();});
  document.getElementById('online').addEventListener('change',function(event){online=event.target.checked;frame();});
  setInterval(frame,1000/30);load();
}());
