'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { ZoomInput, View } = require('../mod/ui/modules/apps/UniversalMinimap/core.js');

function hub() {
  const listeners = [];
  const capture = options => typeof options === 'boolean' ? options : Boolean(options?.capture);
  return {
    listeners, activeElement: null,
    addEventListener(type, fn, options) { listeners.push({ type, fn, options, capture: capture(options) }); },
    removeEventListener(type, fn, options) {
      const index = listeners.findIndex(item => item.type === type && item.fn === fn && item.capture === capture(options));
      if (index !== -1) listeners.splice(index, 1);
    },
    dispatch(type, event = {}) { for (const item of listeners.slice()) if (item.type === type) item.fn(event); }
  };
}
function event(extra = {}) {
  return {
    defaultPrevented: false, prevented: 0, stopped: 0, target: null,
    preventDefault() { this.defaultPrevented = true; this.prevented++; },
    stopPropagation() { this.stopped++; },
    ...extra
  };
}
function setup(options = {}) {
  const document = hub(), window = hub(), zooms = [];
  const input = new ZoomInput(value => zooms.push(value), { document, window, ...options });
  return { document, window, zooms, input,
    down: extra => { const e = event(extra); document.dispatch('keydown', e); return e; },
    up: extra => { const e = event(extra); document.dispatch('keyup', e); return e; },
    wheel: extra => { const e = event(extra); document.dispatch('wheel', e); return e; }
  };
}
function editable(type = 'input') {
  return { isContentEditable: type === 'contenteditable', closest: () => type === 'contenteditable' ? null : {} };
}

test('bracket shortcuts zoom in the requested directions and consume handled keys', () => {
  const h = setup();
  const left = h.down({ key: '[', code: 'BracketLeft' });
  const right = h.down({ key: ']', code: 'BracketRight' });
  assert.deepEqual(h.zooms, [-1, 1]);
  assert.equal(left.defaultPrevented, true);
  assert.equal(right.defaultPrevented, true);
  h.input.destroy();
});

test('bracket key and code fallbacks both work without changing unrelated keys', () => {
  const h = setup();
  h.down({ key: '[' });
  h.down({ code: 'BracketRight' });
  const unrelated = h.down({ key: 'w', code: 'KeyW' });
  assert.deepEqual(h.zooms, [-1, 1]);
  assert.equal(unrelated.defaultPrevented, false);
  h.input.destroy();
});

test('holding 2 gates document-wheel zoom and releasing it restores normal scrolling', () => {
  const h = setup();
  assert.equal(h.wheel({ deltaY: -120 }).defaultPrevented, false);
  const hold = h.down({ key: '2', code: 'Digit2' });
  const inside = h.wheel({ deltaY: -120 });
  const outside = h.wheel({ deltaY: 120 });
  assert.equal(hold.defaultPrevented, true);
  assert.equal(inside.defaultPrevented, true);
  assert.equal(outside.stopped, 1);
  assert.deepEqual(h.zooms, [1, -1]);
  h.up({ key: '2', code: 'Digit2' });
  assert.equal(h.wheel({ deltaY: -120 }).defaultPrevented, false);
  assert.deepEqual(h.zooms, [1, -1]);
  h.input.destroy();
});

test('zero, nonfinite, and horizontal-only wheel events cannot change zoom', () => {
  const h = setup();
  h.down({ code: 'Digit2' });
  for (const deltaY of [0, NaN, Infinity, -Infinity, undefined]) {
    const e = h.wheel({ deltaY, deltaX: 100 });
    assert.equal(e.defaultPrevented, false);
  }
  assert.deepEqual(h.zooms, []);
  h.input.destroy();
});

test('modified keyboard and wheel chords stay available to other controls', () => {
  for (const modifier of ['ctrlKey', 'altKey', 'metaKey', 'shiftKey']) {
    const h = setup();
    assert.equal(h.down({ key: ']', [modifier]: true }).defaultPrevented, false);
    h.down({ key: '2', [modifier]: true });
    assert.equal(h.input.held, false);
    h.down({ key: '2' });
    assert.equal(h.wheel({ deltaY: -120, [modifier]: true }).defaultPrevented, false);
    assert.deepEqual(h.zooms, []);
    h.input.destroy();
  }
});

test('editable event targets and active fields block shortcuts without consuming text input', () => {
  for (const fieldType of ['input', 'textarea', 'select', 'textbox', 'contenteditable']) {
    const h = setup();
    const target = editable(fieldType);
    assert.equal(h.down({ key: ']', target }).defaultPrevented, false);
    h.down({ key: '2', target });
    assert.equal(h.input.held, false);
    h.down({ key: '2' });
    assert.equal(h.wheel({ deltaY: -120, target }).defaultPrevented, false);
    h.document.activeElement = target;
    assert.equal(h.down({ key: '[' }).defaultPrevented, false);
    assert.equal(h.wheel({ deltaY: 120 }).defaultPrevented, false);
    assert.deepEqual(h.zooms, []);
    h.input.destroy();
  }
});

