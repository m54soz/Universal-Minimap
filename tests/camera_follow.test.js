'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { Model, View, project, heading, cameraHeading } = require('../mod/ui/modules/apps/UniversalMinimap/core.js');

function near(actual, expected, message) {
  assert.ok(Math.abs(actual - expected) < 1e-7, `${message}: ${actual} != ${expected}`);
}
function player(cameraDx, cameraDy) {
  return { x: 4000, y: -8000, dx: 1, dy: 0, cameraDx, cameraDy, id: 7, mode: 'vehicle', speed: 0 };
}

test('camera-up projects the viewed direction ahead while vehicle heading stays independent', () => {
  for (const [cameraDx, cameraDy] of [[0, 1], [1, 0], [0, -1], [-1, 0]]) {
    const p = player(cameraDx, cameraDy);
    const forward = project(p.x + cameraDx * 100, p.y + cameraDy * 100, p, true, 2, 160, 120);
    near(forward.x, 160, 'viewed direction x');
    near(forward.y, -80, 'viewed direction y');
    near(heading(p), Math.PI / 2, 'vehicle still faces east');
  }
});

test('camera orbit rotates the map around the player without moving its center', () => {
  const p = player(1, 0);
  const north = project(p.x, p.y + 50, p, true, 1, 160, 120);
  near(north.x, 110, 'north is left when camera faces east');
  near(north.y, 120, 'north height');
  const center = project(p.x, p.y, p, true, 1, 160, 120);
  assert.deepEqual(center, { x: 160, y: 120 });
  const fixedNorth = project(p.x, p.y + 50, p, false, 1, 160, 120);
  assert.deepEqual(fixedNorth, { x: 160, y: 70 });
});

test('older or invalid camera packets safely fall back to vehicle bearing', () => {
  for (const fields of [{}, {cameraDx: 0, cameraDy: 0}, {cameraDx: NaN, cameraDy: 1},
    {cameraDx: Infinity, cameraDy: 0}, {cameraDx: '1', cameraDy: 0}]) {
    near(cameraHeading({x: 0, y: 0, dx: 0, dy: -1, ...fields}), Math.PI, 'fallback south');
  }
});

function renderPlayer(p, cameraUp) {
  const rotations = [];
  const ctx = new Proxy({ rotate: radians => rotations.push(radians) }, {
    get: (target, key) => key in target ? target[key] : () => {},
    set: (target, key, value) => { target[key] = value; return true; }
  });
  const model = new Model({headingUp: cameraUp, details: false, contours: false, landmarks: false, traffic: false});
  model.acceptMap({level: 'camera-test', revision: 1, roads: []});
  model.acceptFrame({level: 'camera-test', revision: 1, player: p, vehicles: [], route: []}, Date.now());
  const element = () => ({style: {}});
  const view = {
    model, ctx, canvas: {}, mapElement: {clientWidth: 340, clientHeight: 320},
    labelElement: element(), message: element(), status: element(), speedNumber: element(), speedUnit: element(),
    compass: element(), scaleElement: element(), root: {classList: {toggle() {}}},
    syncDetails: View.prototype.syncDetails
  };
  const previousWindow = global.window;
  global.window = {devicePixelRatio: 1};
  try { View.prototype.render.call(view); } finally {
    if (previousWindow === undefined) delete global.window; else global.window = previousWindow;
  }
  return {view, rotations};
}

test('actual renderer points the vehicle arrow relative to camera and rotates compass consistently', () => {
  const northCamera = renderPlayer(player(0, 1), true);
  near(northCamera.rotations.at(-1), Math.PI / 2, 'eastbound arrow points right while viewing north');
  near(parseFloat(northCamera.view.compass.style.left), 170, 'north compass centered horizontally');
  const eastCamera = renderPlayer(player(1, 0), true);
  near(eastCamera.rotations.at(-1), 0, 'eastbound arrow points ahead while viewing east');
  near(parseFloat(eastCamera.view.compass.style.left), 33, 'north compass left while viewing east');
  near(parseFloat(eastCamera.view.compass.style.top), 160, 'north compass vertically centered');
  const westCamera = renderPlayer(player(-1, 0), true);
  near(westCamera.rotations.at(-1), Math.PI, 'eastbound arrow points behind while viewing west');
});

test('north-up renderer ignores camera orbit but preserves vehicle facing', () => {
  const {view, rotations} = renderPlayer(player(-1, 0), false);
  near(rotations.at(-1), Math.PI / 2, 'eastbound arrow faces east');
  near(parseFloat(view.compass.style.left), 170, 'north compass x');
  near(parseFloat(view.compass.style.top), 23, 'north compass y');
});

test('orientation label explains camera-follow mode while retaining saved north-up choice', () => {
  const controls = {};
  const view = {model: new Model(), orientation: {setAttribute() {}},
    root: {querySelector: key => controls[key] || (controls[key] = {})}};
  View.prototype.syncSettings.call(view);
  assert.equal(view.orientation.textContent, 'CAMERA UP');
  view.model = new Model({headingUp: false});
  View.prototype.syncSettings.call(view);
  assert.equal(view.orientation.textContent, 'NORTH UP');
});
