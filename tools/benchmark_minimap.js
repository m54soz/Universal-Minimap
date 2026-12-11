'use strict';
// CPU/Canvas-command benchmark; no browser, GPU, game process or synthetic FPS claim.
const fs=require('node:fs');const path=require('node:path');const {performance}=require('node:perf_hooks');
const root=path.resolve(__dirname,'..');const baseline=process.argv[2]||path.join(root,'.test-tmp/performance/core-before.js');
function roads(){
  const result=[];
  for(let ring=0;ring<80;ring++)for(let i=0;i<240;i++){
    const r=80+ring*7,a=i/240*Math.PI*2,b=(i+1)/240*Math.PI*2,w=7,point=(radius,angle)=>[Math.cos(angle)*radius,Math.sin(angle)*radius];
    const p=point(r,a),q=point(r,b),l1=point(r+w/2,a),r1=point(r-w/2,a),l2=point(r+w/2,b),r2=point(r-w/2,b);
    result.push([...p,...q,w,1,ring%3*4,ring%3*4,w,1,...l1,...r1,...l2,...r2]);
  }return result;
}
function run(filename){
  const core=require(filename);const counts={stroke:0,fill:0,drawImage:0};
  function context(){const c={};for(const method of ['setTransform','clearRect','fillRect','beginPath','moveTo','lineTo','closePath','save','restore','translate','rotate','setLineDash','arc','transform','clip','fillText'])c[method]=()=>{};
    for(const method of ['stroke','fill','drawImage'])c[method]=()=>{counts[method]++;};c.measureText=()=>({width:10});return c;}
  global.window={devicePixelRatio:1};global.document={createElement:()=>({width:0,height:0,getContext:()=>context()})};
  const model=new core.Model({details:false,contours:false,landmarks:false,trail:false,traffic:false});
  const data=roads();model.acceptMap({level:'benchmark',revision:1,roads:data});
  model.acceptFrame({level:'benchmark',revision:1,player:{x:0,y:0,z:0,dx:0,dy:1,cameraDx:0,cameraDy:1,id:1,speed:0},route:[],vehicles:[]},Date.now());
  const element=()=>({textContent:'',hidden:false,style:{}});
  const view={model,ctx:context(),canvas:{width:0,height:0},mapElement:{clientWidth:338,clientHeight:264},root:{classList:{toggle(){}}},
    labelElement:element(),message:element(),speedNumber:element(),speedUnit:element(),status:element(),compass:element(),scaleElement:element(),
    detailCache:{tiles:[],raster:null,contours:new core.SpatialIndex([],256,false),interval:20},syncDetails(){}};
  const draw=()=>core.View.prototype.render.call(view);
  for(let i=0;i<200;i++){draw();if(!core.RoadLayer||(view.roadLayer&&!view.roadLayer.job))break;}
  for(const key of Object.keys(counts))counts[key]=0;
  const frames=120,durations=[];
  for(let i=0;i<frames;i++){
    model.player.cameraDx=Math.sin(i/40);model.player.cameraDy=Math.cos(i/40);
    const start=performance.now();draw();durations.push(performance.now()-start);
  }
  durations.sort((a,b)=>a-b);const average=durations.reduce((a,b)=>a+b,0)/frames;
  return {segments:data.length,frames,jsMeanMs:+average.toFixed(4),jsP95Ms:+durations[Math.floor(frames*.95)].toFixed(4),
    canvasPaintCallsPerFrame:(counts.stroke+counts.fill+counts.drawImage)/frames,counts,roadCacheBuilds:view.roadLayer?view.roadLayer.builds:null};
}
const result={method:'Synthetic dense-road CPU benchmark with instrumented Canvas commands; excludes browser/GPU and live game performance.',
  baseline:run(path.resolve(baseline)),optimized:run(path.join(root,'mod/ui/modules/apps/UniversalMinimap/core.js'))};
result.jsMeanReductionPercent=+(100*(1-result.optimized.jsMeanMs/result.baseline.jsMeanMs)).toFixed(2);
result.canvasCommandReductionPercent=+(100*(1-result.optimized.canvasPaintCallsPerFrame/result.baseline.canvasPaintCallsPerFrame)).toFixed(2);
const output=path.join(root,'validation-artifacts/minimap-performance.json');fs.mkdirSync(path.dirname(output),{recursive:true});fs.writeFileSync(output,JSON.stringify(result,null,2)+'\n');console.log(JSON.stringify(result,null,2));
