"""Claude Code's side of voice interaction: the server of the `interaction` plugin (connectors/claude-code/).

The harness starts this process with the session, as an MCP server on stdio. Nothing happens until the user runs the
plugin's start command (/interaction:start); then the session itself keeps the
loop going, with three tools:

    listen    waits for what the user asks for out loud and returns it. The first call brings the voice up: it finds
              the call server on this machine or starts one (a free port, the hub on, the call on the computer's own
              microphone and speakers: local.py), and joins its hub
    say       words for the user to hear: the outcome of a task, in a sentence or two
    stop      ends voice interaction
    setup     the first time: keeps what the user chose (the fast model that talks, the speech providers)

There is no page and no window. What has to be chosen the first time is asked in the session; keys are not typed into
it, they go in ~/.jev-interaction/.env.

So the session works as it always does, on its own model; the talking is done by the call server, on the fast model the
user chose (JEV_FAST_MODEL, the harness's own: adapters/claude_cli.py). No channel and no launch
flag are involved.

The harness's hooks report what the session is doing by calling a fourth tool, `hook`, which the model is never shown
(hooks of type mcp_tool): a prompt typed, a tool about to run, a permission asked, the turn ended.

Between requests the session is idle, so the keyboard is the user's and slash commands run at once. A second Stop hook
(scripts/wait.mjs, asyncRewake) waits in the background and wakes the session with the next thing asked out loud
(`rewakes`). The older loop, one endless turn of `listen` calls kept going by a Stop hook that answered "call listen",
is still there for a Claude Code without asyncRewake (JEV_CONNECT_LOOP=listen).

The hub's small protocol is in harness.py. What Claude Code cannot do from outside: a turn that is running cannot be
interrupted, so more words for a task are heard when it next listens.

MCP is spoken by hand here (newline-delimited JSON-RPC): a handful of messages, nothing to install beside this package.
"""
from __future__ import annotations

import asyncio
import getpass
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import threading
import uuid

from ..harness import needs, where

HARNESS = "Claude Code"          # whose plugin started this: `be` sets these for another harness
TALKER = "claude-code"           # the responder that is that harness's own model (adapters/registry.py)
CONFIGURE = "/plugin configure interaction@jev-interaction"   # where Claude Code asks for the plugin's keys
FAST = "haiku"                   # a fast model of its own, as an example in what the session is told
SERVER = "jev"
LISTEN_S = 45 * 60               # a listen call ends after this with "nobody asked"; under the server's tool time limit
SAY_S = 1.0                      # a listen that arrives before the say sent with it waits this long for it
HOME = pathlib.Path.home() / ".jev-interaction"

INSTRUCTIONS = (
    "Voice interaction (the interaction plugin's start command): the user talks to a voice companion, which hands what they ask "
    "for to you through the `listen` tool. Take each as you would a typed prompt of theirs. They are listening, not "
    "reading: when a task is done, call `say` with its number and what to tell them, a sentence or two in plain spoken "
    "words, what matters and nothing else, no code, no paths, no lists; the details stay on the screen. Then do as the "
    "request's own last sentence says: end your turn, or call `listen` again.")

LISTEN = {"name": "listen", "description": "Start voice interaction, or wait for what the user asks for out loud. Its "
          "answer says what to do next: usually to end the turn, since requests then arrive by themselves.", "inputSchema": {"type": "object", "properties": {}}}
SAY = {"name": "say", "description": "Say something to the user out loud: the outcome of what they asked for by voice, or "
       "something they need to know now. A sentence or two of plain spoken words.",
       "inputSchema": {"type": "object", "required": ["text"], "properties": {
           "text": {"type": "string", "description": "what to say, as it should be heard"},
           "task": {"type": "string", "description": "the number of the task this answers, as listen gave it"}}}}
SETUP = {"name": "setup", "description": "Keep what the user chose for voice interaction (the fast model that does the "
         "talking, the speech providers), as listen asked for the first time. Never a key: keys go in the file listen names.",
         "inputSchema": {"type": "object", "required": ["values"], "properties": {"values": {
             "type": "object", "description": "setting name -> value, for example {\"JEV_FAST_MODEL\": \"<a fast model>\"}",
             "additionalProperties": {"type": "string"}}}}}
