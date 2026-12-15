#!/usr/bin/env node
// The session's waiter (hooks.json: the Stop hook, asyncRewake). The session is idle; this waits in the background for
// the next thing the user asks for out loud and wakes the session with it (exit code 2, the words on stderr). It ends
// quietly when voice interaction is off, when a newer waiter took its place, or when nothing reaches the server.
import crypto from 'node:crypto'
import fs from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'

export function portFiles(hook, home = os.homedir()) {
  const dir = path.join(home, '.jev-interaction', 'connect')
  const keys = []
  if (/^[\w-]{1,80}$/.test(hook.session_id || '')) keys.push(hook.session_id)
  const cwd = hook.cwd || process.env.CLAUDE_PROJECT_DIR || process.cwd()
  let real = cwd
  try { real = fs.realpathSync(cwd) } catch {}
  keys.push('cwd-' + crypto.createHash('sha1').update(real).digest('hex').slice(0, 16))
  return keys.map((key) => path.join(dir, `${key}.port`))
}

function main() {
  let input = ''
  process.stdin.on('data', (chunk) => { input += chunk })
  process.stdin.on('end', () => {
    let hook = {}
    try { hook = JSON.parse(input || '{}') } catch {}
    const file = portFiles(hook).find((candidate) => fs.existsSync(candidate))
    const port = file ? Number(fs.readFileSync(file, 'utf8')) : 0
    if (!port) process.exit(0)                       // voice interaction is not on in this session
    const socket = net.connect(port, '127.0.0.1')
    let answer = ''
    socket.on('connect', () => socket.write('wait\n'))
    socket.on('data', (chunk) => { answer += chunk })
    socket.on('error', () => process.exit(0))
    socket.on('close', () => {
      let text = ''
      try { text = JSON.parse(answer || '{}').text || '' } catch {}
      if (!text) process.exit(0)
      process.stderr.write(text + '\n', () => process.exit(2))
    })
  })
}

if (process.argv[1] && path.resolve(process.argv[1]).endsWith('wait.mjs')) main()
