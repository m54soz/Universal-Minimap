'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { Model, SpatialIndex, project, roadPolygon, terrainContours, terrainRaster, terrainImageBounds, drawMapImage } = require('../mod/ui/modules/apps/UniversalMinimap/core.js');

const road = [0, 0, 10, 0, 8, 1, 2, 2, 12, 1];
const mapPacket = (overrides = {}) => ({ session: 'session-a', level: 'offset-map', revision: 4, part: 1, parts: 1, source: 'hybrid', roads: [road], ...overrides });
const tile = { file: '/levels/offset-map/minimap.png', xMin: 5000, yMin: -8000, xMax: 5200, yMax: -7800 };
const terrain = (overrides = {}) => ({ xMin: 5000, yMin: -8000, xMax: 5010, yMax: -7980, cols: 2, rows: 2, heights: [-10, 10, -10, 10], ...overrides });
const detailsPacket = (overrides = {}) => ({ session: 'session-a', level: 'offset-map', revision: 4, details: { tiles: [tile], terrain: terrain(), pois: [{ x: 5012, y: -7910, z: -3, label: 'Harbour', kind: 'spawn' }] }, ...overrides });
function near(actual, expected, message) { assert.ok(Math.abs(actual - expected) < 1e-6, `${message}: ${actual} != ${expected}`); }
function pointSet(points) { return points.map(p => p.map(n => Math.round(n * 1e7) / 1e7).join(',')).sort(); }
function makeModel() { const m = new Model(); m.acceptMap(mapPacket()); return m; }

test('surface polygons retain the actual asymmetric engine boundary samples', () => {
  const edge = [...road, -2, 5, 1, -4, 12, 8, 11, -6];
  const polygon = roadPolygon(edge);
  assert.equal(polygon.length, 4);
  assert.deepEqual(pointSet(polygon), pointSet([[-2, 5], [1, -4], [12, 8], [11, -6]]));
  assert.deepEqual(edge.slice(10), [-2, 5, 1, -4, 12, 8, 11, -6], 'geometry helper must not mutate source data');
});

test('fallback road ribbons taper to both actual endpoint widths', () => {
  const polygon = roadPolygon([10, 20, 110, 20, 4, 1, 0, 0, 12, 0]);
  assert.deepEqual(pointSet(polygon), pointSet([[10, 22], [10, 18], [110, 26], [110, 14]]));
});

test('legacy six-field roads retain their width at both ends', () => {
  const polygon = roadPolygon([10, 20, 10, 120, 8, 1]);
  assert.deepEqual(pointSet(polygon), pointSet([[6, 20], [14, 20], [6, 120], [14, 120]]));
});

test('spatial queries include visible road surfaces whose centerline is outside the view', () => {
  const wide = [0, 0, 100, 0, 80, 1, 0, 0, 80, 1, 0, 45, 0, -35, 100, 45, 100, -35];
  const index = new SpatialIndex([wide], 16);
  assert.ok(index.query(50, 40, 2).includes(wide));
  assert.ok(!index.query(50, 100, 2).includes(wide));
});

test('matching map details preserve world bounds and negative terrain elevations', () => {
  const model = makeModel();
  assert.equal(model.acceptDetails(detailsPacket()), true);
  assert.deepEqual(model.details.tiles[0], tile);
  assert.deepEqual(model.details.terrain.heights, [-10, 10, -10, 10]);
  assert.equal(model.details.pois[0].label, 'Harbour');
  assert.equal(model.mapReady, true);
  assert.equal(model.roads.length, 1);
});

test('stale, future and foreign-level detail packets cannot replace active map details', () => {
  const model = makeModel();
  model.acceptDetails(detailsPacket());
  const current = model.details;
  for (const invalid of [{ revision: 3 }, { revision: 5 }, { level: 'different-map' }, { session: 'unrelated-session' }]) {
    assert.equal(model.acceptDetails(detailsPacket(invalid)), false);
    assert.equal(model.details, current);
    assert.equal(model.level, 'offset-map');
    assert.equal(model.revision, 4);
    assert.equal(model.session, 'session-a');
    assert.equal(model.roads.length, 1);
  }
});

test('roadless detail arrival does not restart or invalidate completed road data', () => {
  const model = new Model();
  model.acceptMap(mapPacket({ roads: {}, source: 'none' }));
  model.acceptDetails(detailsPacket());
  assert.equal(model.mapReady, true);
  assert.equal(model.pending, null);
  assert.equal(model.roads.length, 0);
  assert.equal(model.details.tiles.length, 1);
});

