"""Run Jev background tasks in a non-interactive Codex subprocess."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

from .adapters.codex_cli import command
from .tasks import Task, Tell


def launch_command() -> list[str]:
    """Resolve npm's Windows shim to its JavaScript entry point."""
    executable = Path(command())
    if executable.suffix.lower() not in (".cmd", ".bat"):
        return [str(executable)]
    script = executable.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    bundled_node = executable.with_name("node.exe")
    node = str(bundled_node) if bundled_node.is_file() else shutil.which("node")
    if node and script.is_file():
        return [node, str(script)]
    raise RuntimeError("Cannot launch the Codex batch shim. Set JEV_CODEX_BIN to codex.exe or install Codex and Node through npm.")


async def stop_process(proc: asyncio.subprocess.Process) -> None:
    """Stop the Codex process and its subprocesses, then drain its output."""
    if proc.returncode is None:
        if os.name == "nt":
            with suppress(OSError):
                killer = await asyncio.create_subprocess_exec(
                    "taskkill.exe", "/PID", str(proc.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                await killer.wait()
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
        else:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
    await proc.communicate()


class CodexCliExecutor:
    """Translate a Codex JSONL turn into Jev's background task events."""

    describe = ("work for Codex in the configured project directory, such as reading files, changing code or running commands. "
                "Give the complete request; the executor starts a new Codex session for each task.")

    def __init__(self, cwd: Path, *, preview: Callable[[Task], Awaitable[None]] | None = None,
                 trace: Callable[[int, dict], Awaitable[None]] | None = None):
        self.cwd = cwd.resolve()
        self.preview = preview
        self.trace = trace

    async def run(self, task: Task, tell: Tell) -> str:
        if self.preview is not None:
            await self.preview(task)
        argv = launch_command() + ["exec", "--json", "--color", "never", "--disable", "plugins", "--disable", "hooks",
                                   "--skip-git-repo-check", "-s", "workspace-write", "-C", str(self.cwd), "-"]
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=self.cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=os.name != "nt", limit=1 << 22,
        )
        try:
            with suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write(task.about.encode())
                await proc.stdin.drain()
            proc.stdin.close()
            return await self._result(proc, task, tell)
        except BaseException:
            if proc.returncode is None:
                await stop_process(proc)
            raise

    async def _result(self, proc: asyncio.subprocess.Process, task: Task, tell: Tell) -> str:
        final = failure = ""
        completed = False
        async for raw in proc.stdout:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "turn.completed":
                completed = True
            elif kind == "turn.failed":
                failure = str((event.get("error") or {}).get("message") or "Codex did not complete its turn")
            elif kind == "error" and not failure:
                failure = str(event.get("message") or "")
            item = event.get("item") or {}
            if item.get("type") == "command_execution":
                if self.trace is not None and kind == "item.completed":
                    output = str(item.get("aggregated_output") or "")
                    await self.trace(task.id, {"command": str(item.get("command") or ""), "exit_code": item.get("exit_code"),
                                               "output": output[-24000:], "truncated": len(output) > 24000})
                if kind == "item.started":
                    await tell.activity(str(item.get("command") or "Running a command")[:160])
                elif kind == "item.completed":
                    await tell.progress(f"Command finished (exit {item.get('exit_code')})")
                    await tell.activity_done()
            elif kind == "item.completed" and item.get("type") == "agent_message":
                final = str(item.get("text") or "").strip() or final
        code = await proc.wait()
        if code or not completed:
            raise RuntimeError(failure[:200] or (f"Codex exited with status {code}" if code else "Codex exited before completing its turn"))
        return final
