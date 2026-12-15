// DeepSeek Harness's side of voice interaction (docs/harness.md).
//
// /interaction            the user talks to the computer; what they ask for comes to this session as a prompt, and
//                         the companion says how it is going and when it is done
// /interaction stop       ends it
// /interaction set A=B    the first time: what the user chooses (the fast model that talks, the speech providers) and
//                         their keys. A command is never sent to the model and this one is not written to the session
//                         log, so a key can be given here
//
// The plugin starts the call server (`jev-interaction serve`: a free port, the call on the computer's own microphone
// and speakers), joins its hub, and speaks the hub's small protocol (jev_interaction/harness.py): prompts in with
// followup() and steer(), turns, tools and approvals out. The talking is done on the harness's own model: the call
// server asks for each reply (`talk`) and the plugin writes it with ctx.llm.stream on the fast model the user chose
// (JEV_FAST_MODEL, as provider/model). The session they work in keeps its own.
import { spawn, spawnSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import fs from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'

export const name = 'jev-interaction'
export const inject = ['commands', 'agents', 'llm']

const HARNESS = 'DeepSeek Harness'
const HOME = process.env.JEV_HOME || path.join(os.homedir(), '.jev-interaction')
const PLACES = [process.env.JEV_INTERACTION_BIN, 'jev-interaction', path.join(os.homedir(), '.local/bin/jev-interaction'),
  '/opt/homebrew/bin/jev-interaction', '/usr/local/bin/jev-interaction'].filter(Boolean)

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const freePort = () => new Promise((resolve, reject) => {
  const s = net.createServer()
  s.once('error', reject)
  s.listen(0, '127.0.0.1', () => { const { port } = s.address(); s.close(() => resolve(port)) })
})
const get = (origin, at) => fetch(origin + at, { signal: AbortSignal.timeout(3000) }).then((r) => (r.ok ? r.json() : null)).catch(() => null)
const textOf = (message) => (message?.content ?? []).filter((b) => b.type === 'text').map((b) => b.text).join('\n').trim()
// Messages as the harness keeps them (an id, a role, content blocks, who it is from), made here so the plugin needs no
// package of the harness's to be found beside it: installed with `dsh plugin add`, it is a link to wherever it lives.
const message = (role, text, source) => Object.freeze({ id: randomUUID(), role, content: [{ type: 'text', text }], source })
const user = (text) => message('user', text, { kind: 'user' })

/** A tool call in a few words, for the voice to say how far the work has got. */
function doing(tool, raw) {
  let a = {}
  try { a = JSON.parse(raw || '{}') } catch { /* arguments as the model wrote them: not always JSON yet */ }
  const file = path.basename(String(a.path || a.file_path || a.file || ''))
  if (/bash|shell|exec|run/i.test(tool)) return `running: ${String(a.description || a.command || a.cmd || '').slice(0, 80)}`
  if (/edit|write|patch/i.test(tool)) return file ? `editing ${file}` : 'editing a file'
  if (/read/i.test(tool)) return file ? `reading ${file}` : 'reading'
  if (/grep|glob|search|find/i.test(tool)) return `searching for ${String(a.pattern || a.query || '').slice(0, 60)}`
  if (/web|fetch/i.test(tool)) return 'looking something up on the web'
  return `using ${tool}`
}

// A permission prompt is told to the user by voice. It is answered where it always is, on the harness's own screen;
// the call server also passes back a spoken allow / deny (`answer`), and whichever comes first is the answer. With
// JEV_VOICE_APPROVALS=0 no `answer` ever arrives and the screen alone decides.
export function approval(s, tell, req, next) {
  const id = String(req.callId || 'permission')
  tell({ type: 'ask', id, text: `${HARNESS} asks to use ${req.toolName}${req.reason ? ': ' + req.reason : ''}` })
  const spoken = new Promise((resolve) => s.asks.set(id, resolve))
    .then((behavior) => (behavior === 'allow' ? 'allowed-once' : 'rejected'))
  return Promise.race([Promise.resolve(next()), spoken]).finally(() => s.asks.delete(id))
}

// Keys are kept in the harness's own credential store (ctx.credentials, `$DSH_HOME/.credentials.yaml`) when it has
// one, by the name of the setting, and handed to the call server in its environment when it starts. A harness without
// the store keeps them as before, in ~/.jev-interaction/.env.
const SECRET = /KEY|TOKEN|SECRET|PASSWORD/
const KEYS = ['JUDGE_API_KEY', 'LLM_API_KEY', 'ASR_API_KEY', 'TTS_API_KEY', 'DOUBAO_ACCESS_TOKEN',
  'JEV_API_KEY', 'ELEVENLABS_API_KEY', 'DASHSCOPE_API_KEY', 'DOUBAO_API_KEY']      // the last four: names they had before

export function splitSecrets(pairs) {
  return [pairs.filter(([k]) => SECRET.test(k)), pairs.filter(([k]) => !SECRET.test(k))]
}

export async function secretEnv(credentials, names = KEYS) {
  const env = {}
  for (const name of credentials ? names : []) {
    const value = (await Promise.resolve(credentials.resolve(name)).catch(() => undefined))?.value
    if (value) env[name] = value
  }
  return env
}

export function mapSessionEvent(event, state) {
  const data = event?.data || {}
  // Whose turn it is: one the voice pushed, or one the user typed in the harness themself. The harness says a turn
  // began without its text; the text comes as a user message, ours when it carries an id we sent. The two may come
  // in either order, so a typed message is kept for the turn about to start, or told at once to one already open.
  if (event?.type === 'user/message') {
    if (data.source?.kind !== 'user' || state.sent?.has(data.id)) return []
    const typed = { type: 'turn_start', text: textOf(data).slice(0, 2000), ours: false }
    if (state.open) return [typed]
    state.typed = typed
    return []
  }
  if (event?.type === 'turn/start') {
    state.last = ''
    state.open = true
    const typed = state.typed
    state.typed = null
    return [typed || { type: 'turn_start', text: '', ours: true }]
  }
  if (event?.type === 'tool/call') {
    state.last = ''
    return [{ type: 'progress', text: doing(data.name, data.arguments) }]
  }
  if (event?.type === 'tool/result') {
    return [{ type: 'tool_done', ...(data.error ? { failed: true } : {}) }]
  }
  if (event?.type === 'assistant/message') {
    const said = textOf(data.message)
    if (!said || data.interrupted) return []
    state.last = said
    return [{ type: 'update', text: said.slice(0, 2000) }]
  }
  if (event?.type === 'turn/end') {
    const why = data.reason
    const error = why?.kind === 'error' ? why.error?.message || 'the turn failed'
      : why?.kind && why.kind !== 'completed' ? `the turn ended early (${why.kind})` : ''
    state.open = false
    return [{ type: 'turn_end', text: state.last, ...(error ? { error } : {}) }]
  }
  return []
}

export function stopServer(child) {
  if (!child) return
  if (process.platform === 'win32') {
    const killed = spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], {
      stdio: 'ignore', windowsHide: true, timeout: 5000,
    })
    if (killed.error || killed.status !== 0) {
      try { child.kill() } catch { /* gone already */ }
    }
    return
  }
  try { process.kill(-child.pid, 'SIGTERM') } catch { try { child.kill('SIGTERM') } catch { /* gone already */ } }
}

