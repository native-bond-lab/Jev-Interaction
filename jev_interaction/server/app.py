"""A runnable call server: one WebSocket per call, one HTTP route for line audio, a few JSON routes for the page.

    pip install "jev-interaction[server]"; jev-interaction serve      then open http://localhost:8080
    (from a clone: ./scripts/setup.sh)

WebSocket /ws: first message {"type": "start", "profile": "companion", "language": "en"} (optionally "voice": a few
seconds of the caller's voice, base64 PCM16 16 kHz, for the voiceprint; kept for this call only), then binary 200 ms PCM16
16 kHz frames and JSON client messages; events come back as JSON. The protocol is in docs/protocol.md.

Providers come from the environment: ASR_PROVIDER / TTS_PROVIDER = elevenlabs (default) or dashscope (mainland China),
any OpenAI-compatible LLM (LLM_BASE_URL, LLM_API_KEY, LLM_MODEL), and JEV_PRESET = recommended (default) | tested | default.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import signal
import time
import uuid
from collections import OrderedDict

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response, StreamingResponse

from jev_interaction.server import paths

paths.load_env()

from jev_interaction import Profile  # noqa: E402  (after .env, so adapters read the keys)
from jev_interaction import harness as H  # noqa: E402
from jev_interaction import preset as preset_config  # noqa: E402
from jev_interaction.adapters import best_embedder, best_sound, best_vad, best_vision, registry  # noqa: E402
from jev_interaction.adapters.vision import decode_payload  # noqa: E402
from jev_interaction.env import env  # noqa: E402
from jev_interaction.recorder import Recorder  # noqa: E402
from jev_interaction.server import personas as PERSONAS  # noqa: E402
from jev_interaction.server import settings as S  # noqa: E402
from jev_interaction.session import Session  # noqa: E402
from jev_interaction.vision import CameraFrame, VisionRequest  # noqa: E402

WEB = paths.WEB
RECORD = os.getenv("JEV_RECORD_CALLS", "1") != "0"     # call logs in runs/ for replay; a public demo sets 0
app = FastAPI(title="Jev-Interaction", docs_url=None, redoc_url=None, openapi_url=None)   # a call page, not a public API to browse
LINES: OrderedDict[str, tuple[str, object]] = OrderedDict()   # line id -> (text, synthesizer); the newest MAX_LINES
MAX_LINES = 2000
ACTION_AUDIO: OrderedDict[str, bytes] = OrderedDict()         # action id -> local WAV bytes (never calls external TTS)
MAX_ACTION_AUDIO = 64
WHOLE: OrderedDict[str, asyncio.Task] = OrderedDict()         # line id -> its whole audio, for clients that ask in byte ranges
MAX_WHOLE = 64
VISION_MAX_BODY = 1_258_291                                   # 1.2 MiB request cap for POST /api/call/vision
MAX_CALLS = int(os.getenv("MAX_CONCURRENT_CALLS", "0"))     # 0 = no limit; set it for a public demo (e.g. a HF Space)
MAX_CALL_S = float(os.getenv("MAX_CALL_SECONDS", "0"))      # 0 = no limit
ENROLL_MAX_BYTES = 35 * 16000 * 2        # at most 35 s of voice before the call is read for the voiceprint
DAY_BUDGET_S = 60 * float(os.getenv("MAX_CALL_MINUTES_PER_DAY", "0"))   # 0 = no limit; all calls together, per UTC day
VAD_NAME = type(best_vad()).__name__     # which ear this server has: TenVAD, or EnergyVAD without the ten-vad package
EMBEDDER = best_embedder()               # the caller's voiceprint: JEV_VOICEPRINT's provider, ECAPA by default (loads in the background)
SOUND = best_sound()                     # "have they finished" from the voice: JEV_SOUND's provider, SmartTurn by default (background load)
VISION = best_vision()                   # stateless call vision observer: enabled when VISION_MODEL is configured
MAX_WAITING = int(os.getenv("MAX_WAITING_CALLS", "20"))     # callers held in line when every line is taken; more than this hear busy
LOG = logging.getLogger("uvicorn.error")   # uvicorn's own logger: the lines land beside its access log
ACTIVE = {"calls": 0}
STARTS: list[float] = []                # when each call in progress began (for the wait a caller in line is told)
WAITING: list[object] = []              # callers in line, first come first
SPENT = {"day": "", "seconds": 0.0}     # call time already used today (finished calls)
# JEV_HARNESS=1: the voice of the coding agents open on this machine (harness.py, docs/harness.md). Their connectors
# join at /harness/ws; a call then has an "agent" kind of background task, sleeps when the line is quiet and is never
# hung up. The user's spoken allow / deny to a permission prompt is passed back to the harness (it can still be answered
# on screen: whichever comes first); JEV_VOICE_APPROVALS=0 leaves it to the screen alone
HUB = H.Hub(voice_approvals=os.getenv("JEV_VOICE_APPROVALS", "1") != "0",
            binding_path=paths.home() / "harness-selection.json") if os.getenv("JEV_HARNESS", "0") == "1" else None
if HUB is not None and os.getenv("JEV_SERVE_PORT"):
    H.announce(int(os.environ["JEV_SERVE_PORT"]))     # so the connectors find this server, whatever port it is on
LOCAL: dict = {}                        # the call on this computer's own microphone and speakers (local.py), when on


async def local_call():
    """JEV_LOCAL_AUDIO=1 (a harness started this server): the call is on the computer itself, with no page."""
    from jev_interaction import local
    if os.getenv("JEV_LOCAL_AUDIO") == "1" and os.getenv("JEV_SERVE_PORT") and not local.available():
        recorder = Recorder(paths.runs_dir() / f"call-local-{time.strftime('%Y%m%d-%H%M%S')}.jsonl" if RECORD else None)
        LOCAL["call"] = asyncio.get_running_loop().create_task(
            local.LocalCall(int(os.environ["JEV_SERVE_PORT"]), recorder=recorder).run())


app.router.on_startup.append(local_call)


def spent_today() -> float:
    day = time.strftime("%Y-%m-%d", time.gmtime())
    if SPENT["day"] != day:
        SPENT.update(day=day, seconds=0.0)
    return SPENT["seconds"]


def wait_estimate(ahead: int) -> int | None:
    """At most how many seconds until the caller with `ahead` others before them gets a line; None when calls have
    no time limit or the line is longer than the calls in progress."""
    if not MAX_CALL_S or ahead >= len(STARTS):
        return None
    now = time.monotonic()
    return max(0, round(sorted(MAX_CALL_S - (now - t) for t in STARTS)[ahead]))


async def wait_in_line(ws: WebSocket, ticket: object) -> bool:
    """Hold a caller until a line is free and it is their turn, telling the page where they stand. False when they
    hang up first."""
    told, told_at = None, 0.0
    while True:
        ahead = WAITING.index(ticket)
        if ahead == 0 and ACTIVE["calls"] < MAX_CALLS:
            await ws.send_text(json.dumps({"type": "ready"}))
            return True
        if ahead != told or time.monotonic() - told_at >= 10:
            told, told_at = ahead, time.monotonic()
            await ws.send_text(json.dumps({"type": "queue", "ahead": ahead, "wait_s": wait_estimate(ahead)}))
        try:
            msg = await asyncio.wait_for(ws.receive(), 1.0)
        except asyncio.TimeoutError:
            continue
        if msg.get("type") == "websocket.disconnect":
            return False


def make_recognizer(language: str):
    return registry.create("asr", language=language)


def voice_overrides() -> dict[str, str]:
    """TTS_VOICES="companion=<voice>,vera=<voice>": a voice per persona for this deployment (e.g. voices only your
    account has), over the persona file's own voice for the chosen provider."""
    pairs = (item.split("=", 1) for item in os.getenv("TTS_VOICES", "").split(",") if "=" in item)
    return {k.strip(): v.strip() for k, v in pairs if k.strip() and v.strip()}


