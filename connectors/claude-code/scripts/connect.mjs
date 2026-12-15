#!/usr/bin/env node
import { spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

function isPython(command, platform) {
  const pathApi = platform === 'win32' ? path.win32 : path
  return /^python(?:\d+(?:\.\d+)*)?w?(?:\.exe)?$/i.test(pathApi.basename(command))
}

export function commandPlan({ env = process.env, platform = process.platform, home = os.homedir(),
  cwd = process.cwd(), exists = fs.existsSync } = {}) {
  const pathApi = platform === 'win32' ? path.win32 : path
  const configured = env.JEV_INTERACTION_BIN
  const python = (command) => ({
    command,
    args: ['-m', 'jev_interaction.cli', 'connect', 'claude-code', '--cwd', cwd],
  })
  const cli = (command) => ({ command, args: ['connect', 'claude-code', '--cwd', cwd] })

  if (configured) return isPython(configured, platform) ? python(configured) : cli(configured)

  const executable = platform === 'win32' ? 'jev-interaction.exe' : 'jev-interaction'
  const bin = platform === 'win32' ? 'Scripts' : 'bin'
  const candidates = [
    env.VIRTUAL_ENV && pathApi.join(env.VIRTUAL_ENV, bin, executable),
    pathApi.join(home, '.jev-interaction', 'venv', bin, executable),
    pathApi.join(home, '.local', 'bin', executable),
    ...(platform === 'win32' ? [] : ['/opt/homebrew/bin/jev-interaction', '/usr/local/bin/jev-interaction']),
  ].filter(Boolean)
  for (const candidate of candidates) {
    if (exists(candidate)) return cli(candidate)
  }

  const pathEntries = (env.PATH || '').split(pathApi.delimiter).filter(Boolean)
  for (const entry of pathEntries) {
    const candidate = pathApi.join(entry, executable)
    if (exists(candidate)) return cli(candidate)
  }
  return null
}

// A plugin option the user left empty arrives as an empty value (or as its own unfilled ${...} name): dropped, so
// that the same setting in ~/.jev-interaction/.env is the one read.
// A filled one is passed on under the setting's own name (CLAUDE_PLUGIN_OPTION_TTS_API_KEY -> TTS_API_KEY).
const OPTION = 'CLAUDE_PLUGIN_OPTION_'
export function filled(env) {
  const kept = Object.entries(env).filter(([, v]) => v !== '' && !String(v).startsWith('${'))
  return Object.fromEntries([...kept, ...kept.filter(([k]) => k.startsWith(OPTION)).map(([k, v]) => [k.slice(OPTION.length), v])])
}

function main() {
  const argv = process.argv.slice(2)
  const cwdAt = argv.indexOf('--cwd')
  const cwd = cwdAt >= 0 && argv[cwdAt + 1] ? argv[cwdAt + 1] : process.env.CLAUDE_PROJECT_DIR || process.cwd()
  const plan = commandPlan({ cwd })
  if (!plan) {
    console.error('interaction: jev-interaction was not found. Install it or set JEV_INTERACTION_BIN to its executable.')
    process.exitCode = 127
    return
  }

  const child = spawn(plan.command, plan.args, { stdio: 'inherit', windowsHide: true, cwd, env: filled(process.env) })
  const stop = () => {
    if (child.exitCode === null) child.kill()
  }
  process.once('SIGINT', stop)
  process.once('SIGTERM', stop)
  child.once('error', (error) => {
    console.error(`interaction: could not start jev-interaction: ${error.message}`)
    process.exitCode = 127
  })
  child.once('exit', (code) => {
    process.removeListener('SIGINT', stop)
    process.removeListener('SIGTERM', stop)
    process.exitCode = code ?? 1
  })
}

if (process.argv[1] && fileURLToPath(import.meta.url) === path.resolve(process.argv[1])) main()
