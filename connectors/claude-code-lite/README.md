# Jev Voice for Claude Code (skills only)

Talk to Claude Code out loud. `/jev-voice:start` brings up a full-duplex voice companion: it hears you, hands what you
ask for to this session, and tells you when it is done. It knows when you have finished a sentence, you can cut in at
any time, and it stays quiet while you think.

This is the skills-only edition of the [interaction plugin](../claude-code): no MCP server and no hooks, only two
skills that have Claude run a command you installed yourself. It is the one Claude's plugin directory accepts from any
publisher. The full plugin also tells the voice what Claude is doing step by step and reads permission prompts out.

## Install

The voice engine is a Python package, installed once:

    pipx install "jev-interaction[server,local]"

Then the plugin:

    /plugin install jev-voice --marketplace native-bond-lab/Jev-Interaction

## Use

- `/jev-voice:start` starts it. The first time it asks which speech providers to use, and names the file your keys go
  in (`~/.jev-interaction/.env`); keys are never typed into the conversation.
- `/jev-voice:stop` ends it.

Claude asks before running `jev-interaction agent ...`; allow `Bash(jev-interaction agent:*)` once to stop the asking.

Nothing is collected by the plugin. Speech and text go only to the providers you chose, with your own keys; the
voiceprint stays on your machine. Details: [docs/harness.md](../../docs/harness.md).