def make_synthesizer(profile: Profile, persona: str | None = None):
    voices = profile.extra.get("voices") or {}
    voice = voice_overrides().get(persona or "") or voices.get(registry.selected("tts"))
    return registry.create("tts", voice=voice)


def profile_card(pid: str, path) -> dict:
    p = Profile.load(path)
    d = p.extra.get("display") or {}
    return {"id": pid, "path": pid, "name": p.name, "title": d.get("title", p.name),
            "title_zh": d.get("title_zh", d.get("title", p.name)), "tagline": d.get("tagline", p.task),
            "tagline_zh": d.get("tagline_zh", d.get("tagline", p.task)), "language": d.get("language", "en"),
            "accent": d.get("accent", "#3ee0c8"), "order": d.get("order", 100),
            "group": d.get("group", "task"), "listed": d.get("listed", True), "own": PERSONAS.is_own(pid)}


@app.get("/api/profiles")
def profiles():
    cards = [profile_card(pid, f) for pid, f in paths.profiles().items()]
    # the page lists the working personas; the others (display.listed: false) are still there to load and to call by id
    return sorted((c for c in cards if c["listed"]), key=lambda c: (c["order"], c["id"]))


@app.get("/api/personas/{pid}")
def get_persona(pid: str):
    """One persona as the page's editor shows it (the editor is offered only where settings are writable)."""
    try:
        return PERSONAS.read(pid, registry.selected("tts"))
    except KeyError:
        raise HTTPException(404, f"no persona {pid!r}") from None