STOP = {"name": "stop", "description": "End voice interaction (the user asked to, or typed that they are done with it).",
        "inputSchema": {"type": "object", "properties": {}}}
WAITERS = HOME / "connect"       # one small file per session: the port its waiter reaches this server on (wait.mjs)
VOICE_ON = ("Voice interaction is on. End your turn now, with a few words that it is on: what the user asks out loud "
            "will reach this session by itself, as a message that starts with \"The user asks, out loud\", and the "
            "keyboard stays theirs meanwhile. Do not call listen again to wait.")


def rewakes() -> bool:
    """Between requests the session is idle and a background hook wakes it when the user asks for something out loud
    (hooks.json: the Stop hook with asyncRewake, scripts/wait.mjs). So what they type, slash commands included, is taken at
    once: a session kept inside one endless turn of `listen` calls held every command until the turn ended, which it
    never did (/interaction:stop sat queued for 32 minutes). JEV_CONNECT_LOOP=listen keeps the older loop, for a
    Claude Code without asyncRewake."""
    return (os.getenv("JEV_CONNECT_LOOP") or "").strip().lower() != "listen"


def asked(task: str, text: str, then: str) -> str:
    return (f"The user asks, out loud (task {task}):\n{text}\n\nDo it as you would a typed request. When it is done, "
            f'call say with task "{task}" and what to tell them, a sentence or two of plain spoken words. {then}')


KEEP_ON = json.dumps({"decision": "block", "reason": "Voice interaction is on. Call the listen tool to wait for what the "
                      "user says next; call stop instead if they asked to end it."})


# ---------------------------------------------------------------------- hooks -> the hub's events
def _doing(tool: str, given: dict) -> str:
    """A tool call in a few words, for the voice to say how far the work has got. Harnesses name their tools
    differently (Bash, shell, exec_command; Edit, apply_patch), so the kind of tool is read from its name."""
    given = given if isinstance(given, dict) else {}
    name = os.path.basename(str(given.get("file_path") or given.get("notebook_path") or given.get("path") or ""))
    kind = tool.lower()
    if re.search(r"bash|shell|exec|command", kind):
        cmd = given.get("command")
        cmd = " ".join(map(str, cmd)) if isinstance(cmd, list) else str(cmd or "")
        return f"running: {given.get('description') or cmd[:80]}"
    if re.search(r"edit|write|patch", kind):
        return f"editing {name}" if name else "editing a file"
    if kind in ("read", "view_image", "read_file"):
        return f"reading {name}" if name else "reading"
    if re.search(r"grep|glob|search_files|find", kind):
        return f"searching for {str(given.get('pattern') or given.get('query') or '')[:60]}"
    if kind in ("task", "agent") or "spawn" in kind:
        return f"a helper is on: {given.get('description') or 'part of it'}"
    if re.search(r"web", kind):
        return "looking something up on the web"
    return f"using {tool}"


OWN = re.compile(r"(^|__|\.|/)(listen|say|stop|setup|hook)$")       # this server's own tools: not work worth telling about


def events(hook: dict) -> list[dict]:
    """One hook payload from Claude Code as the hub's events (harness.py)."""
    name, tool = hook.get("hook_event_name"), str(hook.get("tool_name") or "")
    if name == "UserPromptSubmit":
        return [{"type": "turn_start", "text": str(hook.get("prompt") or ""), "ours": False}]
    if name == "PreToolUse":                      # a new tool call: whatever was asked about the one before is settled
        return [] if OWN.search(tool) else [{"type": "tool_done"}, {"type": "progress", "text": _doing(tool, hook.get("tool_input") or {})}]
    if name == "PermissionRequest":
        what = _doing(tool, hook.get("tool_input") or {})
        return [] if OWN.search(tool) else [{"type": "ask", "id": "permission", "text": f"{HARNESS} asks to use {tool or 'a tool'} ({what})"}]
    if name in ("PostToolUse", "PostToolUseFailure", "PermissionDenied"):
        return [] if OWN.search(tool) else [{"type": "tool_done"}]
    if name == "Stop":
        return [{"type": "turn_end", "text": str(hook.get("last_assistant_message") or "")}]
    if name == "StopFailure":                     # the turn broke off on an error of the model's service, not on the work
        why = str(hook.get("last_assistant_message") or hook.get("error_details") or hook.get("error") or "an error")
        return [{"type": "turn_end", "text": "", "error": why}]
    return []


