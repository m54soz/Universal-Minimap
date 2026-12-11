'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { Model, SpatialIndex, project } = require('../mod/ui/modules/apps/UniversalMinimap/core.js');

const edge = (x1, y1, x2, y2) => [x1, y1, x2, y2, 8, 1];
const player = (x = 0, y = 0, dx = 0, dy = 1, id = 12) => ({ x, y, z: 5, dx, dy, speed: 10, id });
const mapPacket = (overrides = {}) => ({ level: 'test-a', revision: 1, source: 'navgraph', part: 1, parts: 1, roads: [edge(0, 0, 100, 0)], ...overrides });
const frame = (overrides = {}) => ({ level: 'test-a', revision: 1, player: player(), vehicles: [], route: [], ...overrides });
function near(actual, expected, label) {
  assert.ok(Math.abs(actual - expected) < 1e-7, `${label}: expected ${expected}, got ${actual}`);
}

test('north-up projection keeps world east right and north up at a nonzero origin', () => {
  const origin = player(4000, -8000, 1, 0);
  const north = project(4000, -7900, origin, false, 2, 160, 120);
  const east = project(4100, -8000, origin, false, 2, 160, 120);
  near(north.x, 160, 'north x');
  near(north.y, -80, 'north y');
  near(east.x, 360, 'east x');
  near(east.y, 120, 'east y');
});

test('heading-up puts each cardinal forward vector at the top', () => {
  for (const [dx, dy] of [[0, 1], [1, 0], [0, -1], [-1, 0]]) {
    const origin = player(-50, 60, dx, dy);
    const forward = project(origin.x + dx * 100, origin.y + dy * 100, origin, true, 1, 150, 130);
    near(forward.x, 150, `forward x for ${dx},${dy}`);
    near(forward.y, 30, `forward y for ${dx},${dy}`);
  }
});

test('heading-up preserves left and right while facing east', () => {
  const origin = player(0, 0, 1, 0);
  const left = project(0, 40, origin, true, 2, 150, 150);
  const right = project(0, -40, origin, true, 2, 150, 150);
  near(left.x, 70, 'left x');
  near(right.x, 230, 'right x');
  near(left.y, 150, 'left y');
  near(right.y, 150, 'right y');
});

test('spatial index returns a long road crossing the view even when endpoints are outside', () => {
  const crossing = edge(-2000, 0, 2000, 0);
  const far = edge(8000, 8000, 8100, 8100);
  const nearby = new SpatialIndex([crossing, far], 256).query(0, 0, 100);
  assert.ok(nearby.includes(crossing));
  assert.ok(!nearby.includes(far));
});

test('spatial index deduplicates an edge present in multiple visited cells', () => {
  const crossing = edge(-500, -500, 500, 500);
  const nearby = new SpatialIndex([crossing], 128).query(0, 0, 600);
  assert.equal(nearby.filter(item => item === crossing).length, 1);
});

test('spatial index handles negative coordinates', () => {
  const local = edge(-1100, -1000, -900, -1000);
  const remote = edge(900, 1000, 1100, 1000);
  const nearby = new SpatialIndex([local, remote], 128).query(-1000, -1000, 30);
  assert.ok(nearby.includes(local));
  assert.ok(!nearby.includes(remote));
});

test('large road networks cull remote roads', () => {
  const roads = [];
  for (let x = -10000; x <= 10000; x += 100) {
    for (let y = -10000; y <= 10000; y += 100) roads.push(edge(x, y, x + 40, y + 40));
  }
  const visible = new SpatialIndex(roads, 256).query(0, 0, 350);
  assert.ok(visible.length > 0);
  assert.ok(visible.length < roads.length / 20, `${visible.length}/${roads.length} roads returned`);
});

test('road graph chunks assemble out of order without publishing an incomplete graph', () => {
  const model = new Model();
  const first = edge(0, 0, 20, 0);
  const second = edge(20, 0, 50, 20);
  model.acceptMap(mapPacket({ part: 2, parts: 2, roads: [second] }));
  assert.equal(model.roads.length, 0);
  model.acceptMap(mapPacket({ part: 1, parts: 2, roads: [first] }));
  assert.deepEqual(model.roads, [first, second]);
  assert.equal(model.level, 'test-a');
  assert.equal(model.revision, 1);
});

