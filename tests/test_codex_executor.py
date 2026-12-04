import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from jev_interaction import codex_executor
from jev_interaction.tasks import Task


def event(kind, **fields):
    return (json.dumps({"type": kind, **fields}) + "\n").encode()


def process(events, *, code=0, eof=True):
    proc = AsyncMock()
    proc.stdout = asyncio.StreamReader()
    for line in events:
        proc.stdout.feed_data(line)
    if eof:
        proc.stdout.feed_eof()
    proc.stdin.write = Mock()
    proc.stdin.close = Mock()
    proc.returncode = code if eof else None
    proc.wait.return_value = code
    return proc


@pytest.mark.asyncio
async def test_streams_progress_and_returns_final_message(monkeypatch, tmp_path):
    proc = process([
        event("item.completed", item={"type": "agent_message", "text": "I will inspect the folder."}),
        event("item.started", item={"type": "command_execution", "command": "list files"}),
        event("item.completed", item={"type": "command_execution", "exit_code": 0}),
        event("item.completed", item={"type": "agent_message", "text": "Found two files."}),
        event("turn.completed"),
    ])
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(codex_executor, "launch_command", lambda: ["codex"])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    tell = AsyncMock()

    result = await codex_executor.CodexCliExecutor(tmp_path).run(Task(1, "agent", "列出文件", started=0), tell)

    assert result == "Found two files."
    assert spawn.call_args.args[-3:] == ("-C", str(tmp_path), "-")
    proc.stdin.write.assert_called_once_with("列出文件".encode())
    tell.activity.assert_awaited_once_with("list files")
    tell.progress.assert_awaited_once_with("Command finished (exit 0)")
    tell.activity_done.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("events", "code", "message"), [
    ([event("turn.failed", error={"message": "Model unavailable"})], 1, "Model unavailable"),
    ([event("item.completed", item={"type": "agent_message", "text": "Partial"})], 0, "before completing"),
    ([event("turn.completed")], 2, "status 2"),
])
async def test_incomplete_or_failed_turn_is_reported(monkeypatch, tmp_path, events, code, message):
    monkeypatch.setattr(codex_executor, "launch_command", lambda: ["codex"])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process(events, code=code)))
    with pytest.raises(RuntimeError, match=message):
        await codex_executor.CodexCliExecutor(tmp_path).run(Task(1, "agent", "List files", started=0), AsyncMock())


@pytest.mark.asyncio
async def test_cancellation_cleans_up_process(monkeypatch, tmp_path):
    proc = process([], eof=False)
    spawn = AsyncMock(return_value=proc)
    stop = AsyncMock()
    monkeypatch.setattr(codex_executor, "launch_command", lambda: ["codex"])
    monkeypatch.setattr(codex_executor, "stop_process", stop)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    running = asyncio.create_task(codex_executor.CodexCliExecutor(tmp_path).run(Task(1, "agent", "List files", started=0), AsyncMock()))
    await asyncio.sleep(0)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    stop.assert_awaited_once_with(proc)


def test_windows_npm_shim_uses_node(monkeypatch, tmp_path):
    shim = tmp_path / "codex.CMD"
    script = tmp_path / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    script.parent.mkdir(parents=True)
    script.touch()
    monkeypatch.setattr(codex_executor, "command", lambda: str(shim))
    monkeypatch.setattr(codex_executor.shutil, "which", lambda name: "node.exe")
    assert codex_executor.launch_command() == ["node.exe", str(script)]


@pytest.mark.asyncio
async def test_session_dispatches_a_subprocess_and_records_its_result(monkeypatch, tmp_path):
    import sys

    from jev_interaction.adapters.base import Segment
    from jev_interaction.testing import scripted_session

    script = """
import json
import sys

assert sys.stdin.read() == "List the files"
events = [
    {"type": "item.started", "item": {"type": "command_execution", "command": "list files"}},
    {"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0}},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "Found two files."}},
    {"type": "turn.completed"},
]
for entry in events:
    print(json.dumps(entry), flush=True)
"""
    monkeypatch.setattr(codex_executor, "launch_command", lambda: [sys.executable, "-c", script])
    executor = codex_executor.CodexCliExecutor(tmp_path)
    session, events, _ = scripted_session(executors={"agent": executor})
    session.llm.out = ("/task agent: List the files",)
    try:
        await session.on_segment(Segment("List the files"))
        await session.respond("spoke")
        task = session.tasks[0]
        await asyncio.wait_for(session._work[task.id][0], timeout=10)
        assert task.status == "done" and task.result == "Found two files."
        assert any(e.get("progress") == "list files" for e in events if e["type"] == "task")
        assert any("Found two files." in entry.text for entry in session.ledger.turns)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_workbench_sends_summary_with_original_result(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from fastapi import WebSocketDisconnect

    from jev_interaction.server import app as server

    task = Task(1, "agent", "Check README", started=0)
    task.status, task.result = "done", "README.md exists."
    summary_model = Mock()
    summary_model.aclose = AsyncMock()

    async def summarize(messages, *, max_tokens):
        assert json.loads(messages[-1]["content"])["result"] == task.result
        yield "找到了 README.md。"

    summary_model.lines = summarize
    providers = {"judge": Mock(aclose=AsyncMock()), "llm": summary_model}
    monkeypatch.setattr(server.registry, "create", lambda name, **_: providers[name])
    monkeypatch.setattr(server.registry, "missing_settings", lambda: [])
    monkeypatch.setattr(server, "make_recognizer", lambda language: None)
    monkeypatch.setattr(server, "make_synthesizer", lambda *args: None)
    monkeypatch.setattr(server, "best_vad", lambda: None)
    monkeypatch.setattr(server, "CODEX_EXEC", True)
    monkeypatch.setattr(server, "HUB", None)
    monkeypatch.setattr(server, "RECORD", False)
    monkeypatch.setenv("JEV_CODEX_CWD", str(tmp_path))

    class Session:
        def __init__(self, profile, *, send, **kwargs):
            self.send = send
            self.tasks = [task]
            self.pending = []

        def _spawn(self, coro):
            self.pending.append(asyncio.create_task(coro))

        async def start(self):
            await self.send({"type": "task", "id": 1, "status": "done"})
            await asyncio.gather(*self.pending)

        async def close(self):
            pass

    monkeypatch.setattr(server, "Session", Session)
    ws = AsyncMock(headers={"host": "127.0.0.1:8080"}, client=SimpleNamespace(host="127.0.0.1"))
    ws.receive_text.return_value = json.dumps({"workbench": "codex", "profile": "pet_zh"})
    ws.receive.side_effect = WebSocketDisconnect()
    await server.call(ws)

    result = json.loads(ws.send_text.await_args.args[0])
    assert result["result"] == "README.md exists."
    assert {"type": "task_summary", "id": 1, "text": "找到了 README.md。"} in [
        call.args[0] for call in ws.send_json.await_args_list
    ]
    summary_model.aclose.assert_awaited_once()