def hook_of(args: dict) -> dict:
    """The arguments of a `hook` tool call (hooks.json fills them from the hook's own input, "${tool_name}" and so on)
    as the hook payload `events` reads. A field the hook did not have comes through unfilled and counts as empty."""
    got = {k: ("" if isinstance(v, str) and v.startswith("${") else v) for k, v in args.items()}
    tool_input = {k: got[k] for k in ("description", "command", "file_path", "pattern") if got.get(k)}
    return {"hook_event_name": got.get("event"), "prompt": got.get("prompt"), "tool_name": got.get("tool_name"),
            "tool_input": tool_input, "last_assistant_message": got.get("last_assistant_message"), "error": got.get("error")}


# ---------------------------------------------------------------------- the call server, found or started
def _health(url: str) -> dict | None:
    """The call server behind a hub address, asked how it is; None when nothing answers. Never through a proxy: it is
    on this machine, and a system proxy that does not except 127.0.0.1 would take the request and lose it."""
    import urllib.request
    origin = url.replace("ws://", "http://").split("/harness/")[0]
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(origin + "/api/health", timeout=2) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(origin: str, path: str) -> dict | None:
    import urllib.request
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(origin + path, timeout=3) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return None


def env_file() -> pathlib.Path:
    return pathlib.Path(os.getenv("JEV_HOME") or HOME) / ".env"


