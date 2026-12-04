'use strict';

const byId = (id) => document.getElementById(id);
const labels = { running: '运行中', waiting: '等待回复', done: '已完成', failed: '失败', empty: '无结果', stopped: '已停止' };
const tasks = new Map();
const summaries = new Map();
let profiles = [];
let call = null;

function notice(text) {
  byId('notice').textContent = text;
  byId('notice').hidden = !text;
}

function status(text) {
  byId('status').textContent = text;
}

function controls() {
  byId('start').disabled = !!call || !profiles.length;
  byId('profile').disabled = !!call || !profiles.length;
  byId('end').disabled = !call;
  byId('pause').disabled = !call?.ready;
  byId('mic').disabled = !call?.stream;
  byId('pause').textContent = call?.paused ? '恢复 Jev' : '暂停 Jev';
  byId('pause').setAttribute('aria-pressed', String(!!call?.paused));
  byId('mic').textContent = call?.muted ? '开启麦克风' : '关闭麦克风';
  byId('mic').setAttribute('aria-pressed', String(!!call?.muted));
}

function send(active, event) {
  if (active.socket?.readyState === WebSocket.OPEN) active.socket.send(JSON.stringify(event));
}

function closeCall(active, reason = '通话已结束') {
  if (active !== call) return;
  call = null;
  if (active.current) active.current.audio.pause();
  for (const audio of active.backchannels) audio.pause();
  active.socket?.close();
  active.stream?.getTracks().forEach((track) => track.stop());
  active.context?.close().catch(() => {});
  byId('resume').hidden = true;
  status(reason);
  controls();
}

function playNext(active) {
  if (active !== call || active.current) return;
  const line = active.queue.shift();
  if (!line) {
    send(active, { type: 'playback', state: 'idle' });
    return;
  }
  const audio = new Audio(line.audio);
  const current = { line, audio };
  active.current = current;
  audio.onplaying = () => {
    if (active.current !== current || call !== active) return;
     byId('resume').hidden = true;
    send(active, { type: 'playback', state: 'playing' });
  };
  audio.onended = () => {
    if (active.current !== current) return;
    if (active.heardGen !== line.gen) active.heard = [];
    active.heardGen = line.gen;
    active.heard.push(line.text);
    active.current = null;
    playNext(active);
  };
  audio.onerror = () => {
    if (active.current !== current || call !== active) return;
    notice('这句语音播放失败。');
    active.current = null;
    playNext(active);
  };
  audio.play().catch(() => {
    if (active.current !== current || call !== active) return;
    byId('resume').hidden = false;
    notice('浏览器暂时阻止了播放。');
  });
}

function interrupt(active, gen) {
  const current = active.current;
  const heard = active.heardGen === gen ? [...active.heard] : [];
  if (current?.line.gen === gen && Number.isFinite(current.audio.duration) && current.audio.duration > 0) {
    const portion = Math.min(1, current.audio.currentTime / current.audio.duration);
    const chars = [...current.line.text];
    heard.push(chars.slice(0, Math.floor(chars.length * portion)).join(''));
  }
  active.current = null;
  current?.audio.pause();
  for (const audio of active.backchannels) audio.pause();
  active.backchannels.clear();
  active.queue.length = 0;
  byId('resume').hidden = true;
  send(active, { type: 'heard', gen, text: heard.filter(Boolean).join('\n') });
  send(active, { type: 'playback', state: 'idle' });
}

function bubble(kind, title, text) {
  const row = document.createElement('li');
  row.className = `bubble ${kind}`;
  const label = document.createElement('strong');
  label.textContent = title;
  const body = document.createElement('p');
  body.textContent = text;
  row.append(label, body);
  byId('conversation').append(row);
  row.scrollIntoView({ block: 'nearest' });
  return body;
}

function resultBubble(id) {
  if (!summaries.has(id)) summaries.set(id, bubble('result', `Jev 整理 · #${id}`, 'Jev 正在整理返回结果…'));
  return summaries.get(id);
}

function taskRow(id) {
  let row = tasks.get(id);
  if (!row) {
    row = document.createElement('li');
    row.titleLine = document.createElement('div');
    row.titleLine.className = 'task-title';
    row.body = document.createElement('p');
    row.body.className = 'task-value';
    row.raw = document.createElement('details');
    const label = document.createElement('summary');
    label.textContent = '查看实际命令与原始返回';
    row.terminal = document.createElement('pre');
    row.result = document.createElement('pre');
    row.raw.append(label, row.terminal, row.result);
    row.raw.hidden = true;
    row.append(row.titleLine, row.body, row.raw);
    tasks.set(id, row);
    byId('tasks').prepend(row);
  }
  return row;
}

function renderTask(task) {
  const row = taskRow(task.id);
  row.titleLine.textContent = `#${task.id} · ${labels[task.status] || task.status}`;
  row.body.textContent = [task.about, task.question || task.progress].filter(Boolean).join('\n');
  if (typeof task.result === 'string') {
    row.result.textContent = `Codex 返回：\n${task.result}`;
    row.raw.hidden = false;
    resultBubble(task.id);
  }
  byId('empty').hidden = true;
  byId('count').textContent = `${tasks.size} 个任务`;
}