test('duplicate graph chunks do not duplicate roads', () => {
  const model = new Model();
  const packet = mapPacket({ part: 2, parts: 2 });
  model.acceptMap(packet);
  model.acceptMap(packet);
  assert.equal(model.roads.length, 0);
  model.acceptMap(mapPacket({ part: 1, parts: 2 }));
  assert.equal(model.roads.length, 2);
});

test('older graph revision cannot replace a completed newer graph', () => {
  const model = new Model();
  const fresh = edge(100, 100, 200, 200);
  model.acceptMap(mapPacket({ revision: 3, roads: [fresh] }));
  model.acceptMap(mapPacket({ revision: 2, roads: [edge(0, 0, 1, 1)] }));
  assert.equal(model.revision, 3);
  assert.deepEqual(model.roads, [fresh]);
});

test('a level change clears old map, GPS route and travel history', () => {
  const model = new Model();
  model.acceptMap(mapPacket());
  model.acceptFrame(frame({ route: [[0, 0], [40, 0]] }), 0);
  model.acceptFrame(frame({ player: player(10, 0) }), 1000);
  model.acceptMap(mapPacket({ level: 'test-b', revision: 2, source: 'none', roads: [] }));
  assert.equal(model.level, 'test-b');
  assert.equal(model.roads.length, 0);
  assert.equal(model.route.length, 0);
  assert.equal(model.trail.length, 0);
});

test('roadless map still accepts a live player and travel history', () => {
  const model = new Model();
  model.acceptMap(mapPacket({ source: 'none', roads: [] }));
  model.acceptFrame(frame(), 0);
  model.acceptFrame(frame({ player: player(12, 0) }), 1000);
  assert.equal(model.player.x, 12);
  assert.equal(model.roads.length, 0);
  assert.ok(model.trail.length > 0);
});

test('frames without an active player are valid and clear stale navigation state', () => {
  const model = new Model();
  model.acceptMap(mapPacket());
  model.acceptFrame(frame({ route: [[0, 0], [10, 0]] }), 0);
  model.acceptFrame(frame({ player: null, route: [] }), 1000);
  assert.equal(model.player, null);
  assert.equal(model.route.length, 0);
});

test('map packets with malformed roads are ignored or sanitized before indexing', () => {
  const model = new Model();
  assert.doesNotThrow(() => model.acceptMap(mapPacket({ roads: [edge(0, 0, 10, 10), null, ['x', 0, 10, 10, 8, 1], [0, NaN, 5, 5, 8, 1]] })));
  assert.ok(model.roads.every(road => Array.isArray(road) && road.slice(0, 4).every(Number.isFinite)));
  assert.ok(model.roads.some(road => road[2] === 10 && road[3] === 10));
});

test('zoom stays finite and positive under extreme repeated input', () => {
  const model = new Model();
  for (let i = 0; i < 100; ++i) model.zoom(0.5);
  assert.ok(Number.isFinite(model.settings.range) && model.settings.range > 0);
  for (let i = 0; i < 100; ++i) model.zoom(2);
  assert.ok(Number.isFinite(model.settings.range) && model.settings.range < 1000000);
});

test('teleport breaks the travel line instead of drawing across the whole map', () => {
  const model = new Model();
  model.acceptMap(mapPacket());
  model.acceptFrame(frame(), 1000);
  model.acceptFrame(frame({ player: player(20, 0) }), 2000);
  model.acceptFrame(frame({ player: player(3000, 5000) }), 2100);
  assert.equal(model.trail.at(-1).breakBefore, true);
  assert.equal(model.trail.at(-2).breakBefore, false);
});

test('switching vehicles starts a separate travel history', () => {
  const model = new Model();
  model.acceptMap(mapPacket());
  model.acceptFrame(frame(), 1000);
  model.acceptFrame(frame({ player: player(20, 0) }), 2000);
  model.acceptFrame(frame({ player: player(25, 0, 0, 1, 45) }), 2100);
  assert.equal(model.trail.length, 1);
  assert.equal(model.trail[0].x, 25);
  assert.equal(model.trail[0].breakBefore, true);
});

