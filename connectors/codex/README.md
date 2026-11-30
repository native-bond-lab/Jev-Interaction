# Codex CLI

The Codex MCP server exposes voice lifecycle and non-secret settings controls. Voice tasks travel over
Jev-Interaction's local hub to `codex exec --json`; Codex's JSONL events return progress and results to the hub. Each
voice task runs in the configured project folder and gets a Codex CLI thread that can be resumed for follow-up words.
This adapter does not inject work into an already-running interactive Codex turn.

## Install

Install Jev-Interaction with its local call server and audio support:

```powershell
python -m pip install "jev-interaction[server,local]"
codex mcp add jev-interaction -- jev-interaction connect codex
```

Restart Codex after adding the MCP server. Ask it to start voice interaction or call the `start` tool. The first run
starts the local call server and reports any speech or Jev settings still needed. Configure provider names and keys in
the settings page or the user's `.env` file. The `setup` tool can store provider names and other non-secret choices;
it rejects API keys.

When the user asks a task by voice, the connector starts a Codex CLI task in the same project folder. It translates
Codex CLI's JSONL progress and final message events into the hub's progress and result events. Follow-up words resume
that task's Codex thread. The task timeout defaults to 30 minutes and can be changed with
`JEV_CODEX_TASK_TIMEOUT_S`. Cancelling a task or stopping voice interaction terminates its process tree.

The call's speaking model and speech recognition/synthesis providers are selected by Jev-Interaction settings. They
are independent of Codex CLI's task model and credentials.

## Configuration

`codex mcp add` stores the connector under the user's Codex MCP configuration. To use a particular Python
installation, set the command explicitly:

```toml
[mcp_servers.jev-interaction]
command = "C:\\path\\to\\python.exe"
args = ["-m", "jev_interaction.cli", "connect", "codex"]
startup_timeout_sec = 90
```

The connector uses the MCP process working directory as the Codex project folder. `JEV_HOME` can point Jev-Interaction
settings and call logs at a chosen directory.

If Codex CLI is not on `PATH`, set `JEV_CODEX_BIN` to its executable path. The connector also checks the
`CODEX_CLI_PATH` environment variable supplied by Codex.