test('new map revisions clear the old terrain and imagery before new details arrive', () => {
  const model = makeModel();
  model.acceptDetails(detailsPacket());
  model.acceptMap(mapPacket({ revision: 5, roads: [] }));
  assert.ok(!model.details || !model.details.terrain);
  assert.ok(!model.details || !model.details.tiles || model.details.tiles.length === 0);
  assert.equal(model.acceptDetails(detailsPacket()), false);
});

test('optional empty Lua detail collections are harmless', () => {
  const model = makeModel();
  assert.doesNotThrow(() => model.acceptDetails(detailsPacket({ details: { tiles: {}, pois: {} } })));
  assert.equal(model.mapReady, true);
  assert.equal(model.roads.length, 1);
  assert.ok(Array.isArray(model.details.tiles));
  assert.ok(Array.isArray(model.details.pois));
});

test('malformed detail bounds and incomplete height grids are omitted', () => {
  const model = makeModel();
  model.acceptDetails(detailsPacket({ details: { tiles: [{ ...tile, xMax: tile.xMin }, { ...tile, yMax: NaN }], terrain: terrain({ heights: [1] }), pois: [] } }));
  assert.equal(model.details.tiles.length, 0);
  assert.ok(!model.details.terrain);
});

test('contours use displaced world bounds, x-fast row order and real signed heights', () => {
  const segments = terrainContours(terrain(), 5);
  for (const height of [-5, 0, 5]) {
    const contour = segments.filter(s => s[4] === height);
    assert.equal(contour.length, 1, `expected one contour at ${height}m`);
    near(contour[0][0], 5000 + (height + 10) / 2, 'start x');
    near(contour[0][2], 5000 + (height + 10) / 2, 'end x');
    assert.deepEqual([contour[0][1], contour[0][3]].sort((a, b) => a - b), [-8000, -7980]);
  }
});

test('missing terrain samples never become fabricated zero-height contours', () => {
  assert.deepEqual(terrainContours(terrain({ heights: [-10, false, -10, 10] }), 5), []);
});

test('saddle contour cells produce two local segments without a crossing shortcut', () => {
  const input = terrain({ xMin: 0, yMin: 0, xMax: 1, yMax: 1, heights: [-2, 1, 1, -2] });
  const segments = terrainContours(input, 1).filter(s => s[4] === 0);
  assert.equal(segments.length, 2);
  const side = (x, y) => Math.abs(y) < 1e-7 ? 'bottom' : Math.abs(x - 1) < 1e-7 ? 'right' : Math.abs(y - 1) < 1e-7 ? 'top' : Math.abs(x) < 1e-7 ? 'left' : 'interior';
  assert.deepEqual(segments.map(s => [side(s[0], s[1]), side(s[2], s[3])].sort().join(':')).sort(), ['bottom:right', 'left:top']);
});

test('flat terrain produces no spurious contours', () => {
  assert.deepEqual(terrainContours(terrain({ heights: [-5, -5, -5, -5] }), 5), []);
});

test('terrain raster places increasing world Y toward the top while retaining X order', () => {
  const raster = terrainRaster(terrain({ heights: [false, 10, 20, false] }));
  assert.equal(raster.width, 2);
  assert.equal(raster.height, 2);
  // Source: south-west missing, south-east present, north-west present, north-east missing.
  assert.deepEqual([raster.pixels[3], raster.pixels[7], raster.pixels[11], raster.pixels[15]], [255, 0, 0, 255]);
});

test('negative elevations are not assumed to be water without an explicit water surface', () => {
  const belowZero = terrainRaster(terrain({ heights: [-40, -30, -20, -10] }));
  const aboveZero = terrainRaster(terrain({ heights: [60, 70, 80, 90] }));
  assert.deepEqual(belowZero.pixels, aboveZero.pixels, 'translating land vertically must not turn it into a lake');
  const underwater = terrainRaster(terrain({ heights: [-40, -30, -20, -10], waterLevel: 0 }));
  assert.notDeepEqual(underwater.pixels, belowZero.pixels, 'known water surface should affect below-surface coloring');
});

test('unknown terrain height pixels stay transparent instead of painting invented ground', () => {
  const raster = terrainRaster(terrain({ heights: [-10, NaN, false, 20] }));
  assert.deepEqual([raster.pixels[3], raster.pixels[7], raster.pixels[11], raster.pixels[15]], [0, 255, 255, 0]);
  assert.equal(terrainRaster(terrain({ heights: [false, false, false, false] })), null);
});