@app.post("/api/personas")
async def save_persona(request: Request):
    body = await _local_json(request)
    try:
        pid = PERSONAS.save(body, registry.selected("tts"))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "id": pid}


@app.post("/api/personas/{pid}/delete")
async def delete_persona(pid: str, request: Request):
    await _local_json(request)
    if not PERSONAS.delete(pid):
        raise HTTPException(400, "only a persona of yours (profiles/ in the working folder) can be deleted")
    return {"ok": True}


def sound_state() -> str:
    """off (not installed or JEV_SOUND=off) | loading | ready | failed, and the rule it is used with"""
    if SOUND is None:
        return "off"
    state = "ready" if SOUND.ready else ("failed" if getattr(SOUND, "error", "") else "loading")
    return f"{state} ({os.getenv('JEV_SOUND_RULE', 'and')})"


def voiceprint_state() -> str:
    """off (not installed or JEV_VOICEPRINT=0) | loading | ready | failed"""
    if EMBEDDER is None:
        return "off"
    return "ready" if EMBEDDER.ready else ("failed" if getattr(EMBEDDER, "error", "") else "loading")


def vision_state() -> str:
    """off (VISION_MODEL not set or JEV_VISION=off) | ready"""
    return "ready" if VISION is not None else "off"


@app.get("/api/health")
def health():
    missing = registry.missing_settings()
    llm = f"{os.getenv('LLM_MODEL', '')} @ {os.getenv('LLM_BASE_URL', '')}" if os.getenv("LLM_BASE_URL") else None
    return {"ready": not missing, "missing": missing, "preset": os.getenv("JEV_PRESET", "recommended"),
            "vad": VAD_NAME, "voiceprint": voiceprint_state(), "sound": sound_state(), "vision": vision_state(),
            "camera_available": VISION is not None,
            "providers": {"judge": env("JUDGE_MODEL", "JEV_MODEL", *(("LLM_MODEL",) if registry.selected("judge") != "jev" else ()), default="jev-latest"), "llm": llm, "asr": registry.selected("asr"),
                          "tts": registry.selected("tts"), "sound": registry.selected("sound") if SOUND else None,
                          "voiceprint": registry.selected("voiceprint") if EMBEDDER else None,
                          "vision": registry.selected("vision") if VISION else None}, "speech": registry.speech_style(),
            "harness": None if HUB is None else [{"id": k.id, "harness": k.harness, "cwd": k.cwd, "busy": k.busy,
                                                   "bound": k.id == HUB.bound_link_id} for k in HUB.links.values()],
            "local": bool(LOCAL)}


