import assert from 'node:assert/strict'
import test from 'node:test'

import { approval, mapSessionEvent, secretEnv, splitSecrets } from './index.js'

test('an assistant progress message reaches the hub as a user-facing update', () => {
  const state = { last: '' }
  const events = mapSessionEvent({
    type: 'assistant/message',
    data: { message: { content: [{ type: 'text', text: 'Four checks passed; exporting the log.' }] } },
  }, state)

  assert.deepEqual(events, [{ type: 'update', text: 'Four checks passed; exporting the log.' }])
  assert.equal(state.last, 'Four checks passed; exporting the log.')
})

test('an interrupted partial assistant message is not published as task progress', () => {
  const state = { last: 'A completed update' }

  assert.deepEqual(mapSessionEvent({
    type: 'assistant/message',
    data: { interrupted: true, message: { content: [{ type: 'text', text: 'A partial thought' }] } },
  }, state), [])
  assert.equal(state.last, 'A completed update')
})

test('the final assistant update is preserved on the task completion event', () => {
  const state = { last: '' }
  mapSessionEvent({
    type: 'assistant/message',
    data: { message: { content: [{ type: 'text', text: 'The exported log is ready.' }] } },
  }, state)

  assert.deepEqual(mapSessionEvent({ type: 'turn/end', data: { reason: { kind: 'completed' } } }, state), [
    { type: 'turn_end', text: 'The exported log is ready.' },
  ])
})

test('a permission prompt is told by voice and answered by whichever comes first, the screen or a spoken answer', async () => {
  const told = []
  const s = { asks: new Map() }
  const req = { callId: 'c1', toolName: 'shell', reason: 'run the tests' }

  const onScreen = await approval(s, (e) => told.push(e), req, async () => 'allowed-once')
  assert.equal(onScreen, 'allowed-once')
  assert.deepEqual(told[0], { type: 'ask', id: 'c1', text: 'DeepSeek Harness asks to use shell: run the tests' })
  assert.equal(s.asks.size, 0)

  const never = () => new Promise(() => {})                 // the screen's prompt is left open
  const spokenDeny = approval(s, () => {}, req, never)
  s.asks.get('c1')('deny')
  assert.equal(await spokenDeny, 'rejected')
  const spokenAllow = approval(s, () => {}, req, never)
  s.asks.get('c1')('allow')
  assert.equal(await spokenAllow, 'allowed-once')
  assert.equal(s.asks.size, 0)
})

test('a turn the user typed in the harness is told apart from one the voice pushed, in either order of events', () => {
  const typed = (id, text) => ({ type: 'user/message', data: { id, source: { kind: 'user', rpcId: 'r1' }, content: [{ type: 'text', text }] } })
  const ours = (id) => ({ type: 'user/message', data: { id, source: { kind: 'user' }, content: [{ type: 'text', text: 'run the tests' }] } })
  const start = { type: 'turn/start', data: { turn: 1 } }
  const end = { type: 'turn/end', data: { reason: { kind: 'completed' } } }
  const state = { last: '', sent: new Set(['m1']), open: false, typed: null }

  assert.deepEqual(mapSessionEvent(ours('m1'), state), [])                       // pushed by the voice
  assert.deepEqual(mapSessionEvent(start, state), [{ type: 'turn_start', text: '', ours: true }])
  mapSessionEvent(end, state)

  assert.deepEqual(mapSessionEvent(typed('u1', 'rename the module'), state), [])  // typed, message first
  assert.deepEqual(mapSessionEvent(start, state), [{ type: 'turn_start', text: 'rename the module', ours: false }])
  mapSessionEvent(end, state)

  assert.deepEqual(mapSessionEvent(start, state), [{ type: 'turn_start', text: '', ours: true }])   // typed, turn first
  assert.deepEqual(mapSessionEvent(typed('u2', 'and add a test'), state), [{ type: 'turn_start', text: 'and add a test', ours: false }])

  const reminder = { type: 'user/message', data: { id: 'x', source: { kind: 'todo-reminder' }, content: [] } }
  assert.deepEqual(mapSessionEvent(reminder, state), [])                         // not something the user typed
})

test("keys go to the harness's credential store and reach the call server in its environment", async () => {
  const [secrets, plain] = splitSecrets([['TTS_API_KEY', 'k1'], ['ASR_PROVIDER', 'sherpa'], ['DOUBAO_ACCESS_TOKEN', 't']])
  assert.deepEqual(secrets, [['TTS_API_KEY', 'k1'], ['DOUBAO_ACCESS_TOKEN', 't']])
  assert.deepEqual(plain, [['ASR_PROVIDER', 'sherpa']])

  const kept = new Map(secrets)
  const store = { resolve: async (name) => (name === 'ASR_API_KEY' ? Promise.reject(new Error('locked')) : kept.has(name) ? { value: kept.get(name) } : undefined) }
  assert.deepEqual(await secretEnv(store), { TTS_API_KEY: 'k1', DOUBAO_ACCESS_TOKEN: 't' })   // one that fails is left out
  assert.deepEqual(await secretEnv(undefined), {})                                            // no store: nothing added
})
