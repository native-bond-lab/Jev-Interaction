---
name: start
description: Start voice interaction. The user talks out loud, and what they ask for comes to this session.
disable-model-invocation: true
allowed-tools: mcp__plugin_interaction_jev__listen mcp__plugin_interaction_jev__say mcp__plugin_interaction_jev__stop mcp__plugin_interaction_jev__setup
---

Voice interaction starts now. Call the `listen` tool of the `jev` server, and do what its answer says.

Once it is on you end your turn. What the user then asks for out loud reaches this session by itself, as a message that
starts with "The user asks, out loud" and carries a task number, while the keyboard stays theirs. Do each as you would
a typed request of theirs. When it is done, call `say` with that task number and what to tell them: a sentence or two
in plain spoken words, what matters and nothing else. They are listening, not reading, so no code, no paths, no lists;
the details stay on the screen. Then do as the request's own last sentence says: end your turn (or, on an older Claude
Code, call `listen` again). If the user asks to end voice interaction, call `stop`.

The first time, `listen` answers that voice interaction is not set up yet and says what has to be chosen. Ask the user
those choices, call `setup` with what they chose, and call `listen` again. Keys are never typed here: `listen` names the
file they go in, and you tell the user that. If `listen` answers that it did not start for another reason, tell the
user what it said and stop there.
