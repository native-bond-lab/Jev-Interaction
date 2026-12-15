"""connectors/agent.py: voice interaction through four commands, for an agent that can only run commands."""
import asyncio
import io
import json

import pytest

from jev_interaction.connectors import agent as A
from jev_interaction.connectors import claude_code as CC


class Hub:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def close(self):
        pass


class NoService:
    stopped = False

    def stop(self):
        self.stopped = True


@pytest.mark.asyncio
async def test_an_agent_listens_does_the_work_says_the_outcome_and_stops_all_by_running_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("JEV_HOME", str(tmp_path))
    monkeypatch.setattr(CC, "LISTEN_S", 0.5)
    cwd, hub, service = str(tmp_path / "proj"), Hub(), NoService()
    c = CC.Connector(cwd, out=io.StringIO(), service=service)

    async def join():
        c.hub = hub
        return ""
    c.join = join
    link = asyncio.ensure_future(A.serve(cwd, c))
    for _ in range(100):
        if A.card(cwd).exists():
            break
        await asyncio.sleep(0.02)
    assert set(json.loads(A.card(cwd).read_text())) == {"port", "token", "pid"}

    assert await A.run("listen", {}, cwd, wait=0.3) == "Nobody has asked for anything. Voice interaction is on."
    asyncio.get_running_loop().call_later(0.8, c.prompts.put_nowait, {"type": "prompt", "task": "3", "text": "run the tests"})
    heard = await A.run("listen", {}, cwd)                     # no limit: waits through "nobody asked" until someone does
    assert heard.startswith("The user asks, out loud (task 3):\nrun the tests")
    assert {"type": "turn_start", "text": "run the tests", "ours": True} in hub.sent

    assert await A.run("say", {"task": "3", "text": "All green."}, cwd) == "Said."
    assert {"type": "say", "task": "3", "text": "All green."} in hub.sent
    assert await A.run("say", {"text": ""}, cwd) == "Nothing was said: give the words."

    bad = json.loads(A.card(cwd).read_text()) | {"token": "x"}  # a command without the file's token gets nothing
    reader, writer = await asyncio.open_connection("127.0.0.1", bad["port"])
    writer.write((json.dumps({"token": "x", "tool": "say", "args": {"text": "hi"}}) + "\n").encode())
    await writer.drain()
    assert await reader.readline() == b""
    writer.close()

    assert await A.run("stop", {}, cwd) == "Voice interaction is off."
    await asyncio.wait_for(link, 10)
    assert service.stopped and not A.card(cwd).exists()
    assert await A.run("say", {"text": "anyone?"}, cwd) == "Voice interaction is not on."


@pytest.mark.asyncio
async def test_a_listen_that_is_interrupted_takes_no_request_with_it(tmp_path, monkeypatch):
    monkeypatch.setenv("JEV_HOME", str(tmp_path))
    cwd, hub = str(tmp_path / "proj"), Hub()
    c = CC.Connector(cwd, out=io.StringIO(), service=NoService())

    async def join():
        c.hub = hub
        return ""
    c.join = join
    link = asyncio.ensure_future(A.serve(cwd, c))
    for _ in range(100):
        if A.card(cwd).exists():
            break
        await asyncio.sleep(0.02)
    waiting = asyncio.ensure_future(A.run("listen", {}, cwd))
    await asyncio.sleep(0.2)
    waiting.cancel()                                           # Esc in the agent: the command is gone
    await asyncio.gather(waiting, return_exceptions=True)
    await asyncio.sleep(0.2)
    c.prompts.put_nowait({"type": "prompt", "task": "1", "text": "what time is it"})
    assert (await A.run("listen", {}, cwd)).startswith("The user asks, out loud (task 1)")   # still there for the next one
    await A.run("stop", {}, cwd)
    await asyncio.wait_for(link, 10)
