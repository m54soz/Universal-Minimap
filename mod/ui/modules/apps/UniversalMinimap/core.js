/* Universal Minimap. World coordinates are metres; +Y is north, +X east. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.UniversalMinimap = factory();
}(typeof window !== 'undefined' ? window : this, function () {
  'use strict';
  var TAU = Math.PI * 2;
  var finite = function (v) { return typeof v === 'number' && isFinite(v); };
  var clamp = function (v, a, b) { return Math.max(a, Math.min(b, v)); };
  function heading(player) { return player ? Math.atan2(player.dx || 0, player.dy || 1e-12) : 0; }
  function cameraHeading(player) {
    if (player && finite(player.cameraDx) && finite(player.cameraDy) && Math.hypot(player.cameraDx, player.cameraDy) > 0.001)
      return Math.atan2(player.cameraDx, player.cameraDy);
    return heading(player); // Older packets and unavailable camera APIs remain usable.
  }
  function project(x, y, player, headingUp, scale, cx, cy) {
    var a = headingUp ? cameraHeading(player) : 0, dx = x - player.x, dy = y - player.y;
    return {x: cx + (dx * Math.cos(a) - dy * Math.sin(a)) * scale,
      y: cy - (dx * Math.sin(a) + dy * Math.cos(a)) * scale};
  }
  function formatDistance(m, units) {
    if (!finite(m)) return '';
    if (units === 'imperial') return m >= 160.9344 ? (m / 1609.344).toFixed(1) + ' mi' : Math.round(m * 3.28084) + ' ft';
    return m >= 1000 ? (m / 1000).toFixed(1) + ' km' : Math.round(m) + ' m';
  }
  function validEdge(e) { return Array.isArray(e) && e.length >= 4 && e.slice(0, 4).every(finite); }
  function validPoint(p) { return p && finite(p.x) && finite(p.y); }
  function isEditing(element) {
    return Boolean(element && (element.isContentEditable || (element.closest && element.closest('input,textarea,select,[contenteditable]:not([contenteditable="false"]),[role="textbox"]'))));
  }
  function ZoomInput(callback, options) {
    options=options||{};this.callback=callback;this.nativeBindings=Boolean(options.nativeBindings);this.held=false;
    this.document=options.document||(typeof document!=='undefined'?document:null);
    this.window=options.window||(typeof window!=='undefined'?window:null);
    this.blocked=function(event){return Boolean((event&&(event.defaultPrevented||event.ctrlKey||event.altKey||event.metaKey||event.shiftKey||isEditing(event.target)))||isEditing(this.document&&this.document.activeElement));};
    this.keyDown=function(event){
      if(this.nativeBindings||this.blocked(event))return;
      if(event.code==='Digit2'||event.key==='2'){this.held=true;event.preventDefault();return;}
      if(event.key==='Escape'){this.held=false;return;}
      var direction=event.key===']'||event.code==='BracketRight'?1:event.key==='['||event.code==='BracketLeft'?-1:0;
      if(direction){this.callback(direction);event.preventDefault();}
    }.bind(this);
    this.keyUp=function(event){if(event.code==='Digit2'||event.key==='2'||event.key==='Escape')this.held=false;}.bind(this);
    this.wheel=function(event){
      if(this.nativeBindings||!this.held||this.blocked(event)||!finite(event.deltaY)||event.deltaY===0)return;
      this.callback(event.deltaY<0?1:-1);event.preventDefault();event.stopPropagation();
    }.bind(this);
    this.release=function(){this.held=false;if(typeof options.onRelease==='function')options.onRelease();}.bind(this);
    if(this.document){this.document.addEventListener('keydown',this.keyDown,true);this.document.addEventListener('keyup',this.keyUp,true);this.document.addEventListener('wheel',this.wheel,{capture:true,passive:false});this.document.addEventListener('visibilitychange',this.release);}
    if(this.window)this.window.addEventListener('blur',this.release);
  }
  ZoomInput.prototype.nativeZoom=function(direction){if(!this.blocked(null)&&finite(direction)&&direction!==0)this.callback(direction>0?1:-1);};
  ZoomInput.prototype.destroy=function(){
    this.release();if(this.document){this.document.removeEventListener('keydown',this.keyDown,true);this.document.removeEventListener('keyup',this.keyUp,true);this.document.removeEventListener('wheel',this.wheel,true);this.document.removeEventListener('visibilitychange',this.release);}
    if(this.window)this.window.removeEventListener('blur',this.release);
  };
  function roadPolygon(e) {
    // Native road boundaries retain asymmetric bends and changing width exactly.
    if (e.length >= 18 && e.slice(10, 18).every(finite)) return [[e[10], e[11]], [e[14], e[15]], [e[16], e[17]], [e[12], e[13]]];
    var dx = e[2] - e[0], dy = e[3] - e[1], length = Math.hypot(dx, dy);
    if (!length) return [];
    var nx = -dy / length, ny = dx / length, w1 = (finite(e[4]) ? Math.max(0, e[4]) : 6) / 2;
    var w2 = (finite(e[8]) ? Math.max(0, e[8]) : w1 * 2) / 2;
    return [[e[0] + nx * w1, e[1] + ny * w1], [e[2] + nx * w2, e[3] + ny * w2],
      [e[2] - nx * w2, e[3] - ny * w2], [e[0] - nx * w1, e[1] - ny * w1]];
  }
  function edgeBounds(e, widths) {
    var points = widths ? roadPolygon(e) : [], pad = widths ? 2 : 0;
    points.push([e[0], e[1]], [e[2], e[3]]);
    return [Math.min.apply(null, points.map(function (p) { return p[0]; })) - pad,
      Math.min.apply(null, points.map(function (p) { return p[1]; })) - pad,
      Math.max.apply(null, points.map(function (p) { return p[0]; })) + pad,
      Math.max.apply(null, points.map(function (p) { return p[1]; })) + pad];
  }
  function validBounds(t) { return t && [t.xMin,t.yMin,t.xMax,t.yMax].every(finite) && t.xMax > t.xMin && t.yMax > t.yMin; }
  function validTerrain(t) {
    return validBounds(t) && Number.isInteger(t.cols) && Number.isInteger(t.rows) && t.cols >= 2 && t.rows >= 2 &&
      t.cols <= 257 && t.rows <= 257 && Array.isArray(t.heights) && t.heights.length === t.cols * t.rows;
  }
  function terrainContours(t, interval) {
    if (!validTerrain(t) || !finite(interval) || interval <= 0) return [];
    var result = [], sx = (t.xMax - t.xMin) / (t.cols - 1), sy = (t.yMax - t.yMin) / (t.rows - 1);
    for (var y = 0; y < t.rows - 1; y++) for (var x = 0; x < t.cols - 1; x++) {
      var h = [t.heights[y*t.cols+x], t.heights[y*t.cols+x+1], t.heights[(y+1)*t.cols+x+1], t.heights[(y+1)*t.cols+x]];
      if (!h.every(finite)) continue; // Missing terrain is a hole, never an invented zero elevation.
      var low = Math.min.apply(null,h), high = Math.max.apply(null,h);
      var corners = [[t.xMin+x*sx,t.yMin+y*sy],[t.xMin+(x+1)*sx,t.yMin+y*sy],
        [t.xMin+(x+1)*sx,t.yMin+(y+1)*sy],[t.xMin+x*sx,t.yMin+(y+1)*sy]];
      // Limit output on corrupt/extreme inputs while retaining the requested spacing.
      if ((high-low)/interval > 256) continue;
      for (var level = Math.ceil(low/interval)*interval; level < high; level += interval) {
        var crossings = [];
        for (var edge = 0; edge < 4; edge++) {
          var next = (edge+1)%4;
          if ((h[edge]>=level) === (h[next]>=level)) continue;
          var mix = (level-h[edge])/(h[next]-h[edge]);
          crossings[edge] = [corners[edge][0]+mix*(corners[next][0]-corners[edge][0]), corners[edge][1]+mix*(corners[next][1]-corners[edge][1])];
        }
        var hits = crossings.filter(Boolean);
        function segment(a,b) { if (a && b && (a[0]!==b[0] || a[1]!==b[1])) result.push([a[0],a[1],b[0],b[1],level]); }
        if (hits.length === 2) segment(hits[0],hits[1]);
        else if (hits.length === 4) {
          // Bilinear asymptotic decider: keep saddle topology independent of iteration order.
          var q = (h[0]-level)*(h[2]-level)-(h[1]-level)*(h[3]-level);
          if (q >= 0) { segment(crossings[0],crossings[1]); segment(crossings[2],crossings[3]); }
          else { segment(crossings[3],crossings[0]); segment(crossings[1],crossings[2]); }
        }
      }
    }
    return result;
  }
  function terrainRaster(t) {
    if (!validTerrain(t)) return null;
    var values = t.heights.filter(finite); if (!values.length) return null;
    var min = Infinity, max = -Infinity; values.forEach(function (v) { min=Math.min(min,v); max=Math.max(max,v); });
    var pixels = new Uint8ClampedArray(t.cols*t.rows*4), sx=(t.xMax-t.xMin)/(t.cols-1), sy=(t.yMax-t.yMin)/(t.rows-1);
    for (var y=0;y<t.rows;y++) for(var x=0;x<t.cols;x++) {
      var height=t.heights[y*t.cols+x], index=((t.rows-1-y)*t.cols+x)*4;
      if (!finite(height)) continue;
      var l=t.heights[y*t.cols+Math.max(0,x-1)],r=t.heights[y*t.cols+Math.min(t.cols-1,x+1)];
      var b=t.heights[Math.max(0,y-1)*t.cols+x],f=t.heights[Math.min(t.rows-1,y+1)*t.cols+x];
      var dx=finite(l)&&finite(r)?(r-l)/(sx*(x===0||x===t.cols-1?1:2)):0;
      var dy=finite(b)&&finite(f)?(f-b)/(sy*(y===0||y===t.rows-1?1:2)):0;
      var light=clamp((dx*0.45+dy*0.55+0.7)/Math.sqrt(1+dx*dx+dy*dy),0,1);
      var altitude=(height-min)/Math.max(1,max-min), shade=0.65+light*0.55;
      var color=finite(t.waterLevel)&&height<t.waterLevel ? [24,65,82] : [40+altitude*33,61+altitude*22,50+altitude*25];
      pixels[index]=color[0]*shade; pixels[index+1]=color[1]*shade; pixels[index+2]=color[2]*shade; pixels[index+3]=255;
    }
    return {width:t.cols,height:t.rows,pixels:pixels,min:min,max:max};
  }
  function terrainImageBounds(t) {
    var hx=(t.xMax-t.xMin)/(t.cols-1)/2,hy=(t.yMax-t.yMin)/(t.rows-1)/2;
    return {xMin:t.xMin-hx,yMin:t.yMin-hy,xMax:t.xMax+hx,yMax:t.yMax+hy};
  }
  function SpatialIndex(edges, cellSize, includeWidth) {
    this.cellSize = cellSize || 256; this.cells = Object.create(null); this.longEdges = []; this.edges = edges;
    this.bounds = edges.map(function (e) { return edgeBounds(e, includeWidth !== false); });
    var self = this, s = this.cellSize;
    edges.forEach(function (e, id) {
      var bounds = self.bounds[id];
      var x1 = Math.floor(bounds[0] / s), x2 = Math.floor(bounds[2] / s);
      var y1 = Math.floor(bounds[1] / s), y2 = Math.floor(bounds[3] / s);
      if ((x2 - x1 + 1) * (y2 - y1 + 1) > 256) { self.longEdges.push(id); return; }
      for (var x = x1; x <= x2; x++) for (var y = y1; y <= y2; y++) {
        var key = x + ',' + y;
        (self.cells[key] || (self.cells[key] = [])).push(id);
      }
    });
  }
  SpatialIndex.prototype.query = function (x, y, radius) {
    var ids = new Set(this.longEdges), s = this.cellSize, out = [], edges = this.edges, boxes = this.bounds;
    for (var ix = Math.floor((x - radius) / s); ix <= Math.floor((x + radius) / s); ix++) {
      for (var iy = Math.floor((y - radius) / s); iy <= Math.floor((y + radius) / s); iy++) {
        var bucket = this.cells[ix + ',' + iy]; if (bucket) bucket.forEach(function (id) { ids.add(id); });
      }
    }
    ids.forEach(function (id) {
      var box=boxes[id];
      if (box[2]>=x-radius && box[0]<=x+radius && box[3]>=y-radius && box[1]<=y+radius) out.push(edges[id]);
    });
    return out;
  };
  function paintRoad(context,e,polygon,pos,scale,outline) {
    var width1=finite(e[4])?e[4]:7,width2=finite(e[8])?e[8]:width1;
    var color=e[5]<0.25?'#847561':e[5]<0.9?'#b09b76':e[9]===0?'#738b96':'#a6b8bb';
    if(Math.min(width1,width2)*scale>=1.7&&polygon.length===4){
      var q=polygon.map(function(point){return pos(point[0],point[1]);});context.beginPath();
      if(outline){context.strokeStyle='#08151be6';context.lineWidth=2;context.moveTo(q[0].x,q[0].y);context.lineTo(q[1].x,q[1].y);context.moveTo(q[2].x,q[2].y);context.lineTo(q[3].x,q[3].y);context.stroke();}
      else{context.moveTo(q[0].x,q[0].y);for(var j=1;j<4;j++)context.lineTo(q[j].x,q[j].y);context.closePath();context.fillStyle=color;context.fill();context.strokeStyle=color;context.lineWidth=0.45;context.stroke();}
    }else{var a=pos(e[0],e[1]),b=pos(e[2],e[3]);context.lineWidth=Math.max(1.1,(width1+width2)*0.5*scale)+(outline?1.8:0);context.strokeStyle=outline?'#08151be6':color;context.beginPath();context.moveTo(a.x,a.y);context.lineTo(b.x,b.y);context.stroke();}
  }
  function roadLayerContains(entry,player,radius){var b=entry&&entry.bounds;return Boolean(b&&player.x-radius>=b.xMin&&player.x+radius<=b.xMax&&player.y-radius>=b.yMin&&player.y+radius<=b.yMax);}
  function disposeRoadLayer(entry){if(entry&&entry.image){entry.image.width=0;entry.image.height=0;}}
  function RoadLayer(createCanvas){this.createCanvas=createCanvas||function(){return document.createElement('canvas');};this.source=null;this.entry=null;this.job=null;this.builds=0;this.segmentsPainted=0;}
  RoadLayer.prototype.destroy=function(){disposeRoadLayer(this.entry);disposeRoadLayer(this.job);this.entry=this.job=null;};
  RoadLayer.prototype.update=function(model,player,scale,width,height,dpr,maxWork,maxMillis){
    if(this.source!==model.roads){this.destroy();this.source=model.roads;}
    if(!model.roads.length)return null;
    var radius=Math.hypot(width,height)/(2*scale)+4/scale;
    var same=function(entry){return entry&&entry.scale===scale&&entry.width===width&&entry.height===height&&entry.dpr===dpr;};
    if(this.job&&(!same(this.job)||!roadLayerContains(this.job,player,radius))){disposeRoadLayer(this.job);this.job=null;}
    if(!this.job&&(!same(this.entry)||!roadLayerContains(this.entry,player,radius+48/scale))){
      // Keep a margin around the viewport. Its north-up pixels are transformed as
      // one layer during camera turns; original polygons/elevation order stay exact.
      var side=Math.ceil(Math.hypot(width,height)+256),half=side/(2*scale),image=this.createCanvas();
      var backing=Math.min(dpr,2048/side);image.width=image.height=Math.max(1,Math.round(side*backing));
      var context=image.getContext('2d');if(!context)return this.entry;
      context.setTransform(backing,0,0,backing,0,0);context.lineCap='round';context.lineJoin='round';
      var bounds={xMin:player.x-half,yMin:player.y-half,xMax:player.x+half,yMax:player.y+half};
      var groups=new Map(),edges=model.index.query(player.x,player.y,half);
      edges.forEach(function(e){var z=finite(e[6])&&finite(e[7])?(e[6]+e[7])/2:0,key=Math.floor(z/4);if(!groups.has(key))groups.set(key,[]);groups.get(key).push(e);});
      var layers=Array.from(groups.keys()).sort(function(a,b){return a-b;}).map(function(key){return groups.get(key);});
      this.job={image:image,bounds:bounds,context:context,layers:layers,layer:0,pass:0,index:0,scale:scale,width:width,height:height,dpr:dpr,ready:false,
        project:function(x,y){return{x:(x-bounds.xMin)*scale,y:(bounds.yMax-y)*scale};}};
      this.builds++;
    }
    var job=this.job;if(!job)return this.entry;
    var work=0,limit=finite(maxWork)?Math.max(1,maxWork):512;
    var clock=typeof performance!=='undefined'&&performance.now?function(){return performance.now();}:Date.now;
    var started=clock(),timeLimit=finite(maxMillis)?Math.max(0,maxMillis):2;
    while(job.layer<job.layers.length&&work<limit){
      var group=job.layers[job.layer];
      if(job.index>=group.length){job.index=0;job.pass++;if(job.pass===2){job.pass=0;job.layer++;}continue;}
      var edge=group[job.index++];paintRoad(job.context,edge,model.polygons.get(edge)||roadPolygon(edge),job.project,scale,job.pass===0);
      work++;this.segmentsPainted++;
      if(work%32===0&&clock()-started>=timeLimit)break;
    }
    if(job.layer>=job.layers.length){
      disposeRoadLayer(this.entry);job.ready=true;job.context=null;job.layers=null;job.project=null;this.entry=job;this.job=null;
    }
    return this.entry;
  };
  function Model(settings) {
    this.settings = {range: 350, headingUp: true, traffic: true, trail: true, details: true, imagery: false, contours: true, landmarks: true, units: 'metric'};
    settings = settings || {};
    ['headingUp', 'traffic', 'trail', 'details', 'imagery', 'contours', 'landmarks'].forEach(function (k) { if (typeof settings[k] === 'boolean') this.settings[k] = settings[k]; }, this);
    if (settings.units === 'imperial') this.settings.units = 'imperial';
    this.setRange(settings.range || 350);
    this.level = ''; this.revision = -1; this.pending = null; this.label = 'Universal Minimap';
    this.session = null; this.retiredSessions = new Set();
    this.roads = []; this.index = new SpatialIndex([]); this.polygons = new Map(); this.player = null; this.vehicles = [];
    this.route = []; this.trail = []; this.source = 'none'; this.lastFrame = 0; this.routeDistance = null;
    this.connected = false; this.mapReady = false; this.details = null; this.detailsVersion = 0; this.driftAvailable = false;
    this.posePrevious=null;this.poseCurrent=null;
  }
  Model.prototype.setRange = function (v) { if (finite(v)) this.settings.range = clamp(v, 60, 4000); };
  Model.prototype.zoom = function (factor) { if (finite(factor) && factor > 0) this.setRange(this.settings.range * factor); };
  Model.prototype.resetLevel = function (level, revision) {
    this.level = level; this.revision = revision; this.pending = null; this.label = level ? level.split('/').filter(Boolean).pop().replace(/_/g, ' ') : 'Universal Minimap';
    this.roads = []; this.index = new SpatialIndex([]); this.polygons = new Map(); this.source = 'none'; this.mapReady = false;
    this.player = null; this.vehicles = []; this.route = []; this.trail = []; this.routeDistance = null;
    this.driftAvailable = false;
    this.details = null; this.detailsVersion++;
    this.posePrevious=this.poseCurrent=null;
  };
  Model.prototype.advance = function (level, revision) {
    if (level !== this.level) { this.resetLevel(level, revision); return; }
    if (revision > this.revision) {
      this.revision = revision; this.pending = null; this.roads = []; this.index = new SpatialIndex([]); this.polygons = new Map(); this.mapReady = false;
      this.details = null; this.detailsVersion++;
    }
  };
  Model.prototype.acceptSession = function (packet) {
    if (typeof packet.session !== 'string' || packet.session === this.session) return true;
    if (this.retiredSessions.has(packet.session)) return false;
    if (this.session !== null) this.retiredSessions.add(this.session);
    this.session = packet.session; this.resetLevel('', -1);
    return true;
  };
  Model.prototype.acceptMap = function (packet) {
    if (!packet || typeof packet.level !== 'string' || !finite(packet.revision)) return false;
    // BeamNG's Lua JSON encoder can represent an empty table as {}.
    var inputRoads = Array.isArray(packet.roads) ? packet.roads : packet.roads && typeof packet.roads === 'object' && Object.keys(packet.roads).length === 0 ? [] : null;
    if (!inputRoads) return false;
    if (!this.acceptSession(packet)) return false;
    // Revisions are monotonically increasing in the Lua extension, including mission changes.
    if (packet.revision < this.revision) return false;
    var part = packet.part || 1, parts = packet.parts || 1;
    if (!Number.isInteger(parts) || parts < 1 || parts > 10000 || !Number.isInteger(part) || part < 1 || part > parts) return false;
    this.advance(packet.level, packet.revision);
    if (!this.pending || this.pending.revision !== packet.revision) this.pending = {revision: packet.revision, parts: parts, chunks: new Map()};
    if (this.pending.parts !== parts) return false;
    this.pending.chunks.set(part, inputRoads.filter(validEdge));
    if (this.pending.chunks.size !== parts) return false;
    var roads = [];
    for (var n = 1; n <= parts; n++) {
      var chunk = this.pending.chunks.get(n);
      for (var r = 0; r < chunk.length; r++) roads.push(chunk[r]);
    }
    this.roads = roads; this.index = new SpatialIndex(roads); this.source = packet.source || 'none';
    this.polygons=new Map();roads.forEach(function(e){this.polygons.set(e,roadPolygon(e));},this);
    this.label = typeof packet.label === 'string' && packet.label ? packet.label : this.label;
    this.mapReady = true; this.pending = null; return true;
  };
  Model.prototype.acceptDetails = function (packet) {
    // Details enrich an established map; delayed scenery must never switch maps or sessions.
    if (!packet || packet.level!==this.level || packet.revision!==this.revision ||
        (this.session!==null && packet.session!==this.session) || !packet.details || typeof packet.details!=='object') return false;
    var d=packet.details;
    this.details={tiles:Array.isArray(d.tiles)?d.tiles.filter(function(t){return validBounds(t)&&typeof t.file==='string'&&/^\/levels\//.test(t.file)&&!t.file.includes('..')&&!t.file.includes('\\')&&/\.(png|jpe?g)$/i.test(t.file);}):[],
      terrain:validTerrain(d.terrain)?d.terrain:null,
      pois:Array.isArray(d.pois)?d.pois.filter(validPoint):[]};
    this.detailsVersion++; return true;
  };
  Model.prototype.acceptFrame = function (frame, now) {
    if (!frame || typeof frame.level !== 'string' || !finite(frame.revision) || !this.acceptSession(frame) || frame.revision < this.revision) return false;
    this.advance(frame.level, frame.revision);
    this.driftAvailable = frame.driftAvailable === true;
    this.connected = true; this.lastFrame = finite(now) ? now : Date.now();
    var p = validPoint(frame.player) ? frame.player : null, previous = this.player;
    if (!p || !previous || p.id !== previous.id || p.mode !== previous.mode) this.trail = [];
    if (p) {
      var last = this.trail[this.trail.length - 1], distance = last ? Math.hypot(p.x - last.x, p.y - last.y) : 0;
      if (!last || distance > 3) {
        var elapsed = last ? Math.max(0.1, (this.lastFrame - last.time) / 1000) : 0;
        var jump = distance > Math.max(200, (finite(p.speed) ? p.speed : 0) * elapsed * 3 + 30);
        this.trail.push({x: p.x, y: p.y, time: this.lastFrame, breakBefore: jump || !last});
        if (this.trail.length > 1200) this.trail.splice(0, this.trail.length - 1200);
      }
    }
    var oldPose=this.poseCurrent,elapsedPose=oldPose?Math.max(0,(this.lastFrame-oldPose.time)/1000):0;
    var jumpPose=p&&oldPose?Math.hypot(p.x-oldPose.player.x,p.y-oldPose.player.y)>Math.max(200,(finite(p.speed)?p.speed:0)*elapsedPose*3+30):true;
    this.posePrevious=p&&oldPose&&oldPose.player.id===p.id&&oldPose.player.mode===p.mode&&!jumpPose&&this.lastFrame>oldPose.time?oldPose:null;
    this.poseCurrent=p?{player:p,time:this.lastFrame}:null;this.player = p;
    // Pose-only packets arrive at 30Hz. Missing metadata means unchanged; an
    // explicit empty table/array still clears traffic or a completed GPS route.
    if(Object.prototype.hasOwnProperty.call(frame,'vehicles'))this.vehicles=Array.isArray(frame.vehicles)?frame.vehicles.filter(validPoint):[];
    if(Object.prototype.hasOwnProperty.call(frame,'route')){
      this.route=Array.isArray(frame.route)?frame.route.filter(function(v){return Array.isArray(v)&&finite(v[0])&&finite(v[1]);}):[];
      this.routeDistance=finite(frame.routeDistance)?frame.routeDistance:null;
    }else if(Object.prototype.hasOwnProperty.call(frame,'routeDistance'))this.routeDistance=finite(frame.routeDistance)?frame.routeDistance:null;
    return true;
  };
  Model.prototype.renderPlayer=function(now){
    if(!this.player||!this.poseCurrent||!this.posePrevious)return this.player;
    var a=this.posePrevious,b=this.poseCurrent,span=b.time-a.time;if(span<=0||span>500)return this.player;
    // One packet of interpolation, capped at 50ms, removes 30Hz stepping without
    // adding a long smoothing lag or extrapolating a vehicle into unknown space.
    var t=clamp((now-Math.min(span,50)-a.time)/span,0,1),result=Object.assign({},b.player);
    ['x','y','z','speed'].forEach(function(key){if(finite(a.player[key])&&finite(b.player[key]))result[key]=a.player[key]+(b.player[key]-a.player[key])*t;});
    [['dx','dy'],['cameraDx','cameraDy']].forEach(function(keys){
      if(!finite(a.player[keys[0]])||!finite(a.player[keys[1]])||!finite(b.player[keys[0]])||!finite(b.player[keys[1]]))return;
      var first=Math.atan2(a.player[keys[0]],a.player[keys[1]]),last=Math.atan2(b.player[keys[0]],b.player[keys[1]]),delta=Math.atan2(Math.sin(last-first),Math.cos(last-first));
      result[keys[0]]=Math.sin(first+delta*t);result[keys[1]]=Math.cos(first+delta*t);
    });
    return result;
  };

  function View(root, options) {
    options = options || {}; this.root = root; this.model = new Model(options.settings); this.onChange = options.onChange || function () {};
    this.onRefresh = options.onRefresh || function () {}; this.running = true; this.lastDraw = 0;this.roadLayer=new RoadLayer();
    root.classList.add('universal-minimap');
    root.innerHTML = '<div class="umm-header"><span class="umm-dot"></span><span class="umm-label">Universal Minimap</span><button type="button" class="umm-orientation" title="Toggle north up / camera up" aria-label="Toggle map orientation">CAMERA UP</button></div>' +
      '<div class="umm-map"><canvas aria-label="Live minimap showing roads, route and vehicle position"></canvas><div class="umm-message" role="status">Connecting to BeamNG…</div><div class="umm-compass">N</div><div class="umm-controls"><button type="button" data-action="in" aria-label="Zoom in" title="Zoom in (])">+</button><button type="button" data-action="out" aria-label="Zoom out" title="Zoom out ([)">−</button></div><div class="umm-scale"></div><div class="umm-speed"><strong>0</strong><span>km/h</span></div></div>' +
      '<div class="umm-footer"><span class="umm-status">Waiting for a level</span><button type="button" data-action="settings" aria-label="Map settings" title="Map settings">•••</button></div>' +
      '<div class="umm-settings" hidden><small><b>[</b> Zoom out · <b>]</b> Zoom in<br>Hold <b>2</b> + scroll to zoom</small><label><input type="checkbox" data-setting="details" checked> Terrain backdrop</label><label><input type="checkbox" data-setting="imagery"> Authored map imagery</label><label><input type="checkbox" data-setting="contours" checked> Elevation contours</label><label><input type="checkbox" data-setting="landmarks" checked> Location labels</label><label><input type="checkbox" data-setting="traffic" checked> Nearby vehicles</label><label><input type="checkbox" data-setting="trail" checked> Travelled path</label><label><input type="checkbox" data-setting="imperial"> Miles / mph</label><button type="button" data-action="refresh">Reload map data</button><button type="button" data-action="clear">Clear travelled path</button><small>Road shapes and map details come from this level. Imagery and named locations depend on what its author provides.</small></div>';
    this.canvas = root.querySelector('canvas'); this.ctx = this.canvas.getContext('2d');
    this.mapElement = root.querySelector('.umm-map'); this.message = root.querySelector('.umm-message');
    this.labelElement = root.querySelector('.umm-label'); this.status = root.querySelector('.umm-status');
    this.compass = root.querySelector('.umm-compass'); this.scaleElement = root.querySelector('.umm-scale');
    this.speedNumber = root.querySelector('.umm-speed strong'); this.speedUnit = root.querySelector('.umm-speed span');
    this.orientation = root.querySelector('.umm-orientation'); this.settingsPanel = root.querySelector('.umm-settings');
    var self = this;
    this.zoomInput=new ZoomInput(function(direction){self.model.zoom(direction>0?1/1.35:1.35);self.onChange(self.model.settings);},{nativeBindings:options.nativeBindings,onRelease:options.onRelease});
    this.click = function (event) {
      var button = event.target.closest('button'); if (!button) return;
      event.stopPropagation();
      if (button === self.orientation) self.model.settings.headingUp = !self.model.settings.headingUp;
      var action = button.getAttribute('data-action');
      if (action === 'in') self.model.zoom(1 / 1.35);
      if (action === 'out') self.model.zoom(1.35);
      if (action === 'settings') self.settingsPanel.hidden = !self.settingsPanel.hidden;
      if (action === 'refresh') self.onRefresh();
      if (action === 'clear') self.model.trail = [];
      self.syncSettings(); self.onChange(self.model.settings);
    };
    this.change = function (event) {
      var key = event.target.getAttribute('data-setting');
      if (key === 'imperial') self.model.settings.units = event.target.checked ? 'imperial' : 'metric';
      else if (['traffic','trail','details','imagery','contours','landmarks'].indexOf(key)!==-1) self.model.settings[key] = event.target.checked;
      self.onChange(self.model.settings);
    };
    this.wheel = function (event) { if(event.defaultPrevented||event.deltaY===0)return;event.preventDefault(); event.stopPropagation(); self.model.zoom(event.deltaY > 0 ? 1.15 : 1 / 1.15); self.onChange(self.model.settings); };
    root.addEventListener('click', this.click); root.addEventListener('change', this.change);
    this.mapElement.addEventListener('wheel', this.wheel, {passive: false}); this.syncSettings();
    this.tick = function (time) {
      if (!self.running) return;
      if (time - self.lastDraw >= 15) { self.render(); self.lastDraw = time; }
      self.raf = requestAnimationFrame(self.tick);
    };
    this.raf = requestAnimationFrame(this.tick);
  }
  View.prototype.syncSettings = function () {
    var s = this.model.settings;
    var northUp = !s.headingUp || Boolean(this.drift && this.drift.draft);
    this.orientation.textContent = northUp ? 'NORTH UP' : 'CAMERA UP';
    this.orientation.setAttribute('aria-pressed', String(northUp));
    this.root.querySelector('[data-setting="traffic"]').checked = s.traffic;
    this.root.querySelector('[data-setting="trail"]').checked = s.trail;
    ['details','imagery','contours','landmarks'].forEach(function(key){this.root.querySelector('[data-setting="'+key+'"]').checked=s[key];},this);
    this.root.querySelector('[data-setting="imperial"]').checked = s.units === 'imperial';
  };
  View.prototype.destroy = function () {
    this.running = false; cancelAnimationFrame(this.raf);
    if (this.drift) this.drift.destroy();
    this.zoomInput.destroy();
    this.roadLayer.destroy();
    if(this.detailCache) this.detailCache.tiles.forEach(releaseTile);
    this.root.removeEventListener('click', this.click); this.root.removeEventListener('change', this.change);
    this.mapElement.removeEventListener('wheel', this.wheel); this.root.innerHTML = '';
  };
  View.prototype.syncDetails = function () {
    if (this.detailCache && this.detailCache.version===this.model.detailsVersion) return;
    if(this.detailCache) this.detailCache.tiles.forEach(releaseTile);
    var cache={version:this.model.detailsVersion,tiles:[],raster:null,contours:new SpatialIndex([],256,false),interval:20};
    this.detailCache=cache;
    var details=this.model.details;if(!details)return;
    details.tiles.forEach(function(tile){
      cache.tiles.push({bounds:tile,image:null,ready:false,loading:false,failed:false});
    });
    var terrain=details.terrain, raster=terrainRaster(terrain);
    if(raster){
      var canvas=document.createElement('canvas');canvas.width=raster.width;canvas.height=raster.height;
      var context=canvas.getContext('2d'), data=context.createImageData(raster.width,raster.height);data.data.set(raster.pixels);context.putImageData(data,0,0);
      // Samples are vertices. Put pixel centres on those vertices, then clip the
      // extra half sample at the outer edge instead of shifting the terrain.
      cache.raster={image:canvas,bounds:terrainImageBounds(terrain),clipBounds:terrain,ready:true};
      var desired=Math.max(5,(raster.max-raster.min)/14), magnitude=Math.pow(10,Math.floor(Math.log10(desired)));
      cache.interval=[1,2,5,10].map(function(v){return v*magnitude;}).filter(function(v){return v>=desired;})[0];
      cache.contours=new SpatialIndex(terrainContours(terrain,cache.interval),256,false);
    }
  };
  function releaseTile(tile){if(tile.image){tile.image.onload=tile.image.onerror=null;tile.image.src='';tile.image=null;}tile.ready=false;tile.loading=false;}
  function loadVisibleTiles(cache,player,radius){
    var visible=cache.tiles.filter(function(tile){var t=tile.bounds;return t.xMax>=player.x-radius&&t.xMin<=player.x+radius&&t.yMax>=player.y-radius&&t.yMin<=player.y+radius;});
    visible.sort(function(a,b){function distance(tile){var t=tile.bounds;return Math.hypot((t.xMin+t.xMax)/2-player.x,(t.yMin+t.yMax)/2-player.y);}return distance(a)-distance(b);});
    var wanted=new Set(visible.slice(0,24));
    cache.tiles.forEach(function(tile){if(!wanted.has(tile))releaseTile(tile);});
    var loading=cache.tiles.filter(function(tile){return tile.loading;}).length;
    visible.slice(0,24).forEach(function(tile){
      if(tile.image||tile.failed||loading>=4)return;
      var image=new Image();tile.image=image;tile.loading=true;loading++;
      image.onload=function(){tile.loading=false;tile.ready=image.naturalWidth>0&&image.naturalHeight>0;};
      image.onerror=function(){tile.loading=false;tile.ready=false;tile.failed=true;};
      image.src=(window.__bngHttpBase||'')+tile.bounds.file.split('/').map(encodeURIComponent).join('/');
    });
  }
  function drawMapImage(context,entry,pos){
    if(!entry.ready)return false;
    var t=entry.bounds, tl=pos(t.xMin,t.yMax),tr=pos(t.xMax,t.yMax),bl=pos(t.xMin,t.yMin);
    var iw=entry.image.naturalWidth||entry.image.width,ih=entry.image.naturalHeight||entry.image.height;
    if(!iw||!ih)return false;
    context.save();
    if(entry.clipBounds){var bounds=entry.clipBounds,points=[[bounds.xMin,bounds.yMin],[bounds.xMin,bounds.yMax],[bounds.xMax,bounds.yMax],[bounds.xMax,bounds.yMin]].map(function(p){return pos(p[0],p[1]);});context.beginPath();context.moveTo(points[0].x,points[0].y);points.slice(1).forEach(function(p){context.lineTo(p.x,p.y);});context.closePath();context.clip();}
    context.transform((tr.x-tl.x)/iw,(tr.y-tl.y)/iw,(bl.x-tl.x)/ih,(bl.y-tl.y)/ih,tl.x,tl.y);
    context.drawImage(entry.image,0,0);context.restore();return true;
  }
  View.prototype.render = function () {
    var m = this.model, p = m.renderPlayer(Date.now()), s = m.settings, c = this.ctx;
    var w = this.mapElement.clientWidth, h = this.mapElement.clientHeight;
    if (w < 1 || h < 1 || !c) return;
    var dpr = clamp(window.devicePixelRatio || 1, 1, 2);
    if (this.canvas.width !== Math.round(w * dpr) || this.canvas.height !== Math.round(h * dpr)) {
      this.canvas.width = Math.round(w * dpr); this.canvas.height = Math.round(h * dpr);
    }
    c.setTransform(dpr, 0, 0, dpr, 0, 0); c.clearRect(0, 0, w, h);
    c.fillStyle = '#111d25'; c.fillRect(0, 0, w, h);
    this.labelElement.textContent = m.label;
    var stale = m.connected && Date.now() - m.lastFrame > 5000;
    if (this.drift) this.drift.update(m, stale);
    this.message.hidden = Boolean(p && !stale);
    this.message.textContent = stale ? 'Reconnecting to BeamNG…' : !m.connected ? 'Connecting to BeamNG…' : !m.level ? 'Load a map to begin' : 'Waiting for a vehicle…';
    this.root.classList.toggle('umm-live', Boolean(p && !stale));
    var speed = p && finite(p.speed) ? p.speed : 0;
    this.speedNumber.textContent = String(Math.round(speed * (s.units === 'imperial' ? 2.236936 : 3.6)));
    this.speedUnit.textContent = s.units === 'imperial' ? 'mph' : 'km/h';
    if (!p) { this.status.textContent = m.level ? 'Waiting for player position' : 'Waiting for a level'; this.scaleElement.textContent = ''; return; }
    var scale = Math.min(w, h) / (s.range * 2), cx = w / 2, cy = h / 2;
    var realPlayer = p, editCenter = this.drift && this.drift.center;
    if (editCenter) p = editCenter;
    var rotation=!editCenter&&s.headingUp?cameraHeading(realPlayer):0,cos=Math.cos(rotation)*scale,sin=Math.sin(rotation)*scale;
    var pos = function (x, y) { var dx=x-p.x,dy=y-p.y;return {x:cx+dx*cos-dy*sin,y:cy-dx*sin-dy*cos}; };
    var radius = Math.hypot(w, h) / (2 * scale) + 30;
    this.syncDetails();
    var cache=this.detailCache, backdrop=false;
    c.imageSmoothingEnabled=true;c.imageSmoothingQuality='high';
    if(s.details){
      if(cache.raster)backdrop=drawMapImage(c,cache.raster,pos)||backdrop;
      if(s.imagery||!cache.raster){loadVisibleTiles(cache,p,radius);cache.tiles.forEach(function(tile){var t=tile.bounds;if(t.xMax>=p.x-radius&&t.xMin<=p.x+radius&&t.yMax>=p.y-radius&&t.yMin<=p.y+radius)backdrop=drawMapImage(c,tile,pos)||backdrop;});}
      if(backdrop){c.fillStyle='rgba(8,18,24,0.22)';c.fillRect(0,0,w,h);}
    }
    var grid = Math.pow(10, Math.floor(Math.log10(s.range / 2)));
    if (s.range / grid > 8) grid *= 2;
    c.strokeStyle = backdrop ? '#b8d7d00b' : '#20313b'; c.lineWidth = 1; c.beginPath();
    for (var gx = Math.floor((p.x - radius) / grid) * grid; gx < p.x + radius; gx += grid) {
      var ga = pos(gx, p.y - radius), gb = pos(gx, p.y + radius); c.moveTo(ga.x, ga.y); c.lineTo(gb.x, gb.y);
    }
    for (var gy = Math.floor((p.y - radius) / grid) * grid; gy < p.y + radius; gy += grid) {
      var gc = pos(p.x - radius, gy), gd = pos(p.x + radius, gy); c.moveTo(gc.x, gc.y); c.lineTo(gd.x, gd.y);
    }
    c.stroke();
    if(s.contours&&cache.raster){
      var contourEdges=cache.contours.query(p.x,p.y,radius),labels=[];
      [false,true].forEach(function(major){
        c.strokeStyle=major?'#e0d9ae55':'#d8deb52d';c.lineWidth=major?0.95:0.55;c.beginPath();
        contourEdges.forEach(function(e){
          if((Math.abs(Math.round(e[4]/cache.interval))%5===0)!==major)return;
          var a=pos(e[0],e[1]),b=pos(e[2],e[3]);c.moveTo(a.x,a.y);c.lineTo(b.x,b.y);
          if(major&&labels.length<4&&Math.hypot(a.x-b.x,a.y-b.y)>22&&a.x>28&&a.y>28&&a.x<w-40&&a.y<h-35&&labels.every(function(q){return Math.hypot(a.x-q.x,a.y-q.y)>80;})){labels.push({x:a.x,y:a.y,height:e[4]});}
        });c.stroke();
      });
      labels.forEach(function(label){c.font='8px "Segoe UI",Arial';c.fillStyle='#c6cbb4';c.fillText(formatDistance(label.height,s.units),label.x+3,label.y-3);});
    }
    if(!this.roadLayer)this.roadLayer=new RoadLayer();
    var roadsImage=this.roadLayer.update(m,p,scale,w,h,dpr);
    if(roadsImage)drawMapImage(c,roadsImage,pos);
    c.lineCap = 'round'; c.lineJoin = 'round';
    if (s.trail && m.trail.length > 1) {
      c.strokeStyle = '#56b5bba0'; c.lineWidth = 2; c.setLineDash([3, 5]); c.beginPath();
      m.trail.forEach(function (point, i) { var q = pos(point.x, point.y); if (i === 0 || point.breakBefore) c.moveTo(q.x, q.y); else c.lineTo(q.x, q.y); });
      c.stroke(); c.setLineDash([]);
    }
    if (m.route.length > 1 && !editCenter) {
      c.strokeStyle = '#051c25'; c.lineWidth = 8; c.beginPath();
      m.route.forEach(function (point, i) { var q = pos(point[0], point[1]); if (i) c.lineTo(q.x, q.y); else c.moveTo(q.x, q.y); });
      c.stroke(); c.strokeStyle = '#58e4ec'; c.lineWidth = 4; c.stroke();
      var end = m.route[m.route.length - 1], dest = pos(end[0], end[1]);
      c.fillStyle = '#ecfaff'; c.beginPath(); c.arc(dest.x, dest.y, 6, 0, TAU); c.fill();
      c.fillStyle = '#159eab'; c.beginPath(); c.arc(dest.x, dest.y, 3, 0, TAU); c.fill();
    }
    if (this.drift) this.drift.draw(c, pos, {center: p, width: w, height: h, scale: scale});
    if (s.traffic) m.vehicles.forEach(function (vehicle) {
      if (vehicle.id === p.id) return; var v = pos(vehicle.x, vehicle.y);
      if (v.x < -8 || v.y < -8 || v.x > w + 8 || v.y > h + 8) return;
      c.fillStyle = '#ffc879'; c.strokeStyle = '#32261e'; c.lineWidth = 1.5;
      c.beginPath(); c.arc(v.x, v.y, 3.5, 0, TAU); c.fill(); c.stroke();
    });
    if(s.landmarks&&m.details){
      var occupied=[];
      m.details.pois.filter(function(point){return Math.hypot(point.x-p.x,point.y-p.y)<radius;}).sort(function(a,b){return Math.hypot(a.x-p.x,a.y-p.y)-Math.hypot(b.x-p.x,b.y-p.y);}).slice(0,40).forEach(function(point){
        var q=pos(point.x,point.y);if(q.x<15||q.y<25||q.x>w-15||q.y>h-25||Math.hypot(q.x-cx,q.y-cy)<24)return;
        c.fillStyle='#f1e7c7';c.strokeStyle='#283537';c.lineWidth=2;c.beginPath();c.moveTo(q.x,q.y-4);c.lineTo(q.x+4,q.y);c.lineTo(q.x,q.y+4);c.lineTo(q.x-4,q.y);c.closePath();c.fill();c.stroke();
        var label=typeof point.label==='string'?point.label.slice(0,36):'';if(!label||s.range>1500)return;
        c.font='9px "Segoe UI",Arial';var tw=c.measureText(label).width;
        var tx=clamp(q.x+8,5,w-tw-5),ty=q.y+3;
        if(occupied.some(function(box){return tx<box[2]&&tx+tw>box[0]&&ty-10<box[3]&&ty+3>box[1];}))return;
        occupied.push([tx-4,ty-12,tx+tw+4,ty+5]);c.fillStyle='#11232ddd';c.fillRect(tx-3,ty-10,tw+6,14);c.fillStyle='#e0e8dc';c.fillText(label,tx,ty);
      });
    }
    var playerScreen = pos(realPlayer.x, realPlayer.y);
    c.save(); c.translate(playerScreen.x, playerScreen.y); c.rotate(heading(realPlayer) - rotation);
    c.shadowBlur = 15; c.shadowColor = '#5de9ee88'; c.fillStyle = '#72f0ef'; c.strokeStyle = '#0a2631'; c.lineWidth = 2;
    c.beginPath(); c.moveTo(0, -13); c.lineTo(9, 10); c.lineTo(0, 6); c.lineTo(-9, 10); c.closePath(); c.fill(); c.stroke(); c.restore();
    var a = -rotation, compassRadius = Math.max(15, Math.min(w, h) / 2 - 23);
    this.compass.style.left = (cx + Math.sin(a) * compassRadius) + 'px';
    this.compass.style.top = (cy - Math.cos(a) * compassRadius) + 'px';
    var scaleMeters = s.range / 3, exponent = Math.pow(10, Math.floor(Math.log10(scaleMeters)));
    scaleMeters = Math.max(1, Math.floor(scaleMeters / exponent) * exponent);
    this.scaleElement.textContent = formatDistance(scaleMeters, s.units); this.scaleElement.style.width = (scaleMeters * scale) + 'px';
    var mode = realPlayer.mode === 'camera' ? 'Free camera · ' : realPlayer.mode === 'walk' ? 'On foot · ' : '';
    var driftStatus = this.drift && this.drift.status(function(distance){return formatDistance(distance,s.units);});
    if (driftStatus) this.status.textContent = driftStatus;
    else if (m.route.length > 1 && m.routeDistance !== null) this.status.textContent = mode + formatDistance(m.routeDistance, s.units) + ' to destination';
    else if (!m.mapReady) this.status.textContent = 'Loading map data…';
    else if(this.roadLayer.job&&!this.roadLayer.entry)this.status.textContent='Loading roads…';
    else if (!m.roads.length) this.status.textContent = mode + 'Off-road · ' + Math.round(p.x) + ', ' + Math.round(p.y);
    else this.status.textContent = mode + (m.source === 'hybrid'||m.source === 'surfaceRoads'||m.source === 'decalRoads' ? 'Detailed road surfaces' : 'Live road network') + (backdrop ? ' · Terrain' : '');
  };
  return {Model: Model, View: View, SpatialIndex: SpatialIndex, project: project, heading: heading, cameraHeading: cameraHeading, formatDistance: formatDistance,
    roadPolygon:roadPolygon,terrainContours:terrainContours,terrainRaster:terrainRaster,terrainImageBounds:terrainImageBounds,drawMapImage:drawMapImage,ZoomInput:ZoomInput,RoadLayer:RoadLayer,paintRoad:paintRoad};
}));
