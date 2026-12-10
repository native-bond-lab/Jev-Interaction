import asyncio
import json
import sys

import pytest

from jev_interaction.connectors.codex import MCP_NAME, CodexConnector, _windows_sandbox_args


def test_a_voice_task_has_workspace_write_access_without_enabling_the_jev_mcp_server():
    connector = CodexConnector("/project", codex_bin=["codex"])
    argv = connector._argv("task-1")

    assert 'sandbox_mode="workspace-write"' in argv
    assert f"mcp_servers.{MCP_NAME}.enabled=false" in argv
    assert any(argument.startswith(f"mcp_servers.{MCP_NAME}.command=") for argument in argv)
    assert any(argument.startswith(f"mcp_servers.{MCP_NAME}.args=") for argument in argv)


def test_a_windows_codex_voice_task_prefers_the_available_sandbox_runtime_without_widening_file_access(monkeypatch):
    connector = CodexConnector("/project", codex_bin=["codex"])
    monkeypatch.setattr("jev_interaction.connectors.codex.sys.platform", "win32")
    argv = connector._argv("task-1")

    assert "-c" in argv
    assert "features.prefer_mxc=true" in argv
    assert 'sandbox_mode="workspace-write"' in argv
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv
    assert _windows_sandbox_args("linux") == []


def test_a_codex_follow_up_keeps_the_project_flag_before_the_resume_command():
    connector = CodexConnector("/project", codex_bin=["codex"])
    connector.threads["task-1"] = "thread-1"

    argv = connector._argv("task-1")
    resume = argv.index("resume")

    assert argv.index("--cd") < resume
    assert "--skip-git-repo-check" in argv[:resume]
    assert argv[resume + 1] == "thread-1"
    assert argv[-1] == "-"


def test_a_codex_progress_update_summarizes_shell_work_instead_of_sending_the_command_to_speech():
    from jev_interaction.connectors.codex import _progress

    assert _progress({"type": "command_execution", "command": "pytest tests/test_search.py -q"}) == (
        "running the relevant tests")
    assert _progress({"type": "command_execution",
                      "command": 'powershell.exe -Command "Get-Content C:\\project\\src\\search.py"'}) == (
        "reviewing the relevant files")


@pytest.mark.asyncio
async def test_a_codex_narrative_update_is_available_before_the_task_finishes(tmp_path):
    fake_codex = tmp_path / "fake_codex.py"
    fake_codex.write_text(
        """import json
events = [
    {"type": "item.completed", "item": {
        "type": "agent_message", "text": "Four checks passed; all succeeded, exporting the log."
    }},
    {"type": "item.started", "item": {"type": "command_execution", "command": "python export_log.py"}},
    {"type": "item.completed", "item": {
        "type": "command_execution", "command": "python export_log.py", "status": "completed"
    }},
    {"type": "item.completed", "item": {
        "type": "agent_message", "text": "The log is exported."
    }},
    {"type": "turn.completed", "last_agent_message": "The log is exported."},
]
for event in events:
    print(json.dumps(event), flush=True)
"""
    )
    hub = Hub()
    connector = CodexConnector(str(tmp_path), codex_bin=[sys.executable, str(fake_codex)])
    connector.hub = hub
    connector.on = True
    connector.worker = asyncio.create_task(connector._work())
    connector._enqueue("task-1", "Check the log.")
    try:
        await asyncio.wait_for(connector.queue.join(), timeout=2)
    finally:
        connector.worker.cancel()
        await asyncio.gather(connector.worker, return_exceptions=True)

    updates = [event["text"] for event in hub.events if event.get("type") == "update"]
    assert updates == ["Four checks passed; all succeeded, exporting the log."]
    assert hub.events[-1] == {"type": "turn_end", "text": "The log is exported."}


class Hub:
    def __init__(self):
        self.events = []

    async def send(self, raw):
        self.events.append(json.loads(raw))

    async def close(self):
        pass


@pytest.mark.asyncio
async def test_a_codex_windows_runtime_failure_is_reported_as_failed_instead_of_task_success(tmp_path):
    fake_codex = tmp_path / "fake_codex.py"
    fake_codex.write_text(
        """import json
events = [
    {"type": "thread.started", "thread_id": "thread-1"},
    {"type": "item.completed", "item": {
        "type": "command_execution",
        "status": "failed",
        "aggregated_output": "Failed to create unified exec process: app runtime provisioning service is unavailable",
    }},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "The file was created."}},
    {"type": "turn.completed", "last_agent_message": "The file was created."},
]
for event in events:
    print(json.dumps(event), flush=True)
"""
    )
    hub = Hub()
    connector = CodexConnector(str(tmp_path), codex_bin=[sys.executable, str(fake_codex)])
    connector.hub = hub
    connector.on = True
    connector.worker = asyncio.create_task(connector._work())
    connector._enqueue("task-1", "Create a file.")
    try:
        await asyncio.wait_for(connector.queue.join(), timeout=2)
    finally:
        connector.worker.cancel()
        await asyncio.gather(connector.worker, return_exceptions=True)

    turn_end = [event for event in hub.events if event.get("type") == "turn_end"]
    assert len(turn_end) == 1
    assert turn_end[0]["text"] == ""
    assert "Windows execution runtime" in turn_end[0]["error"]


@pytest.mark.asyncio
async def test_start_during_a_codex_hub_reconnect_does_not_launch_a_second_call_server():
    class Service:
        llm_default = None

        def __init__(self):
            self.starts = 0

        def start(self):
            self.starts += 1
            return "ws://local", ""

        def stop(self):
            pass

    service = Service()
    connector = CodexConnector("/project", codex_bin="codex", service=service)
    connector.on = True
    reconnecting = asyncio.Event()

    async def reconnect():
        await reconnecting.wait()

    connector._reconnect = reconnect

    try:
        assert await connector.start() == "Voice interaction is reconnecting."
        assert service.starts == 0
        assert connector.worker is not None and connector.reconnector is not None
    finally:
        await connector.stop()


@pytest.mark.asyncio
async def test_cancelling_a_codex_turn_while_its_cli_is_exiting_does_not_report_a_late_success(tmp_path, monkeypatch):
    fake_codex = tmp_path / "fake_codex.py"
    marker = tmp_path / "turn-completed"
    fake_codex.write_text(
        """import json, os, time
print(json.dumps({"type": "thread.started", "thread_id": "thread-1"}), flush=True)
print(json.dumps({"type": "turn.completed", "last_agent_message": "The task is done."}), flush=True)
open(os.environ["JEV_CODEX_TURN_MARKER"], "w").close()
time.sleep(30)
"""
    )
    hub = Hub()
    connector = CodexConnector(str(tmp_path), codex_bin=[sys.executable, str(fake_codex)], task_timeout_s=5)
    connector.hub = hub
    connector.on = True
    connector.worker = asyncio.create_task(connector._work())
    import jev_interaction.connectors.codex as codex
    monkeypatch.setattr(codex, "POST_TURN_EXIT_S", 2)
    monkeypatch.setenv("JEV_CODEX_TURN_MARKER", str(marker))
    try:
        await connector._hub_event({"type": "prompt", "task": "task-1", "text": "Finish the task."})
        deadline = asyncio.get_running_loop().time() + 2
        while not marker.exists() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert marker.exists()
        await asyncio.sleep(0.05)
        await connector._hub_event({"type": "cancel", "task": "task-1"})
        await asyncio.wait_for(connector.queue.join(), timeout=2)

        assert not [event for event in hub.events if event.get("type") == "turn_end"]
    finally:
        await connector.stop()
