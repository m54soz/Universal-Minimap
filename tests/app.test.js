'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require.resolve('../mod/ui/modules/apps/UniversalMinimap/app.js'), 'utf8');

function harness(options = {}) {
  const calls = [], views = [], elements = [], timers = new Map(), stored = new Map();
  const listeners = new Map();
  let directive, time = 10000, timerId = 0;
  const core = { View: function View(root, config) {
    this.root = root;
    this.options = config;
    this.model = { mapReady: false, pending: null, lastFrame: 0,
      acceptMap: data => { this.map = data; },
      acceptDetails: data => { this.details = data; },
      acceptFrame: (data, now) => { this.frame = data; this.frameTime = now; }
    };
    this.destroy = () => { this.destroyed = true; };
    views.push(this);
  }};
  const context = {
    Promise, console, Date: class extends Date { static now() { return time; } },
    window: { UniversalMinimap: options.lazy ? undefined : core, __bngHttpBase: options.httpBase },
    document: {
      getElementById: id => elements.find(item => item.id === id),
      createElement: tag => ({ tag, remove() { this.removed = true; } }),
      head: { appendChild: item => { elements.push(item); } }
    },
    angular: { module: name => ({ directive: (name, factory) => { directive = factory.at(-1)(); } }) },
    bngApi: { engineLua: value => { calls.push(value); } },
    localStorage: {
      getItem: key => stored.get(key),
      setItem: (key, value) => { stored.set(key, value); }
    },
    setInterval: (fn, delay) => { const id = ++timerId; timers.set(id, { fn, delay }); return id; },
    clearInterval: id => { timers.delete(id); }
  };
  vm.runInNewContext(source, context, { filename: 'app.js' });
  const root = { textContent: '' };
  directive.link({ $on: (name, callback) => { listeners.set(name, callback); } }, [root]);
  return { calls, views, elements, timers, stored, core, context, root,
    event: (name, value) => listeners.get(name)?.({}, value),
    advance: ms => { time += ms; },
    flush: () => new Promise(resolve => setImmediate(resolve))
  };
}

test('wrapper subscribes after renderer loads and keeps a bounded heartbeat', async () => {
  const h = harness();
  await h.flush();
  assert.equal(h.views.length, 1);
  assert.equal(h.calls.filter(call => call.includes('.subscribe(')).length, 1);
  assert.equal(h.timers.size, 1);
  const timer = [...h.timers.values()][0];
  assert.equal(timer.delay, 5000);
  h.advance(5000);
  timer.fn();
  assert.equal(h.calls.filter(call => call.includes('.subscribe(')).length, 2);
  assert.equal(h.calls.filter(call => call.includes('.requestMap(')).length, 1);
});

test('wrapper forwards live graph and frame packets to the model', async () => {
  const h = harness();
  await h.flush();
  const map = { level: 'test', revision: 2, roads: [] };
  const frame = { level: 'test', revision: 2, player: { x: 1, y: 2 } };
  h.event('UMinimapMap', map);
  h.event('UMinimapFrame', frame);
  assert.equal(h.views[0].map, map);
  assert.equal(h.views[0].frame, frame);
  assert.equal(h.views[0].frameTime, 10000);
});

test('wrapper forwards scenery details through the same established model', async () => {
  const h = harness();
  await h.flush();
  const details = { level: 'test', revision: 2, session: 'session-a', details: { tiles: [], terrain: null, pois: [] } };
  h.event('UMinimapDetails', details);
  assert.equal(h.views[0].details, details);
  assert.equal(h.views.length, 1);
});

test('detail events before the renderer loads do not create an orphan view', async () => {
  const h = harness({ lazy: true });
  assert.doesNotThrow(() => h.event('UMinimapDetails', { level: 'test', revision: 2, details: {} }));
  assert.equal(h.views.length, 0);
  assert.equal(h.calls.length, 0);
});

test('wrapper throttles missing-map recovery requests', async () => {
  const h = harness();
  await h.flush();
  for (let i = 0; i < 20; ++i) h.event('UMinimapFrame', { level: 'test', revision: 2 });
  assert.equal(h.calls.filter(call => call.includes('.requestMap(')).length, 1);
  h.advance(2000);
  h.event('UMinimapFrame', { level: 'test', revision: 2 });
  assert.equal(h.calls.filter(call => call.includes('.requestMap(')).length, 2);
});

test('removing app stops heartbeat, destroys renderer and unsubscribes the same client', async () => {
  const h = harness();
  await h.flush();
  const client = h.calls.find(call => call.includes('.subscribe(')).match(/\.subscribe\("([^"]+)"\)/)[1];
  h.event('$destroy');
  assert.equal(h.timers.size, 0);
  assert.equal(h.views[0].destroyed, true);
  assert.ok(h.calls.some(call => call.includes(`.unsubscribe("${client}")`)));
});

test('removing app before async script load cannot create an orphan subscription', async () => {
  const h = harness({ lazy: true });
  const script = h.elements.find(item => item.tag === 'script');
  assert.ok(script);
  h.event('$destroy');
  h.context.window.UniversalMinimap = h.core;
  script.onload();
  await h.flush();
  assert.equal(h.views.length, 0);
  assert.equal(h.timers.size, 0);
  assert.equal(h.calls.filter(call => call.includes('.subscribe(')).length, 0);
});

test('renderer load failure is visible instead of silently leaving a blank app', async () => {
  const h = harness({ lazy: true });
  const script = h.elements.find(item => item.tag === 'script');
  script.onerror();
  await h.flush();
  assert.match(h.root.textContent, /failed to load/i);
  assert.match(h.root.textContent, /Ctrl\+F5/);
  assert.equal(h.calls.length, 0);
});

test('user settings are persisted through the renderer change callback', async () => {
  const h = harness();
  await h.flush();
  const value = { range: 900, headingUp: false, traffic: true, trail: false, units: 'imperial' };
  h.views[0].options.onChange(value);
  assert.deepEqual(JSON.parse(h.stored.get('universalMinimap.settings.v1')), value);
});

test('renderer and styles respect BeamNG embedded UI path prefixes', () => {
  const h = harness({ lazy: true, httpBase: '/embedded-game' });
  assert.equal(h.elements.find(item => item.tag === 'script').src, '/embedded-game/ui/modules/apps/UniversalMinimap/core.js');
  assert.equal(h.elements.find(item => item.tag === 'link').href, '/embedded-game/ui/modules/apps/UniversalMinimap/app.css');
});

test('heartbeat does not restart a large graph transfer that is still making progress', async () => {
  const h = harness();
  await h.flush();
  const timer = [...h.timers.values()][0];
  h.views[0].model.pending = { revision: 4, parts: 600, chunks: new Map([[1, []]]) };
  h.advance(4900);
  h.event('UMinimapMap', { level: 'large-map', revision: 4, part: 299, parts: 600, roads: [[0, 0, 1, 1, 8, 1]] });
  h.advance(100);
  h.views[0].model.lastFrame = 15000;
  timer.fn();
  assert.equal(h.calls.filter(call => call.includes('.requestMap(')).length, 0);
  h.advance(6000);
  h.views[0].model.lastFrame = 21000;
  timer.fn();
  assert.equal(h.calls.filter(call => call.includes('.requestMap(')).length, 1, 'a stalled transfer should still be retried');
});
