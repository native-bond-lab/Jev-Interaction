import assert from 'node:assert/strict'
import test from 'node:test'

import { approval, mapSessionEvent } from './index.js'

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
