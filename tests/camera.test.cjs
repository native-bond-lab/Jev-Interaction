'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createBuffer, grayChanged } = require('../jev_interaction/server/web/camera.js');

function makeGray(fill, boxFill) {
  const arr = new Uint8Array(80 * 45).fill(fill);
  if (boxFill != null) {
    for (let y = 5; y < 35; y++) {
      for (let x = 10; x < 60; x++) arr[y * 80 + x] = boxFill;
    }
  }
  return arr;
}

test('grayChanged ignores static frames and detects >5% local change', () => {
  const a = makeGray(50);
  const b = makeGray(50);
  const c = makeGray(50, 220);
  assert.equal(grayChanged(a, b), false);
  assert.equal(grayChanged(a, c), true);
});

test('createBuffer holds <=8s / 42 frames, bumps revision during cooldown, and samples active/passive pulls', () => {
  const buf = createBuffer();
  const still = makeGray(60);
  const moved = makeGray(60, 230);

  // Static frames do not trigger active glimpse
  buf.push('f0', still, 1000);
  buf.push('f1', still, 1200);
  buf.push('f2', still, 1400);
  assert.equal(buf.revision(), 0);
  assert.equal(buf.takeActive(1400), null);

  // Motion bumps revision; waits 800 ms settle before active glimpse
  const r = buf.push('f3', moved, 1600);
  assert.equal(r.revisionBumped, true);
  assert.equal(r.revision, 1);
  assert.equal(buf.takeActive(2000), null);

  buf.push('f4', moved, 2200);
  buf.push('f5', moved, 2500);
  const glimpse = buf.takeActive(2500);
  assert.ok(glimpse);
  assert.equal(glimpse.mode, 'glimpse');
  assert.equal(glimpse.revision, 1);
  assert.ok(glimpse.frames.length >= 1 && glimpse.frames.length <= 6);
  // Oldest first (descending age_ms)
  for (let i = 1; i < glimpse.frames.length; i++) {
    assert.ok(glimpse.frames[i - 1].age_ms >= glimpse.frames[i].age_ms);
  }

  // During 8 s cooldown, scene change still bumps revision without firing another glimpse
  const r2 = buf.push('f6', still, 3000);
  assert.equal(r2.revisionBumped, true);
  assert.equal(r2.revision, 2);
  buf.push('f7', still, 4000);
  assert.equal(buf.takeActive(4000), null);

  // Presence pull returns exactly 1 latest frame
  const pres = buf.pull('presence', 1, 4100);
  assert.equal(pres.frames.length, 1);
  assert.equal(pres.frames[0].jpeg, 'f7');
  assert.equal(pres.frames[0].age_ms, 100);

  // Detail pull caps at 3 frames; focus pull returns up to 9
  for (let i = 0; i < 45; i++) {
    buf.push(`p${i}`, still, 5000 + i * 200);
  }
  assert.ok(buf.size() <= 42);
  const detail = buf.pull('detail', 3, 14000);
  assert.ok(detail.frames.length >= 1 && detail.frames.length <= 3);
  const focus = buf.pull('focus', 9, 14000);
  assert.ok(focus.frames.length >= 6 && focus.frames.length <= 9);

  // Clear wipes all frames from RAM
  buf.clear();
  assert.equal(buf.size(), 0);
  assert.deepEqual(buf.pull('focus', 9, 14500).frames, []);
});