def keep(values: dict[str, str]) -> None:
    """Write settings into the call server's .env (private to the user), each name once."""
    f = env_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    lines = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
    left = dict(values)
    for i, line in enumerate(lines):
        name = line.split("=", 1)[0].strip()
        if name in left and not line.lstrip().startswith("#"):
            if left[name] or not line.split("=", 1)[1].strip():      # an empty value never wipes one that is there
                lines[i] = f"{name}={left[name]}"
            del left[name]
    lines += [f"{k}={v}" for k, v in left.items()]
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if os.name == "nt":
        principal = f"{os.getenv('USERDOMAIN')}\\{os.getenv('USERNAME')}" if os.getenv("USERNAME") else getpass.getuser()
        subprocess.run(["icacls", str(f), "/inheritance:r", "/grant:r", f"{principal}:(F)"],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    else:
        f.chmod(0o600)


def unset(origin: str) -> tuple[list[str], list[str], str]:
    """What the call server still needs, read from its own settings: (things to choose, keys to put in the file, the
    choices spelled out for the session to put to the user)."""
    return needs((_get(origin, "/api/settings") or {}).get("steps") or [])


class Service:
    """The call server this connector started; it ends with the connector."""

    def __init__(self):
        self.server: subprocess.Popen | None = None

    def start(self) -> tuple[str, str]:
        """(hub address, "") once a call server is up and set up; ("", why not) otherwise. Blocking: run in a thread."""
        from ..local import available
        url = where()
        health = _health(url)
        if health is None:
            try:
                import fastapi  # noqa: F401  (the call server's extras)
                import uvicorn  # noqa: F401
            except ImportError:
                return "", 'the call server is not installed: pip install "jev-interaction[server,local]"'
            if available():
                return "", available()
            port = _free_port()
            HOME.mkdir(parents=True, exist_ok=True)
            # the call is on this computer's own microphone and speakers, and the talking is done by the harness's own
            # model unless the user chose another
            env = {**os.environ, "JEV_HARNESS": "1", "JEV_HOME": os.getenv("JEV_HOME") or str(HOME), "JEV_LLM_DEFAULT": TALKER,
                   "JEV_LOCAL_AUDIO": os.getenv("JEV_LOCAL_AUDIO") or "1"}
            log = open(HOME / "server.log", "ab")        # noqa: SIM115 - the server's for as long as it runs
            self.server = subprocess.Popen([sys.executable, "-m", "jev_interaction.cli", "serve", "--port", str(port), "--quiet"],
                                           env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
            url = f"ws://127.0.0.1:{port}/harness/ws"
            for _ in range(180):                  # a first start loads models: up to a minute and a half
                health = _health(url)
                if health is not None or self.server.poll() is not None:
                    break
                threading.Event().wait(0.5)
            if health is None:
                self.stop()
                return "", f"the call server did not start (see {HOME / 'server.log'})"
        if health.get("harness") is None:
            return "", "a call server is running on this machine without its hub for coding agents (JEV_HARNESS=1)"
        if health.get("missing"):                 # the first time: the user chooses, here in the session
            choose, keys, said = unset(url.replace("ws://", "http://").split("/harness/")[0])
            if keys:
                keep({k: "" for k in keys})       # the keys' names are in the file, waiting for their values
            self.stop()                           # it is started again, with what they chose, at the next listen
            ask = (f"Ask the user to choose, then call setup with their choices:\n{said}\n" if choose else "")
            key = (f"Keys are not typed into this conversation. Tell the user to give {', '.join(keys)} in the plugin's "
                   f"own options ({CONFIGURE}, kept in the system keychain; then restart Claude Code), or to fill "
                   f"them in in the file {env_file()} (the names are already there).\n" if keys else "")
            return "", f"voice interaction is not set up yet.\n{ask}{key}When that is done, call listen again"
        return url, ""

    def stop(self) -> None:
        p, self.server = self.server, None
        if p is not None and p.poll() is None:
            if os.name == "nt":
                try:
                    subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], check=False,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                if p.poll() is None:
                    p.terminate()
            else:
                try:
                    os.killpg(p.pid, 15)
                except OSError:
                    p.terminate()
            try:
                p.wait(5)                         # gone before anything looks for a call server again
            except subprocess.TimeoutExpired:
                p.kill()
                try:
                    p.wait(2)
                except subprocess.TimeoutExpired:
                    pass


# ---------------------------------------------------------------------- the MCP server
class Connector:
    def __init__(self, cwd: str, out=None, url: str | None = None, service: Service | None = None):
        self.cwd, self.out = cwd, out or sys.stdout
        self.url = url                            # a hub given by hand (a test): joined as it is, nothing started
        self.service = service or Service()
        self.session_id = os.getenv("JEV_CONNECT_SESSION_ID") or uuid.uuid4().hex
        self.hub = None                           # the socket to the call server's hub, while joined
        self.reader: asyncio.Task | None = None
        self.on = False                           # voice interaction is on in this session
        self.prompts: asyncio.Queue = asyncio.Queue()
        self.turn: str | None = None              # the turn the session is in, until it ends: "voice" (a task that
                                                  # listen handed it) or "typed" (the user typed a prompt)
        self.said = asyncio.Event()               # the session has said something for the task it is on
        self.task = ""                            # ... its number
        self.reminded = False                     # ... and has been told once that listen comes after say
        self.calls: dict = {}                     # tool calls in progress, by their request id
        self.waits = None                         # the server the session's waiter connects to (rewakes)
        self.waiter: asyncio.Task | None = None   # the one waiter that gets the next request: the newest
        self.keys: set[str] = set()               # the names the waiter may look this server up by
        self.loop = False                         # no hook wakes this session: it waits in `listen` (connectors/agent.py)
        self._lock = threading.Lock()

    def note(self, what: str, **more) -> None:
        """JEV_CONNECT_LOG names a file: every tool call and its answer is written there, with the time (to see what a
        session really did, in what order)."""
        path = os.getenv("JEV_CONNECT_LOG")
        if path:
            import time
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": round(time.time(), 2), "what": what, **more}, ensure_ascii=False) + "\n")

    def write(self, message: dict) -> None:
        with self._lock:
            self.out.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
            self.out.flush()

    async def to_hub(self, event: dict) -> bool:
        if self.hub is None:
            return False
        try:
            await self.hub.send(json.dumps(event, ensure_ascii=False))
            return True
        except Exception:  # noqa: BLE001 - the call server went away
            self.hub = None
            return False

    # ---- the hub
    async def join(self) -> str:
        """On the hub, or why not (a sentence for the session to tell the user)."""
        if self.hub is not None:
            return ""
        url, why = (self.url, "") if self.url else await asyncio.to_thread(self.service.start)
        if why:
            return why
        import websockets
        try:
            try:
                self.hub = await websockets.connect(url, max_size=None, proxy=None)     # this machine: never a proxy
            except TypeError:                     # websockets before 15: no proxy support, no such argument
                self.hub = await websockets.connect(url, max_size=None)
        except Exception as exc:  # noqa: BLE001
            return f"the call server could not be reached: {type(exc).__name__}"
        await self.to_hub({"type": "hello", "harness": HARNESS, "session_id": self.session_id,
                           "cwd": self.cwd, "steer": "turn", "acks": True})
        self.reader = asyncio.get_running_loop().create_task(self._from_hub(self.hub))
        return ""

    async def _from_hub(self, ws) -> None:
        try:
            async for raw in ws:
                e = json.loads(raw)
                if e.get("type") in ("prompt", "steer") and e.get("text"):
                    self.prompts.put_nowait(e)    # "cancel", "answer": a running turn takes neither from outside
        except Exception:  # noqa: BLE001 - the call server went away: the next listen finds or starts one
            pass
        finally:
            if self.hub is ws:
                self.hub = None

    # ---- the waiter (rewakes): the session is idle, and the next request wakes it
    async def open_waits(self, session: str = "") -> None:
        """Listen on this machine for the session's waiter, and leave the port where it looks: under Claude Code's own
        session id once a hook has given it, and under the project folder until then."""
        if self.waits is None:
            self.waits = await asyncio.start_server(self._waiter, "127.0.0.1", 0)
        port = self.waits.sockets[0].getsockname()[1]
        import hashlib
        for key in filter(None, (session, "cwd-" + hashlib.sha1(os.path.realpath(self.cwd).encode()).hexdigest()[:16])):
            if key not in self.keys and re.fullmatch(r"[\w-]{1,80}", key):
                WAITERS.mkdir(parents=True, exist_ok=True)
                (WAITERS / f"{key}.port").write_text(str(port), encoding="utf-8")
                self.keys.add(key)

    async def _waiter(self, reader, writer) -> None:
        """One waiter: answered with the next request out loud, or with nothing when voice interaction is off, a newer
        waiter took its place, or it went away (its hook timed out; the request stays for the next one)."""
        me = asyncio.current_task()
        if self.waiter is not None and not self.waiter.done():
            self.waiter.cancel()
        self.waiter = me
        answer, get, gone = {}, None, None
        try:
            if self.on:
                get, gone = asyncio.ensure_future(self.prompts.get()), asyncio.ensure_future(reader.read())
                done, _ = await asyncio.wait({get, gone}, return_when=asyncio.FIRST_COMPLETED)
                if get in done:
                    answer = {"text": await self.take(get.result(), "When say has answered, end your turn.")}
        except asyncio.CancelledError:            # a newer waiter, or voice interaction turned off: ends with nothing
            pass
        finally:
            for waiting in (get, gone):           # a request not taken stays in the queue for the next waiter
                if waiting is not None and not waiting.done():
                    waiting.cancel()
            try:
                writer.write((json.dumps(answer, ensure_ascii=False) + "\n").encode())
                writer.close()
            except Exception:  # noqa: BLE001 - the waiter went away first
                pass

    async def take(self, e: dict, then: str) -> str:
        """A request out loud becomes the session's turn: the words it is given."""
        task, self.turn = str(e.get("task") or ""), "voice"
        self.task, self.reminded = task, False
        self.said.clear()
        await self.to_hub({"type": "turn_start", "text": e["text"], "ours": True})
        return asked(task, e["text"], then)

    async def leave(self) -> None:
        self.on, self.turn = False, None
        if self.waiter is not None and not self.waiter.done():
            self.waiter.cancel()                  # its hook ends quietly: nothing more will come
            await asyncio.gather(self.waiter, return_exceptions=True)    # answered before the server goes
        for key in self.keys:
            (WAITERS / f"{key}.port").unlink(missing_ok=True)
        self.keys.clear()
        if self.waits is not None:
            self.waits.close()
            self.waits = None
        ws, self.hub = self.hub, None
        if ws is not None:
            await ws.close()

    # ---- the tools
    async def listen(self) -> str:
        why = await self.join()
        if why:
            self.on = False
            return f"Voice interaction did not start: {why}."
        self.on = True
        if self.turn == "voice":                  # back from the work: that task's turn is over
            if not self.said.is_set():            # say and listen are often called together, and listen may get here
                try:                              # first: the outcome is waited for a moment
                    await asyncio.wait_for(self.said.wait(), SAY_S)
                except asyncio.TimeoutError:
                    pass
            if not self.said.is_set() and not self.reminded:
                # ... or the two were sent in one step with listen first, and say will not run while this waits: it is
                # answered at once, so the outcome is said, and the session listens again
                self.reminded = True
                return (f'Task {self.task} has no outcome said yet. Call say with task "{self.task}" and what to tell the '
                        "user; when it has answered, call listen again. One after the other: listen waits.")
            self.turn = None
            await self.to_hub({"type": "turn_end", "text": ""})
        if rewakes() and not self.loop:           # the session goes idle; its waiter brings the next request (hooks.json)
            await self.open_waits()
            if self.prompts.empty():
                return VOICE_ON
            return await self.take(self.prompts.get_nowait(), "When say has answered, end your turn.")
        try:
            e = await asyncio.wait_for(self.prompts.get(), LISTEN_S)
        except asyncio.TimeoutError:
            return "Nobody has asked for anything. Call listen again to keep listening."
        return await self.take(e, "When say has answered, call listen again: one after the other, since listen waits.")

    @staticmethod
    def setup(values: dict) -> str:
        """Keep what the user chose. A key is refused: it does not go through the conversation."""
        secret = [k for k in values if re.search(r"KEY|TOKEN|SECRET|PASSWORD", str(k), re.I)]
        if secret:
            return (f"Not kept: {', '.join(secret)} is a key. Keys go in the plugin's own options ({CONFIGURE}) or in "
                    f"{env_file()}, typed there by the user, not here.")
        bad = [k for k in values if not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(k))]
        if bad or not values:
            return "Not kept: give setting names and values, for example {\"JEV_FAST_MODEL\": \"" + FAST + "\"}."
        keep({str(k): str(v).strip() for k, v in values.items()})
        return "Kept. Call listen again."

    async def hook(self, args: dict) -> str:
        """One of Claude Code's hooks: passed on to the hub; answered with no verdict, except that a turn ending while
        voice interaction is on is sent back to listening."""
        hook = hook_of(args)
        ended = hook["hook_event_name"] == "Stop"
        if self.on and rewakes():
            await self.open_waits(str(args.get("session_id") or "") if not str(args.get("session_id") or "").startswith("${") else "")
            if ended and self.turn == "voice" and not self.said.is_set() and not self.reminded:
                self.reminded = True              # a task from the voice ends with its outcome said: asked for once
                return json.dumps({"decision": "block", "reason": (
                    f'Task {self.task} has no outcome said yet. Call say with task "{self.task}" and what to tell the '
                    "user, then end your turn.")})
            if ended and self.turn == "voice":    # the task's turn is over; what was said was said with `say`
                self.turn = None
                await self.to_hub({"type": "turn_end", "text": ""})
                return "{}"
        for event in events(hook):
            if event["type"] == "turn_start":
                self.turn = self.turn or "typed"
            elif event["type"] == "turn_end":
                if self.turn is None:             # no turn is open: a task's turn ended when the session went back to
                    continue                      # listen, and this is only the session stopping after it
                self.turn = None
            await self.to_hub(event)
        return KEEP_ON if ended and self.on and not rewakes() else "{}"

    async def call(self, mid, name: str, args: dict) -> None:
        self.note("call", id=mid, name=name, args={k: str(v)[:160] for k, v in args.items()})
        try:
            if name == "hook":
                text = await self.hook(args)
            elif name == "listen":
                text = await self.listen()
            elif name == "say":
                # the words are `text`; a session sometimes names them otherwise (Claude, 11-23: "message"), and they are
                # the user's answer either way
                words = str(next((args[k] for k in ("text", "message", "content", "words") if args.get(k)), "")).strip()
                if not words:
                    text = 'Nothing was said: give the words in "text".'
                else:
                    sent = await self.to_hub({"type": "say", "task": str(args.get("task") or self.task), "text": words})
                    self.said.set()
                    text = "Said." if sent else "Voice interaction is not on: nothing was said."
            elif name == "stop":
                await self.leave()
                await asyncio.to_thread(self.service.stop)
                text = "Voice interaction is off."
            elif name == "setup":
                text = self.setup(args.get("values") or {})
            else:
                self.write({"id": mid, "error": {"code": -32602, "message": f"no such tool: {name}"}})
                return
            self.note("answer", id=mid, name=name, text=text[:200])
            self.write({"id": mid, "result": {"content": [{"type": "text", "text": text}]}})
        except asyncio.CancelledError:            # the user interrupted it (Esc): they are back at the keyboard
            self.note("cancelled", id=mid, name=name)
            self.on = False
            raise
        finally:
            self.calls.pop(mid, None)

    # ---- Claude Code -> us
    async def on_mcp(self, m: dict) -> None:
        method, mid, params = m.get("method"), m.get("id"), m.get("params") or {}
        if method == "initialize":
            self.write({"id": mid, "result": {"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                                              "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER, "version": "0.2.0"},
                                              "instructions": INSTRUCTIONS}})
        elif method == "ping":
            self.write({"id": mid, "result": {}})
        elif method == "tools/list":
            self.write({"id": mid, "result": {"tools": [LISTEN, SAY, STOP, SETUP]}})
        elif method == "tools/call":              # each in its own task: a hook must get through while listen waits
            self.calls[mid] = asyncio.get_running_loop().create_task(self.call(mid, str(params.get("name")), params.get("arguments") or {}))
        elif method == "notifications/cancelled":
            call = self.calls.get(params.get("requestId"))
            if call is not None:
                call.cancel()
        elif mid is not None and method:          # a request this server has no answer to
            self.write({"id": mid, "error": {"code": -32601, "message": f"no such method: {method}"}})

    async def run(self, stdin=None) -> None:
        loop, lines = asyncio.get_running_loop(), asyncio.Queue()
        stdin = stdin or sys.stdin

        def read():                               # stdin on a thread: a pipe from Claude Code, closed when the session ends
            for line in stdin:
                loop.call_soon_threadsafe(lines.put_nowait, line)
            loop.call_soon_threadsafe(lines.put_nowait, None)
        threading.Thread(target=read, daemon=True).start()
        try:
            while (line := await lines.get()) is not None:
                if line.strip():
                    try:
                        await self.on_mcp(json.loads(line))
                    except json.JSONDecodeError:
                        pass
        finally:
            for call in list(self.calls.values()):
                call.cancel()
            await self.leave()
            self.service.stop()                   # what this session started ends with it


def main(url: str | None = None, cwd: str | None = None) -> int:
    asyncio.run(Connector(cwd or os.getenv("CLAUDE_PROJECT_DIR") or os.getenv("JEV_PROJECT_DIR") or os.getcwd(), url=url).run())
    return 0
