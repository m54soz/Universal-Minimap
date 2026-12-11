/* Single-player route planner and map editor. World coordinates use metres. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.UniversalMinimapDrift = factory();
}(typeof window !== 'undefined' ? window : this, function () {
  'use strict';

  const MAX_WAYPOINTS = 36;
  const MAX_MARKERS = 500;
  const SNAP_DISTANCE = 27;
  const ROUTE_COLOR = '#7caeff';
  const GUIDE_COLOR = '#ffd180';
  const STORAGE = 'universalMinimap.driftRoutes.v1';
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const finite = Number.isFinite;
  const distance = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);
  const mix = (a, b, t) => a.map((value, i) => value + (b[i] - value) * t);

  function validWaypoint(point) {
    return Array.isArray(point) && point.length >= 3 &&
      point.slice(0, 3).every(v => finite(v) && Math.abs(v) <= 1000000);
  }

  function sanitizeRoute(route) {
    const points = route && Array.isArray(route.points) ? route.points : [];
    return {points: points.slice(0, MAX_WAYPOINTS).filter(validWaypoint).map(p => p.slice(0, 3)),
      loop: Boolean(route && route.loop === true)};
  }

  class MinHeap {
    constructor() { this.entries = []; }
    push(item) {
      const heap = this.entries;
      let i = heap.length;
      heap.push(item);
      while (i) {
        const parent = (i - 1) >> 1;
        if (heap[parent][0] <= item[0]) break;
        heap[i] = heap[parent];
        i = parent;
      }
      heap[i] = item;
    }
    pop() {
      const heap = this.entries;
      if (!heap.length) return null;
      const first = heap[0], last = heap.pop();
      let i = 0;
      while (i * 2 + 1 < heap.length) {
        let next = i * 2 + 1;
        if (next + 1 < heap.length && heap[next + 1][0] < heap[next][0]) next++;
        if (heap[next][0] >= last[0]) break;
        heap[i] = heap[next];
        i = next;
      }
      if (heap.length) heap[i] = last;
      return first;
    }
  }

  class RoadGraph {
    constructor(model) {
      this.lookup = new Map();
      this.index = model.index;
      const buckets = new Map();
      const size = 1.45;
      function node(point) {
        const cellX = Math.floor(point[0] / size), cellY = Math.floor(point[1] / size);
        for (let x = cellX - 1; x <= cellX + 1; x++) for (let y = cellY - 1; y <= cellY + 1; y++) {
          const list = buckets.get(x + ',' + y);
          if (!list) continue;
          for (const item of list) {
            if (Math.abs(item.point[2] - point[2]) < 0.85 && distance(item.point, point) < size) return item;
          }
        }
        const key = cellX + ',' + cellY;
        const added = {point, links: []};
        if (!buckets.has(key)) buckets.set(key, []);
        buckets.get(key).push(added);
        return added;
      }
      for (const edge of model.roads) {
        if (edge[5] === 0) continue;
        const width = finite(edge[4]) ? clamp(edge[4], 0.5, 100) : 6;
        const a = [edge[0], edge[1], finite(edge[6]) ? edge[6] : 0, width];
        const b = [edge[2], edge[3], finite(edge[7]) ? edge[7] : a[2],
          finite(edge[8]) ? clamp(edge[8], 0.5, 100) : width];
        if (!validWaypoint(a) || !validWaypoint(b) || distance(a, b) < 0.08) continue;
        const from = node(a), to = node(b);
        this.lookup.set(edge, {from, to, a, b});
        if (from !== to) {
          const cost = Math.max(distance(a, b), distance(from.point, to.point));
          from.links.push({node: to, cost, a, b});
          to.links.push({node: from, cost, a: b, b: a});
        }
      }
    }
    snap(point) {
      let best = null, bestScore = Infinity;
      for (const edge of this.index.query(point[0], point[1], SNAP_DISTANCE)) {
        const item = this.lookup.get(edge);
        if (!item) continue;
        const {a, b} = item;
        const dx = b[0] - a[0], dy = b[1] - a[1];
        const t = clamp(((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / (dx * dx + dy * dy), 0, 1);
        const projected = mix(a, b, t);
        const d = distance(point, projected);
        // The hint breaks ties between stacked decks without favoring a much
        // farther road on a steep map.
        const score = d + Math.min(10, Math.abs(point[2] - projected[2]) * 0.45);
        if (d <= SNAP_DISTANCE && score < bestScore) {
          best = {edge: item, point: projected};
          bestScore = score;
        }
      }
      return best;
    }
    route(start, end) {
      if (start.edge === end.edge) return [start.point, end.point];
      const heap = new MinHeap();
      const costs = new Map(), back = new Map();
      let winner = null, winningCost = Infinity;
      for (const node of [start.edge.from, start.edge.to]) {
        const cost = distance(start.point, node.point);
        costs.set(node, cost);
        heap.push([cost + distance(node.point, end.point), cost, node]);
      }
      for (let visited = 0; visited < 65000; visited++) {
        const entry = heap.pop();
        if (!entry || entry[0] > winningCost) break;
        const [, cost, node] = entry;
        if (cost !== costs.get(node)) continue;
        if (node === end.edge.from || node === end.edge.to) {
          const total = cost + distance(node.point, end.point);
          if (total < winningCost) { winner = node; winningCost = total; }
        }
        for (const link of node.links) {
          const candidate = cost + link.cost;
          if (candidate >= (costs.get(link.node) ?? Infinity)) continue;
          costs.set(link.node, candidate);
          back.set(link.node, {parent: node, link});
          heap.push([candidate + distance(link.node.point, end.point), candidate, link.node]);
        }
      }
      if (!winner) return null;
      const points = [end.point, winner.point];
      while (back.has(winner)) {
        const {parent, link} = back.get(winner);
        points.push(link.b, link.a);
        winner = parent;
      }
      points.push(start.point);
      return points.reverse();
    }
  }

  function sampledPath(points) {
    const lengths = [0];
    for (let i = 1; i < points.length; i++) lengths.push(lengths[i - 1] + distance(points[i - 1], points[i]));
    const length = lengths[lengths.length - 1];
    if (length < 0.1) return {points: points.slice(0, 1), length};
    const count = clamp(Math.ceil(length / 3.5), 1, 720);
    const samples = [points[0].slice()];
    let segment = 1;
    for (let i = 1; i < count; i++) {
      const d = length * i / count;
      while (segment < lengths.length - 1 && lengths[segment] < d) segment++;
      const span = lengths[segment] - lengths[segment - 1];
      samples.push(mix(points[segment - 1], points[segment], span > 0 ? (d - lengths[segment - 1]) / span : 0));
    }
    samples.push(points[points.length - 1].slice());
    return {points: samples, length};
  }

  function driftGuide(points, length) {
    const offsets = points.map(() => 0);
    const spacing = length / Math.max(1, points.length - 1);
    const probe = Math.max(1, Math.round(10 / Math.max(0.5, spacing)));
    const lead = Math.max(2, Math.round(22 / Math.max(0.5, spacing)));
    const turns = points.map((point, i) => {
      const a = points[Math.max(0, i - probe)], b = points[Math.min(points.length - 1, i + probe)];
      const ux = point[0] - a[0], uy = point[1] - a[1], vx = b[0] - point[0], vy = b[1] - point[1];
      return Math.atan2(ux * vy - uy * vx, ux * vx + uy * vy);
    });
    for (let i = 1; i < turns.length - 1;) {
      if (Math.abs(turns[i]) < 0.14) { i++; continue; }
      const direction = Math.sign(turns[i]), start = i;
      let weighted = 0, weight = 0;
      while (i < turns.length - 1 && direction * turns[i] >= 0.10) {
        weighted += i * Math.abs(turns[i]);
        weight += Math.abs(turns[i]);
        i++;
      }
      const apex = weighted / weight;
      const from = Math.max(0, start - lead), to = Math.min(points.length - 1, i - 1 + lead);
      for (let j = from + 1; j < to; j++) {
        const phase = j < apex ? (j - from) / (apex - from) : (to - j) / (to - apex);
        const offset = direction * (-Math.sin(2 * Math.PI * phase) * 0.65 + Math.pow(phase, 4) * 0.85);
        if (Math.abs(offset) > Math.abs(offsets[j])) offsets[j] = clamp(offset, -1, 1);
      }
    }
    return {offsets, points: points.map((p, i) => {
      const a = points[Math.max(0, i - 1)], b = points[Math.min(points.length - 1, i + 1)];
      const span = distance(a, b);
      const offset = offsets[i] * clamp(p[3] / 2 - 1.2, 0, 4);
      if (span < 0.05) return p;
      return [p[0] - (b[1] - a[1]) * offset / span, p[1] + (b[0] - a[0]) * offset / span, p[2], p[3]];
    })};
  }

  function planRoute(route, graph) {
    const {points, loop} = sanitizeRoute(route);
    const snaps = points.map(point => graph.snap(point));
    const waypoints = points.map((point, i) => snaps[i] ? snaps[i].point : point);
    const segments = [];
    let total = 0, manual = 0;
    const pairs = points.length - 1 + (loop && points.length > 2 ? 1 : 0);
    for (let i = 0; i < pairs; i++) {
      const j = (i + 1) % points.length;
      const path = snaps[i] && snaps[j] && graph.route(snaps[i], snaps[j]);
      const road = Boolean(path);
      const previous = segments[segments.length - 1];
      if (road && previous && previous.road) {
        for (let k = 1; k < path.length; k++) previous.points.push(path[k]);
      } else {
        segments.push({road, points: path || [[...waypoints[i].slice(0, 3), 0], [...waypoints[j].slice(0, 3), 0]]});
      }
      if (!road) manual++;
    }
    const legs = [];
    for (const segment of segments) {
      const sampled = sampledPath(segment.points);
      if (sampled.length < 0.2) continue;
      total += sampled.length;
      const guide = segment.road ? driftGuide(sampled.points, sampled.length) : null;
      if (guide) guide.strength = sampled.points.map((p, i) => distance(p, guide.points[i]));
      legs.push({...sampled, road: segment.road, guide});
    }
    return {waypoints, legs, total, manual};
  }

  function worldMarkers(plan) {
    const markers = [];
    const spacing = Math.max(14, plan.total / 220);
    for (const leg of plan.legs) {
      let travel = spacing;
      for (let i = 1; i < leg.points.length && markers.length < MAX_MARKERS - 1; i++) {
        const a = leg.points[i - 1], b = leg.points[i];
        travel += distance(a, b);
        if (travel < spacing || distance(a, b) < 0.05) continue;
        travel %= spacing;
        markers.push([a[0], a[1], a[2], b[0] - a[0], b[1] - a[1], leg.road ? 0 : 2]);
        const guide = leg.guide;
        if (guide && distance(a, guide.points[i - 1]) > 0.35) {
          const point = guide.points[i - 1], next = guide.points[i];
          markers.push([point[0], point[1], point[2], next[0] - point[0], next[1] - point[1], 1]);
        }
      }
    }
    return markers;
  }

  function heightHint(model, x, y) {
    const terrain = model.details && model.details.terrain;
    if (terrain && x >= terrain.xMin && x <= terrain.xMax && y >= terrain.yMin && y <= terrain.yMax) {
      const col = Math.round((x - terrain.xMin) * (terrain.cols - 1) / (terrain.xMax - terrain.xMin));
      const row = Math.round((y - terrain.yMin) * (terrain.rows - 1) / (terrain.yMax - terrain.yMin));
      const value = terrain.heights[row * terrain.cols + col];
      if (finite(value)) return value;
    }
    return model.player && finite(model.player.z) ? model.player.z : 0;
  }

  class Editor {
    constructor(view, options = {}) {
      this.view = view;
      this.options = options;
      this.saved = sanitizeRoute(null);
      this.plan = null;
      this.draft = null;
      this.draftPlan = null;
      this.graph = null;
      this.level = '';
      this.mapIndex = null;
      this.sent = false;
      this.canUse = false;
      this.center = null;
      this.projection = null;
      this.pointer = null;
      this.storageError = false;

      this.button = document.createElement('button');
      this.button.type = 'button';
      this.button.className = 'umm-drift-button';
      this.button.textContent = 'Drift';
      this.button.disabled = true;
      this.button.title = 'Drift routes · Single-player only';
      const footer = view.root.querySelector('.umm-footer');
      footer.insertBefore(this.button, footer.lastElementChild);

      this.panel = document.createElement('div');
      this.panel.className = 'umm-drift-panel';
      this.panel.hidden = true;
      this.panel.innerHTML = '<div class="umm-drift-head"><strong>Drift route</strong><span>Single-player only</span></div>' +
        '<small>Click to add a waypoint. Drag to pan.</small>' +
        '<div class="umm-drift-legend"><span>Route</span><span>Suggested drift line</span></div>' +
        '<small class="umm-drift-info" aria-live="polite"></small>' +
        '<div class="umm-drift-actions"><label><input type="checkbox" data-drift="loop"> Loop</label>' +
        '<button type="button" data-drift="undo">Undo</button><button type="button" data-drift="clear">Clear</button>' +
        '<button type="button" data-drift="save">Save</button><button type="button" data-drift="cancel">Cancel</button></div>';
      view.root.insertBefore(this.panel, footer);
      this.loop = this.panel.querySelector('[data-drift="loop"]');
      this.info = this.panel.querySelector('.umm-drift-info');
      this.undoButton = this.panel.querySelector('[data-drift="undo"]');
      this.clearButton = this.panel.querySelector('[data-drift="clear"]');

      this.toggle = event => { event.stopPropagation(); this.draft ? this.close() : this.open(); };
      this.action = event => {
        event.stopPropagation();
        if (!this.draft || !this.canUse) return;
        const button = event.target.closest('button');
        const action = button && button.dataset.drift;
        if (action === 'cancel') { this.close(); return; }
        if (action === 'save') { this.save(); return; }
        if (action === 'undo') this.draft.points.pop();
        else if (action === 'clear') this.draft.points.length = 0;
        else return;
        this.refreshDraft();
      };
      this.changeLoop = () => {
        if (!this.draft || !this.canUse) return;
        this.draft.loop = this.loop.checked;
        this.refreshDraft();
      };
      this.pointerDown = event => {
        if (!this.draft || !this.canUse || !this.projection || event.button !== 0) return;
        event.preventDefault();
        this.pointer = {id: event.pointerId, x: event.clientX, y: event.clientY,
          center: this.center, scale: this.projection.scale, dragged: false};
        if (view.canvas.setPointerCapture) view.canvas.setPointerCapture(event.pointerId);
      };
      this.pointerMove = event => {
        const p = this.pointer;
        if (!p || p.id !== event.pointerId || !this.draft) return;
        const dx = event.clientX - p.x, dy = event.clientY - p.y;
        if (!p.dragged && Math.hypot(dx, dy) < 5) return;
        p.dragged = true;
        this.center = {x: p.center.x - dx / p.scale, y: p.center.y + dy / p.scale};
      };
      this.pointerUp = event => {
        const p = this.pointer, projection = this.projection;
        if (!p || p.id !== event.pointerId) return;
        this.pointer = null;
        if (event.type === 'pointercancel' || p.dragged || !this.draft || !this.canUse || !projection) return;
        if (this.draft.points.length >= MAX_WAYPOINTS) return;
        const rect = view.canvas.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) return;
        const dx = (event.clientX - rect.left) * projection.width / rect.width - projection.width / 2;
        const dy = (event.clientY - rect.top) * projection.height / rect.height - projection.height / 2;
        const x = projection.center.x + dx / projection.scale, y = projection.center.y - dy / projection.scale;
        const model = view.model, road = this.graph.snap([x, y, heightHint(model, x, y)]);
        const point = road ? road.point.slice(0, 3) : [x, y, heightHint(model, x, y)];
        this.draft.points.push(point);
        this.refreshDraft();
      };
      this.button.addEventListener('click', this.toggle);
      this.panel.addEventListener('click', this.action);
      this.loop.addEventListener('change', this.changeLoop);
      view.canvas.addEventListener('pointerdown', this.pointerDown);
      view.canvas.addEventListener('pointermove', this.pointerMove);
      view.canvas.addEventListener('pointerup', this.pointerUp);
      view.canvas.addEventListener('pointercancel', this.pointerUp);
    }

    storageKey() { return STORAGE + ':' + encodeURIComponent(this.level); }

    update(model, stale) {
      const allowed = !stale && (this.options.preview || model.driftAvailable === true) && Boolean(model.level);
      if (model.level !== this.level) {
        this.close();
        this.level = model.level;
        this.saved = sanitizeRoute(null);
        this.graph = this.plan = null;
        this.mapIndex = null;
        this.sent = false;
        this.storageError = false;
        if (this.level) {
          try { this.saved = sanitizeRoute(JSON.parse(localStorage.getItem(this.storageKey()))); }
          catch (_) { this.storageError = true; }
        }
      }
      this.canUse = allowed && model.mapReady && Boolean(model.player);
      this.button.disabled = !this.canUse;
      const label = allowed ? 'Drift' : 'Drift · Solo';
      if (this.button.textContent !== label) this.button.textContent = label;
      this.button.title = !allowed ? 'Drift routes · Single-player only' :
        this.canUse ? 'Edit drift route · Single-player only' : 'Drift routes · Waiting for map and player';
      if (!this.canUse) {
        if (this.draft) this.close();
        this.sent = false;
        return;
      }
      if (this.mapIndex !== model.index) {
        this.mapIndex = model.index;
        this.graph = this.plan = null;
        this.sent = false;
        if (this.draft) this.refreshDraft();
      }
      if (!this.plan && this.saved.points.length) this.plan = planRoute(this.saved, this.roadGraph());
      if (!this.sent && this.plan) this.publish();
    }

    roadGraph() {
      if (!this.graph) this.graph = new RoadGraph(this.view.model);
      return this.graph;
    }

    open() {
      if (!this.canUse) return;
      const p = this.view.model.player;
      this.center = {x: p.x, y: p.y};
      this.draft = sanitizeRoute(this.saved);
      this.loop.checked = this.draft.loop;
      this.view.settingsPanel.hidden = true;
      this.view.orientation.disabled = true;
      this.view.orientation.textContent = 'NORTH UP';
      this.view.root.classList.add('umm-drift-editing');
      this.panel.hidden = false;
      this.refreshDraft();
    }

    refreshDraft() {
      this.draftPlan = planRoute(this.draft, this.roadGraph());
      const count = this.draft.points.length, manual = this.draftPlan.manual;
      this.info.textContent = manual ? manual + (manual === 1 ? ' manual leg' : ' manual legs') + ' · no connected road' :
        count + '/' + MAX_WAYPOINTS + ' waypoints' + (count < 2 ? ' · add at least two' : '');
      this.undoButton.disabled = !count;
      this.clearButton.disabled = !count;
    }

    close() {
      this.draft = this.draftPlan = this.center = this.pointer = this.projection = null;
      this.panel.hidden = true;
      this.view.root.classList.remove('umm-drift-editing');
      this.view.orientation.disabled = false;
      this.view.syncSettings();
    }

    save() {
      if (!this.canUse || !this.draft) return;
      if (this.draft.points.length > 0 && (!this.draftPlan || !this.draftPlan.legs.length)) {
        this.info.textContent = 'Place two separate waypoints to save a route.';
        return;
      }
      this.saved = sanitizeRoute(this.draft);
      this.plan = this.draftPlan;
      try { localStorage.setItem(this.storageKey(), JSON.stringify(this.saved)); this.storageError = false; }
      catch (_) { this.storageError = true; }
      this.publish();
      this.close();
    }

    publish() {
      if (!this.canUse) return;
      if (this.options.publish) this.options.publish(this.view.model, this.plan ? worldMarkers(this.plan) : []);
      this.sent = true;
    }

    draw(context, toScreen, projection) {
      if (!this.canUse) return;
      this.projection = projection;
      const plan = this.draft ? this.draftPlan : this.plan;
      if (!plan) return;
      const c = context;
      c.save();
      c.lineCap = 'round'; c.lineJoin = 'round';
      function stroke(points, color, width, guide) {
        c.beginPath();
        let connected = false;
        points.forEach((p, i) => {
          if (guide && guide[i] < 0.23 && (!i || guide[i - 1] < 0.23)) { connected = false; return; }
          const q = toScreen(p[0], p[1]);
          if (connected) c.lineTo(q.x, q.y);
          else c.moveTo(q.x, q.y);
          connected = true;
        });
        c.strokeStyle = color; c.lineWidth = width; c.stroke();
      }
      for (const leg of plan.legs) {
        if (!leg.road) c.setLineDash([5, 5]);
        stroke(leg.points, '#0e2031', 7);
        stroke(leg.points, ROUTE_COLOR, 3);
        if (!leg.road) c.setLineDash([]);
        if (leg.guide) {
          const strengths = leg.guide.strength;
          stroke(leg.guide.points, '#422c18', 4.2, strengths);
          stroke(leg.guide.points, GUIDE_COLOR, 2.3, strengths);
        }
      }
      c.font = 'bold 9px Segoe UI, Arial'; c.textAlign = 'center'; c.textBaseline = 'middle';
      plan.waypoints.forEach((p, i) => {
        const q = toScreen(p[0], p[1]);
        c.beginPath(); c.arc(q.x, q.y, 7, 0, Math.PI * 2);
        c.fillStyle = '#192c47'; c.fill();
        c.strokeStyle = ROUTE_COLOR; c.lineWidth = 1.15; c.stroke();
        c.fillStyle = '#f0f5ff'; c.fillText(String(i + 1), q.x, q.y);
      });
      c.restore();
    }

    status(format) {
      if (!this.canUse) return '';
      if (this.draft) return 'Drift preview · North up';
      if (this.storageError && this.plan && this.plan.legs.length) return 'Active drift route · Could not save';
      return this.plan && this.plan.legs.length ? 'Drift route · ' + format(this.plan.total) : '';
    }

    destroy() {
      const canvas = this.view.canvas;
      canvas.removeEventListener('pointerdown', this.pointerDown);
      canvas.removeEventListener('pointermove', this.pointerMove);
      canvas.removeEventListener('pointerup', this.pointerUp);
      canvas.removeEventListener('pointercancel', this.pointerUp);
      this.close();
      this.button.remove();
      this.panel.remove();
    }
  }

  return {RoadGraph, sanitizeRoute, sampledPath, planRoute, driftGuide, worldMarkers,
    Editor, MAX_WAYPOINTS, ROUTE_COLOR, GUIDE_COLOR, STORAGE};
}));
