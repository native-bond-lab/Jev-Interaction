# Privacy

Jev-Interaction is software you run on your own machine. Native Bond Lab operates no server for it and receives
nothing from it: no account, no telemetry, no analytics, no crash reports.

This covers the Python package `jev-interaction` and its plugins (`interaction` and `jev-voice` for Claude Code,
`dsh-jev-interaction` for DeepSeek Harness).

## What leaves your machine

Only what the providers you chose need to do their part, sent with your own keys, straight from your machine to them:

| Part | What is sent | To |
|---|---|---|
| Speech recognition | the audio of your microphone while voice interaction is on | the recognition provider you set |
| Turn-taking decisions | the recent words of the conversation, as text | the judge you set (Jev by default) |
| Talking | the conversation and what you asked for, as text | the language model you set, or your coding agent's own |
| Speech synthesis | the words to be spoken | the synthesis provider you set |

Each of these can be a model on your own machine instead, and then nothing is sent for that part. What a provider
does with what it receives is governed by that provider's own terms and privacy policy.

What you ask for out loud is handed to your coding agent's session as a prompt, exactly as if you had typed it.

## What is kept on your machine

All of it under `~/.jev-interaction/` (or the folder you run the call server in), readable by you alone:

- **Settings and keys** you gave (`.env`), or your harness's own credential store where it has one.
- **A voiceprint** (`voiceprint.npz`): a few vectors that describe the owner's voice, so that other people's talk is
  not answered. No audio is written. Delete it with `jev-interaction voiceprint --forget`.
- **Call logs** (`runs/`): the words heard and said and the decisions taken, as text, so a call can be replayed and
  tuned. No audio. Turn them off with `JEV_RECORD_CALLS=0`; delete the folder at any time.

Nothing else is stored, and none of it is uploaded.

## Children

The software is a developer tool and is not directed at anyone under 18.

## Changes and contact

Changes to this page are part of the repository's history. Questions:
[open an issue](https://github.com/native-bond-lab/Jev-Interaction/issues), or see [SECURITY.md](SECURITY.md) for
reports that should not be public.
