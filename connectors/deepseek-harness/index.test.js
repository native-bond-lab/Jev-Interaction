import assert from 'node:assert/strict'
import test from 'node:test'

import { mapSessionEvent } from './index.js'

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
