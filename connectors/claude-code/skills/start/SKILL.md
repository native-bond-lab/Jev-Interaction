---
name: start
description: Start voice interaction. The user talks out loud, and what they ask for comes to this session.
disable-model-invocation: true
allowed-tools: mcp__plugin_interaction_jev__listen mcp__plugin_interaction_jev__say mcp__plugin_interaction_jev__stop mcp__plugin_interaction_jev__setup mcp__plugin_interaction_jev__harness
---

Voice interaction starts now. Call the `listen` tool of the `jev` server.

It returns what the user asked for out loud, with a task number. Do it as you would a typed request of theirs. When it
is done, call `say` with that task number and what to tell them: a sentence or two in plain spoken words, what matters
and nothing else. They are listening, not reading, so no code, no paths, no lists; the details stay on the screen.
When `say` has answered, call `listen` again. One after the other, never in the same step: `listen` waits, and what is
sent along with it does not run until it returns.

While you are working, or between one `listen` and the next, the user may speak: those words are typed into your input
box and reach you as a message from them, with a task number in it. Do that work the same way, then `say` with its
number.

Keep going this way: listen, do the work, say, listen. If the user asks to end voice interaction, call `stop`.

More than one window of Claude Code, or a Codex window, may be using the same call server on this computer. When
`listen` says several are connected, or the user says which window they mean, call the `harness` tool: with no
argument it lists the sessions and which one is chosen; with the id the user named it sends their voice tasks there. Say
which window it is in plain words when you report back.

The first time, `listen` answers that voice interaction is not set up yet and says what has to be chosen. Ask the user
those choices, call `setup` with what they chose, and call `listen` again. Keys are never typed here: `listen` names the
file they go in, and you tell the user that. If `listen` answers that it did not start for another reason, tell the
user what it said and stop there.
