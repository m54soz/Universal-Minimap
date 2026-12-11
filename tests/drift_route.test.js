'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { SpatialIndex, Model } = require('../mod/ui/modules/apps/UniversalMinimap/core.js');
const { RoadGraph, planRoute, worldMarkers, sanitizeRoute } = require('../mod/ui/modules/apps/UniversalMinimap/drift.js');

function edge(x, y, xx, yy, z = 10, width = 10) {
  return [x,y,xx,yy,width,1,z,z,width,1];
}

function graph(roads) {
  return new RoadGraph({roads, index: new SpatialIndex(roads)});
}

test('waypoints follow a connected bend and the suggested line stays within the available width', () => {
  const roads = [edge(-65,0,0,0),edge(0,0,0,65)];
  const route = planRoute({points:[[-59,1,10],[0,0,10],[1,59,10]]}, graph(roads));
  assert.equal(route.manual, 0);
  assert.equal(route.legs.length, 1);
  assert.ok(route.total > 115);
  const leg = route.legs[0];
  assert.ok(leg.guide.offsets.some(offset => offset < -0.25), 'outside entry or exit');
  assert.ok(leg.guide.offsets.some(offset => offset > 0.35), 'inside apex');
  leg.guide.points.forEach((point, i) => {
    const center = leg.points[i];
    assert.ok(Math.hypot(point[0] - center[0], point[1] - center[1]) <= 3.81);
    assert.equal(point[2], center[2]);
  });
  const markers = worldMarkers(route);
  assert.ok(markers.some(m => m[5] === 1), 'road payload includes guide arrows');
  assert.ok(markers.some(m => m[5] === 0), 'road payload includes route arrows');
});

test('a bridge and a road beneath it cannot form a false junction', () => {
  const roads = [edge(-60,0,0,0,10),edge(0,0,60,0,10),edge(0,-55,0,0,27),edge(0,0,0,55,27)];
  const route = planRoute({points:[[-58,0,10],[0,54,27]]}, graph(roads));
  assert.equal(route.manual, 1);
  assert.equal(route.legs[0].guide, null);
  assert.ok(worldMarkers(route).every(m => m[5] === 2));
});

test('roadless levels support manual loops and persist only bounded coordinates', () => {
  const points = [[0,0,2],[20,0,3],[20,20,5]];
  const route = planRoute({points, loop:true}, graph([]));
  assert.equal(route.manual, 3);
  assert.deepEqual(route.legs.at(-1).points.at(-1).slice(0,3), points[0]);
  assert.deepEqual(sanitizeRoute({points:[[1,2,Infinity],[2,3,4], ['x',3,4]]}).points, [[2,3,4]]);
});

test('the rendered feature is enabled only by current single-player telemetry', () => {
  const model = new Model();
  model.acceptFrame({level:'test',revision:1,driftAvailable:true}, 1000);
  assert.equal(model.driftAvailable, true);
  model.acceptFrame({level:'test',revision:1,driftAvailable:false}, 1020);
  assert.equal(model.driftAvailable, false);
  model.acceptFrame({level:'legacy',revision:2}, 1040);
  assert.equal(model.driftAvailable, false);
});