function receive(active, event) {
  switch (event.type) {
    case 'workspace':
      byId('workspace').textContent = `工作目录  ${event.cwd}`;
      active.ready = true;
      controls();
      status('已连接');
      break;
    case 'user':
      if (!active.userDraft) active.userDraft = bubble('user', '你', event.text);
      else active.userDraft.textContent = event.text;
      if (!event.partial) active.userDraft = null;
      break;
    case 'line': {
      active.userDraft = null;
      if (active.replyGen !== event.gen) {
        active.replyGen = event.gen;
        active.replyText = bubble('reply', 'Jev', event.text);
      } else {
        active.replyText.textContent += '\n' + event.text;
      }
      if (!active.paused) {
        active.queue.push(event);
        playNext(active);
      }
      break;
    }
    case 'listen': {
      if (active.paused) break;
      const audio = new Audio(event.audio);
      active.backchannels.add(audio);
      const forget = () => active.backchannels.delete(audio);
      audio.onended = audio.onerror = forget;
      audio.play().catch(forget);
      break;
    }
    case 'task_preview':
      active.userDraft = null;
      bubble('preview', `Jev 理解 · #${event.id}`, event.about);
      requestAnimationFrame(() => requestAnimationFrame(() => {
        if (active === call && !active.paused) send(active, { type: 'preview_rendered', id: event.id });
      }));
      break;
    case 'task':
      renderTask(event);
      break;
    case 'task_command': {
      const row = taskRow(event.id);
      const truncated = event.truncated ? '（输出仅显示末尾）\n' : '';
      row.terminal.textContent += `命令：${event.command}\n退出码：${event.exit_code ?? '未知'}\n${truncated}${event.output}\n\n`;
      row.raw.hidden = false;
      break;
    }
    case 'task_summary':
      resultBubble(event.id).textContent = event.text || 'Jev 暂时无法整理。任务详情中仍可查看 Codex 返回。';
      break;
    case 'workbench_pause':
      active.paused = event.paused;
      controls();
      status(active.paused ? 'Jev 已暂停 · 已派任务继续' : '已连接');
      break;
    case 'stop':
      if (active.current && event.gen != null && active.current.line.gen > event.gen) break;
      interrupt(active, event.gen);
      break;
    case 'finish_line':
      active.queue = active.queue.filter((line) => line.gen > event.gen);
      break;
    case 'sleep':
      if (!active.paused) status('休眠 · 开口唤醒');
      break;
    case 'wake':
    case 'ready':
      if (!active.paused) status('已连接');
      break;
    case 'queue':
      status(`等待通话 · 前方 ${event.ahead} 位`);
      break;
    case 'error':
    case 'busy':
      notice(event.text || '语音服务发生错误。');
      break;
    case 'hangup':
      closeCall(active);
      break;
  }
}

async function connect() {
  if (call) return;
  const profile = profiles.find((item) => item.id === byId('profile').value);
  if (!profile) return;
  const active = { queue: [], current: null, heard: [], backchannels: new Set() };
  call = active;
  controls();
  notice('');
  status('正在连接');
  byId('workspace').textContent = '工作目录由服务端配置，通话连接后显示。';
  byId('conversation').replaceChildren();
  summaries.clear();
  byId('tasks').replaceChildren();
  tasks.clear();
  byId('empty').hidden = false;
  byId('count').textContent = '0 个任务';
  try {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error('请从本机 HTTP 或 HTTPS 页面打开，才能使用麦克风。');
    active.context = new AudioContext({ sampleRate: 16000 });
    await active.context.resume();
    active.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 } });
    if (active !== call) {
      active.stream.getTracks().forEach((track) => track.stop());
      return;
    }
    controls();
    await active.context.audioWorklet.addModule('/codex-voice-mic.js');
    if (active !== call) return;
    const socket = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
    active.socket = socket;
    socket.onopen = () => send(active, { type: 'start', workbench: 'codex', profile: profile.id, language: profile.language });
    socket.onmessage = ({ data }) => {
      if (call === active && typeof data === 'string') receive(active, JSON.parse(data));
    };
    socket.onclose = () => closeCall(active);
    socket.onerror = () => notice('无法连接本机 Jev 服务。');
    const microphone = active.context.createMediaStreamSource(active.stream);
    const worklet = new AudioWorkletNode(active.context, 'jev-microphone', { numberOfOutputs: 0 });
    worklet.port.onmessage = ({ data }) => {
      if (!active.paused && socket.readyState === WebSocket.OPEN && socket.bufferedAmount < 128000) socket.send(data);
    };
    microphone.connect(worklet);
    active.microphone = microphone;
    active.worklet = worklet;
  } catch (error) {
    if (active !== call) return;
    notice(error.message || '无法启动麦克风。');
    closeCall(active, '连接失败');
  }
}

byId('start').addEventListener('click', connect);
byId('end').addEventListener('click', () => { if (call) closeCall(call); });
byId('mic').addEventListener('click', () => {
  if (!call?.stream) return;
  call.muted = !call.muted;
  for (const track of call.stream.getAudioTracks()) track.enabled = !call.muted;
  controls();
});
byId('pause').addEventListener('click', () => {
  const active = call;
  if (!active?.ready) return;
  active.paused = !active.paused;
  active.userDraft = null;
  controls();
  send(active, { type: 'workbench_pause', paused: active.paused });
});
byId('resume').addEventListener('click', () => {
  call?.current?.audio.play().then(() => notice('')).catch(() => notice('播放仍被阻止，请检查浏览器权限。'));
});

fetch('/api/profiles').then((response) => {
  if (!response.ok) throw new Error();
  return response.json();
}).then((items) => {
  const desk = { id: 'pet_zh', language: 'zh', name: '阿黄' };
  profiles = [desk, ...items.filter((item) => item.id !== desk.id)];
  for (const item of profiles) byId('profile').add(new Option(item.name, item.id));
  byId('profile').value = 'pet_zh';
  controls();
}).catch(() => notice('读取语音角色失败，请确认 Jev 服务已启动。'));