@app.post("/api/call/vision")
async def call_vision(request: Request):
    """Stateless vision observation endpoint (Bearer-authenticated via JEV_CALL_VISION_TOKEN)."""
    token = (os.getenv("JEV_CALL_VISION_TOKEN") or "").strip()
    if not token or VISION is None:
        raise HTTPException(503, "call vision endpoint is not enabled")
    auth = request.headers.get("authorization", "")
    prefix, _, presented = auth.partition(" ")
    if prefix.lower() != "bearer" or not hmac.compare_digest(presented.strip(), token):
        raise HTTPException(401, "unauthorized")
    raw = await request.body()
    if len(raw) > VISION_MAX_BODY:
        raise HTTPException(413, "request too large")
    try:
        body = json.loads(raw)
        _, question, focus_context, presence_only = decode_payload(body)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, f"invalid vision payload: {exc}") from exc
    frames = [
        CameraFrame(
            jpeg=base64.b64decode(item["jpeg"], validate=True),
            age_ms=item["age_ms"],
            rotation=item.get("rotation", 0),
        )
        for item in body["frames"]
    ]
    res = await VISION.observe(
        VisionRequest(frames=frames, question=question, focus_context=focus_context, presence_only=presence_only)
    )
    out: dict = {"status": res.status}
    if res.observation:
        out["observation"] = res.observation
    if res.needs_detail:
        out["needs_detail"] = True
    return out


def _who(request) -> tuple[str | None, str, str]:
    return (request.client.host if request.client else None, request.headers.get("host", ""), request.headers.get("origin", ""))


async def _local_json(request: Request) -> dict:
    """The body of a settings request that really comes from this server's own page on this machine."""
    if not S.is_writable(*_who(request)):
        raise HTTPException(403, "Settings can only be changed from this server's page, on the machine running it.")
    if not request.headers.get("content-type", "").startswith("application/json"):
        raise HTTPException(415, "Send JSON.")      # a cross-site form or text/plain post is refused before it is read
    return await request.json()


@app.get("/api/settings")
def get_settings(request: Request):
    return S.read(*_who(request))


@app.post("/api/settings")
async def save_settings(request: Request):
    body = await _local_json(request)
    try:
        S.write(body.get("values") or {})
    except KeyError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "health": health()}


@app.post("/api/settings/test")
async def test_settings(request: Request):
    body = await _local_json(request)
    return await S.test(body.get("node", ""), make_recognizer, make_synthesizer)


@app.post("/api/settings/detect")
async def detect_key(request: Request):
    body = await _local_json(request)
    return {"candidates": registry.detect(str(body.get("node", "")), str(body.get("key", "")))}


@app.post("/api/settings/models")
async def list_models(request: Request):
    body = await _local_json(request)
    return await S.models(str(body.get("base_url", "")), body.get("key") or None)


async def _whole(synth, text: str) -> bytes:
    return b"".join([chunk async for chunk in synth.audio(text)])


def byte_range(header: str, size: int) -> tuple[int, int] | None:
    """The first range of a Range header as (start, end) inside `size` bytes; None when it cannot be met."""
    spec = header.strip().removeprefix("bytes=").split(",")[0].strip()
    first, _, last = spec.partition("-")
    try:
        if not first:                                   # "-500": the last 500 bytes
            start, end = max(0, size - int(last)), size - 1
        else:
            start, end = int(first), min(int(last), size - 1) if last else size - 1
    except ValueError:
        return None
    return (start, end) if 0 <= start <= end < size else None


async def _timed(synth, text: str):
    """The line's audio, with how long it took written to tts.log: a reply that plays for twenty seconds should say
    whether the synthesizer was that slow or the audio never came."""
    started = time.monotonic()
    first = None
    total = 0
    try:
        async for chunk in synth.audio(text):
            if first is None:
                first = time.monotonic() - started
            total += len(chunk)
            yield chunk
    finally:
        took = time.monotonic() - started
        if first is not None and (took > 3.0 or first > 1.0):
            try:
                with open(paths.home() / "tts.log", "a", encoding="utf-8") as f:
                    f.write(f"{time.strftime('%H:%M:%S')} first={first:.2f}s total={took:.2f}s "
                            f"bytes={total} chars={len(text)} {text[:24]}\n")
            except OSError:
                pass