export async function selectHarness(origin, text) {
  const health = await get(origin, '/api/health')
  const id = text.trim()
  if (!id) {
    const links = health?.harness || []
    if (!links.length) return { kind: 'success', text: 'No harness sessions are connected yet.' }
    const lines = links.map((link) => `${link.id}  ${link.harness}  ${link.cwd}${link.bound ? '  (selected)' : ''}`)
    return { kind: 'success', text: `Connected harness sessions:\n${lines.join('\n')}\nChoose one with /interaction harness <id>, or clear with /interaction harness clear.` }
  }
  const linkId = id.toLowerCase() === 'clear' ? '' : id
  const response = await fetch(origin + '/harness/bind', {
    method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ link_id: linkId }),
    signal: AbortSignal.timeout(3000),
  }).catch(() => null)
  if (!response?.ok) {
    const detail = response ? (await response.json().catch(() => ({}))).detail || response.status : 'the call server did not answer'
    return { kind: 'error', text: `Harness selection failed: ${detail}` }
  }
  const result = await response.json()
  return { kind: 'success', text: result.bound
    ? `Voice tasks are now bound to ${result.bound.harness} (${result.bound.cwd}), id ${result.bound.id}.`
    : 'Harness selection cleared. Voice tasks will use the only connected session; if several are connected, select one with /interaction harness <id>.' }
}

