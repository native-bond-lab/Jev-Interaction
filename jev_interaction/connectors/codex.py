"""Codex CLI task adapter.

MCP handles voice lifecycle and non-secret settings. Tasks go from the hub to `codex exec --json`; its JSONL events
become the hub's progress and result events, outside the Codex chat/tool channel.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import threading
import uuid
from collections.abc import Sequence

from ..harness import where
from .claude_code import Connector as SharedConnector
from .claude_code import Service

SERVER = "jev-interaction-codex"
HARNESS = "Codex CLI"
TASK_TIMEOUT_S = 1800.0
RECONNECT_S = 2.0
POST_TURN_EXIT_S = 0.5
MCP_NAME = os.getenv("JEV_CODEX_MCP_NAME", "jev-interaction")
WINDOWS_RUNTIME_FAILURES = (
    "app runtime provisioning service is unavailable",
    "registered Core process has no package identity",
)

START = {"name": "start", "description": "Start the voice call and connect Codex CLI as a task executor.",
         "inputSchema": {"type": "object", "properties": {}}}
STOP = {"name": "stop", "description": "Stop voice interaction and its Codex task processes.",
        "inputSchema": {"type": "object", "properties": {}}}
STATUS = {"name": "status", "description": "Report whether the voice task connector is running.",
          "inputSchema": {"type": "object", "properties": {}}}
SETUP = {"name": "setup", "description": "Save provider names and non-secret voice settings. Never enter API keys here.",
         "inputSchema": {"type": "object", "required": ["values"], "properties": {
             "values": {"type": "object", "additionalProperties": {"type": "string"}}}}}
INSTRUCTIONS = (
    "The `start` tool turns on voice interaction and `stop` turns it off. Use `setup` only for provider names and "
    "non-secret settings; API keys belong in the Jev-Interaction settings page or .env. The connector receives tasks "
    "from the local hub and runs them with `codex exec --json` in this project folder. Progress and the final result "
    "return through the hub. The model used for the voice conversation is configured separately by Jev-Interaction."
)


def _progress(item: dict, *, completed: bool = False) -> str:
    kind = item.get("type")
    if kind == "command_execution":
        command = " ".join(str(item.get("command") or "").split())
        if command and not completed:
            lowered = command.lower()
            if re.search(r"\b(?:pytest|jest|vitest|unittest|cargo test|go test)\b", lowered):
                return "running the relevant tests"
            if re.search(r"\b(?:rg|grep|findstr|select-string)\b", lowered):
                return "searching the relevant code"
            if re.search(r"\b(?:git status|git diff|git log|git show)\b", lowered):
                return "checking code changes and history"
            if re.search(r"\b(?:get-content|cat|sed|type)\b", lowered):
                return "reviewing the relevant files"
            return "working through the task"
        return "Codex completed a command" if completed else "working through the task"
    if kind == "file_change":
        changes = item.get("changes") or []
        paths = [str(change.get("path") or "") for change in changes if isinstance(change, dict) and change.get("path")]
        if paths and not completed:
            names = ", ".join(pathlib.Path(path).name for path in paths[:3])
            return f"editing {names[:100]}"
        return "Codex changed files" if completed else "Codex is changing files"
    if kind == "web_search":
        query = " ".join(str(item.get("query") or "").split())
        if query and not completed:
            return f"searching the web for {query[:80]}"
        return "Codex finished searching" if completed else "Codex is searching the web"
    if kind == "mcp_tool_call":
        tool = str(item.get("tool_name") or item.get("name") or "")
        if tool and not completed:
            return f"using {tool[:80]}"
        return "Codex finished using a tool" if completed else "Codex is using a tool"
    return ""


def _windows_sandbox_args(platform: str | None = None) -> list[str]:
    platform = platform or sys.platform
    if platform == "win32":
        # Prefer the Windows sandbox runtime that avoids legacy provisioning failures when available.
        return ["-c", "features.prefer_mxc=true"]
    return []


class CodexConnector:
    def __init__(self, cwd: str, out=None, *, codex_bin: str | Sequence[str] | None = None,
                 service: Service | None = None, task_timeout_s: float | None = None):
        self.cwd = str(pathlib.Path(cwd).resolve())
        self.out = out or sys.stdout
        self.service = service or Service(llm_default=None)
        self.codex_bin = codex_bin or os.getenv("JEV_CODEX_BIN") or os.getenv("CODEX_CLI_PATH") or shutil.which("codex") or "codex"
        configured_timeout = os.getenv("JEV_CODEX_TASK_TIMEOUT_S") if task_timeout_s is None else task_timeout_s
        try:
            parsed_timeout = float(configured_timeout or TASK_TIMEOUT_S)
        except (TypeError, ValueError):
            parsed_timeout = TASK_TIMEOUT_S
        self.task_timeout_s = min(86400.0, max(1.0, parsed_timeout)) if math.isfinite(parsed_timeout) else TASK_TIMEOUT_S
        self.session_id = uuid.uuid4().hex
        self.url: str | None = None
        self.hub = None
        self.reader: asyncio.Task | None = None
        self.reconnector: asyncio.Task | None = None
        self.worker: asyncio.Task | None = None
        self.on = False
        self.queue: asyncio.Queue = asyncio.Queue()
        self.pending: dict[str, int] = {}
        self.processes: dict[str, asyncio.subprocess.Process] = {}
        self.threads: dict[str, str] = {}
        self.cancelled: set[str] = set()
        self.calls: dict[object, asyncio.Task] = {}
        self._write_lock = threading.Lock()

    def _command(self) -> list[str] | None:
        if not isinstance(self.codex_bin, str):
            return list(self.codex_bin) or None
        found = shutil.which(self.codex_bin)
        if found:
            return [found]
        return [self.codex_bin] if pathlib.Path(self.codex_bin).is_file() else None

    def write(self, message: dict) -> None:
        with self._write_lock:
            self.out.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
            self.out.flush()

    async def _send(self, event: dict) -> bool:
        if self.hub is None:
            return False
        try:
            await self.hub.send(json.dumps(event, ensure_ascii=False))
            return True
        except Exception:  # noqa: BLE001 - the call server may have gone away
            return False

    async def _join(self) -> None:
        import websockets

        try:
            self.hub = await websockets.connect(self.url or where(), max_size=None, proxy=None)
        except TypeError:  # websockets before 15 has no proxy argument
            self.hub = await websockets.connect(self.url or where(), max_size=None)
        await self._send({"type": "hello", "harness": HARNESS, "session_id": self.session_id,
                          "cwd": self.cwd, "steer": "turn", "acks": True})
        self.reader = asyncio.get_running_loop().create_task(self._read_hub(self.hub))

    async def _read_hub(self, ws) -> None:
        try:
            async for raw in ws:
                await self._hub_event(json.loads(raw))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - reconnect below if the call server is still up
            pass
        finally:
            if self.hub is ws:
                self.hub = None
                for process in list(self.processes.values()):
                    await self._terminate(process)

    async def _reconnect(self) -> None:
        while self.on:
            if self.hub is None:
                try:
                    await self._join()
                except Exception:  # noqa: BLE001 - the bounded retry keeps an active call recoverable
                    pass
            await asyncio.sleep(RECONNECT_S)

    async def _hub_event(self, event: dict) -> None:
        kind, task_id = event.get("type"), str(event.get("task") or "")
        if kind == "prompt" and event.get("text"):
            await self._send({"type": "turn_start", "text": event["text"], "ours": True})
            self._enqueue(task_id, str(event["text"]))
        elif kind == "steer" and event.get("text"):
            await self._send({"type": "turn_start", "text": event["text"], "ours": True})
            self._enqueue(task_id, str(event["text"]))
        elif kind == "cancel":
            self.cancelled.add(task_id)
            process = self.processes.get(task_id)
            if process is not None:
                await self._terminate(process)

    def _enqueue(self, task_id: str, prompt: str) -> None:
        self.pending[task_id] = self.pending.get(task_id, 0) + 1
        self.queue.put_nowait((task_id, prompt))

    async def _work(self) -> None:
        while True:
            task_id, prompt = await self.queue.get()
            try:
                if task_id and task_id not in self.cancelled:
                    await self._execute(task_id, prompt)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - every task ends with a hub event
                if task_id not in self.cancelled:
                    await self._send({"type": "turn_end", "text": "", "error": str(exc)[:300]})
            finally:
                remaining = self.pending.get(task_id, 1) - 1
                if remaining > 0:
                    self.pending[task_id] = remaining
                else:
                    self.pending.pop(task_id, None)
                    self.cancelled.discard(task_id)
                self.queue.task_done()

    def _argv(self, task_id: str) -> list[str]:
        command = self._command()
        if not command:
            raise RuntimeError("Codex CLI was not found; install it or set JEV_CODEX_BIN")
        server = f"mcp_servers.{MCP_NAME}"
        common = ["--json", *_windows_sandbox_args(), "-c", f"{server}.command={json.dumps(sys.executable)}",
                  "-c", f"{server}.args={json.dumps(['-m', 'jev_interaction.cli', 'connect', 'codex'])}",
                  "-c", f"{server}.enabled=false", "-c", 'sandbox_mode="workspace-write"', "--cd", self.cwd,
                  "--skip-git-repo-check"]
        thread_id = self.threads.get(task_id)
        if thread_id:
            return [*command, "exec", *common, "resume", thread_id, "-"]
        return [*command, "exec", *common, "-"]

    async def _execute(self, task_id: str, prompt: str) -> None:
        options = {"stdin": asyncio.subprocess.PIPE, "stdout": asyncio.subprocess.PIPE,
                   "stderr": asyncio.subprocess.DEVNULL, "limit": 1 << 22}
        if os.name != "nt":
            options["start_new_session"] = True
        process = await asyncio.create_subprocess_exec(*self._argv(task_id), **options)
        self.processes[task_id] = process
        try:
            process.stdin.write(prompt.encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()
            loop, deadline = asyncio.get_running_loop(), asyncio.get_running_loop().time() + self.task_timeout_s
            result, error, ended, pending_update = "", "", False, ""

            async def publish_update() -> None:
                nonlocal pending_update
                if pending_update:
                    await self._send({"type": "update", "text": pending_update})
                    pending_update = ""

            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                try:
                    raw = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
                except asyncio.TimeoutError:
                    raise RuntimeError(f"Codex task exceeded its {self.task_timeout_s:g} second limit") from None
                if not raw:
                    break
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                kind = event.get("type")
                if kind == "thread.started" and event.get("thread_id"):
                    self.threads[task_id] = str(event["thread_id"])
                elif kind == "item.started":
                    await publish_update()
                    item = event.get("item") or {}
                    update = _progress(item)
                    if update:
                        await self._send({"type": "progress", "text": update})
                elif kind == "item.completed":
                    item = event.get("item") or {}
                    if item.get("type") == "agent_message":
                        await publish_update()
                        message = str(item.get("text") or "")
                        if message.strip():
                            result, pending_update = message, message[:2000]
                    else:
                        await publish_update()
                    if item.get("type") == "command_execution" and item.get("status") == "failed":
                        output = str(item.get("aggregated_output") or "")
                        if any(message in output for message in WINDOWS_RUNTIME_FAILURES):
                            raise RuntimeError(
                                "Codex's Windows execution runtime is unavailable. "
                                "Provision the Windows sandbox with Codex's elevated setup, then retry the task."
                            )
                    update = _progress(item, completed=True)
                    if update:
                        await self._send({"type": "step_done"})
                elif kind == "turn.failed":
                    detail = event.get("error")
                    error = str(detail.get("message") if isinstance(detail, dict) else detail or "Codex could not finish the task")
                    ended = True
                    break
                elif kind == "error":
                    error = str(event.get("message") or "Codex CLI reported an error")
                    ended = True
                    break
                elif kind == "turn.completed":
                    result = str(event.get("last_agent_message") or result)
                    ended = True
                    break
            if ended and process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), timeout=POST_TURN_EXIT_S)
                except asyncio.TimeoutError:
                    await self._terminate(process)
            if error:
                raise RuntimeError(error[:300])
            if not ended:
                raise RuntimeError(f"Codex CLI exited with status {process.returncode} before completing the task")
            if not result.strip():
                raise RuntimeError("Codex completed the turn without a final response")
            if task_id in self.cancelled:
                return
            await self._send({"type": "turn_end", "text": result})
        finally:
            if process.returncode is None:
                await self._terminate(process)
            if self.processes.get(task_id) is process:
                self.processes.pop(task_id, None)

    @staticmethod
    async def _terminate(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        if os.name == "nt":
            try:
                await asyncio.wait_for(asyncio.to_thread(
                    subprocess.run, ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5),
                    timeout=6)
            except (OSError, asyncio.TimeoutError, subprocess.TimeoutExpired):
                pass
            if process.returncode is None:
                process.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except OSError:
                process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            process.kill()
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass

    async def start(self) -> str:
        if self.on:
            if self.hub is not None:
                return "Voice interaction is already on."
            if self.worker is None or self.worker.done():
                self.worker = asyncio.create_task(self._work())
            if self.reconnector is None or self.reconnector.done():
                self.reconnector = asyncio.create_task(self._reconnect())
            return "Voice interaction is reconnecting."
        if not self._command():
            return "Codex CLI was not found. Install it or set JEV_CODEX_BIN to its executable path."
        url, why = await asyncio.to_thread(self.service.start)
        if why:
            return f"Voice interaction did not start: {why.replace('call listen again', 'call start again')}"
        self.url = url
        try:
            await self._join()
        except Exception as exc:  # noqa: BLE001 - start has a user-facing result
            await asyncio.to_thread(self.service.stop)
            return f"Voice interaction could not join its local task hub: {type(exc).__name__}"
        self.on = True
        self.worker = asyncio.create_task(self._work())
        self.reconnector = asyncio.create_task(self._reconnect())
        return "Voice interaction is on. Codex CLI is connected for background tasks."

    async def stop(self) -> str:
        self.on = False
        tasks = [task for task in (self.reconnector, self.reader, self.worker) if task is not None]
        for task in tasks:
            task.cancel()
        for process in list(self.processes.values()):
            await self._terminate(process)
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=12)
            except asyncio.TimeoutError:
                pass
        if self.hub is not None:
            try:
                await asyncio.wait_for(self.hub.close(), timeout=2)
            except asyncio.TimeoutError:
                pass
            self.hub = None
        while True:
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            else:
                self.queue.task_done()
        self.pending.clear()
        self.cancelled.clear()
        self.threads.clear()
        await asyncio.to_thread(self.service.stop)
        return "Voice interaction is off."

    async def _call(self, mid, name: str, args: dict) -> None:
        try:
            if name == "start":
                text = await self.start()
            elif name == "stop":
                text = await self.stop()
            elif name == "status":
                text = "Voice interaction is on." if self.on else "Voice interaction is off."
            elif name == "setup":
                text = SharedConnector.setup(args.get("values") or {})
            else:
                self.write({"id": mid, "error": {"code": -32602, "message": f"no such tool: {name}"}})
                return
            self.write({"id": mid, "result": {"content": [{"type": "text", "text": text}]}})
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - report connector failures instead of stranding an MCP call
            self.write({"id": mid, "result": {"isError": True,
                                              "content": [{"type": "text", "text": f"{type(exc).__name__}: {str(exc)[:240]}"}]}})
        finally:
            self.calls.pop(mid, None)

    async def _mcp(self, message: dict) -> None:
        method, mid = message.get("method"), message.get("id")
        if method == "initialize":
            self.write({"id": mid, "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                                              "serverInfo": {"name": SERVER, "version": "0.3.0"},
                                              "instructions": INSTRUCTIONS}})
        elif method == "ping":
            self.write({"id": mid, "result": {}})
        elif method == "tools/list":
            self.write({"id": mid, "result": {"tools": [START, STOP, STATUS, SETUP]}})
        elif method == "tools/call":
            params = message.get("params") or {}
            self.calls[mid] = asyncio.create_task(
                self._call(mid, str(params.get("name") or ""), params.get("arguments") or {}))
        elif method == "notifications/cancelled":
            call = self.calls.get((message.get("params") or {}).get("requestId"))
            if call is not None:
                call.cancel()
        elif mid is not None and method:
            self.write({"id": mid, "error": {"code": -32601, "message": f"no such method: {method}"}})

    async def run(self, stdin=None) -> None:
        loop, messages = asyncio.get_running_loop(), asyncio.Queue()
        stdin = stdin or sys.stdin

        def read() -> None:
            for line in stdin:
                loop.call_soon_threadsafe(messages.put_nowait, line)
            loop.call_soon_threadsafe(messages.put_nowait, None)

        threading.Thread(target=read, daemon=True).start()
        try:
            while (line := await messages.get()) is not None:
                if line.strip():
                    try:
                        await self._mcp(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        finally:
            for call in list(self.calls.values()):
                call.cancel()
            await self.stop()


def main(url: str | None = None, cwd: str | None = None) -> int:
    connector = CodexConnector(cwd or os.getcwd())
    connector.url = url
    asyncio.run(connector.run())
    return 0
