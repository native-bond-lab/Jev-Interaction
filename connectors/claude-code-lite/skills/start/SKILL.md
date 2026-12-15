---
name: start
description: Start voice interaction. The user talks out loud, and what they ask for comes to this session.
disable-model-invocation: true
---

Voice interaction starts now. It runs through one command, `jev-interaction agent`, which you run with the Bash tool.

1. Run `jev-interaction agent listen --wait 5` with a timeout of three minutes (the first start loads models). Its
   answer says where things stand:
   - "Nobody has asked for anything. Voice interaction is on." It is on: go to step 2.
   - It is not set up yet, and what has to be chosen. Ask the user those choices, run
     `jev-interaction agent setup NAME=value NAME=value` with what they chose, and run step 1 again. Keys are never
     typed here: the answer names the file they go in, and you tell the user that.
   - It did not start for another reason: tell the user what it said and stop there.
   - The command is not found: tell the user to install it with `pipx install "jev-interaction[server,local]"`.
2. Run `jev-interaction agent listen` in the background (the Bash tool's `run_in_background`), tell the user in a few
   words that voice interaction is on, and end your turn. The keyboard stays theirs.
3. When that background command finishes, what it printed is what the user asked for out loud, with a task number. Do
   it as you would a typed request of theirs.
4. When it is done, run `jev-interaction agent say --task N "..."` with that task number and what to tell them: a
   sentence or two in plain spoken words, what matters and nothing else. They are listening, not reading, so no code,
   no paths, no lists; the details stay on the screen.
5. Go back to step 2.

Where an answer says to call `listen`, `say`, `setup` or `stop`, run the `jev-interaction agent` command of that name.
If the user asks to end voice interaction, run `jev-interaction agent stop`.

So that you are not asked each time, the user can allow `Bash(jev-interaction agent:*)` once.