export function apply(ctx) {
  const s = { server: null, origin: '', ws: null, agent: null, last: '', asks: new Map(), talks: new Map(), on: false, sent: new Set(), open: false, typed: null }

  const vault = () => { try { return ctx.get?.('credentials') } catch { return undefined } }

  // ---------------------------------------------------------------- the call server, started by the harness
  async function serve() {
    if (s.origin && await get(s.origin, '/api/health')) return ''
    const port = await freePort()
    const kept = await secretEnv(vault())
    fs.mkdirSync(HOME, { recursive: true })
    let said = '', gone = false
    for (const bin of PLACES) {
      const args = ['serve', '--port', String(port), '--quiet']
      const pythonScript = /\.py$/i.test(bin)
      const child = spawn(pythonScript ? (process.env.JEV_PYTHON_BIN || process.env.PYTHON || process.env.PYTHON3 || 'python') : bin,
        pythonScript ? [bin, ...args] : args, {
        stdio: ['ignore', 'pipe', 'pipe'], detached: true,
        windowsHide: true,                  // Windows gives a console program its own window otherwise: no window, it talks
        // the call is on this computer's own microphone and speakers, and the talking is done on the harness's model
        env: { ...process.env, ...kept, JEV_HARNESS: '1', JEV_LOCAL_AUDIO: process.env.JEV_LOCAL_AUDIO || '1', JEV_LLM_DEFAULT: 'harness', JEV_HOME: HOME },
      })
      const started = await new Promise((resolve) => { child.once('error', () => resolve(false)); child.once('spawn', () => resolve(true)) })
      if (!started) continue
      gone = false
      const log = fs.createWriteStream(path.join(HOME, 'server.log'))     // what this call server says, kept: why a call did not start is in here
      const keep = (d) => { said = (said + d).slice(-400); log.write(d) }
      child.stdout.on('data', keep); child.stderr.on('data', keep)
      child.once('exit', () => { gone = true; if (s.server === child) s.server = null })
      s.server = child; s.origin = `http://127.0.0.1:${port}`
      for (let i = 0; i < 180 && !gone; i++) {       // a first start loads models: up to a minute and a half
        if (await get(s.origin, '/api/health')) return ''
        await sleep(500)
      }
      halt()
      return `the call server did not start${said ? ': ' + said.trim().slice(-200) : ''}`
    }
    return 'jev-interaction is not installed: pip install "jev-interaction[server,local]" (or set JEV_INTERACTION_BIN to its path)'
  }
  function halt() {
    const child = s.server
    s.server = null
    stopServer(child)
  }

  // ---------------------------------------------------------------- the hub
  const tell = (event) => { if (s.ws?.readyState === 1) s.ws.send(JSON.stringify(event)) }
  function join() {
    return new Promise((resolve) => {
      const ws = new WebSocket(s.origin.replace('http://', 'ws://') + '/harness/ws')
      ws.onopen = () => {
        s.ws = ws
        tell({ type: 'hello', harness: HARNESS, session_id: String(s.agent?.session?.id || ''),
          cwd: s.agent?.session?.header?.cwd || process.cwd(), steer: 'now', acks: true, talks: true })
        resolve('')
      }
      ws.onerror = () => resolve('the call server could not be reached')
      ws.onclose = () => {
        if (s.ws === ws) s.ws = null
        else if (s.ws || !s.on) return       // another socket has the hub, or the call never started: nothing to rejoin
        // The call server can outlive this socket (a reload, a laptop waking up). While it is still up, rejoin, and
        // keep trying: a rejoin that fails closes too and comes back here. Without the hub the engine has no model
        // to talk with and the call is silent with no error anywhere.
        if (!s.server) return
        clearTimeout(s.hubRetry)
        s.hubRetry = setTimeout(() => { if (s.server && !s.ws) join().catch(() => {}) }, 2000)
      }
      ws.onmessage = (m) => { try { fromHub(JSON.parse(m.data)) } catch { /* not ours to break on */ } }
    })
  }
  function fromHub(e) {
    const agent = s.agent
    if (e.type === 'prompt' && agent) agent.followup(sent(e.text))
    else if (e.type === 'steer' && agent) agent.steer(sent(e.text))          // reaches the turn at its next step
    else if (e.type === 'cancel' && agent) agent.cancel({ kind: 'user' })
    else if (e.type === 'answer') { const done = s.asks.get(e.id); if (done) done(e.behavior) }
    else if (e.type === 'talk') talk(e)
    else if (e.type === 'talk_stop') s.talks.get(e.id)?.abort()
  }

  // a message the voice sends into the session: remembered by its id, so the turn it starts is known as ours
  function sent(text) {
    const m = user(text)
    s.sent.add(m.id)
    if (s.sent.size > 200) s.sent.delete(s.sent.values().next().value)
    return m
  }

  // ---------------------------------------------------------------- the talking, on the harness's own model
  const STALL_MS = 15000          // no text this long: give up on the model and let the engine fall back

  async function talk(e) {
    const stop = new AbortController()
    s.talks.set(e.id, stop)
    let said = false, stalled = false
    const stall = setTimeout(() => { if (!said) { stalled = true; stop.abort() } }, STALL_MS)
    try {
      let [provider, model] = String(e.model || '').includes('/') ? [e.model.split('/')[0], e.model.split('/').slice(1).join('/')] : ['', e.model]
      if (!provider) provider = s.agent?.model?.current()?.provider       // the session's own provider, a model of the user's choice
      if (!provider || !model) throw new Error('no fast model chosen: /interaction set JEV_FAST_MODEL=provider/model')
      const messages = e.messages.map((m) => m.role === 'assistant'       // its own lines so far, as lines this model wrote
        ? message('assistant', m.content, { kind: 'model', provider, model })
        : user(m.content))
      let buf = ''
      // No sessionId: the call's lines must not queue behind the agent's own turn. A task is dispatched on that
      // session, and while the agent works the shared session is busy — with sessionId here the voice went silent for
      // exactly as long as the work took. This is an independent model call.
      const ask = (withSession) => ctx.llm.stream({ provider, model, system: e.system, messages, maxTokens: e.max_tokens,
        temperature: 0.7, ...(withSession ? { sessionId: s.agent?.session?.id } : {}), signal: stop.signal })
      const say = (chunk) => {
        if (chunk.type === 'text-delta') {
          buf += chunk.text
          let at
          while ((at = buf.indexOf('\n')) >= 0) {                        // a line is said as soon as it is whole
            const line = buf.slice(0, at).trim(); buf = buf.slice(at + 1)
            if (line) { said = true; clearTimeout(stall); tell({ type: 'talk_line', id: e.id, text: line }) }
          }
        } else if (chunk.type === 'finish' && (chunk.reason?.kind === 'error' || chunk.reason === 'error')) {
          throw new Error(chunk.reason?.failure?.message || chunk.failure?.message || 'the model could not answer')
        }
      }
      try {
        // Independent of the agent's session: a dispatched task holds that session, and the call went silent for as long
        // as the work took. If this harness insists on a session, the retry below keeps the call working.
        for await (const chunk of ask(false)) say(chunk)
      } catch (err) {
        if (said || stop.signal.aborted) throw err          // it answered, or was abandoned: nothing to retry
        for await (const chunk of ask(true)) say(chunk)
      }
      if (buf.trim()) tell({ type: 'talk_line', id: e.id, text: buf.trim() })
      tell({ type: 'talk_end', id: e.id })
    } catch (err) {
      tell({ type: 'talk_end', id: e.id, ...(stalled ? { error: 'the fast model did not answer in time' }          // said, so the engine can fall back
        : stop.signal.aborted ? {} : { error: String(err?.message || err).slice(0, 200) }) })
    } finally {
      clearTimeout(stall)
      s.talks.delete(e.id)
    }
  }

  // ---------------------------------------------------------------- what the session is doing, told to the hub
  ctx.on('session/event', (session, event) => {
    if (!s.on || !s.agent || session.id !== s.agent.session.id) return
    for (const mapped of mapSessionEvent(event, s)) tell(mapped)
  })
  ctx.on('approval/request', (req, next) => (s.on && s.agent && req.agent?.id === s.agent.id ? approval(s, tell, req, next) : next()))

  // ---------------------------------------------------------------- /interaction
  async function start(agent) {
    s.agent = agent
    const why = await serve()
    if (why) return { kind: 'error', text: `Voice interaction did not start: ${why}.` }
    const setup = await get(s.origin, '/harness/setup')
    if (setup && !setup.ready) {
      const keys = setup.keys.length ? `\nKeys: ${setup.keys.map((k) => `/interaction set ${k}=...`).join('  ')}` : ''
      return { kind: 'success', text: `Voice interaction is not set up yet. Choose with /interaction set NAME=value:\n${setup.said}${keys}\nThen run /interaction again.` }
    }
    if (!s.ws) { const no = await join(); if (no) return { kind: 'error', text: `Voice interaction did not start: ${no}.` } }
    s.on = true
    return { kind: 'success', text: 'Voice interaction is on: talk to the computer. /interaction stop ends it.' }
  }
  function stop() {
    s.on = false
    clearTimeout(s.hubRetry)
    for (const t of s.talks.values()) t.abort()
    try { s.ws?.close() } catch { /* closed already */ }
    s.ws = null
    halt()
  }
  async function set(agent, text) {
    const pairs = [...text.matchAll(/([A-Z][A-Z0-9_]*)=(\S+)/g)].map((m) => [m[1], m[2]])
    if (!pairs.length) return { kind: 'error', text: 'Give NAME=value, for example /interaction set JEV_FAST_MODEL=deepseek-official/deepseek-flash' }
    s.agent = agent
    const store = vault()
    const [secrets, plain] = store ? splitSecrets(pairs) : [[], pairs]
    try {
      for (const [name, value] of secrets) await store.set(name, value)
    } catch (err) {
      return { kind: 'error', text: `Not kept: the harness's credential store refused it (${String(err?.message || err).slice(0, 120)}).` }
    }
    if (secrets.length) { halt(); s.origin = '' }  // started again below, on a new port, with the keys in its environment
    const why = await serve()
    if (why) return { kind: 'error', text: `Not kept: ${why}.` }
    const r = !plain.length ? { ok: true } : await fetch(s.origin + '/api/settings', { method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ values: Object.fromEntries(plain) }) }).catch(() => null)
    if (!r?.ok) return { kind: 'error', text: `Not kept: ${r ? (await r.json().catch(() => ({}))).detail || r.status : 'the call server did not answer'}` }
    const setup = await get(s.origin, '/harness/setup')
    const left = setup && !setup.ready ? ` Still to give: ${[...setup.choose, ...setup.keys].join(', ')}.` : ' Everything is set: run /interaction.'
    return { kind: 'success', text: `Kept ${pairs.map(([k]) => k).join(', ')}.${left}` }
  }
  async function harness(text) {
    if (!s.origin || !await get(s.origin, '/api/health')) {
      return { kind: 'error', text: 'Start /interaction first, then use /interaction harness to choose its task session.' }
    }
    return selectHarness(s.origin, text)
  }
  ctx.effect(() => ctx.commands.register({
    name: 'interaction',
    description: 'Talk out loud, choose which connected harness receives voice tasks, stop, or set it up',
    input: { hint: '[stop | set NAME=value | harness [id|clear]]' },
    recordInput: false,                          // a key given with `set` is not written to the session log
    handler: (invocation) => {
      const text = invocation.rawInput.trim()
      if (text === 'stop' || text === 'off') { stop(); return { kind: 'success', text: 'Voice interaction is off.' } }
      if (text.startsWith('set')) return set(invocation.agent, text.slice(3))
      if (/^harness(?:\s|$)/i.test(text)) return harness(text.replace(/^harness\b/i, ''))
      return start(invocation.agent)
    },
  }))
  ctx.effect(() => () => stop())               // the harness closing, or the plugin unloaded: what it started ends with it
}