test('keyup, Escape, focus loss and page visibility changes cannot leave the modifier stuck', () => {
  const h = setup();
  const releases = [
    () => h.up({ code: 'Digit2', target: editable() }),
    () => h.down({ key: 'Escape' }),
    () => h.up({ key: 'Escape' }),
    () => h.window.dispatch('blur'),
    () => h.document.dispatch('visibilitychange')
  ];
  for (const release of releases) {
    h.down({ key: '2' });
    assert.equal(h.input.held, true);
    release();
    assert.equal(h.input.held, false);
    assert.equal(h.wheel({ deltaY: -1 }).defaultPrevented, false);
  }
  assert.deepEqual(h.zooms, []);
  h.input.destroy();
});

test('native binding mode bypasses DOM input so one physical control cannot zoom twice', () => {
  const h = setup({ nativeBindings: true });
  assert.equal(h.down({ key: ']' }).defaultPrevented, false);
  assert.equal(h.down({ key: '2' }).defaultPrevented, false);
  assert.equal(h.wheel({ deltaY: -120 }).defaultPrevented, false);
  assert.deepEqual(h.zooms, []);
  h.input.nativeZoom(5);
  h.input.nativeZoom(-3);
  assert.deepEqual(h.zooms, [1, -1]);
  h.input.destroy();
});

test('native zoom still respects focused text fields and ignores invalid directions', () => {
  const h = setup({ nativeBindings: true });
  for (const value of [0, NaN, Infinity, undefined, '1']) h.input.nativeZoom(value);
  h.document.activeElement = editable();
  h.input.nativeZoom(1);
  h.input.nativeZoom(-1);
  assert.deepEqual(h.zooms, []);
  h.document.activeElement = null;
  h.input.nativeZoom(1);
  assert.deepEqual(h.zooms, [1]);
  h.input.destroy();
});

test('focus loss and teardown release native modifiers even when DOM keys are bypassed', () => {
  let releases = 0;
  const h = setup({ nativeBindings: true, onRelease: () => { releases++; } });
  h.window.dispatch('blur');
  h.document.dispatch('visibilitychange');
  assert.equal(releases, 2);
  h.input.destroy();
  assert.equal(releases, 3);
  h.window.dispatch('blur');
  h.document.dispatch('visibilitychange');
  assert.equal(releases, 3);
});

test('destroy removes all registered listeners and clears held-key state', () => {
  const h = setup();
  const wheel = h.document.listeners.find(item => item.type === 'wheel');
  assert.equal(wheel.capture, true);
  assert.equal(wheel.options.passive, false);
  h.down({ key: '2' });
  h.input.destroy();
  assert.equal(h.document.listeners.length, 0);
  assert.equal(h.window.listeners.length, 0);
  assert.equal(h.input.held, false);
  h.down({ key: ']' });
  h.wheel({ deltaY: -120 });
  assert.deepEqual(h.zooms, []);
});

test('already-consumed input cannot trigger a second global zoom action', () => {
  const h = setup();
  h.down({ key: ']', defaultPrevented: true });
  h.down({ key: '2' });
  h.wheel({ deltaY: -120, defaultPrevented: true });
  assert.deepEqual(h.zooms, []);
  h.input.destroy();
});

test('held-2 wheel over the map changes the actual View range only once', t => {
  const document = hub(), window = hub(), mapElement = hub(), fields = new Map();
  let view;
  const previous = new Map(['document', 'window', 'requestAnimationFrame', 'cancelAnimationFrame'].map(name => [name, Object.getOwnPropertyDescriptor(global, name)]));
  Object.assign(global, { document, window, requestAnimationFrame: () => 123, cancelAnimationFrame: () => {} });
  t.after(() => {
    try { if (view) view.destroy(); }
    finally { for (const [name, descriptor] of previous) { if (descriptor) Object.defineProperty(global, name, descriptor); else delete global[name]; } }
  });
  const root = Object.assign(hub(), {
    classList: { add() {}, toggle() {} },
    querySelector(selector) {
      if (selector === 'canvas') return { getContext: () => ({}) };
      if (selector === '.umm-map') return mapElement;
      if (!fields.has(selector)) fields.set(selector, { style: {}, setAttribute() {} });
      return fields.get(selector);
    }
  });
  let saves = 0, releases = 0;
  view = new View(root, { onChange: () => { saves++; }, onRelease: () => { releases++; } });
  const initial = view.model.settings.range;
  document.dispatch('keydown', event({ key: '2', code: 'Digit2' }));
  const scroll = event({ deltaY: -120, target: mapElement });
  document.dispatch('wheel', scroll);
  // Deliberately invoke the local listener even though propagation is stopped:
  // its defaultPrevented guard protects against synthetic duplicate dispatch too.
  mapElement.dispatch('wheel', scroll);
  assert.ok(Math.abs(view.model.settings.range - initial / 1.35) < 1e-8);
  assert.equal(saves, 1);
  assert.equal(scroll.defaultPrevented, true);
  window.dispatch('blur');
  assert.equal(releases, 1);
  assert.equal(view.zoomInput.held, false);
});
