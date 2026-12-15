# Jev Interaction

A conversation layer for DeepSeek Harness: you talk, it hands the work to your session, tells you where it stands
when you ask, and tells you when it is done. Full-duplex: it knows when you have finished, you can cut in at any
time, and it stays quiet while you think. It talks on the harness's own fast model, so no extra model key is needed.

## Before you start

The plugin starts a local call server, which is a Python package:

    pipx install "jev-interaction[server,local]"

## Use

- `/interaction` starts it. The first time, it lists what is still to choose.
- `/interaction set NAME=value` keeps a choice or a key (not sent to the model, not written to the session log).
- `/interaction stop` ends it.

Speech recognition, the voice and the judge are yours to choose, including models on your own machine, which need
no key. Details: https://github.com/native-bond-lab/Jev-Interaction/blob/main/docs/harness.md
