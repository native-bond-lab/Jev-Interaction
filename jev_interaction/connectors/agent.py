"""Voice interaction for a coding agent that can do no more than run a command.

The plugin for Claude Code (claude_code.py) is an MCP server with hooks. Where a harness will not take those from a
plugin (Claude's plugin directory accepts them from verified organizations only), the same link is reached through four
commands the agent runs itself:

    jev-interaction agent listen          wait for what the user asks for out loud; prints it (--wait N: at most N s)
    jev-interaction agent say --task N "what to tell them"
    jev-interaction agent setup NAME=value ...
    jev-interaction agent stop

Behind them one small process per project folder holds the link to the call server (it starts with the first `listen`
and ends with `stop`, or ten minutes after the last command let go of it). The commands reach it on a local port named
in ~/.jev-interaction/agents/<folder>.json, with a token only that file holds.

Less than the full plugin: no hooks, so the voice does not hear what the agent is doing step by step, does not notice a
turn the user typed, and a permission prompt is not read out. It hears a task start, and its outcome.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import pathlib
import secrets
import subprocess
import sys
import time

from . import claude_code as CC

IDLE_S = 600.0                   # nothing waiting on the link this long: the session is gone, and so is its link
START_S = 20.0                   # how long a command waits for the link's process to come up
NOBODY = "Nobody has asked for anything."


def card(cwd: str) -> pathlib.Path:
    home = pathlib.Path(os.getenv("JEV_HOME") or CC.HOME)
    return home / "agents" / f"{hashlib.sha1(os.path.abspath(cwd).encode()).hexdigest()[:12]}.json"


# ---------------------------------------------------------------------- the link's process
async def answer(c: CC.Connector, tool: str, args: dict, done: asyncio.Event) -> str:
    if tool == "listen":
        wait = float(args.get("wait") or 0)
        if not wait:
            return await c.listen()
        why = await c.join()                      # starting the call server is not what the limit is for
        if why:
            return f"Voice interaction did not start: {why}."
        try:
            return await asyncio.wait_for(c.listen(), wait)
        except asyncio.TimeoutError:
            return f"{NOBODY} Voice interaction is on."
    if tool == "say":
        words = str(args.get("text") or "").strip()
        if not words:
            return "Nothing was said: give the words."
        sent = await c.to_hub({"type": "say", "task": str(args.get("task") or c.task), "text": words})
        c.said.set()
        return "Said." if sent else "Voice interaction is not on: nothing was said."
    if tool == "setup":
        return c.setup(args.get("values") or {})
    if tool == "stop":
        await c.leave()
        await asyncio.to_thread(c.service.stop)
        done.set()
        return "Voice interaction is off."
    return f"no such command: {tool}"


async def serve(cwd: str, connector: CC.Connector | None = None) -> None:
    c = connector or CC.Connector(cwd, out=open(os.devnull, "w", encoding="utf-8"))   # noqa: SIM115 - lives as long as this
    c.loop = True                                 # no hook wakes this agent: it waits in `listen`
    token, done, busy, last = secrets.token_hex(16), asyncio.Event(), set(), [time.monotonic()]

    async def on(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        mine = asyncio.current_task()
        busy.add(mine)
        try:
            m = json.loads(await reader.readline() or b"{}")
            if not secrets.compare_digest(str(m.get("token") or ""), token):
                return
            work = asyncio.ensure_future(answer(c, str(m.get("tool")), m.get("args") or {}, done))
            gone = asyncio.ensure_future(reader.read())          # the command was interrupted: nothing is taken for it
            await asyncio.wait({work, gone}, return_when=asyncio.FIRST_COMPLETED)
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                c.on = False
                return
            gone.cancel()
            writer.write((json.dumps({"text": work.result()}, ensure_ascii=False) + "\n").encode())
            await writer.drain()
        except Exception:  # noqa: BLE001 - one command failing is not the link failing
            pass
        finally:
            busy.discard(mine)
            last[0] = time.monotonic()
            with contextlib.suppress(Exception):
                writer.close()

    server = await asyncio.start_server(on, "127.0.0.1", 0)
    f = card(cwd)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"port": server.sockets[0].getsockname()[1], "token": token, "pid": os.getpid()}))
    with contextlib.suppress(OSError):
        f.chmod(0o600)
    try:
        while not done.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(done.wait(), 5)
            if not busy and time.monotonic() - last[0] > float(os.getenv("JEV_AGENT_IDLE_S") or IDLE_S):
                break
    finally:
        server.close()
        with contextlib.suppress(Exception):
            if json.loads(f.read_text()).get("token") == token:
                f.unlink()
        await c.leave()
        await asyncio.to_thread(c.service.stop)


# ---------------------------------------------------------------------- the commands
async def _ask(cwd: str, tool: str, args: dict) -> str | None:
    """The link's answer, or None when no link is up for this folder."""
    try:
        at = json.loads(card(cwd).read_text())
        reader, writer = await asyncio.open_connection("127.0.0.1", int(at["port"]))
    except (OSError, ValueError, KeyError):
        return None
    try:
        writer.write((json.dumps({"token": at["token"], "tool": tool, "args": args}) + "\n").encode())
        await writer.drain()
        line = await reader.readline()
        return json.loads(line)["text"] if line else None
    finally:
        writer.close()


async def run(tool: str, args: dict, cwd: str, wait: float = 0) -> str:
    until = time.monotonic() + wait if wait else None
    if tool == "listen" and wait:
        args = {**args, "wait": wait}
    said = await _ask(cwd, tool, args)
    if said is None and tool in ("say", "stop"):
        return "Voice interaction is not on."
    if said is None:                              # the first command of the session: the link's process is started
        log = card(cwd).with_suffix(".log")
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "ab") as out:
            subprocess.Popen([sys.executable, "-m", "jev_interaction.cli", "agent", "serve", "--cwd", cwd],
                             stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        t0 = time.monotonic()
        while said is None and time.monotonic() - t0 < START_S:
            await asyncio.sleep(0.3)
            said = await _ask(cwd, tool, args)
        if said is None:
            return f"Voice interaction did not start: its link did not come up (see {log})."
    while tool == "listen" and said.startswith(NOBODY) and (until is None or time.monotonic() < until):
        said = await _ask(cwd, tool, args) or "Voice interaction is off."     # still nobody: keep waiting, quietly
    return said


def main(a) -> int:
    cwd = a.cwd or os.getenv("CLAUDE_PROJECT_DIR") or os.getcwd()
    if a.tool == "serve":
        asyncio.run(serve(cwd))
        return 0
    if a.tool == "say":
        args = {"task": a.task or "", "text": " ".join(a.words)}
    elif a.tool == "setup":
        args = {"values": dict(w.split("=", 1) for w in a.words if "=" in w)}
    else:
        args = {}
    print(asyncio.run(run(a.tool, args, cwd, a.wait)))
    return 0