@app.get("/tts/{line_id}")
async def tts(line_id: str, request: Request):
    """A line's audio. Streamed as it is synthesized, so playing starts on the first chunk. A player that asks for byte
    ranges instead (Safari and every iPhone browser probe with "bytes=0-1" and play nothing unless they get that part
    back) is given the parts it asks for from the whole line, synthesized once."""
    action_wav = ACTION_AUDIO.get(line_id)
    if action_wav is not None:
        asked = request.headers.get("range", "").strip()
        if not asked or asked == "bytes=0-":
            return Response(action_wav, media_type="audio/wav", headers={"Accept-Ranges": "bytes"})
        part = byte_range(asked, len(action_wav))
        if part is None:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{len(action_wav)}"})
        start, end = part
        return Response(action_wav[start:end + 1], status_code=206, media_type="audio/wav",
                        headers={"Content-Range": f"bytes {start}-{end}/{len(action_wav)}", "Accept-Ranges": "bytes"})
    found = LINES.get(line_id)
    if found is None:
        raise HTTPException(404)
    text, synth = found
    asked = request.headers.get("range", "").strip()
    if not asked or asked == "bytes=0-":                # no range, or "all of it from the start": the stream
        return StreamingResponse(_timed(synth, text), media_type=synth.media_type)
    if line_id not in WHOLE:
        WHOLE[line_id] = asyncio.create_task(_whole(synth, text))
        while len(WHOLE) > MAX_WHOLE:
            WHOLE.popitem(last=False)
    try:
        body = await WHOLE[line_id]
    except Exception:  # noqa: BLE001 - the synthesizer failed: not kept, so the next request tries again
        WHOLE.pop(line_id, None)
        raise HTTPException(502) from None
    part = byte_range(asked, len(body))
    if part is None:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{len(body)}"})
    start, end = part
    return Response(body[start:end + 1], status_code=206, media_type=synth.media_type,
                    headers={"Content-Range": f"bytes {start}-{end}/{len(body)}", "Accept-Ranges": "bytes"})


def _this_machine(client, origin: str) -> bool:
    """A harness connector: a process on this machine, never a page (a browser always sends an Origin)."""
    return HUB is not None and not origin and client is not None and client.host in S.LOOPBACK


@app.websocket("/harness/ws")
async def harness_link(ws: WebSocket):
    """One harness session's connector on the hub: its first message says which harness and where (harness.py)."""
    if not _this_machine(ws.client, ws.headers.get("origin", "")):
        await ws.close(code=4403)
        return
    await ws.accept()

    async def send(event: dict):
        await ws.send_text(json.dumps(event, ensure_ascii=False))
    link = None
    try:
        hello = json.loads(await ws.receive_text())
        link = HUB.add(H.Link(str(hello.get("harness") or "harness"), send, cwd=str(hello.get("cwd") or ""),
                              session_id=str(hello.get("session_id") or ""),
                              steer=str(hello.get("steer") or "turn"), acks=bool(hello.get("acks")), talks=bool(hello.get("talks"))))
        LOG.info("harness joined: %s", link.harness)
        while True:
            HUB.post(link, json.loads(await ws.receive_text()))
    except (WebSocketDisconnect, RuntimeError, ValueError):
        pass
    finally:
        if link is not None:
            HUB.drop(link)
            LOG.info("harness left: %s", link.harness)
            if LOCAL and HUB.talker() is None:
                GONE["task"] = GONE.get("task") or asyncio.get_running_loop().create_task(_harness_gone())