function imageContext() {
  const calls = [];
  return { calls,
    save() { calls.push(['save']); },
    beginPath() { calls.push(['beginPath']); },
    moveTo(...args) { calls.push(['moveTo', ...args]); },
    lineTo(...args) { calls.push(['lineTo', ...args]); },
    closePath() { calls.push(['closePath']); },
    clip() { calls.push(['clip']); },
    transform(...args) { calls.push(['transform', ...args]); },
    drawImage(...args) { calls.push(['drawImage', ...args]); },
    restore() { calls.push(['restore']); }
  };
}

test('georeferenced imagery uses exact north-up bounds and preserves the canvas transform', () => {
  const context = imageContext();
  const image = { naturalWidth: 200, naturalHeight: 400 };
  const bounds = { xMin: 5000, yMin: -8000, xMax: 5020, yMax: -7960 };
  const center = { x: 5010, y: -7980, dx: 1, dy: 0 };
  assert.equal(drawMapImage(context, { ready: true, image, bounds }, (x, y) => project(x, y, center, false, 2, 100, 150)), true);
  assert.deepEqual(context.calls.map(c => c[0]), ['save', 'transform', 'drawImage', 'restore']);
  const [, a, b, c, d, e, f] = context.calls[1];
  for (const [x, y, expectedX, expectedY] of [[0, 0, 80, 110], [200, 0, 120, 110], [0, 400, 80, 190], [200, 400, 120, 190]]) {
    near(a * x + c * y + e, expectedX, 'image corner x');
    near(b * x + d * y + f, expectedY, 'image corner y');
  }
});

test('georeferenced imagery rotates with east-facing heading-up without mirroring', () => {
  const context = imageContext();
  const image = { width: 200, height: 400 };
  const bounds = { xMin: 5000, yMin: -8000, xMax: 5020, yMax: -7960 };
  const center = { x: 5010, y: -7980, dx: 1, dy: 0 };
  assert.equal(drawMapImage(context, { ready: true, image, bounds }, (x, y) => project(x, y, center, true, 2, 100, 150)), true);
  const [, a, b, c, d, e, f] = context.calls[1];
  for (const [x, y, expectedX, expectedY] of [[0, 0, 60, 170], [200, 0, 60, 130], [0, 400, 140, 170], [200, 400, 140, 130]]) {
    near(a * x + c * y + e, expectedX, 'rotated image corner x');
    near(b * x + d * y + f, expectedY, 'rotated image corner y');
  }
});

test('unloaded or empty imagery does not alter the drawing context', () => {
  const context = imageContext();
  assert.equal(drawMapImage(context, { ready: false }, () => { throw new Error('must not project'); }), false);
  assert.equal(drawMapImage(context, { ready: true, bounds: tile, image: { width: 0, height: 0 } }, (x, y) => ({ x, y })), false);
  assert.equal(context.calls.length, 0);
});

test('terrain pixel centers align with actual sampled world coordinates at map edges and center', () => {
  const grid = terrain({ xMin: 5000, yMin: -8000, xMax: 9096, yMax: -3904, cols: 129, rows: 129, heights: Array(129 * 129).fill(20) });
  const context = imageContext();
  const bounds = terrainImageBounds(grid);
  const image = { width: grid.cols, height: grid.rows };
  const center = { x: 7048, y: -5952, dx: 0, dy: 1 };
  const pos = (x, y) => project(x, y, center, false, 1, 0, 0);
  drawMapImage(context, { ready: true, image, bounds, clipBounds: grid }, pos);
  const [, a, b, c, d, e, f] = context.calls.find(call => call[0] === 'transform');
  for (const [column, row] of [[0, 0], [128, 0], [0, 128], [128, 128], [64, 64]]) {
    const pixelX = column + 0.5, pixelY = grid.rows - 1 - row + 0.5;
    const expected = pos(grid.xMin + column * 32, grid.yMin + row * 32);
    near(a * pixelX + c * pixelY + e, expected.x, 'registered sample x');
    near(b * pixelX + d * pixelY + f, expected.y, 'registered sample y');
  }
  const clipIndex = context.calls.findIndex(call => call[0] === 'clip');
  const transformIndex = context.calls.findIndex(call => call[0] === 'transform');
  assert.ok(clipIndex > 0 && clipIndex < transformIndex, 'half-cell raster extension must be clipped before drawing');
  const boundary = context.calls.filter(call => call[0] === 'moveTo' || call[0] === 'lineTo').map(call => call.slice(1));
  assert.deepEqual(pointSet(boundary), pointSet([pos(grid.xMin, grid.yMin), pos(grid.xMin, grid.yMax), pos(grid.xMax, grid.yMin), pos(grid.xMax, grid.yMax)].map(p => [p.x, p.y])));
});