test('travel history has a finite bound during long drives', () => {
  const model = new Model();
  model.acceptMap(mapPacket());
  for (let i = 0; i < 4000; ++i) model.acceptFrame(frame({ player: player(i * 4, 0) }), i * 1000);
  assert.ok(model.trail.length <= 1200);
  assert.equal(model.trail.at(-1).x, 3999 * 4);
});

test('old frames cannot move the player back to a previous map', () => {
  const model = new Model();
  model.acceptMap(mapPacket({ level: 'test-b', revision: 5, roads: [] }));
  model.acceptFrame(frame({ level: 'test-b', revision: 5, player: player(500, 500) }), 1000);
  model.acceptFrame(frame({ level: 'test-a', revision: 4, player: player(0, 0) }), 1100);
  assert.equal(model.level, 'test-b');
  assert.equal(model.player.x, 500);
});

test('an empty Lua table is accepted as a roadless graph', () => {
  const model = new Model();
  assert.equal(model.acceptMap(mapPacket({ roads: {}, source: 'none' })), true);
  assert.equal(model.mapReady, true);
  assert.deepEqual(model.roads, []);
});

test('refreshing roads on the same map preserves the current player and travel history', () => {
  const model = new Model();
  model.acceptMap(mapPacket());
  model.acceptFrame(frame(), 1000);
  model.acceptFrame(frame({ player: player(20, 0) }), 2000);
  const history = model.trail.slice();
  model.acceptMap(mapPacket({ revision: 2, roads: [edge(10, 10, 100, 100)] }));
  assert.equal(model.player.x, 20);
  assert.deepEqual(model.trail, history);
});

test('invalid graph chunk metadata cannot discard a valid graph', () => {
  const model = new Model();
  model.acceptMap(mapPacket());
  model.acceptMap(mapPacket({ revision: 2, part: 4, parts: 3 }));
  assert.equal(model.revision, 1);
  assert.equal(model.mapReady, true);
  assert.equal(model.roads.length, 1);
});

test('a new Lua session can restart revision numbering and discard the previous session state', () => {
  const model = new Model();
  model.acceptMap(mapPacket({ session: 'before-reload', revision: 200 }));
  model.acceptFrame(frame({ session: 'before-reload', revision: 200 }), 1000);
  model.acceptFrame(frame({ session: 'before-reload', revision: 200, player: player(20, 0) }), 2000);
  model.acceptMap(mapPacket({ session: 'after-reload', revision: 1, roads: [] }));
  assert.equal(model.session, 'after-reload');
  assert.equal(model.revision, 1);
  assert.equal(model.player, null);
  assert.equal(model.trail.length, 0);
  assert.deepEqual(model.roads, []);
});

test('a frame from the new Lua session recovers before the replacement graph arrives', () => {
  const model = new Model();
  model.acceptMap(mapPacket({ session: 'before-reload', revision: 200 }));
  model.acceptFrame(frame({ session: 'after-reload', revision: 1, player: player(500, 600) }), 3000);
  assert.equal(model.session, 'after-reload');
  assert.equal(model.revision, 1);
  assert.equal(model.player.x, 500);
  assert.equal(model.roads.length, 0);
  assert.equal(model.mapReady, false);
});

test('queued packets from a retired Lua session cannot replace the replacement session', () => {
  const model = new Model();
  model.acceptMap(mapPacket({ session: 'before-reload', revision: 200 }));
  model.acceptMap(mapPacket({ session: 'after-reload', revision: 1, roads: [] }));
  model.acceptFrame(frame({ session: 'after-reload', revision: 1, player: player(500, 600) }), 3000);
  model.acceptFrame(frame({ session: 'before-reload', revision: 999, player: player(0, 0) }), 3500);
  model.acceptMap(mapPacket({ session: 'before-reload', revision: 999 }));
  assert.equal(model.session, 'after-reload');
  assert.equal(model.revision, 1);
  assert.equal(model.player.x, 500);
  assert.equal(model.lastFrame, 3000);
  assert.deepEqual(model.roads, []);
});