GONE: dict = {}                         # the wait after the last talking connector left (_harness_gone)
HARNESS_GONE_GRACE_S = float(os.getenv("JEV_HARNESS_GONE_GRACE_S", "20"))
GONE_SAID = {"zh": "编程助手那边断开了，我先下线，重新打开就能接着聊。",
             "en": "The coding agent disconnected, so I'm going offline. Start it again and we can pick up."}


async def _harness_gone() -> None:
    """The harness that lends the voice its model went away (its window closed, or it crashed) and did not come back:
    with nobody to write the lines the call would only listen, so the voice says so once and the server ends, closing
    the microphone. The connector starts a fresh one the next time voice interaction is turned on."""
    try:
        await asyncio.sleep(HARNESS_GONE_GRACE_S)          # a restart of the same window rejoins within this
        if HUB.talker() is not None:
            return
        LOG.info("no harness to talk on: ending the local call")
        voice = HUB.voice()
        if voice is not None and not voice.closed:
            text = GONE_SAID["zh" if str(voice.speak_language).startswith("zh") else "en"]
            lid = uuid.uuid4().hex
            voice.gen += 1
            try:
                await voice.send(type="line", gen=voice.gen, id=lid, text=text, audio=f"/tts/{lid}")
                await asyncio.sleep(6.0)                   # long enough for the line to be played
            except Exception:  # noqa: BLE001 - the line is a courtesy; the call ends either way
                pass
        call = LOCAL.pop("call", None)
        if call is not None:
            call.cancel()
        os.kill(os.getpid(), signal.SIGTERM)
    finally:
        GONE.pop("task", None)


@app.get("/harness/setup")
def harness_setup(request: Request):
    """What is still to be chosen before a call can start, for a connector to put to its user (harness.needs)."""
    if not _this_machine(request.client, request.headers.get("origin", "")):
        raise HTTPException(403, "Only from this machine, with JEV_HARNESS=1.")
    choose, keys, said = H.needs(S.steps())
    return {"ready": not registry.missing_settings(), "choose": choose, "keys": keys, "said": said}


@app.post("/harness/bind")
async def bind_harness(request: Request):
    """Bind voice tasks to a connected local harness session; speech provider selection stays independent."""
    if not _this_machine(request.client, request.headers.get("origin", "")):
        raise HTTPException(403, "Only from this machine, with JEV_HARNESS=1.")
    body = await request.json()
    link_id = str(body.get("link_id") or "").strip()
    if not link_id:
        HUB.bind(None)
        return {"ok": True, "bound": None}
    link = HUB.bind(link_id)
    if link is None:
        if link_id in HUB.links and not HUB.links[link_id].session_id:
            raise HTTPException(409, "This harness connector did not provide a stable session id.")
        raise HTTPException(404, "No connected harness has that id.")
    return {"ok": True, "bound": {"id": link.id, "harness": link.harness, "cwd": link.cwd}}


def same_origin(origin: str, host: str) -> bool:
    """A call may be opened only by this server's own page (or an origin listed in ALLOWED_ORIGINS): any other site
    could otherwise open a billed call through the visitor's browser."""
    if not origin:
        return True
    allowed = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
    return S._host_only(origin) == S._host_only(host) or origin in allowed


