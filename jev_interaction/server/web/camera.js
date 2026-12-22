// Opt-in browser camera capture with a RAM-only rolling buffer (~5 FPS, 8 s / 42 frames) and
// 80x45 grayscale change pre-filtering. Still frames never leave the browser: only motion-triggered
// glimpses (<=6 frames) or server-requested pulls (focus <=9, detail <=3, presence 1) are uploaded,
// keeping the 200 ms PCM audio stream free of video bandwidth contention.
(function (root) {
  'use strict';

  const INTERVAL_MS = 200;
  const MAX_EDGE = 640;
  const MAX_BYTES = 96000;
  const RETENTION_MS = 8000;
  const MAX_FRAMES = 42;
  const GRAY_W = 80;
  const GRAY_H = 45;
  const MOTION_SETTLE_MS = 800;
  const COOLDOWN_MS = 8000;
  const HEARTBEAT_MS = 1000;
  const ACTIVE_AGES_MS = [2800, 2200, 1600, 1000, 500, 0];
  const PASSIVE_AGES_MS = [7600, 5400, 3800, 2600, 1800, 1200, 800, 400, 0];

  function grayChanged(prev, next) {
    if (!prev || !next || prev.length !== next.length) return false;
    let changed = 0;
    for (let i = 0; i < next.length; i++) {
      if (Math.abs(next[i] - prev[i]) > 20) changed++;
    }
    return changed > Math.floor(next.length / 20);
  }

  function createBuffer(opts) {
    const cfg = Object.assign({
      retentionMs: RETENTION_MS,
      maxFrames: MAX_FRAMES,
      motionSettleMs: MOTION_SETTLE_MS,
      cooldownMs: COOLDOWN_MS,
    }, opts || {});

    let frames = [];
    let gray = null;
    let baselineAt = 0;
    let revision = 0;
    let motionAt = 0;
    let nextGlimpseAt = 0;

    function prune(now) {
      while (frames.length && (frames.length > cfg.maxFrames || now - frames[0].at > cfg.retentionMs)) {
        frames.shift();
      }
    }

    function push(jpeg, grayGrid, now, rotation) {
      let revisionBumped = false;
      if (grayGrid && gray && grayChanged(gray, grayGrid)) {
        revision++;
        revisionBumped = true;
        if (!motionAt && now >= nextGlimpseAt) motionAt = now;
      }
      if (grayGrid && (!gray || now - baselineAt >= 1000 || motionAt)) {
        gray = grayGrid;
        baselineAt = now;
      }
      frames.push({ at: now, jpeg, rotation: rotation || 0, revision });
      prune(now);
      return { revision, revisionBumped };
    }

    function sample(ages, now, limit) {
      prune(now);
      if (!frames.length) return [];
      const out = [];
      let idx = 0;
      for (const targetAge of ages) {
        while (idx < frames.length - 1 && (now - frames[idx].at) > targetAge) idx++;
        if (idx >= frames.length) break;
        const actualAge = Math.max(0, Math.round(now - frames[idx].at));
        if (targetAge > 0 && targetAge - actualAge > 300) continue;
        out.push({ jpeg: frames[idx].jpeg, age_ms: actualAge, rotation: frames[idx].rotation });
        idx++;
      }
      if (limit && out.length > limit) return out.slice(out.length - limit);
      return out;
    }

    function takeActive(now) {
      prune(now);
      if (!motionAt || now - motionAt < cfg.motionSettleMs || frames.length < 3) return null;
      motionAt = 0;
      nextGlimpseAt = now + cfg.cooldownMs;
      const picked = sample(ACTIVE_AGES_MS, now, 6);
      return picked.length ? { mode: 'glimpse', revision, frames: picked } : null;
    }

    function pull(mode, maxFrames, now) {
      prune(now);
      if (!frames.length) return { mode: mode || 'focus', revision, frames: [] };
      if (mode === 'presence') {
        const last = frames[frames.length - 1];
        return {
          mode: 'presence',
          revision,
          frames: [{ jpeg: last.jpeg, age_ms: Math.max(0, Math.round(now - last.at)), rotation: last.rotation }],
        };
      }
      const limit = Math.max(1, Math.min(9, maxFrames || (mode === 'detail' ? 3 : 9)));
      motionAt = 0;
      return { mode: mode || 'focus', revision, frames: sample(PASSIVE_AGES_MS, now, limit) };
    }

    function clear() {
      frames = [];
      gray = null;
      baselineAt = 0;
      motionAt = 0;
      nextGlimpseAt = 0;
    }

    return {
      push,
      takeActive,
      pull,
      clear,
      revision: () => revision,
      size: () => frames.length,
    };
  }

  // ---------- browser capture runtime ----------
  let stream = null;
  let timer = null;
  let canvas = null;
  let grayCanvas = null;
  let buffer = null;
  let lastHeartbeatAt = 0;

  function sampleGray(video) {
    if (!grayCanvas) {
      grayCanvas = document.createElement('canvas');
      grayCanvas.width = GRAY_W;
      grayCanvas.height = GRAY_H;
    }
    const gctx = grayCanvas.getContext('2d', { willReadFrequently: true });
    gctx.drawImage(video, 0, 0, GRAY_W, GRAY_H);
    const data = gctx.getImageData(0, 0, GRAY_W, GRAY_H).data;
    const out = new Uint8Array(GRAY_W * GRAY_H);
    for (let i = 0; i < out.length; i++) {
      out[i] = Math.round(0.299 * data[i * 4] + 0.587 * data[i * 4 + 1] + 0.114 * data[i * 4 + 2]);
    }
    return out;
  }

  function encodeJpeg(video) {
    if (!canvas) canvas = document.createElement('canvas');
    const scale = Math.min(1, MAX_EDGE / Math.max(video.videoWidth, video.videoHeight));
    const w = Math.max(16, Math.round(video.videoWidth * scale));
    const h = Math.max(16, Math.round(video.videoHeight * scale));
    canvas.width = w;
    canvas.height = h;
    canvas.getContext('2d').drawImage(video, 0, 0, w, h);
    let dataUrl = canvas.toDataURL('image/jpeg', 0.72);
    let b64 = dataUrl.split(',')[1] || '';
    if (b64.length * 0.75 > MAX_BYTES) {
      dataUrl = canvas.toDataURL('image/jpeg', 0.52);
      b64 = dataUrl.split(',')[1] || '';
    }
    if (!b64 || b64.length * 0.75 > MAX_BYTES) return '';
    return b64;
  }

  async function start(videoEl, callbacks) {
    stop(videoEl);
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error('camera_unavailable');
    }
    stream = await navigator.mediaDevices.getUserMedia({
      video: { width: { ideal: MAX_EDGE }, height: { ideal: 360 }, facingMode: 'user' },
      audio: false,
    });
    videoEl.srcObject = stream;
    try { await videoEl.play(); } catch (e) { /* autoplay handled by playsinline muted */ }

    const cb = typeof callbacks === 'function' ? { onGlimpse: callbacks } : (callbacks || {});
    buffer = createBuffer();
    lastHeartbeatAt = 0;

    timer = setInterval(() => {
      if (!videoEl || !videoEl.videoWidth || videoEl.readyState < 2 || !buffer) return;
      const now = performance.now();
      const b64 = encodeJpeg(videoEl);
      if (!b64) return;
      const grid = sampleGray(videoEl);
      const { revision, revisionBumped } = buffer.push(b64, grid, now, 0);
      if (cb.onStatus && (revisionBumped || now - lastHeartbeatAt >= HEARTBEAT_MS)) {
        lastHeartbeatAt = now;
        cb.onStatus({ revision });
      }
      const glimpse = buffer.takeActive(now);
      if (glimpse && cb.onGlimpse) cb.onGlimpse(glimpse);
    }, INTERVAL_MS);
    return true;
  }

  function pull(mode, maxFrames) {
    if (!buffer) return { mode: mode || 'focus', revision: 0, frames: [] };
    return buffer.pull(mode, maxFrames, performance.now());
  }

  function stop(videoEl) {
    if (timer) { clearInterval(timer); timer = null; }
    if (buffer) { buffer.clear(); buffer = null; }
    lastHeartbeatAt = 0;
    if (stream) {
      stream.getTracks().forEach((tr) => tr.stop());
      stream = null;
    }
    if (videoEl) { videoEl.srcObject = null; }
  }

  function active() {
    return !!(stream && stream.getVideoTracks().some((tr) => tr.readyState === 'live'));
  }

  const api = { start, stop, active, pull, createBuffer, grayChanged, ACTIVE_AGES_MS, PASSIVE_AGES_MS };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (root) root.JevCamera = api;
})(typeof window !== 'undefined' ? window : null);
