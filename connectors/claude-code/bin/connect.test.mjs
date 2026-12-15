import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'

import { commandPlan, filled } from './connect.mjs'

test('a plugin option left empty does not hide the same setting in .env', () => {
  assert.deepEqual(filled({ ASR_API_KEY: '', TTS_API_KEY: '${user_config.tts_api_key}', JUDGE_API_KEY: 'k', PATH: '/bin' }),
    { JUDGE_API_KEY: 'k', PATH: '/bin' })
})

test('a configured Python venv starts the Claude connector without requiring its CLI shim on PATH', () => {
  const cwd = 'C:\\Users\\A\\project'
  const python = 'C:\\Users\\A\\.jev-interaction\\venv\\Scripts\\python.exe'
  const plan = commandPlan({
    env: { JEV_INTERACTION_BIN: python },
    platform: 'win32',
    cwd,
  })

  assert.deepEqual(plan, {
    command: python,
    args: ['-m', 'jev_interaction.cli', 'connect', 'claude-code', '--cwd', cwd],
  })
})

test('a user venv installation is found even when Claude Code has a shortened PATH', () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'jev-claude-launcher-'))
  const platform = process.platform
  const pathApi = platform === 'win32' ? path.win32 : path
  const executable = platform === 'win32' ? 'jev-interaction.exe' : 'jev-interaction'
  const bin = platform === 'win32' ? 'Scripts' : 'bin'
  const cli = pathApi.join(home, '.jev-interaction', 'venv', bin, executable)
  fs.mkdirSync(path.dirname(cli), { recursive: true })
  fs.writeFileSync(cli, '')

  const plan = commandPlan({ env: { PATH: '' }, platform, home, cwd: home })

  assert.deepEqual(plan, {
    command: cli,
    args: ['connect', 'claude-code', '--cwd', home],
  })
})

test('the Claude plugin invokes the packaged Node launcher instead of a shell-only command', () => {
  const root = path.resolve(import.meta.dirname, '..')
  const manifest = JSON.parse(fs.readFileSync(path.join(root, '.claude-plugin', 'plugin.json'), 'utf8'))

  assert.equal(manifest.mcpServers.jev.command, 'node')
  assert.equal(manifest.mcpServers.jev.args[0], '${CLAUDE_PLUGIN_ROOT}/bin/connect.mjs')
  assert.equal(fs.existsSync(path.join(root, 'bin', 'connect.mjs')), true)
})