@app.websocket("/ws")
async def call(ws: WebSocket):
    if not same_origin(ws.headers.get("origin", ""), ws.headers.get("host", "")):
        await ws.close(code=4403)
        return
    await ws.accept()
    day_used = {"type": "busy", "text": "Today's call minutes are used up. Come back tomorrow, or run it yourself."}
    if DAY_BUDGET_S and spent_today() >= DAY_BUDGET_S:
        await ws.send_text(json.dumps(day_used))
        await ws.close(code=4429)
        return
    start = json.loads(await ws.receive_text())
    # a few seconds of the caller's voice said before the call, for the voiceprint: used in memory for this call, never
    # written or logged, and forgotten when the call ends (Session.close)
    voice = start.pop("voice", None)
    pid = str(start.get("profile") or "companion").rsplit("/", 1)[-1].removesuffix(".yaml")   # an id, or an old-style path
    path = paths.profiles().get(pid)
    if path is None:
        await ws.close(code=4404)
        return
    missing = registry.missing_settings()
    if missing:
        await ws.send_text(json.dumps({"type": "error", "what": "settings", "missing": missing,
                                       "text": "Missing settings: " + ", ".join(missing)}))
        await ws.close(code=4412)
        return
    if MAX_CALLS and (ACTIVE["calls"] >= MAX_CALLS or WAITING):     # every line is taken: wait in line, first come first
        if len(WAITING) >= MAX_WAITING:
            await ws.send_text(json.dumps({"type": "busy", "text": "All lines are busy and the line is full, try again in a few minutes."}))
            await ws.close(code=4429)
            return
        ticket = object()
        WAITING.append(ticket)
        try:
            try:
                admitted = await wait_in_line(ws, ticket)
            except (WebSocketDisconnect, RuntimeError):
                admitted = False
        finally:
            WAITING.remove(ticket)
        if not admitted:
            return
        if DAY_BUDGET_S and spent_today() >= DAY_BUDGET_S:
            await ws.send_text(json.dumps(day_used))
            await ws.close(code=4429)
            return
    profile = Profile.load(path)
    language = start.get("language") or (profile.extra.get("display") or {}).get("language", "en")
    cfg = preset_config(os.getenv("JEV_PRESET", "recommended"), language=language,
                        turn_question=env("JUDGE_TURN_QUESTION", "JEV_TURN_QUESTION", default="engine"),
                        judge_provider=env("JUDGE_QUESTIONS", "JEV_PROVIDER", default="jev"), sound_rule=os.getenv("JEV_SOUND_RULE") or "and")
    if HUB is not None:
        cfg.sleep_when_idle = True            # it stays beside them all day: quiet means present and silent, never a
        if not (os.getenv("JEV_SLEEP_AFTER_S") or "").strip():   # hang-up, and it steps back soon after the talk stops
            cfg.sleep_after_s = 20.0
        cfg.listen_facts = True
        cfg.user_clock = os.getenv("JEV_USER_CLOCK", "local").strip()
        cfg.floor_facts = os.getenv("JEV_FLOOR", "facts").strip().lower() != "actions"   # as our product asks it
    if LOCAL:
        cfg.echo_tail_s, cfg.echo_same = 3.0, 0.7    # the computer's own speakers and microphone: nothing cancels the echo
    synth = make_synthesizer(profile, pid)
    # who else can be put on this line (the persona's `cast`): the caller asks, Jev hears it, the session hands over
    cast = {pid: profile, **{c: Profile.load(paths.profiles()[c]) for c in profile.extra.get("cast") or [] if c in paths.profiles()}}

    async def send(event: dict):
        nonlocal synth
        if event.get("type") == "persona":       # someone else is on the line from here: their voice for the lines after
            synth = make_synthesizer(cast[event["id"]], event["id"])
        if event.get("type") == "listen" and event.get("action") and session is not None:
            wav = session.action_audio.get(event["id"])
            if wav is not None:
                ACTION_AUDIO[event["id"]] = wav
                while len(ACTION_AUDIO) > MAX_ACTION_AUDIO:
                    ACTION_AUDIO.popitem(last=False)
        elif event.get("type") in ("line", "listen"):
            LINES[event["id"]] = (event["text"], synth)
            while len(LINES) > MAX_LINES:
                LINES.popitem(last=False)
        await ws.send_text(json.dumps(event, ensure_ascii=False))

    ACTIVE["calls"] += 1       # the line is this caller's from here: nothing awaits between the check above and here
    started = time.monotonic()
    STARTS.append(started)
    why = "the page closed it"                # how the call ended, for the log: no words of the call are logged
    LOG.info("call start profile=%s language=%s", pid, language)
    judge = session = None
    try:
        judge = registry.create("judge")
        session = Session(profile, send=send, judge=judge, recognizer=make_recognizer(language),
                          responder=registry.create("llm"), vad=best_vad(), config=cfg, cast=cast, embedder=EMBEDDER, sound=SOUND,
                          executors={HUB.kind: HUB.executor()} if HUB is not None else None,
                          owner_print=paths.home() / "voiceprint.npz" if HUB is not None else None,   # theirs, kept here
                          recorder=Recorder(paths.runs_dir() / f"call-{time.strftime('%Y%m%d-%H%M%S')}.jsonl" if RECORD else None),
                          vision=VISION)
        session.recognizer_factory = lambda: make_recognizer(language)
        if voice and EMBEDDER is not None:
            try:
                pcm = base64.b64decode(voice)[:ENROLL_MAX_BYTES]
            except (ValueError, TypeError):
                pcm = b""
            voice = None
            made = await session.enroll_sample(pcm)
            pcm = b""
            await ws.send_text(json.dumps({"type": "voiceprint", "state": "enrolled" if made else "skipped"}))
        if HUB is not None:
            HUB.attach(session)
        try:
            await session.start()
            await ws.send_text(json.dumps({"type": "camera", "available": VISION is not None, "live": False}))
        except Exception as exc:  # noqa: BLE001 - e.g. the recognizer refused the key: tell the page, end the call
            why = f"start failed: {type(exc).__name__}: {str(exc)[:160]}"
            await ws.send_text(json.dumps({"type": "error", "what": "start", "text": why.removeprefix("start failed: ")}))
            return
        while True:
            if MAX_CALL_S and time.monotonic() - started > MAX_CALL_S:
                why = "time limit"
                await ws.send_text(json.dumps({"type": "hangup", "why": why}))
                break
            if DAY_BUDGET_S and spent_today() + time.monotonic() - started > DAY_BUDGET_S:
                why = "daily limit"
                await ws.send_text(json.dumps({"type": "hangup", "why": why}))
                break
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if msg.get("bytes"):
                await session.on_audio(msg["bytes"])
            elif msg.get("text"):
                await session.on_client(json.loads(msg["text"]))
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001 - named in the log, then raised as before
        why = f"error: {type(exc).__name__}: {str(exc)[:160]}"
        try:                                   # said to whoever is on the line, so a call that died is not just silence
            await ws.send_text(json.dumps({"type": "error", "what": "call", "text": why.removeprefix("error: ")}))
        except Exception:  # noqa: BLE001 - the line is gone already
            pass
        raise
    finally:
        LOG.info("call end profile=%s seconds=%.0f why=%s", pid, time.monotonic() - started, why)
        ACTIVE["calls"] -= 1
        STARTS.remove(started)
        spent_today()
        SPENT["seconds"] += time.monotonic() - started
        try:
            if session is not None:
                if HUB is not None:
                    HUB.detach(session)
                await session.close()
        finally:
            if judge is not None:
                await judge.aclose()


