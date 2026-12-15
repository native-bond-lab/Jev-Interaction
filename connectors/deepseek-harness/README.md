# interaction: talk to DeepSeek Harness out loud

A DeepSeek Harness plugin. `/interaction` brings up a voice companion for the session you are in: it hears you, hands
what you ask for to the session, tells you how it is going and when it is done, and sleeps in between.
`/interaction stop` ends it.

- The session keeps working on its own model. The talking is done by a fast model of the harness's own that you choose
  the first time (`/interaction set JEV_FAST_MODEL=provider/model`), through the harness: no second key.
- Nothing to start beside the harness, and no page or window: the plugin starts the call server on a free port, on the
  computer's own microphone and speakers, and takes it down when the harness closes.
- Speech recognition and synthesis are providers of your choice. None is chosen for you.

## Install

    pipx install "jev-interaction[server,local]"        # or: uv tool install "jev-interaction[server,local]"
    dsh plugin --profile tui add dsh-jev-interaction     # the same with --profile web for `dsh web`

The plugin is on npm as `dsh-jev-interaction`. `dsh plugin add` puts it in the profile; nothing else is edited. From a
checkout of this repository, give the folder's absolute path instead (`<path>/connectors/deepseek-harness`).
After updating the repository, update the plugin in the same profile and restart DSH so its cached plugin copy receives
assistant progress updates from the current connector.

## The first time

`/interaction` says what is still to choose. Each is given with `/interaction set NAME=value` (several at once is
fine); a command is never sent to the model and this one is not written to the session log, so a key can be given
there: it is kept in the harness's own credential store when it has one, otherwise in `~/.jev-interaction/.env`,
where it can also be put by hand.

    /interaction set JEV_FAST_MODEL=deepseek-official/deepseek-flash
    /interaction set ASR_PROVIDER=... TTS_PROVIDER=...
    /interaction

Why a call did not start is in `~/.jev-interaction/server.log`.

Setup and how it works: [docs/harness.md](../../docs/harness.md).