@app.post("/api/call-report")
async def call_report(request: Request):
    """The page says how a call failed or dropped (a refused microphone, a socket that never opened or closed on its
    own, a line the browser would not play; and, a few seconds in, whether the microphone is reaching the
    server: the audio context's state and the frames sent), so the server log shows the failures that never reached the call route. No words of the call, no identity."""
    try:
        body = json.loads((await request.body())[:400])
        seen = {k: (str(body[k])[:40] if isinstance(body[k], str) else body[k]) for k in ("opened", "code", "seconds", "mic", "audio", "at", "ctx", "frames", "rate", "muted")
                if isinstance(body.get(k), (bool, int, float, str))}
    except (ValueError, AttributeError):
        raise HTTPException(400, "Send JSON.") from None
    LOG.info("call report %s", json.dumps(seen))
    return {"ok": True}


NO_STALE = {"Cache-Control": "no-cache"}     # revalidate the page's files each time, so an update is never half-applied


@app.get("/")
def index():
    return FileResponse(WEB / "index.html", headers=NO_STALE)


@app.get("/{name:path}")
def web_file(name: str):
    """Everything else the page asks for comes from web/ (scripts, styles, images), never from outside it."""
    path = (WEB / name).resolve()
    if WEB.resolve() not in path.parents or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, headers=NO_STALE)
