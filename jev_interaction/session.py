"""One call: audio in, decisions by Jev, lines out.

The session is transport-agnostic. Feed it 200 ms PCM16 frames (`on_audio`) and client messages (`on_client`); it sends
events through `send` and keeps the call's history in a Ledger. It holds the call's state and its loop; every
interaction decision is a module in decisions/ that the session offers each new segment of words and each tick, whose
question is in judge/questions.py and whose answer goes through the policy configured for it (policy.py):

    the user pauses        turn     -> answer now? (drawn against p(finished) after Jev's suggested wait)
                           listen   -> a listening sound of some kind, or none
    both talk at once      floor    -> carry on / yield / finish the sentence / take the floor back / react
    the agent leads        cut_in   -> talk over the user now?
    quiet on the line      quiet    -> go on / check on them / wait / hang up

Work that takes longer than a breath runs in the background as a task (tasks.py) while the call carries on: the
responder starts it with a line of its own, what happens to it goes on the record, and its news is told in a quiet.
While a task is unfinished and nobody makes a sound the session sleeps: nothing is asked of Jev and nothing goes to the
recognizer until the user's voice, the task, or the client wakes it (`sleep`, `wake`).

Events to the client: line {id, text, audio}, listen {id, text, audio}, stop, finish_line, hangup,
user {text}, pace {pace, probs}, persona {id, name, gen}, decision {...}, task {id, kind, about, status, ...},
sleep {why}, wake {why}. Client messages: playback {state: playing | idle}, heard {gen, text}, sleep, wake.
"""
from __future__ import annotations

import asyncio
import base64
import difflib
import json
import os
import random
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict

from . import speaking
from . import tasks as T
from .adapters.base import VAD, Recognizer, Responder, Segment, VisionObserver
from .config import Config, Pace, barge_stop_after_ms
from .decisions import DECISIONS, Decision
from .decisions import remark as session_remark
from .decisions import report as task_report
from .decisions import vision as vision_decision
from .judge import JevClient
from .judge.client import probs as P
from .judge.state import Now
from .ledger import Ledger, Turn
from .profile import Profile
from .recorder import Recorder
from .utterance import Utterance, frame_db, is_far
from .vision import (
    WHISTLE_MS,
    ActionTracker,
    CameraFrame,
    CameraTimeline,
    FrameBuffer,
    VisionRequest,
    VisionResult,
    evidence_action,
    explicit_look,
    pcm_to_wav,
    prompt_text,
    visual_move,
)
from .voiceprint import MIN_ENROLL, Voiceprint, voiced_parts

SYSTEM_TEMPLATE = (__import__("pathlib").Path(__file__).parent / "prompts" / "system.md").read_text(encoding="utf-8")

SAFE_SPLIT = re.compile(r"[,;，、]")


async def _one_line(text: str) -> AsyncIterator[str]:
    yield text


def configured_safe_words(cfg: Config) -> list[str]:
    """The words that stop everything with no judgement at all: JEV_SAFE_WORDS (comma-separated) when a deployment
    sets it, else the config's own. A word too long for the recognizer to close is no use, and neither is one the
    agent's own lines are full of."""
    words = [w.strip() for w in SAFE_SPLIT.split(os.getenv("JEV_SAFE_WORDS") or "") if w.strip()]
    return words or list(cfg.safe_words)


def says(text: str, word: str) -> bool:
    """Did they say that word? Chinese and Japanese have no spaces between words, so a word boundary is not asked of
    them: there the word is looked for as it is."""
    if not word:
        return False
    return re.search(rf"\b{re.escape(word)}\b", text, re.I) is not None if word.isascii() else word in text


QUIET_WORDS = ("安静点", "安静一会儿", "让我安静", "别说话", "先别说话", "别出声", "闭嘴", "别吵", "别吵我",
               "先别吵", "别打扰", "先别打扰", "别理我", "先别理我", "我在忙", "quiet", "be quiet", "shush")


def configured_quiet_words() -> list[str]:
    """The ways a user asks the agent to be quiet: JEV_QUIET_WORDS (comma-separated) when the deployment sets it."""
    words = [w.strip() for w in SAFE_SPLIT.split(os.getenv("JEV_QUIET_WORDS") or "") if w.strip()]
    return words or list(QUIET_WORDS)


def _minutes(name: str, default: float) -> float:
    """A number of minutes from the environment. A value that is not one (a typo in .env) must not stop a call."""
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def detect_language(text: str) -> str | None:
    """Which language they are speaking, from the words themselves: kana, then Han characters, then Latin letters.
    None when there is too little to tell ("ok", "嗯"), so a short answer never flips the call."""
    if not text:
        return None
    kana = sum(1 for c in text if "\u3040" <= c <= "\u30ff")
    han = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    latin = sum(1 for c in text if c.isascii() and c.isalpha())
    if kana >= 2:
        return "ja"
    if han >= 2:
        return "zh"
    if latin >= 3:
        return "en"
    return None


HUSHED = {"zh": "好。", "en": "Okay.", "ja": "はい。", "ko": "네."}     # the one word a quiet order is always answered with
CALLED_BACK = {"zh": "在。", "en": "I'm here.", "ja": "はい。", "ko": "네."}
ASR_MISSED = {
    "zh": "刚才没听清，你再说一遍？",
    "en": "I didn't catch that. Could you say it again?",
    "ja": "今の言葉が聞き取れませんでした。もう一度お願いします。",
    "ko": "방금 말씀을 알아듣지 못했어요. 다시 말씀해 주세요.",
}
MODEL_FAILED = {                                    # the model returned no usable words twice: say what happened, not "嗯？"
    "zh": "抱歉，刚才没答出来。我在听，你再说一次？",
    "en": "Sorry, I couldn't answer just now. I'm listening; could you say that again?",
    "ja": "すみません、さっき返事ができませんでした。聞いています。もう一度お願いします。",
    "ko": "죄송해요, 방금 답하지 못했어요. 듣고 있으니 다시 말씀해 주세요.",
}
TASK_REPORT_FAILED = {
    "zh": "任务消息还在，但我刚才没能说清。你问我，我再试一次。",
    "en": "That task update is still here, but I couldn't explain it just now. Ask me again and I'll retry.",
    "ja": "タスクの更新は残っていますが、今はうまく説明できませんでした。もう一度聞いてください。",
    "ko": "작업 알림은 남아 있지만 방금 제대로 설명하지 못했어요. 다시 물어보시면 다시 답할게요.",
}
ACTS_SAID = {                                     # the work has started: say so, the answer comes later
    "task": {"zh": "稍等，我这就去问它。", "en": "One moment, I'm asking.", "ja": "少々お待ちを、聞いてきます。"},
    "tell": {"zh": "好，我传给它。", "en": "Right, passing that on.", "ja": "はい、伝えます。"},
    "stop": {"zh": "好，我让它停下。", "en": "Okay, stopping it.", "ja": "はい、止めます。"},
}


class Session:
    def __init__(self, profile: Profile, *, send: Callable[[dict], Awaitable[None]], judge: JevClient, recognizer: Recognizer,
                 responder: Responder, vad: VAD, config: Config | None = None, recorder: Recorder | None = None,
                 system_template: str = SYSTEM_TEMPLATE, speech: str | None = None, cast: dict[str, Profile] | None = None,
                 embedder=None, sound=None, executors: dict[str, T.Executor] | None = None, owner_print=None,
                 vision: VisionObserver | None = None):
        self.p, self.cfg, self.send_event = profile, config or Config(), send
        self.safe_words = configured_safe_words(self.cfg)
        self.quiet_words = configured_quiet_words()
        self.quiet_minutes = _minutes("JEV_QUIET_MINUTES", 15.0)
        self.quiet_until = 0.0                   # monotonic time until which nothing is said into a silence
        self.quiet_hint = False                   # their words named a way of asking for quiet: Jev confirms or not
        self.speak_language = self.cfg.language   # the language the call is answered in: follows the one they speak
        self.user_last = time.monotonic()         # when they last said something: the silence is counted from here
        self.lang_votes = 0                       # utterances in another language so far: two in a row switch the call
        self.beat = {"frames": 0, "voiced": 0, "words": 0, "asr_frames_sent": 0, "asr_restarts": 0,
                     "at": time.monotonic()}       # microphone and recognizer health, per 10 s
        self.voice_at = self.asr_at = self.asr_final_at = time.monotonic()   # voice, any result, last finished sentence
        self.asr_stream_at = self.asr_at                 # the current stream's recovery baseline
        self._asr_in = None                       # frames on their way to the recognizer, drained by their own task
        self._asr_task = None
        self.asr_restart_at = 0.0                 # when a fresh stream was last opened
        self.asr_restarting = False
        self.voice_run_ms = 0                     # continuous voiced time, for an occasional backchannel
        self.backchannel_cooldown_ms = 0
        self.backchannel_busy = False
        self.stopping = False                     # a hard stop is already on its way: one per burst, not one per frame
        self.judge, self.asr, self.llm, self.vad = judge, recognizer, responder, vad
        self.recognizer_factory: Callable[[], Recognizer] | None = None
        self._asr_segments_task: asyncio.Task | None = None
        self._asr_send_lock = asyncio.Lock()
        self._asr_generation = 0
        self.asr_retry_fast = False
        self.asr_retry_after = 0.0
        self.ledger = Ledger()                   # the call's one record, on one clock (ledger.py)
        self.rec = recorder or Recorder(None)
        if speech is None:                       # how to write for the voice in use: the synthesizer's speaking style
            from .adapters import registry
            speech = registry.speech_prompt()
        self.executors = dict(executors or {})   # kind -> who does that kind of background task (tasks.py)
        work = "\n\n" + T.prompt(self.executors) if self.executors else ""     # a call with no tasks reads the prompt as before
        self.owner_name = ""                     # what the person whose machine this is asked to be called (_learn_name)
        self._system = lambda p: (system_template.format(name=p.name, profile=p.prompt or p.task, speech=speech) + work
                                  + (f"\n\nThe person you are beside asked to be called {self.owner_name}."
                                     if self.owner_name else ""))
        self.system = self._system(profile)
        self.policies = {**Config().policies, **self.cfg.policies, **profile.policies}   # a task type may bring its own;
        # a Config(policies=...) written before a decision existed keeps that decision's default
        self.cast = dict(cast or {})             # id -> profile: everyone who can be on this line (Session.hand_over)
        self.decisions: dict[str, Decision] = dict(DECISIONS)       # asked in this order on new words and on each tick
        self.lines: dict[str, str] = {}          # line id -> text, fetched by the client from the TTS route
        self.replies: dict[int, Turn] = {}       # gen -> the agent's turn in the record, for the client's `heard`
        self.pace, self.pace_probs, self.transition = self.cfg.start_pace, {}, None
        self.user_turns = 0
        self.utt_seq = 0
        self.silence_ms = 0
        self.judged: dict | None = None          # the latest turn answer for the open utterance
        self.speaking = False                    # the client is playing a line of the agent's
        # From our product's engine. After the safe word nothing is said of its own accord until they speak again
        # (safe_hold), and the words still coming in its wake are not a turn (SAFE_TAIL_S). A line that took the floor
        # back, or jumped in, is not itself taken back or jumped (moved_gen); one cut-in to an utterance (cut_utt), and
        # MOVE_COOLDOWN_S between two such moves: in a pushy pace it could chain them over the user.
        self.safe_hold, self.safe_at = False, 0.0
        self.moved_gen, self.cut_utt, self.last_move = -1, -1, 0.0
        self.last_over = None                     # (turn, when): their words over the end of a line (_answer_tail_words)
        self.speaking_until = 0.0                # when the lines already sent must be over by, however the client reports
        self.voice_since_result = 0.0            # ms of voice heard since the recognizer last produced anything
        self.voice_since_final = 0.0             # voiced time since the last final, including across partial results
        self.played_until = 0.0                  # when the client last stopped playing one (the echo tail, _own_words)
        self.generating = False
        self.response_task: asyncio.Task | None = None
        self.response_state: dict | None = None  # one reply's playback confirmation; queued audio is not yet heard
        self.pending_task_reports: dict[int, dict[str, object]] = {}
        self.gen = 0
        self.idle_since = time.monotonic()
        self.rest_since = self.idle_since        # since the two last exchanged anything: what the sleep clock counts from.
                                                 # A line the agent says into a quiet on its own does not move it
        self.last_kind = ""                      # the kind of the agent's latest line (speaking.EVENTS)
        self.called_response: dict | None = None # short protection from residual voice around a called reply
        self.quiet_marks: list[float] = []
        self.spoke_into_quiet = 0
        self.listen_last = 0.0
        self.listen_gap = self.cfg.listen_gap_s  # to the next sound that could be left out; moved after each one
        self.caller_levels: list[float] = []   # loudness of the utterances answered as the caller's (Config.far_db)
        self.embedder = embedder                # speaker embeddings for the caller's voiceprint; None: no voiceprint
        # each speaker model has its own cosines: one that names its lines (adapters/sherpa_speaker.py) is read by them
        self.voiceprint = Voiceprint(getattr(embedder, "same", None) or self.cfg.voice_same,
                                     getattr(embedder, "other", None) or self.cfg.voice_other,
                                     self.cfg.far_db or 10.0, self.cfg.voice_verdict_ms)
        # owner_print: the file of the owner's kept print (their own machine). With one, the voice is known from the
        # first word, and a sound that is clearly not theirs does not wake a quiet session (_doze)
        # No kept print yet: the first call is where they meet. It asks them to talk for a moment (start), and what they
        # then say to it becomes the kept print (_meet): no command to run, nothing to read aloud.
        self.owner_print = owner_print if embedder is not None else None
        self.meeting = self.owner_print is not None and not self.voiceprint.load(self.owner_print)
        self.meeting_audio = bytearray()
        self.owner_file = self.owner_print.with_name("owner.json") if self.owner_print is not None else None
        self.name_asks = 0                       # how many of their lines were read for what to call them
        if self.owner_file is not None and self.owner_file.exists():
            try:
                self.owner_name = str(json.loads(self.owner_file.read_text(encoding="utf-8")).get("name") or "")[:40]
            except (OSError, ValueError):
                self.owner_name = ""
            self.system = self._system(self.p)
        self._owner_checked: set[int] = set()    # utterances whose voice over the line was already checked (_stop_for_owner)
        self.wake_wait_ms = 0                    # asleep with a kept print: audio heard since enough voice to wake
        self.other_speaker_active = False
        self.other_speaker_quiet_ms = 0
        self.other_speaker_probe = bytearray()
        self.other_speaker_probe_ms = 0
        self.other_speaker_probe_busy = False
        self.other_speaker_last_segment: tuple[float, Segment] | None = None
        self._barge_waiting: set[int] = set()
        self.sound = sound                       # "have they finished" from the voice (adapters/smart_turn.py); None: words alone
        self.audio_tail = bytearray()            # the last 8 s of the line from the user, pauses included, for the sound model
        self.heard_sound: tuple[int, int, float] | None = None   # (utterance id, ms of quiet it was scored at, p(finished))
        self._sound_busy = False
        self.hanging_up = False
        self.tasks: list[T.Task] = []            # every background task of the call, in the order they were started
        self._work: dict[int, tuple[asyncio.Task, T.Tell]] = {}   # the ones still going: what runs them, their line back
        self.asleep = False                      # a task is unfinished and the line has gone quiet: see `sleep`
        self.woke_at = 0.0                       # a voice wake gets a short ASR grace before an empty utterance sleeps
        self.preroll = bytearray()               # asleep: the last of the audio, heard on waking
        self.wake_ms = 0                         # asleep: voice in a row so far
        self.woke = ""                           # what last woke it ("voice", "task", "client", "speak"); "" once words came
        # Beside the user all day (Config.sleep_when_idle), "asleep" is how it stays present and quiet: it hears a
        # voice at once and answers what is said to it. These follow one stretch of talk, from waking to stepping back.
        self.from_beside = False                 # the open words came while it was beside them: are they for it at all?
        self.stretch_turns = 0                   # the user's turns since it last stepped back
        self.settled = False                     # it has said its few words on stepping back and waits to go quiet
        self.typed_at = 0.0                      # when they last typed to the harness instead of speaking
        self.seen: list[str] = []                # what happened in the session they work in, not yet spoken of
        self.remark_due = False                  # that session reached a pause: is any of it worth a word?
        self.remark_at = 0.0                     # nothing of its own accord about the session before this
        self.remarks_unanswered = 0              # such words in a row they let pass
        self.busy: set[str] = set()              # decisions with a question out to Jev right now
        self._tasks: set[asyncio.Task] = set()
        self.closed = False

        # call vision & idle character micro-actions (vision/)
        self.vision: VisionObserver | None = vision
        self.camera_buffer = FrameBuffer(cooldown_s=self.cfg.vision_cooldown_s)
        self.camera_timeline = CameraTimeline(
            max_age_s=self.cfg.vision_history_s,
            max_items=self.cfg.vision_history_max,
            reuse_s=self.cfg.vision_reuse_s,
        )
        self.actions = ActionTracker()
        self.action_audio: dict[str, bytes] = {}
        self._vision_epoch: int = 0
        self._vision_at: float = 0.0
        self._vision_result: VisionResult | None = None
        self._vision_seq: int = 0
        self._vision_busy: bool = False
        self._vision_task: asyncio.Task | None = None
        self._vision_plan: str = "none"
        self._vision_plan_utt: int = 0
        self._vision_plan_text: str = ""
        self._vision_reuse_at: float = 0.0
        self._vision_open_until: float = 0.0
        self._vision_next_welcome: float = 0.0
        self._vision_welcome_asked: bool = False
        self._vision_space_until: float = 0.0
        self._vision_next_focus: float = 0.0
        self._vision_present_until: float = 0.0
        self._vision_offered: bool = False
        self._idle_action_tried: bool = False
        self._action_stop_sent: str = ""
        # Optional client-buffered camera mode (browser holds the 8 s rolling buffer and serves camera_pull)
        self._client_camera_buffered: bool = False
        self._client_camera_epoch: int = 0
        self._client_camera_seq: int = 0
        self._client_camera_revision: int = 0
        self._client_camera_last_at: float = 0.0
        self._vision_pulls: dict[str, asyncio.Future] = {}

    # ------------------------------------------------------------------ lifecycle
    async def start(self, greet: bool = True):
        try:
            await asyncio.wait_for(self.asr.connect(), self.ASR_CONNECT_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - startup must not wait forever on an ASR provider
            self.rec.write("asr", what=f"connect failed: {type(exc).__name__}: {str(exc)[:120]}")
            raise
        self.asr_stream_at = self.asr_at = time.monotonic()
        self.rec.write("asr", what="connected")
        self.ledger.started = time.monotonic()   # the call's clock starts when the line is up
        self._asr_segments_task = self._spawn(self._segments_loop(self.asr))
        self._spawn(self._tick_loop())
        self._reset_quiet()
        if greet:
            if self.meeting:
                self.ledger.event("(this is the first time the two of you meet, so you introduce yourselves as people do: "
                                  "say who you are and what you are here for, and ask what to call them. You do not know "
                                  "their voice yet either: have them talk to you for a little while, about themselves or "
                                  "anything, so that you can tell their voice from other people's in the room)")
            elif self.owner_file is not None and not self.owner_name:
                self.ledger.event("(you know their voice, and you never learned what to call them: tell them your name "
                                  "and ask theirs when you greet them)")
            await self.respond("pickup")

    async def close(self):
        self.closed = True
        self.gen += 1
        self._cancel_vision()
        self._clear_vision_pulls()
        self._client_camera_buffered = False
        self._client_camera_epoch = 0
        self._client_camera_last_at = 0.0
        self.camera_buffer.close()
        self.camera_timeline.clear()
        self.actions.clear()
        self.action_audio.clear()
        self._vision_result = None
        self._vision_epoch = 0
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._asr_task is not None:
            if self._asr_in is not None:
                if self._asr_in.full():
                    try:
                        self._asr_in.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                self._asr_in.put_nowait(None)
            done, _ = await asyncio.wait({self._asr_task}, timeout=3.0)
            if not done:
                self._asr_task.cancel()
                done, _ = await asyncio.wait({self._asr_task}, timeout=1.0)
            if not done:
                self.rec.write("asr", what="audio feeder did not stop within 4 s")
        try:
            await asyncio.wait_for(self.asr.close(), self.ASR_CLOSE_TIMEOUT_S)
        except asyncio.TimeoutError:
            self.rec.write("asr", what=f"close timed out after {self.ASR_CLOSE_TIMEOUT_S:.0f} s")
        except Exception as exc:  # noqa: BLE001 - audio teardown must not strand the rest of call cleanup
            self.rec.write("asr", what=f"close failed: {type(exc).__name__}: {str(exc)[:120]}")
        if self.embedder is not None:
            self._keep_print()
            self.voiceprint.clear()               # beyond a kept print, the caller's voice is for this call only
            self.rec.write("voice_cleared")
        self.rec.write("end", ledger=[t.__dict__ for t in self.ledger.turns], timeline=self.ledger.timeline())
        self.rec.close()

    def _spawn(self, coro):
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._task_done)
        return t

    def _task_done(self, t: asyncio.Task):
        self._tasks.discard(t)
        if not t.cancelled() and t.exception() is not None:
            exc = t.exception()
            self.rec.write("task_error", error=f"{type(exc).__name__}: {str(exc)[:200]}")

    NOTED = ("decision", "pace", "persona", "stop", "finish_line", "hangup", "listen", "task", "sleep", "wake")   # what the engine did, as it is
                                                                                        # told to the client: kept in the record
    async def send(self, **event):
        self.rec.write("send", **event)
        if event.get("type") in self.NOTED:
            self.ledger.note(event["type"], **{k: v for k, v in event.items() if k not in ("type", "audio")})
        await self.send_event(event)

    # ------------------------------------------------------------------ inputs
    def _response_waiting_for_playback(self) -> bool:
        state = self.response_state
        return (self.generating and state is not None and state.get("gen") == self.gen
                and not state.get("played"))

    def _voice(self, pcm: bytes) -> tuple[bool, int]:
        """Is there voice in this frame, and how many ms of it."""
        playing = self.speaking and not self._response_waiting_for_playback()
        if hasattr(self.vad, "voiced_ms"):       # how much of the frame is voice, the bar raised while the agent's line plays
            heard = self.vad.voiced_ms(pcm, playing)
            return heard >= self.cfg.voice_min_ms, heard
        return self.vad.is_voice(pcm), self.cfg.frame_ms

    async def on_audio(self, pcm: bytes):
        if self.asleep:
            await self._doze(pcm)
            return
        self._queue_audio(pcm)
        await asyncio.sleep(0)                    # let the bounded ASR feeder take the frame without waiting on its send
        await self._hear_frame(pcm)

    def _queue_audio(self, pcm: bytes) -> None:
        """Hand the frame to the recognizer without ever waiting on it.

        This used to `await asr.send(pcm)` right here, inside the socket's read loop: a pushy recognizer socket stalled the
        loop, the client's sends stalled behind it, and the microphone went silent in bursts (heartbeats of 50, 3, 0)."""
        if self._asr_in is None:
            self._asr_in = asyncio.Queue(maxsize=400)
            self._asr_task = asyncio.create_task(self._feed_asr())
        if self._asr_in.full():
            try:
                self._asr_in.get_nowait()             # a frame behind: losing one is better than losing the read loop
            except asyncio.QueueEmpty:
                pass
        self._asr_in.put_nowait(pcm)

    async def _feed_asr(self) -> None:
        while True:
            try:
                pcm = await asyncio.wait_for(self._asr_in.get(), self.ASR_KEEPALIVE_S)
            except asyncio.TimeoutError:
                pcm = self._silence_frame()
                if not self.asr_restarting:
                    self.rec.write("asr", what="keepalive silence frame")
            if pcm is None:
                return
            while self.asr_restarting and not self.closed:    # what they say while the stream is rebuilt is kept and
                await asyncio.sleep(0.05)                     # sent to the new one (it used to be thrown away)
            generation = self._asr_generation
            try:
                async with self._asr_send_lock:
                    if self.asr_restarting or generation != self._asr_generation:
                        continue
                    recognizer = self.asr
                    await asyncio.wait_for(recognizer.send(pcm), self.ASR_SEND_TIMEOUT_S)
                self.asr_send_failed = False
                self.beat["asr_frames_sent"] = self.beat.get("asr_frames_sent", 0) + 1
            except Exception as exc:  # noqa: BLE001 - the recognizer is gone: the watchdog rebuilds it
                # 45000081 is the vendor closing the session after 8 s without audio; every later frame is refused. Waiting
                # the watchdog's full 12 s for that is twelve seconds of a deaf call, so the rebuild is asked for now.
                self.asr_needs_restart = True
                self.asr_restart_reason = f"send failed: {type(exc).__name__}: {str(exc)[:80]}"
                self.asr_retry_fast = True
                if not getattr(self, "asr_send_failed", False):
                    self.asr_send_failed = True
                    self.rec.write("asr", what=self.asr_restart_reason)

    def _silence_frame(self) -> bytes:
        size = self.cfg.sample_rate * 2 * self.cfg.frame_ms // 1000
        return b"\x00" * size

    async def _hear_frame(self, pcm: bytes) -> None:
        step = self.cfg.frame_ms
        if self.sound is not None:
            self.audio_tail += pcm
            del self.audio_tail[:-self.SOUND_WINDOW]
        voiced, heard = self._voice(pcm)
        self.beat["frames"] += 1
        self.beat["voiced"] += 1 if voiced else 0
        if self.utt is not None and (self.utt.who or {}).get("label") == "other":
            self._hold_other_speaker()
        if self.other_speaker_active:
            self.silence_ms += step
            if voiced:
                self.other_speaker_quiet_ms = 0
                self._probe_other_speaker(pcm, heard)
            else:
                self.other_speaker_quiet_ms += step
            if self.other_speaker_quiet_ms >= self.cfg.sound_close_ms:
                self._release_other_speaker("quiet")
            return
        audible_speaking = self.speaking and not self._response_waiting_for_playback()
        if voiced and not audible_speaking:       # queued audio is not audible yet; this is still the user's voice
            self.voice_at = time.monotonic()
        if voiced:
            self.voice_since_result += heard          # one cough is not a reason to rebuild the recognizer
            self.voice_since_final += heard
        if voiced and not audible_speaking:
            self.voice_run_ms += heard
            self.backchannel_cooldown_ms = max(0, self.backchannel_cooldown_ms - heard)
        else:
            self.voice_run_ms = 0
        if voiced:
            stop_action_id = self.actions.mark_user_overlap()
            if stop_action_id and stop_action_id != self._action_stop_sent:
                self._action_stop_sent = stop_action_id
                await self.send(type="stop_action", id=stop_action_id)
            if self.utt is None:
                self._open_utterance()
            elif self.silence_ms >= self.cfg.pause_mark_ms:     # their voice is back after a pause inside the turn
                self.utt.pauses.append((len(self.utt.segments), self.silence_ms / 1000))
            self.utt.ended = time.monotonic()
            self.utt.speech_ms += heard
            self.utt.levels.append(frame_db(pcm))
            self._hear_voice(pcm, heard)
            self.silence_ms = 0
            self.heard_sound = None               # the voice is back: the last reading of the pause no longer holds
            if audible_speaking:
                self.utt.over_ms += heard         # only voice over the line counts, not what came before it
                self._over()
            self._maybe_backchannel()
        elif self.utt is not None:
            self.silence_ms += step
            self._hear_pause()
            if not self.utt.heard and self.silence_ms >= self.cfg.sound_close_ms:
                self.utt = None                   # a sound and nothing after it: nobody's turn
                # Keep feeding ASR briefly after a voice wake: its final result can arrive after the acoustic pause.

    async def on_client(self, msg: dict):
        if msg.get("type") == "playback":
            playback_gen = msg.get("gen")
            if playback_gen is not None and playback_gen != self.gen:
                # A late report from a reply that is no longer the current one cannot clear the new reply. What it
                # says of its own task report still counts: heard to its end, the result has been told.
                earlier = self.pending_task_reports.get(playback_gen)
                if earlier is not None and msg.get("state") == "playing":
                    earlier["played"] = True
                elif earlier is not None and msg.get("state") == "idle":
                    self.pending_task_reports.pop(playback_gen, None)
                    if msg.get("complete") is not False and earlier["played"]:
                        self._mark_task_news_reported(playback_gen, earlier["snapshots"])
                return
            state = self.called_response
            if state is not None and state.get("gen") == self.gen:
                if msg.get("state") == "playing" and state.get("started_at") is None:
                    state["started_at"] = time.monotonic()
            was_speaking = self.speaking
            if (msg.get("state") == "playing" and playback_gen is None and self.response_state is not None
                    and self.response_state.get("gen") == self.gen):
                playback_gen = self.response_state["gen"]
            if playback_gen is None and msg.get("state") == "idle" and was_speaking:
                playback_gen = next(reversed(self.pending_task_reports), None)
                if (playback_gen is None and self.response_state is not None
                        and self.response_state.get("played")):
                    playback_gen = self.response_state["gen"]
            if (msg.get("state") == "playing" and self.response_state is not None
                    and self.response_state.get("gen") == playback_gen):
                self.response_state["played"] = True
            if msg.get("state") == "playing" and playback_gen is not None:
                self.camera_timeline.mark_played(playback_gen)
            pending = self.pending_task_reports.get(playback_gen)
            if msg.get("state") == "playing" and pending is not None:
                pending["played"] = True
            completed = msg.get("complete") is not False
            if msg.get("state") == "idle" and completed and playback_gen is not None:
                self.camera_timeline.mark_played(playback_gen)
            if (msg.get("state") == "idle" and self.response_state is not None
                    and self.response_state.get("gen") == playback_gen and self.response_state.get("played")):
                self.response_state["playback_idle"] = completed
            if was_speaking and msg.get("state") != "playing":
                self.played_until = time.monotonic()  # the echo of the last line can still come back for a moment
            self.speaking = msg.get("state") == "playing"
            if msg.get("state") == "idle" and playback_gen is not None:
                pending = self.pending_task_reports.pop(playback_gen, None)
                if pending and completed and pending["played"]:
                    self._mark_task_news_reported(playback_gen, pending["snapshots"])
            if not self.speaking:
                self.speaking_until = 0.0          # the client says the speakers are empty: nothing is owed
            if self.speaking:
                # Even the client's own "playing" gets a deadline: a player that reports playing and then wedges must not
                # hold the call for minutes.
                self.speaking_until = max(self.speaking_until, time.monotonic() + 20.0)   # never sooner than the
                                                  # lines already sent need: a long reply was called over while it played
            if not self.speaking:
                self.ledger.agent_ended(but=self.replies.get(self.gen) if self.generating else None)
            if not self.speaking and not self.generating:
                self.idle_since = time.monotonic()
                if self.last_kind not in self.UNPROMPTED:
                    self.rest_since = self.idle_since
                self._reset_quiet()
                self._answer_tail_words()
                if self.hanging_up:
                    await self.send(type="hangup")
        elif msg.get("type") == "sleep":          # the client puts it to sleep (a key, a click) ...
            await self.sleep("client")
        elif msg.get("type") == "wake":           # ... or wakes it
            await self.wake("client")
        elif msg.get("type") == "typing":         # they are writing to it instead of speaking
            self.typed()
        elif msg.get("type") == "camera":
            state = msg.get("state")
            if state == "off":
                self.on_camera_off()
            elif state == "on" and msg.get("buffered") is True and self.vision is not None:
                self._client_camera_seq += 1
                self._client_camera_buffered = True
                self._client_camera_epoch = self._client_camera_seq
                rev = msg.get("revision", 0)
                self._client_camera_revision = rev if type(rev) is int and rev >= 0 else 0
                self._client_camera_last_at = self._now()
            elif state == "live" and self._client_camera_buffered and self.vision is not None:
                if self._client_camera_epoch == 0:
                    self._client_camera_seq += 1
                    self._client_camera_epoch = self._client_camera_seq
                rev = msg.get("revision")
                if type(rev) is int and rev >= 0:
                    self._client_camera_revision = rev
                self._client_camera_last_at = self._now()
        elif msg.get("type") == "camera_frame":
            raw = msg.get("jpeg")
            if isinstance(raw, str) and raw:
                try:
                    jpeg = base64.b64decode(raw, validate=True)
                except ValueError:
                    return
                rotation = msg.get("rotation", 0)
                if type(rotation) is int:
                    self.on_camera_frame(jpeg, rotation=rotation)
        elif msg.get("type") == "camera_frames":
            self._on_camera_frames(msg)
        elif msg.get("type") == "action_playback":
            self.on_action_playback(msg)
        elif msg.get("type") == "heard":
            heard = (msg.get("text") or "").strip()
            turn = self.replies.get(msg.get("gen"))
            if turn is not None:                  # the client names the reply: all of it that was played, "" for none
                self._cut(turn, heard)
            else:                                 # a client that sends no gen: the last reply, and only what it heard
                last = self.ledger.last_agent()
                if last and heard:
                    self._cut(last, heard)

    @staticmethod
    def _cut(turn, heard: str) -> None:
        """A reply the user heard only part of: the record keeps what they heard as its words and the rest as unheard.
        The client shows and measures the words without audio tags, so that is what is compared."""
        whole = speaking.plain(turn.text)
        if heard in (turn.text, whole):
            return
        turn.unheard = whole[len(heard):].strip() if whole.startswith(heard) else ""
        turn.text, turn.cut = heard, True

    async def _told_check(self, gen: int, line: str, unmarked: dict[int, tuple[str, str]]) -> None:
        """The line just said had results in front of it that it did not mark as told: whether it told them is read off
        the line by Jev. One that was told waits for the line to be heard, like a marked one; a judge that fails leaves
        it as news, and it comes up again."""
        for task_id, snapshot in unmarked.items():
            answers = await self._ask("task_told", task_report.told_question(),
                                      {"agent_line": line, "task_result": snapshot[1][:self.cfg.task_result_chars]})
            if self.closed or not task_report.was_told(answers):
                continue
            waiting = self.pending_task_reports.get(gen)
            if waiting is not None:               # still playing: told once it has been heard to its end
                waiting["snapshots"][task_id] = snapshot
            else:
                self._mark_task_news_reported(gen, {task_id: snapshot})

    def _mark_task_news_reported(self, gen: int, snapshots: dict[int, tuple[str, str]]) -> None:
        for task_id, snapshot in snapshots.items():
            task = next((t for t in self.tasks if t.id == task_id), None)
            if task is None or not task.news or (task.status, task.result) != snapshot:
                continue
            task.news = False
            task.news_at, task.report_checked_turn = None, -1
            self.rec.write("task", what="result reported aloud", id=task.id, gen=gen)

    async def _segments_loop(self, recognizer=None):
        recognizer = recognizer or self.asr
        try:
            async for seg in recognizer.segments():
                if self.closed or recognizer is not self.asr:
                    return
                await self.on_segment(seg)
            if self.closed or recognizer is not self.asr or getattr(recognizer, "finished", False):
                return
            self.rec.write("asr", what="segment stream ended unexpectedly")
            self.asr_restart_reason = "segment stream ended unexpectedly"
            self.asr_retry_fast = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - ASR contracts may surface failures through the iterator alone
            if not self.closed and recognizer is self.asr:
                self.rec.write("asr", what=f"segment stream failed: {type(exc).__name__}: {str(exc)[:120]}")
                self.asr_restart_reason = f"segment stream failed: {type(exc).__name__}"
                self.asr_retry_fast = True
        finally:
            if not self.closed and recognizer is self.asr and not getattr(recognizer, "finished", False):
                self.asr_needs_restart = True

    async def on_segment(self, seg: Segment):
        text = seg.text.strip()
        if not text:
            return
        voiced_ms = self.voice_since_result
        self.voice_since_result = 0.0             # the recognizer is producing: it is not a dead stream
        if seg.final:
            self.voice_since_final = 0.0
        self.asr_at = time.monotonic()
        if seg.final:
            self.asr_final_at = self.asr_at
        if self._already_answering(text):         # the recognizer saying again what the reply now being written answers
            self.rec.write("asr", what="repeats the words being answered: not a new turn", text=text[:80], final=seg.final)
            return
        if self.other_speaker_active or (self.utt is not None and
                                         (self.utt.who or {}).get("label") == "other"):
            self.other_speaker_last_segment = (time.monotonic(), seg)
            self.rec.write("voice", what="ignored other speaker transcript", text=text[:120])
            return
        candidate = self.utt
        if candidate is not None:
            await self._wait_for_voice_identity(candidate)
            if self.utt is not candidate:         # the turn moved on while the voice was being looked at: words that
                if (candidate.who or {}).get("label") == "other" or self._already_answering(text):   # are theirs
                    return                                                # and new are still heard, below
            elif (candidate.who or {}).get("label") == "other":
                self._hold_other_speaker()
                self.other_speaker_last_segment = (time.monotonic(), seg)
                self.rec.write("voice", what="ignored other speaker transcript", text=text[:120])
                return
        if self._own_words(text, voiced_ms, final=seg.final):
            if seg.final:
                self.rec.write("echo", text=text)   # the agent's own line, back through the microphone: nobody said it
            return
        if (seg.final or self.utt is not None) and any(says(text, w) for w in self.safe_words):
            if time.monotonic() - self.safe_at >= self.SAFE_TAIL_S:    # heard in the words so far: it does not wait for
                await self.safe_word(text)                             # the sentence to close; the same one again is not
            return                                                     # a second
        if seg.final and self.safe_hold:
            if time.monotonic() - self.safe_at < self.SAFE_TAIL_S:
                self.rec.write("safe_tail", text=text)                 # the rest of what they were saying: not a turn
                return
            self.safe_hold = False                                     # they speak again: the call goes on
        if seg.final:                             # quiet mode: they asked for it, and they end it by talking to us again
            self.quiet_at_open_hint = self.quiet_mode()   # remembered before their words end the quiet
            self.quiet_at_open = self.quiet_at_open_hint   # VAD may have opened this utterance before its final words
            asked = any(says(text, w) for w in self.quiet_words)
            if asked and (self.speaking or self.generating):
                self.enter_quiet()                # no turn question will be asked over a line: the words are enough
            elif asked:
                self.quiet_hint = True            # the turn question carries Jev's confirmation (decisions/turn.py)
            elif self.quiet_mode():
                self.quiet_until = 0.0
            spoken = detect_language(text)   # the language of the call follows the one they are speaking
            if spoken == self.speak_language:
                self.lang_votes = 0
            elif spoken:                          # one English phrase used to flip a whole call: two in a row do it
                self.lang_votes = getattr(self, "lang_votes", 0) + 1
                if self.lang_votes >= 2:
                    self.speak_language, self.lang_votes = spoken, 0
                    self.ledger.event(f"(they are speaking {spoken}: the call answers in it)")
        if not seg.final:                         # the words so far of a piece still being said: only an overlap uses them
            self.asr_at = time.monotonic()        # a partial result is the recognizer working: not a dead stream
            await self._defer_unplayed_response()
            if self.utt is not None:
                self.utt.hearing = text
                self._over()
            return
        if self.utt is None:
            self._open_utterance()
            self.utt.speech_ms = max(self.utt.speech_ms, 400)
        self.woke = ""                            # words: whatever woke the session, it is a turn now
        self.rest_since = time.monotonic()
        self.user_last = time.monotonic()          # their own words: the idle clock that leads to silence starts here
        self.utt.hearing = ""
        if seg.revises and self.utt.segments:
            # The recognizer's snapshot grew: the same sentence, more words. Replacing it keeps the turn finite; appending
            # it meant the user never stopped talking and the agent never answered.
            self.utt.segments[-1] = (self.utt.segments[-1][0], text)
        else:
            self.utt.segments.append((time.monotonic(), text))
        self.asr_at = self.asr_final_at = time.monotonic()   # producing again — and a finished sentence: what the call needs
        self.beat["words"] = self.beat.get("words", 0) + 1
        self.user_pending, self.user_pending_at = True, time.monotonic()   # owed a line of the agent's
        await self.send(type="user", text=self.utt.text, partial=True)
        await self._defer_unplayed_response()
        for d in list(self.decisions.values()):
            d.on_words(self)                      # floor while the agent speaks; turn (and cut_in) while it is quiet

    def _over(self):
        """The user's voice has been going over the agent's line for a while (Config.overlap_ask_ms, and each time as
        much again) and words have been made out that the recognizer has not closed: they go to the floor question now.
        Nothing happens to the line until Jev answers; a sound without words asks nothing and the line plays on."""
        u = self.utt
        if self._called_floor_protected():
            return
        if (u is not None and self.speaking and not self.stopping and self._beside_owner()
                and 0 < self.cfg.beside_stop_ms <= u.over_ms < barge_stop_after_ms()):
            if not self._someone_else() and u.id not in self._owner_checked:
                self._owner_checked.add(u.id)
                self._spawn(self._stop_for_owner(u, self.gen))
            return
        if (u is not None and self.speaking and not self.stopping and u.over_ms >= barge_stop_after_ms()
                and not self.cfg.floor_facts):    # asked as facts (as our product does), no clock stops the line: Jev's
                                                  # answer about their words does
            if self._someone_else():
                return
            if (self._voice_filter_available()
                    and (u.who or {}).get("label") not in ("caller", "other")):
                if u.id not in self._barge_waiting:
                    self._barge_waiting.add(u.id)
                    self._spawn(self._wait_then_barge(u, self.gen))
                return
            self.rec.write("barge_in", over_ms=u.over_ms, gen=self.gen,
                           voice=(u.who or {}).get("label", "unknown"))
            self.stopping = True                  # one stop per burst: every voiced frame would otherwise spawn one
            self._spawn(self._stop_line())
            return
        if (u is None or not self.speaking or "floor" in self.busy
                or u.over_ms < max(u.over_ask_at, self.cfg.overlap_ask_ms)):
            return
        u.over_ask_at = u.over_ms + self.cfg.overlap_ask_ms
        self._spawn(self.ask("floor", gen=self.gen, early=True, closed=len(u.segments)))

    def _voice_filter_available(self) -> bool:
        """Only gate speech after a ready embedder and a usable caller print are both present."""
        return (self.embedder is not None and self.embedder.ready and len(self.voiceprint.entries) >= MIN_ENROLL
                and self.voiceprint.mean is not None)

    def _hold_other_speaker(self) -> None:
        if self.silence_ms >= self.cfg.sound_close_ms:
            if self.utt is not None and (self.utt.who or {}).get("label") == "other":
                self.rec.write("voice", what="other speaker ended", utt=self.utt.id)
                self.utt, self.judged = None, None
            return
        if not self.other_speaker_active:
            self.other_speaker_probe.clear()
            if self.utt is not None:
                self.other_speaker_probe.extend(self.utt.audio[-self._voice_probe_window():])
            self.other_speaker_probe_ms = 0
        self.other_speaker_active = True
        self.other_speaker_quiet_ms = max(self.other_speaker_quiet_ms, self.silence_ms)

    def _voice_probe_window(self) -> int:
        return self.cfg.sample_rate * 2 * self.cfg.voice_verdict_ms // 1000

    def _probe_other_speaker(self, pcm: bytes, heard: int) -> None:
        if not self._voice_filter_available():
            if not self.other_speaker_probe_busy:
                self.other_speaker_probe_busy = True
                self._spawn(self._fallback_other_speaker())
            return
        self.other_speaker_probe.extend(pcm)
        del self.other_speaker_probe[:-self._voice_probe_window()]
        self.other_speaker_probe_ms += heard
        self._schedule_other_speaker_probe()

    def _schedule_other_speaker_probe(self) -> None:
        if (not self.other_speaker_active or self.other_speaker_probe_ms < self.OTHER_VOICE_PROBE_MS
                or self.other_speaker_probe_busy):
            return
        self.other_speaker_probe_ms = 0
        self.other_speaker_probe_busy = True
        pcm = bytes(self.other_speaker_probe)
        self._spawn(self._judge_other_speaker(pcm, frame_db(pcm)))

    async def _fallback_other_speaker(self) -> None:
        try:
            await self._resume_other_speaker("voiceprint unavailable", {"label": "unknown"})
        finally:
            self.other_speaker_probe_busy = False

    async def _judge_other_speaker(self, pcm: bytes, level: float) -> None:
        try:
            try:
                emb = await asyncio.to_thread(self.embedder.embed, pcm)
                if not self.other_speaker_active:
                    return
                who = self.voiceprint.judge(emb, level, self.cfg.voice_verdict_ms)
            except Exception as exc:  # noqa: BLE001 - a failed filter falls back to the caller-hearing path
                self.rec.write("voice", what=f"other speaker monitor failed: {type(exc).__name__}: {str(exc)[:100]}")
                await self._resume_other_speaker("voiceprint error", {"label": "unknown"})
                return
            self.rec.write("voice", what="other speaker monitor", label=who["label"], sim=who["sim"])
            if who["label"] != "other":
                await self._resume_other_speaker("caller or uncertain voice", who)
        finally:
            self.other_speaker_probe_busy = False
            self._schedule_other_speaker_probe()

    async def _resume_other_speaker(self, reason: str, identity: dict) -> None:
        pending = self.other_speaker_last_segment
        self.other_speaker_last_segment = None
        self._release_other_speaker(reason, identity)
        if pending and time.monotonic() - pending[0] <= self.cfg.voice_verdict_ms / 1000 + 0.5:
            await self.on_segment(pending[1])

    def _release_other_speaker(self, reason: str, identity: dict | None = None) -> None:
        if not self.other_speaker_active:
            return
        probe = bytes(self.other_speaker_probe)
        if self.utt is not None and (self.utt.who or {}).get("label") == "other":
            self.rec.write("voice", what="other speaker ended", utt=self.utt.id, reason=reason)
            self.utt, self.judged = None, None
        self.other_speaker_active = False
        self.other_speaker_quiet_ms = self.other_speaker_probe_ms = 0
        self.other_speaker_probe.clear()
        self.other_speaker_last_segment = None
        self.silence_ms = 0
        self.voice_since_result = self.voice_since_final = 0.0
        if identity is not None and probe:
            self.utt_seq += 1
            over = self.speaking and not self._response_waiting_for_playback()
            u = Utterance(self.utt_seq, time.monotonic(), over=over,
                          speech_ms=self.cfg.voice_verdict_ms, over_ms=self.cfg.voice_verdict_ms if over else 0)
            u.audio.extend(probe)
            u.levels.append(frame_db(probe))
            u.who = identity
            u.ended = time.monotonic()
            self.utt, self.judged = u, None
            self.user_pending, self.user_pending_at = True, time.monotonic()
            self._over()

    async def _wait_for_voice_identity(self, u: Utterance, *, continue_until_verdict: bool = False) -> None:
        """Let an uncertain speaker get one more voiceprint check; short pauses and a deadline keep this bounded."""
        if not self._voice_filter_available() or self.utt is not u:
            return
        label = (u.who or {}).get("label")
        if label in ("caller", "other"):
            return
        mark = self.cfg.voice_verdict_ms
        if u.speech_ms < mark and not continue_until_verdict and label != "unknown":
            return
        remaining_s = max(0.0, (mark - u.speech_ms) / 1000)
        deadline = time.monotonic() + min(1.8, remaining_s + 0.55)
        unknown_at = time.monotonic() if label == "unknown" else None
        if unknown_at is not None:
            deadline = max(deadline, unknown_at + self.VOICE_UNKNOWN_RECHECK_S)
        while self.utt is u:
            label = (u.who or {}).get("label")
            if label in ("caller", "other"):
                return
            if label == "unknown" and self.silence_ms >= 300 and not continue_until_verdict:
                return                            # they have stopped: there is no more of the voice to hear, and another
                                                  # look says the same. Waiting for one put 1.25 s on every answer of a
                                                  # call whose print was thin
            now = time.monotonic()
            if label == "unknown" and unknown_at is None:
                unknown_at = now
                deadline = max(deadline, unknown_at + self.VOICE_UNKNOWN_RECHECK_S)
            if now >= deadline:
                return
            if u.speech_ms < mark and self.silence_ms >= 300:
                return
            await asyncio.sleep(0.02)

    def _beside_owner(self) -> bool:
        """On its owner's machine, with their kept print: whose voice it is can be told in a moment."""
        return self.cfg.sleep_when_idle and self.voiceprint.owner and self._voice_filter_available()

    async def _stop_for_owner(self, u: Utterance, gen: int) -> None:
        """Beside its owner, their voice over its line is enough to stop: it does not wait for the words, or for the
        floor question (a person at the next desk who says "stop" is not telling a story's listener to carry on). The
        voice is checked against the kept print first, on what there is of it; only a voice that is clearly someone
        else's leaves the line playing. One check per utterance: after it, the usual ways decide."""
        try:
            emb = await asyncio.to_thread(self.embedder.embed, bytes(u.audio))
        except Exception:  # noqa: BLE001 - a model that fails is no reason to talk over them
            emb = None
        if emb is None:                           # too little of the voice yet to tell whose: look again as more comes
            self._owner_checked.discard(u.id)
            return
        who = self.voiceprint.judge(emb, u.level, self.cfg.voice_verdict_ms)
        self.rec.write("voice", what="over the line", utt=u.id, label=who["label"], sim=who["sim"], over_ms=u.over_ms)
        if who["label"] == "other":
            u.who = {**who, "emb": emb}
            return
        if self.utt is not u or self.gen != gen or not self.speaking or self.stopping:
            return
        self.rec.write("barge_in", over_ms=u.over_ms, gen=self.gen, voice=who["label"])
        self.stopping = True
        await self._stop_line()

    async def _wait_then_barge(self, u: Utterance, gen: int) -> None:
        try:
            await self._wait_for_voice_identity(u, continue_until_verdict=True)
            if (self.utt is not u or self.gen != gen or not self.speaking or self.stopping
                    or u.over_ms < barge_stop_after_ms() or self._someone_else()):
                return
            self.rec.write("barge_in", over_ms=u.over_ms, gen=self.gen,
                           voice=(u.who or {}).get("label", "unknown"))
            self.stopping = True
            await self._stop_line()
        finally:
            self._barge_waiting.discard(u.id)

    CALLED_PREPLAY_S = 3.0
    CALLED_PLAYBACK_GUARD_S = 0.5

    def _called_floor_protected(self) -> bool:
        """Ignore residual overlap only around a called reply; protection expires if audio never starts."""
        state = self.called_response
        if state is None or state.get("gen") != self.gen:
            return False
        now = time.monotonic()
        started = state.get("started_at")
        if started is not None:
            return now - started < self.CALLED_PLAYBACK_GUARD_S
        return now < state.get("preplay_until", 0.0)

    def _own_words(self, text: str, voiced_ms: int = 0, *, final: bool = True) -> bool:
        """The recognizer heard words of the agent's own recent lines (a speaker next to the microphone): while a line
        plays, and for Config.echo_tail_s after (the recognizer closes a segment a moment after the sound), then only
        a longer piece. Text alone cannot distinguish a user repeating the same words, so a closed segment with voice
        evidence is kept. A short partial matching the live line is deferred from the floor judge; the audio clock still
        enforces the normal sustained-interruption rule."""
        since = time.monotonic() - self.played_until
        if not self.speaking and since >= self.cfg.echo_tail_s:
            return False
        norm = lambda s: re.sub(r"\[[^\]]*\]|[\W_]+", "", s).lower()  # noqa: E731 - audio tags are never heard
        heard = norm(text)
        if not heard:
            return False
        if not final and self.speaking and len(heard) < 6:
            # Short opening fragments ("刚", "I'm") often arrive before the TTS echo grows into a full phrase.
            # Defer only this partial; a final transcript is still handled as the user's words.
            return any(norm(line).startswith(heard) for line in list(self.lines.values())[-2:])
        if voiced_ms >= self.cfg.voice_min_ms or (self.utt is not None and self.utt.speech_ms >= self.cfg.voice_min_ms):
            return False
        if len(heard) < 6:
            return False
        for line in list(self.lines.values())[-6:]:
            said = norm(line)
            if heard in said:
                return True
            blocks = difflib.SequenceMatcher(None, heard, said, autojunk=False).get_matching_blocks()
            longest = max((b.size for b in blocks), default=0)
            if longest >= 6 and longest >= self.cfg.echo_same * len(heard):
                return True
        return False

    def _open_utterance(self):
        self.utt_seq += 1
        self.utt = Utterance(self.utt_seq, time.monotonic(),
                             over=self.speaking and not self._response_waiting_for_playback())
        self.judged = None
        self.silence_ms = 0
        if self.sound is not None:                # the sound model reads this utterance, not the turn before it, a long
            del self.audio_tail[:-(self.cfg.sample_rate * 2 * 300 // 1000)]   # silence or the agent's own voice
        self.quiet_at_open = getattr(self, "quiet_at_open_hint", False)   # silent under an order: they are back

    # ------------------------------------------------------------------ pace
    def params(self) -> Pace:
        """The current pace, with its timing blended across paces by Jev's probabilities (no jump at the argmax), as the
        persona on the line takes it (Profile.turn_taking: a persona handed the line brings its own)."""
        base = self.cfg.pace(self.pace)
        probs = {k: v for k, v in self.pace_probs.items() if v > 0 and any(p.name == k for p in self.cfg.paces)}
        if not probs or self.user_turns < self.cfg.opening_turns:
            return self.p.turn_taking.apply(base)
        tot = sum(probs.values())
        mix = lambda attr: sum(v / tot * getattr(self.cfg.pace(k), attr) for k, v in probs.items())  # noqa: E731
        return self.p.turn_taking.apply(Pace(base.name, base.description, max_wait_ms=int(mix("max_wait_ms")),
                                             yield_p=mix("yield_p"), leads=base.leads, cut_in=base.cut_in,
                                             lead_after_s=mix("lead_after_s")))

    async def _update_pace(self, probs: dict):
        self.pace_probs = probs
        if not probs:
            return
        choice = max(probs, key=probs.get)
        if choice != self.pace and self.user_turns >= self.cfg.opening_turns:
            self.transition = (self.pace, choice)
            self.pace = choice
            self.rec.write("pace", pace=choice, probs=probs)
            await self.send(type="pace", pace=choice, probs=probs)

    # ------------------------------------------------------------------ not said to me (tested knobs, off by default)
    def _offer_elsewhere(self) -> bool:
        # the call's first words are the caller's. Beside them all day it sits in a room: they turn to a colleague, take
        # a call, and other people talk nearby, in the middle of a conversation as much as out of a quiet
        return (self.cfg.not_for_me or self.cfg.sleep_when_idle) and self.user_turns >= 1

    def said_elsewhere(self, answers: dict) -> bool:
        """Jev's answer to who the words are for (questions.addressed): someone else, and sure of it."""
        from .judge.client import probs
        return self._offer_elsewhere() and probs(answers, "addressed").get("someone_else", 0.0) >= self.cfg.elsewhere_min

    def voice_reading(self) -> str:
        """What the voiceprint says of the voice now speaking, for Jev to weigh with the words; "" when it says nothing."""
        label = (self.utt.who or {}).get("label") if self.utt is not None else None
        return {"caller": "it matches the user's own voice", "other": "it is not the user's voice: someone else nearby",
                "unknown": "not enough of it yet to tell whose voice it is"}.get(label, "")

    def _far(self) -> bool:
        """This voice is Config.far_db or more under the caller's answered words: someone farther from the phone."""
        return is_far(self.utt, self.caller_levels, self.cfg.far_db)

    def _someone_else(self) -> str | None:
        """Why this voice is not the caller's, or None: "far" (Config.far_db) or "voice" (the voiceprint says so)."""
        if self._far():
            return "far"
        if self.utt is not None and (self.utt.who or {}).get("label") == "other":
            return "voice"
        return None

    # ------------------------------------------------------------------ voiceprint
    VOICE_WINDOW = 4000 * 32                 # bytes of 16 kHz PCM16 kept per utterance: the last 4 s are embedded
    VOICE_EVERY_MS = 1000                    # judged again each time this much more voice has come
    VOICE_UNKNOWN_RECHECK_S = 1.25           # allow one more embedding before an uncertain overlap may stop the line
    OTHER_VOICE_PROBE_MS = 500               # notice the caller returning while another speaker is still audible

    def _hear_voice(self, pcm: bytes, heard: int) -> None:
        """Keep the utterance's voice and, once there is enough of it, ask the voiceprint who it is (off the loop)."""
        if self.embedder is None:
            return
        u = self.utt
        u.audio += pcm
        del u.audio[:-self.VOICE_WINDOW]
        before = u.speech_ms - heard
        mark = self.cfg.voice_verdict_ms
        if before < mark <= u.speech_ms or (u.speech_ms > mark and before // self.VOICE_EVERY_MS != u.speech_ms // self.VOICE_EVERY_MS):
            self._spawn(self._judge_voice(u))

    SOUND_WINDOW = 8 * 16000 * 2         # 8 s of 16 kHz PCM16: all the sound model hears

    def sound_ready(self) -> bool:
        return self.sound is not None and self.cfg.sound_rule != "off" and getattr(self.sound, "ready", True)

    def _hear_pause(self) -> None:
        """A frame of quiet after the user's words: the sound model reads the last 8 s (one reading at a time; a frame
        that comes while one is running is skipped, the next one is read). Each reading goes on the call's record."""
        u = self.utt
        if not self.sound_ready() or self._sound_busy or u is None or not u.segments or self.speaking:
            return
        self._sound_busy = True
        self._spawn(self._read_sound(u.id, self.silence_ms, bytes(self.audio_tail)))

    async def _read_sound(self, utt_id: int, quiet_ms: int, pcm: bytes) -> None:
        try:
            p = await asyncio.to_thread(self.sound.score, pcm)
        finally:
            self._sound_busy = False
        if p is None or self.utt is None or self.utt.id != utt_id or self.silence_ms < quiet_ms:
            return                                # the model is not ready, or the voice came back meanwhile
        self.heard_sound = (utt_id, quiet_ms, p)
        self.ledger.note("judge", purpose="sound", p=round(p, 3), quiet_ms=quiet_ms)

    def sound_p(self) -> float | None:
        """The latest reading of this pause, None when there is none yet."""
        h = self.heard_sound
        return h[2] if h and self.utt is not None and h[0] == self.utt.id else None

    async def _embed(self, u: Utterance):
        if self.embedder is None or not self.embedder.ready:
            return None
        return await asyncio.to_thread(self.embedder.embed, bytes(u.audio))

    async def _judge_voice(self, u: Utterance) -> None:
        emb = await self._embed(u)
        if emb is None:
            return
        who = self.voiceprint.judge(emb, u.level, u.speech_ms)
        u.who = {**who, "emb": emb}
        self.rec.write("voice", utt=u.id, **who)

    ENROLL_SECONDS_PER_PART = 4          # the voiced part of a sample is cut into pieces of about this long, 2 to 4 of them:
                                         # at least two, so a stranger can be told from the first words (voiceprint.MIN_ENROLL)

    async def enroll_sample(self, pcm: bytes, wait_s: float = 5.0) -> int:
        """A few seconds the caller says before the call (16 kHz PCM16, lines read aloud): the print starts from it. Only
        the frames with voice in them count (reading starts late and stops to breathe). Waits up to `wait_s` for a model
        still loading; without one the print is learned from the call as before. Returns the entries made. The audio is
        not kept: only the embeddings, in memory, until the call ends."""
        if self.embedder is None or not pcm:
            return 0
        waited = 0.0
        while not self.embedder.ready and waited < wait_s:
            await asyncio.sleep(0.2)
            waited += 0.2
        if not self.embedder.ready:
            return 0
        parts, level, seconds = voiced_parts(pcm, self.cfg.sample_rate, self.cfg.frame_ms, self.ENROLL_SECONDS_PER_PART)
        if not parts:
            return 0
        n = 0
        for k, part in enumerate(parts):
            emb = await asyncio.to_thread(self.embedder.embed, part)
            if emb is not None:
                self.voiceprint.add(-1 - k, emb, level)
                n += 1
        self.rec.write("voice_enroll", source="sample", n=len(self.voiceprint.entries), voiced_s=round(seconds, 1))
        return n

    async def _enroll(self, u: Utterance) -> None:
        """An answered utterance teaches the caller's print, unless it was judged someone else's."""
        if self.meeting and self.embedder is not None and self.embedder.ready:
            await self._meet(u)
        if self.owner_file is not None and not self.owner_name and self.name_asks < self.NAME_ASKS and u.text:
            self.name_asks += 1
            self._spawn(self._learn_name())
        if self.embedder is None or u.speech_ms < self.cfg.voice_enroll_ms or (u.who or {}).get("label") == "other":
            return
        if (self.voiceprint.owner and (u.who or {}).get("label") != "caller"
                and not self.voiceprint.takes((u.who or {}).get("sim"))):
            return                                # a kept print learns only from a voice it already knows as theirs,
                                                  # or, while it is thin, one nearer theirs than not (Voiceprint.takes)
        emb = (u.who or {}).get("emb")
        if emb is None:
            emb = await self._embed(u)
        if emb is not None:
            self.voiceprint.learn(emb, (u.who or {}).get("sim"))     # before it joins the mean it is measured against
            self.voiceprint.add(u.id, emb, u.level)
            self.rec.write("voice_enroll", utt=u.id, n=len(self.voiceprint.entries))

    NAME_ASKS = 6                        # their first lines of a call are read for what to call them, while it is unknown
    NAME_PROMPT = ("Below is what a person said to a voice assistant that had just asked what to call them. The text is "
                   "recognized speech and may hold errors. If they said what they want to be called, reply with that name "
                   "alone, as they said it. If they did not, reply with the single word NONE.")

    async def _learn_name(self) -> None:
        """The other half of the introduction: what they asked to be called, read from their own lines by the
        responder's model and kept beside the voiceprint (owner.json), so every later call knows who it is beside."""
        said = "\n".join(t.text for t in self.ledger.turns[-12:] if t.role == "user" and t.text)
        if not said:
            return
        name = ""
        try:
            async for piece in self.llm.lines([{"role": "system", "content": self.NAME_PROMPT},
                                               {"role": "user", "content": said}], max_tokens=20):
                name += piece
        except Exception as exc:  # noqa: BLE001 - not knowing a name is no reason to disturb the call
            self.rec.write("owner", error=f"{type(exc).__name__}: {str(exc)[:120]}")
            return
        name = name.strip().strip("\"'。.，, ")
        if not name or name.upper() == "NONE" or len(name) > 40 or "\n" in name or self.owner_name:
            return
        self.owner_name = name
        self.system = self._system(self.p)
        try:
            self.owner_file.write_text(json.dumps({"name": name}, ensure_ascii=False), encoding="utf-8")
            self.owner_file.chmod(0o600)
        except OSError as exc:
            self.rec.write("owner", error=f"{type(exc).__name__}: {str(exc)[:120]}")
        self.rec.write("owner", what="name kept")
        self.ledger.event(f"(they asked to be called {name}: you will know it from now on)")

    MEET_SECONDS = 8.0                   # this much of their voice, over the words it answered, makes the kept print

    async def _meet(self, u: Utterance) -> None:
        """The first call on their machine: the words it answers are gathered until there is enough voice to know them
        by, then kept (embeddings in the home folder, never the audio) and they are told."""
        self.meeting_audio.extend(u.audio)
        del self.meeting_audio[:-(self.cfg.sample_rate * 2 * 40)]
        parts, level, seconds = voiced_parts(bytes(self.meeting_audio), self.cfg.sample_rate, self.cfg.frame_ms,
                                             self.ENROLL_SECONDS_PER_PART)
        if seconds < self.MEET_SECONDS:
            return
        embs = [e for e in [await asyncio.to_thread(self.embedder.embed, p) for p in parts] if e is not None]
        if len(embs) < MIN_ENROLL:
            return
        self.voiceprint.clear()
        self.voiceprint.owner = True
        for k, emb in enumerate(embs):
            self.voiceprint.add(-1 - k, emb, level)
        self.meeting = False
        self.meeting_audio.clear()
        try:
            self.voiceprint.save(self.owner_print)
        except OSError as exc:
            self.rec.write("voice_enroll", source="met", error=f"{type(exc).__name__}: {str(exc)[:120]}")
            return
        self.rec.write("voice_enroll", source="met", n=len(embs), voiced_s=round(seconds, 1))
        self.ledger.event("(you know their voice now, and will from now on: other people talking nearby are not taken "
                          "for them. Let them know in a few words when you next speak)")
        await self.send(type="voiceprint", state="kept")

    def _keep_print(self) -> None:
        """What a call learned of the owner's voice, and of the voices beside them, goes into the kept print."""
        vp = self.voiceprint
        if self.owner_print is None or not vp.owner or not vp.changed:
            return
        try:
            vp.save(self.owner_print)
            self.rec.write("voice_enroll", source="kept", learned=len(vp.learned), others=len(vp.others))
        except (OSError, IndexError) as exc:
            self.rec.write("voice_enroll", source="kept", error=f"{type(exc).__name__}: {str(exc)[:120]}")

    async def _not_for_me(self, why: str):
        """The words were someone else's: not answered, not added to the history; the line goes on."""
        text = self.utt.text if self.utt else ""
        self.rec.write("not_for_me", why=why, text=text, level=self.utt.level if self.utt else None)
        await self.send(type="decision", what="not_for_me", why=why, text=text)
        who = (self.utt.who or {}) if self.utt else {}
        if who.get("emb") is not None and who.get("label") != "caller" and self.utt.speech_ms >= self.cfg.voice_enroll_ms:
            self.voiceprint.not_theirs(who["emb"])        # whoever it was is known the next time they speak
            self._keep_print()
        if why in ("far", "voice"):
            self._hold_other_speaker()
        self.utt, self.judged = None, None
        if self.from_beside and self.cfg.sleep_when_idle and not self.other_speaker_active:
            self.woke, self.woke_at = "", 0.0     # it was beside them and the words were not for it: quiet again,
            await self.sleep("elsewhere")         # nothing said

    # ------------------------------------------------------------------ judgements
    def now(self, quiet_s: float | None = None) -> Now:
        """The call at this instant, read off its record: the one account every question asked now is put to
        (judge/state.py). `quiet_s`: the quiet as the caller measured it, when it asks about a quiet of its own."""
        t = time.monotonic()
        u, last = self.utt, self.ledger.last_agent()
        gaps = sorted(self.ledger.reply_gaps())
        return Now(name=self.p.short, at=self.ledger.clock(t), agent_sounding=self.speaking or self.generating,
                   agent_line=last.text if last else "", user_open=u is not None,
                   segments=tuple((self.ledger.clock(at), words) for at, words in u.segments) if u else (),
                   heard=u.heard if u else "", asides=tuple(u.asides) if u else (), speech_ms=u.speech_ms if u else 0,
                   silence_ms=self.silence_ms if u else 0, quiet_s=t - self.idle_since if quiet_s is None else quiet_s,
                   spoke_into_quiet=self.spoke_into_quiet, usual_reply_s=gaps[len(gaps) // 2] if len(gaps) >= 2 else None)

    ASK_PER_CALL = 16        # a judge takes this many questions in one request (Bailian: "questions: 17 exceeds 16")

    async def _ask(self, purpose: str, questions: dict, state: str | dict, now: Now | None = None) -> dict:
        """Jev's answers, or {} when the judge fails or is slow: every decision then takes its fallback (floor -> carry on,
        turn -> the pace's max wait, quiet -> nothing), so a judge error never freezes the call. The answer goes into
        the call's record with its probabilities (and into the log with the state it was given), so what was done with
        it can be worked out again later under other thresholds.

        A decision that asks more questions than the judge takes in one request has them asked in parts and put back
        together: adding a question must never cost a decision all of its answers."""
        if len(questions) > self.ASK_PER_CALL:
            out: dict = {}
            items = list(questions.items())
            for i in range(0, len(items), self.ASK_PER_CALL):
                out.update(await self._ask(purpose, dict(items[i:i + self.ASK_PER_CALL]), state, now))
            return out
        t = time.monotonic()
        try:
            answers = await asyncio.wait_for(self.judge.ask(questions, state), self.cfg.judge_timeout_s)
        except Exception as exc:  # noqa: BLE001
            self.rec.write("judge_error", purpose=purpose, error=f"{type(exc).__name__}: {str(exc)[:200]}")
            await self.send(type="error", what="judge", purpose=purpose, text=f"{type(exc).__name__}: {str(exc)[:120]}")
            return {}
        ms, given = int((time.monotonic() - t) * 1000), {k: P(answers, k) for k in questions}
        self.ledger.note("judge", purpose=purpose, asked=self.ledger.clock(t), ms=ms, answers=given)
        self.rec.write("judge", purpose=purpose, ms=ms, state=state, questions=questions, answers=given,
                       now=asdict(now) if now else None)
        return answers

    async def ask(self, name: str, **ctx):
        """Put one decision to Jev now and apply its answer (decisions/base.py: Decision.ask)."""
        await self.decisions[name].ask(self, **ctx)

    async def ask_turn(self, utt_id: int):
        await self.ask("turn", utt_id=utt_id)

    async def ask_floor(self, gen: int):
        await self.ask("floor", gen=gen)

    async def ask_cut_in(self, gen: int):
        await self.ask("cut_in", gen=gen)

    async def ask_quiet(self, quiet_s: float):
        await self.ask("quiet", quiet_s=quiet_s)

    # ------------------------------------------------------------------ the clock
    async def _tick_loop(self):
        while not self.closed:
            await asyncio.sleep(0.1)
            try:
                await self.tick()
            except asyncio.CancelledError:
                if self.closed:
                    raise
                self.rec.write("respond", what="pending reply cancelled before playback")
            except Exception as exc:  # noqa: BLE001 - one bad tick must not end the call
                self.rec.write("tick_error", error=f"{type(exc).__name__}: {exc}")

    ASR_KEEPALIVE_S = 2.0                   # send a quiet frame before Doubao closes a stream after an audio gap
    ASR_SEND_TIMEOUT_S = 2.0                 # a stuck send must not hold the independent audio feeder
    ASR_CONNECT_TIMEOUT_S = 15.0             # provider setup must not leave a call pending forever
    ASR_CLOSE_TIMEOUT_S = 3.0                # a stalled provider must not hold call teardown
    ASR_READER_STOP_TIMEOUT_S = 1.0           # replacing a stream must release its old result consumer
    ASR_RESTART_LOCK_TIMEOUT_S = 2.5          # wait at most one bounded send before replacing the stream
    ASR_DEAD_S = 12.0                        # no result for 12 s while the user was recently heard: no progress at all
    ASR_NO_FINAL_S = 60.0                    # no final for 60 s on this stream while meaningful voice kept arriving
    ASR_VOICE_MS = 2000.0                    # 2 s of voiced audio, not one VAD blip, is evidence of a stuck stream
    ASR_COOLDOWN_S = 20.0                    # ordinary restarts are 20 s apart; a broken stream gets a 2 s retry
    ASR_WAKE_GRACE_S = 5.0                   # after voice wakes a sleeping call, let ASR finish before sleeping again

    def _asr_watch(self, now: float) -> None:
        """The streaming recognizer can stop returning results with the socket open and no error; the call then hears
        nothing at all. It restarts after 12 s without any result or 60 s without a final on this stream, only after
        2 s of voiced audio and recent voice; ordinary restarts are separated by 20 s, while an explicit stream failure
        gets a 2 s retry."""
        starved = now - self.asr_at >= self.ASR_DEAD_S
        no_final = now - max(getattr(self, "asr_final_at", 0.0), getattr(self, "asr_stream_at", 0.0)) >= self.ASR_NO_FINAL_S
        # Silence is not a stall: while nobody talks the recognizer rightly says nothing. Only a stream that stays
        # silent through two seconds of real voice is dead — one cough used to be enough, and that rebuilt the
        # recognizer seven times in one call, throwing away whatever was being said each time.
        speaking_well = getattr(self, "voice_since_result", 0.0) >= self.ASR_VOICE_MS
        speaking_without_final = getattr(self, "voice_since_final", 0.0) >= self.ASR_VOICE_MS
        # A frame the recognizer refused means its session is closed (the vendor ends it after 8 s without audio):
        # waiting the full dead time for that is a deaf call, so a refusal asks for the rebuild at once.
        refused = getattr(self, "asr_needs_restart", False)
        fast_retry = getattr(self, "asr_retry_fast", refused)
        can_restart = self.recognizer_factory is not None or callable(getattr(self.asr, "restart", None))
        if (self.closed or self.asr_restarting or not can_restart
                or not ((starved and speaking_well) or (no_final and speaking_without_final) or refused)
                or (not refused and now - self.voice_at > 10.0)
                or now < self.asr_retry_after
                or now - self.asr_restart_at < (2.0 if fast_retry else self.ASR_COOLDOWN_S)):
            return
        self.asr_needs_restart = False
        self.asr_restarting = True
        self._asr_generation += 1
        self.asr_restart_at = now
        self.beat["asr_restarts"] = self.beat.get("asr_restarts", 0) + 1
        why = getattr(self, "asr_restart_reason", None)
        if not why:
            why = ("the recognizer refused the audio" if refused
                   else f"no finished sentence for {self.ASR_NO_FINAL_S:.0f} s" if no_final
                   else f"no result for {self.ASR_DEAD_S:.0f} s")
        self.rec.write("asr", what=f"{why} while a voice was heard: opening a fresh stream")

        async def rebuild():
            self.asr_restarting = True
            acquired = False
            try:
                await asyncio.wait_for(self._asr_send_lock.acquire(), self.ASR_RESTART_LOCK_TIMEOUT_S)
                acquired = True
                queued = 0
                if self._asr_in is not None and self.recognizer_factory is None:   # a rebuilt stream hears what was
                    while not self._asr_in.empty():                                # said meanwhile (the queue's 8 s)
                        try:
                            self._asr_in.get_nowait()
                            queued += 1
                        except asyncio.QueueEmpty:
                            break
                if queued:
                    self.rec.write("asr", what="discarded stale microphone frames before stream recovery", count=queued)

                if self.recognizer_factory is not None:
                    await self._replace_recognizer()
                else:
                    await asyncio.wait_for(self.asr.restart(), self.ASR_CONNECT_TIMEOUT_S)
                    error = getattr(self.asr, "error", None)
                    if error is not None:
                        raise RuntimeError(f"recognizer restart reported an error: {error}")
                    reader = self._asr_segments_task
                    if reader is not None and reader.done():   # the old stream ended its results: the fresh one needs a reader
                        self._asr_segments_task = self._spawn(self._segments_loop(self.asr))
                self.asr_stream_at = self.asr_at = time.monotonic()
                self.voice_since_result = self.voice_since_final = 0.0
                self.asr_needs_restart = False
                self.asr_restart_reason = None
                self.asr_send_failed = False
                self.asr_retry_fast = False
                self.asr_retry_after = 0.0
                self.rec.write("asr", what="fresh stream open; waiting for its first result")
            except Exception as exc:  # noqa: BLE001 - the call goes on; the cooldown keeps it from spinning
                self.rec.write("asr", what=f"the fresh stream failed: {type(exc).__name__}: {exc}")
                self.asr_needs_restart = True
                self.asr_restart_reason = "stream recovery failed"
                self.asr_retry_fast = False
                self.asr_retry_after = time.monotonic() + self.ASR_COOLDOWN_S
            finally:
                if acquired:
                    self._asr_send_lock.release()
                self.asr_restarting = False

        self._spawn(rebuild())

    async def _replace_recognizer(self) -> None:
        # The new one is connected before the old one is let go: a reconnect that failed left the call on a closed
        # recognizer with nobody reading it, deaf until the next try.
        replacement = self.recognizer_factory()
        try:
            await asyncio.wait_for(replacement.connect(), self.ASR_CONNECT_TIMEOUT_S)
        except Exception:
            try:
                await asyncio.wait_for(replacement.close(), self.ASR_CLOSE_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - preserve the setup error while recording failed cleanup
                self.rec.write("asr", what=f"failed replacement cleanup: {type(exc).__name__}: {str(exc)[:120]}")
            raise
        old = self.asr
        reader = self._asr_segments_task
        if reader is not None and not reader.done():
            reader.cancel()
            done, _ = await asyncio.wait({reader}, timeout=self.ASR_READER_STOP_TIMEOUT_S)
            if not done:
                self.rec.write("asr", what="old result reader did not stop within its deadline")
        try:
            await asyncio.wait_for(old.close(), self.ASR_CLOSE_TIMEOUT_S)
        except asyncio.TimeoutError:
            self.rec.write("asr", what=f"old stream close timed out after {self.ASR_CLOSE_TIMEOUT_S:.0f} s")
        except Exception as exc:  # noqa: BLE001 - still try a clean instance from the configured provider
            self.rec.write("asr", what=f"old stream close failed: {type(exc).__name__}: {str(exc)[:120]}")
        self.asr = replacement
        self._asr_segments_task = self._spawn(self._segments_loop(replacement))

    async def tick(self):
        now = time.monotonic()
        self._asr_watch(now)
        if (self.woke == "voice" and self.utt is None and not any(t.news for t in self.tasks)
                and now - self.woke_at >= self.ASR_WAKE_GRACE_S):
            spoken = self.voice_since_final >= self.ASR_VOICE_MS
            self.woke, self.woke_at = "", 0.0
            if spoken:                            # a sentence's worth of voice and no words: they did speak to it
                self.rec.write("asr", what="voice wake produced no words; asking the user to repeat")
                await self.respond("no_words")
            else:                                 # a cough, a door, a word across the room: nothing was said to it
                self.rec.write("asr", what="voice wake produced no words; quiet again")
                await self.sleep("no words")
            return
        if self.speaking and now > getattr(self, "speaking_until", 0.0):
            # The client never reported the line finished. Its own length said it must be over by now, so it is: this is
            # what kept the call believing it was talking for minutes (no answers, no initiative, until a restart).
            self.speaking = False
            self.rec.write("playback", what="no report from the client: the line is taken as finished")
        if now - self.beat["at"] >= 10.0:          # what the microphone gave the call, for whoever reads the log later
            self.rec.write("audio", frames=self.beat["frames"], voiced=self.beat["voiced"],
                           asr_words=self.beat.get("words", 0),   # segments closed in this window, not the open one
                           asr_frames_sent=self.beat.get("asr_frames_sent", 0),
                           asr_restarts=self.beat.get("asr_restarts", 0),
                           user_silent_s=round(now - self.user_last, 1),
                           speaking=self.speaking, generating=self.generating)   # so a stuck call is visible in the log
            self.beat = {"frames": 0, "voiced": 0, "words": 0, "asr_frames_sent": 0, "asr_restarts": 0, "at": now}
        if await self._tasks_tick(now):           # a task's news is being told, or the session is asleep
            return
        await self._watch_camera(now)
        for d in list(self.decisions.values()):
            if await d.on_tick(self, now):        # it answered or dropped the words: the rest look again next tick
                break

    def _reset_quiet(self):
        j = self.cfg.quiet_jitter
        self.quiet_marks = [m * random.uniform(1 - j, 1 + j) for m in self.cfg.quiet_marks_s]

    def user_idle_s(self, now: float | None = None) -> float:
        """Seconds since they last said anything: the clock that turns a companion into a silent one."""
        return (now if now is not None else time.monotonic()) - self.user_last

    def quiet_mode(self) -> bool:
        """They asked for quiet a moment ago: nothing is said into a silence until they speak to us again."""
        return time.monotonic() < self.quiet_until

    def enter_quiet(self) -> None:
        """The silence is theirs from now on: said in so many words (`JEV_QUIET_WORDS`), or read from what they said by
        Jev (decisions/turn.py, JEV_QUIET_ASK_MIN). With JEV_QUIET_MINUTES=0 there is no clock on it at all."""
        self.quiet_until = float("inf") if self.quiet_minutes <= 0 else time.monotonic() + self.quiet_minutes * 60
        self.ledger.event("(they asked for quiet: nothing is said into the silence until they speak again)")

    # ------------------------------------------------------------------ background tasks (tasks.py)
    def open_tasks(self) -> list[T.Task]:
        """The tasks not finished yet: running, or waiting on the user."""
        return [t for t in self.tasks if t.open]

    def tasks_line(self, news: bool = True, task_ids: set[int] | None = None) -> str:
        """The tasks still going and the results not yet said aloud."""
        tasks = self.tasks if task_ids is None else [task for task in self.tasks if task.id in task_ids]
        return T.line(tasks, self.ledger.clock(), news=news)

    async def _task_event(self, task: T.Task, entry: bool = True) -> None:
        """Something happened to a task: on the record where it happened, in the log, and told to the client."""
        if entry:
            outcome = task.status in (T.DONE, T.EMPTY, T.FAILED)
            self.ledger.event(T.entry(task, self.cfg.task_result_chars), task_id=task.id, task_outcome=outcome)
        self.rec.write("task", **task.public(), result=task.result)
        await self.send(type="task", **task.public())

    async def start_task(self, kind: str, about: str, **given) -> T.Task | None:
        """Set a task going with the executor of that kind; the call carries on. None when there is no such kind (the
        record says so, and the responder reads it). `given` is for the executor (Task.given)."""
        executor = self.executors.get(kind)
        if executor is None or not about:
            kinds = ", ".join(self.executors) or "none"
            self.ledger.event(f"(no task was started: {kind or '?'} is not a kind of task on this call; the kinds: {kinds})"
                              if executor is None else "(no task was started: the /task line did not say what to do)")
            return None
        task = T.Task(len(self.tasks) + 1, kind, about, started=self.ledger.clock(), given=given)
        self.tasks.append(task)
        tell = T.Tell(self, task)
        self._work[task.id] = (self._spawn(self._run_task(task, executor, tell)), tell)
        await self._task_event(task)
        return task

    async def _run_task(self, task: T.Task, executor: T.Executor, tell: T.Tell) -> None:
        try:
            result = (await executor.run(task, tell) or "").strip()
            status = T.DONE if result else T.EMPTY
        except asyncio.CancelledError:
            raise                                 # stopped (stop_task), or the call ended
        except Exception as exc:  # noqa: BLE001 - whatever it was, the call is told the task failed
            result, status = f"{type(exc).__name__}: {str(exc)[:200]}", T.FAILED
        finally:
            self._work.pop(task.id, None)
        task.status, task.result, task.ended, task.question, task.news = status, result, self.ledger.clock(), "", True
        task.news_at, task.report_checked_turn = time.monotonic(), -1
        task.report_attempted_turn = -1
        await self._task_event(task)
        await self.wake("task")

    async def _task_progress(self, task: T.Task, text: str, *, steps: list[dict] | None = None) -> None:
        progress = T.progress_text(text)
        snapshot = T.progress_steps(steps) if steps is not None else None
        if task.progress == progress and (snapshot is None or task.steps == snapshot):
            return
        task.progress = progress
        if steps is not None:
            task.steps = snapshot
        await self._task_event(task, entry=False)     # shown with the agent's next line; not an entry, nothing is said

    async def _task_activity(self, task: T.Task, text: str) -> None:
        progress = T.progress_text(text)
        steps = T.activity(task.steps, text)
        if task.progress == progress and task.steps == steps:
            return
        task.progress, task.steps = progress, steps
        await self._task_event(task, entry=False)

    async def _task_activity_done(self, task: T.Task, *, failed: bool = False) -> None:
        steps = T.activity_done(task.steps, failed=failed)
        if task.steps == steps:
            return
        task.steps = steps
        await self._task_event(task, entry=False)

    async def _task_update(self, task: T.Task, text: str) -> None:
        summary = T.spoken_update(text)
        if not task.open or not summary or summary == task.update:
            return
        task.update = summary
        await self._task_event(task, entry=False)

    async def _task_asks(self, task: T.Task, question: str) -> None:
        task.status, task.question, task.news = T.WAITING, " ".join((question or "").split()), True
        task.news_at, task.report_checked_turn = time.monotonic(), -1
        await self._task_event(task)
        await self.wake("task")

    def _task_resumed(self, task: T.Task) -> None:
        """What a task asked the user is over: they answered, or it was answered elsewhere (on their own screen)."""
        if task.status != T.WAITING:
            return
        task.status, task.question, task.news = T.RUNNING, "", False
        task.news_at, task.report_checked_turn = None, -1
        if not self.closed:
            self._spawn(self._task_event(task, entry=False))

    async def tell_task(self, task_id: int, text: str) -> bool:
        """Words for a task that is going: the user's answer to what it asked, or more for it to work with (an executor
        that can take that has `steer`). False when it could not be passed on; the record says why."""
        task = next((t for t in self.tasks if t.id == task_id and t.open), None)
        work = self._work.get(task_id)
        if task is None or work is None:
            self.ledger.event(f"(nothing was passed on: no background task {task_id} is going)")
            return False
        if task.status == T.WAITING and work[1].answer(text):
            self._task_resumed(task)
            return True
        steer = getattr(self.executors.get(task.kind), "steer", None)
        if steer is None:
            self.ledger.event(f"(nothing was passed on: background task {task_id} takes no more words while it runs)")
            return False
        await steer(task, text)
        return True

    async def stop_task(self, task_id: int) -> bool:
        task = next((t for t in self.tasks if t.id == task_id and t.open), None)
        work = self._work.pop(task_id, None)
        if task is None or work is None:
            self.ledger.event(f"(nothing was stopped: no background task {task_id} is going)")
            return False
        work[0].cancel()
        task.status, task.ended, task.question, task.news = T.STOPPED, self.ledger.clock(), "", False
        await self._task_event(task)
        return True

    async def _act(self, text: str) -> None:
        """A line the responder wrote to start, steer or stop a task (tasks.action)."""
        verb, head, tail = T.action(text)
        self.rec.write("act", text=text)
        if verb == "task":
            await self.start_task(head, tail)
        elif not head.isdigit():
            self.ledger.event(f"(nothing was done: /{verb} needs the task's number)")
        elif verb == "tell":
            await self.tell_task(int(head), tail)
        elif verb == "reported":
            task = next((t for t in self.tasks if t.id == int(head) and t.news and t.status != T.RUNNING), None)
            state = self.response_state
            if (task is not None and state is not None and state.get("gen") == self.gen
                    and task.id in state.get("reportable", set())):
                state.setdefault("reported", {})[task.id] = (task.status, task.result)
                self.rec.write("task", what="result report queued for playback", id=task.id, gen=self.gen)
            else:
                self.rec.write("task", what="result report ignored without pending news", id=int(head))
        else:
            await self.stop_task(int(head))

    async def _tasks_tick(self, now: float) -> bool:
        """Before the quiet decision, decide whether task news belongs in this quiet or should wait for the next turn."""
        if self.utt is not None or self.speaking or self.generating:
            return False                          # task reporting must never suspend turn or floor checks
        if "task_report" in self.busy:
            return True
        # the silence is the longer of: since the last exchange, and since their own last words (a line of its own
        # into the quiet does not reset the second one — that is what keeps a monologue from going on forever)
        quiet_s, rest_s = now - self.idle_since, max(now - self.rest_since, self.user_idle_s(now))
        waiting = (getattr(self, "user_pending", False)
                   and now - getattr(self, "user_pending_at", 0.0) < 15.0)   # an answer is owed, but not forever
        news = [t for t in self.tasks if t.news]
        if news and not self.quiet_mode() and not waiting:
            urgent = [t for t in news if t.status == T.WAITING and t.report_checked_turn != self.user_turns]
            if urgent:
                self.woke = ""
                for task in urgent:
                    task.report_checked_turn = self.user_turns
                self._spawn(self.respond("task_back", task_ids={task.id for task in urgent}))
                return True
            if self.woke == "task" or quiet_s >= self.cfg.task_report_after_s:
                due = next((t for t in news if not t.open and t.report_attempted_turn != self.user_turns
                            and t.report_checked_turn != self.user_turns), None)
                if due is not None:
                    self._spawn(self._task_report_check(due, self.gen))
                    return True
        if self.remark_due and self._remark_open(now):
            self.remark_due = False
            self._spawn(self._remark_check(self.gen))
            return True
        if self.asleep:
            return True
        if self.cfg.sleep_after_s is not None and rest_s >= self.cfg.sleep_after_s and (self.open_tasks() or self.cfg.sleep_when_idle):
            if self._settle_due(now):             # stepping back from a conversation: a few words first, once
                self.settled = True
                self._spawn(self.respond("settle", quiet_s=rest_s))
                return True
            if self.settled and quiet_s < self.cfg.settle_grace_s:
                return False                      # just said: they may still go on with it
            await self.sleep("task" if self.open_tasks() else "quiet")
            return True
        return False

    SEEN_MAX = 16

    def observe(self, text: str, *, pause: bool = False) -> None:
        """Something happened in the session the user works in (the harness tells it: harness.py). Kept until the agent
        next speaks of it; `pause`: that work has stopped for now, the moment a word about it could fall."""
        text = " ".join((text or "").split())
        if text and (not self.seen or self.seen[-1] != text):
            self.seen = (self.seen + [text])[-self.SEEN_MAX:]
        if pause and self.seen:
            self.remark_due = True

    def seen_lines(self) -> list[str]:
        return list(self.seen)

    def _remark_open(self, now: float) -> bool:
        """May it say something of its own accord about their session now? The engine's part: nobody has the floor,
        they have not asked for quiet, the last such word is far enough back, and they have not let two pass."""
        from .decisions.quiet import lead_enabled
        return (self.cfg.sleep_when_idle and lead_enabled() and not self.quiet_mode() and self.remarks_unanswered < 2
                and now >= self.remark_at and "remark" not in self.busy)

    async def _remark_check(self, gen: int) -> None:
        self.busy.add("remark")
        try:
            was_beside = self.asleep
            answers = await self._ask("remark", session_remark.QUESTION, session_remark.state(self))
            if (self.closed or gen != self.gen or self.utt is not None or self.speaking or self.generating
                    or self.quiet_mode() or not self.seen):
                return
            score = round(P(session_remark.B.merge(answers), "remark").get("worth_saying", 0.0), 3)
            if not session_remark.worth_saying(answers):
                self.rec.write("remark", action="held", worth_saying=score)
                return
            self.rec.write("remark", action="say", worth_saying=score)
            seen, self.seen = self.seen, []
            self.ledger.event("(in the session they are working in, since you last spoke of it:\n"
                              + "\n".join(seen) + ")")
            await self.respond("remark")
            turn = self.replies.get(self.gen)
            if turn is not None and turn.text:
                self.remark_at = time.monotonic() + self.cfg.remark_gap_s * 2 ** self.remarks_unanswered
                self.remarks_unanswered += 1
            elif was_beside:                      # it read what happened and had nothing to say: quiet as before
                await self.sleep("quiet")
        finally:
            self.busy.discard("remark")

    def typed(self) -> None:
        """They typed to the harness: here, and at the keyboard (Config.typing_hold_s)."""
        self.typed_at = time.monotonic()

    def typing(self, now: float | None = None) -> bool:
        return (now if now is not None else time.monotonic()) - self.typed_at < self.cfg.typing_hold_s

    def _settle_due(self, now: float) -> bool:
        """Beside them all day, leaving a conversation is marked with a few words, so the quiet that follows reads as
        "still here" and not as gone. Only a conversation: one question and its answer ends without it. Not while
        work is going on, they asked for quiet, or they are typing: then it simply goes quiet."""
        from .decisions.quiet import lead_enabled
        return (self.cfg.sleep_when_idle and not self.settled and self.stretch_turns >= 2 and not self.open_tasks()
                and not self.quiet_mode() and not self.typing(now) and lead_enabled())

    async def _task_report_check(self, task: T.Task, gen: int) -> None:
        """Give each result its own decision, and keep deferred results available on request."""
        if "task_report" in self.busy:
            return
        self.busy.add("task_report")
        try:
            answers = await self._ask("task_report", task_report.QUESTION, task_report.state(self, [task]))
            if (self.closed or gen != self.gen or self.utt is not None or self.speaking or self.generating
                    or self.asleep or self.quiet_mode() or not task.news):
                return
            checked = time.monotonic()
            task.report_checked_turn = self.user_turns
            score = round(task_report.probabilities(answers).get("still_waiting", 0.0), 3)
            if not task_report.should_report(answers):
                self.rec.write("task_report", action="held", id=task.id, still_waiting=score,
                               result_age_s=round(checked - (task.news_at or checked), 1))
                return
            self.woke = ""
            task.report_attempted_turn = self.user_turns
            self.rec.write("task_report", action="tell", task_ids=[task.id], still_waiting=score)
            await self.respond("task_back", task_ids={task.id})
        finally:
            self.busy.discard("task_report")

    # ------------------------------------------------------------------ sleep
    async def sleep(self, why: str = "task") -> bool:
        """Nothing to do but wait: no question goes to Jev and no audio to the recognizer until the user's voice
        (Config.wake_voice_ms of it), a task's news, or the client wakes the session. Not while anyone has the floor."""
        if self.asleep or self.closed or self.utt is not None or self.speaking or self.generating:
            return False
        self.asleep, self.wake_ms, self.woke, self.wake_wait_ms = True, 0, "", 0
        self.woke_at = 0.0
        self.from_beside, self.stretch_turns, self.settled = False, 0, False
        self.preroll.clear()
        await self.send(type="sleep", why=why)
        return True

    async def wake(self, why: str) -> bool:
        if not self.asleep:
            return False
        self.asleep, self.woke = False, why
        self.woke_at = time.monotonic() if why == "voice" else 0.0
        if why == "voice":
            self.from_beside = True
            # A stale stream watchdog must not rebuild the recognizer while wake audio is being replayed.
            self.asr_stream_at = self.asr_at = self.woke_at
            self.voice_since_result = self.voice_since_final = 0.0
        if why != "task":                         # the quiet starts over from here; a task's news is told at once
            self.idle_since = self.rest_since = time.monotonic()
        self._reset_quiet()
        await self.send(type="wake", why=why)
        return True

    WAKE_VOICE_CHECK_MS = 1000           # asleep with a kept print: this much is heard before waking, to tell whose voice

    async def _doze(self, pcm: bytes) -> None:
        """A frame while asleep: kept for a moment, and listened to only for a voice. Enough of it in a row wakes the
        session, which then hears the kept audio as if it had been awake, so the first words are not lost."""
        self.preroll += pcm
        keep_ms = max(self.cfg.sleep_preroll_ms, 2 * self.WAKE_VOICE_CHECK_MS + 400 if self.wake_wait_ms else 0)
        del self.preroll[:-(self.cfg.sample_rate * 2 * keep_ms // 1000)]      # while whose voice it is is being told, enough
        voiced, heard = self._voice(pcm)                                      # of it is kept for the second look
        if self.wake_wait_ms:                     # enough voice already: hearing a little more of it, to know whose
            before = self.wake_wait_ms
            self.wake_wait_ms += len(pcm) * 1000 // (self.cfg.sample_rate * 2)
            check = self.WAKE_VOICE_CHECK_MS
            if not (before < check <= self.wake_wait_ms or before < 2 * check <= self.wake_wait_ms):
                return                            # looked at once at one second of it, and once more at two
        else:
            self.wake_ms = self.wake_ms + heard if voiced else 0
            if self.wake_ms < self.cfg.wake_voice_ms:
                return
            if self._voice_filter_available() and self.voiceprint.owner:
                self.wake_wait_ms = self.wake_ms
                return
        held, frame = bytes(self.preroll), self.cfg.sample_rate * 2 * self.cfg.frame_ms // 1000
        if self.wake_wait_ms:
            again = self.wake_wait_ms >= 2 * self.WAKE_VOICE_CHECK_MS      # the second look, on twice as much of it
            clip = held[-(self.cfg.sample_rate * 2 * self.WAKE_VOICE_CHECK_MS * (2 if again else 1) // 1000):]
            try:
                emb = await asyncio.to_thread(self.embedder.embed, clip)
            except Exception:  # noqa: BLE001 - a model that fails is no reason to stay deaf
                emb = None
            who = self.voiceprint.judge(emb, None, self.cfg.voice_verdict_ms)
            self.rec.write("voice", what="wake check", label=who["label"], sim=who["sim"], again=again)
            if emb is not None and who["label"] == "unknown" and not again:
                return                            # could be them, could be someone who sounds a little like them (a
                                                  # colleague woke it twenty times in half an hour, and was answered
                                                  # once): another second is heard before deciding
            self.wake_wait_ms = 0
            if who["label"] == "other":           # not their voice (the second look had twice as much of it to tell): it
                self.wake_ms = 0                  # stays as it was. Still unsure, it wakes: a thin print leaves its own
                return                            # owner unsure, and who the words are for is asked of Jev once awake
        self.preroll.clear()
        await self.wake("voice")
        for i in range(0, len(held), frame):
            await self.on_audio(held[i:i + frame])

    # ------------------------------------------------------------------ speaking
    def data_line(self, kind: str, quiet_s: float = 0.0, listen: str = "", who: str = "", news: bool = False,
                  task_ids: set[int] | None = None) -> str:
        """The bracketed line the responder reads before it speaks (speaking.py has the wording for each kind)."""
        pace = self.pace + (f" (just changed from {self.transition[0]})" if self.transition else "")
        if kind != "listen":
            self.transition = None
        last = self.ledger.last_agent()
        event = speaking.event_text(kind, last=last.text if last else "", quiet_s=quiet_s, listen=listen, who=who)
        clock = ""
        if self.cfg.user_clock and kind != "listen" and (
                kind == "pickup" or time.monotonic() - getattr(self, "clock_told", 0.0) >= 1800):
            clock, self.clock_told = speaking.user_clock(self.cfg.user_clock), time.monotonic()
        return speaking.data_line(pace, event, self.speak_language, self.tasks_line(news=news, task_ids=task_ids), clock)

    @property
    def rec(self) -> Recorder:
        return self._rec

    @rec.setter
    def rec(self, recorder: Recorder):
        """The call log, every line of it stamped with the call's clock."""
        self._rec = recorder
        recorder.clock = self.ledger.clock

    @property
    def utt(self) -> Utterance | None:
        """The user's turn in progress. It lives in the ledger, with the rest of the call (Ledger.open)."""
        return self.ledger.open

    @utt.setter
    def utt(self, value: Utterance | None):
        self.ledger.open = value

    def others(self) -> dict[str, Profile]:
        """Who else can be put on the line right now: the cast without the one on it."""
        return {pid: p for pid, p in self.cast.items() if p is not self.p}

    async def hand_over(self, pid: str):
        """The user asked for someone else in the cast. The one on the line says so in a few words; then the other is
        on it: their prompt for the responder, their manner for Jev, their policies, and (the transport's part, told by
        the `persona` event) their voice. The record stays one record and says who said what (ledger.py)."""
        new, old, gen = self.cast[pid], self.p, self.gen + 1
        await self.respond("hand_over", who=new.short)
        if self.gen != gen or self.closed:        # the user spoke over the goodbye: they are still talking to this one
            return
        self.p, self.system = new, self._system(new)
        self.policies = {**self.cfg.policies, **new.policies}
        self.pace, self.pace_probs, self.transition = self.cfg.start_pace, {}, None
        self.rec.write("persona", id=pid, name=new.name)
        await self.send(type="persona", id=pid, name=new.name, gen=self.gen + 1,
                        accent=(new.extra.get("display") or {}).get("accent"))
        await self.respond("take_over", who=old.short)

    # ------------------------------------------------------------------ call vision & idle character actions
    @staticmethod
    def _now() -> float:
        return time.monotonic()

    @staticmethod
    def _norm_words(text: str) -> str:
        return re.sub(r"[\W_]+", "", (text or "").lower())

    CLIENT_CAMERA_STALL_S = 3.0
    CAMERA_PULL_TIMEOUT_S = 1.5

    def _client_camera_live(self, now: float | None = None) -> bool:
        if not self._client_camera_buffered or self._client_camera_epoch == 0:
            return False
        ts = self._now() if now is None else now
        if ts - self._client_camera_last_at > self.CLIENT_CAMERA_STALL_S:
            self._client_camera_epoch = 0
            self._clear_vision_pulls()
            return False
        return True

    def _active_camera_epoch(self, now: float | None = None) -> int:
        if self.vision is None:
            return 0
        srv = self.camera_buffer.current()
        if srv:
            return srv
        return self._client_camera_epoch if self._client_camera_live(now) else 0

    def _latest_camera_revision(self) -> tuple[int, int]:
        """Return (active_epoch, latest_revision) across server-buffered or client-buffered camera."""
        epoch, frame = self.camera_buffer.latest()
        if epoch and frame is not None:
            return epoch, frame.revision
        if self._client_camera_live():
            return self._client_camera_epoch, self._client_camera_revision
        return 0, -1

    def _clear_vision_pulls(self) -> None:
        pulls = list(self._vision_pulls.values())
        self._vision_pulls.clear()
        for fut in pulls:
            if not fut.done():
                fut.set_result((0, []))

    def _decode_client_frames(self, raw_frames: object, revision: int) -> list[CameraFrame]:
        if not isinstance(raw_frames, list) or not raw_frames or len(raw_frames) > 9:
            return []
        out: list[CameraFrame] = []
        for item in raw_frames:
            if not isinstance(item, dict):
                return []
            raw = item.get("jpeg")
            age = item.get("age_ms", 0)
            rot = item.get("rotation", 0)
            if not isinstance(raw, str) or not raw or len(raw) > 128000:
                return []
            if type(age) is not int or age < 0 or age >= 8500 or rot not in (0, 90, 180, 270):
                return []
            try:
                jpeg = base64.b64decode(raw, validate=True)
            except ValueError:
                return []
            out.append(CameraFrame(jpeg=jpeg, age_ms=age, rotation=rot, revision=revision))
        return out

    def _on_camera_frames(self, msg: dict) -> None:
        if self.closed or self.vision is None:
            return
        rev = msg.get("revision")
        if type(rev) is int and rev >= 0:
            self._client_camera_revision = rev
        self._client_camera_last_at = self._now()
        epoch = self._active_camera_epoch()
        frames = self._decode_client_frames(msg.get("frames"), self._client_camera_revision)
        pull_id = msg.get("pull_id")
        if isinstance(pull_id, str) and pull_id in self._vision_pulls:
            fut = self._vision_pulls.pop(pull_id)
            if not fut.done():
                fut.set_result((epoch, frames))
            return
        if (
            msg.get("mode") == "glimpse"
            and epoch
            and frames
            and not self._vision_busy
            and not self.safe_hold
            and not self.hanging_up
            and not self.asleep
            and not (self.generating and self._vision_plan == "focusing")
        ):
            if self._vision_epoch != epoch:
                self._vision_epoch = epoch
            self._observe_scene(epoch, frames, detail="")

    async def _pull_camera_frames(self, mode: str, max_frames: int) -> tuple[int, list[CameraFrame]]:
        """Acquire frames synchronously from server FrameBuffer or on-demand from a client-buffered browser."""
        if self.camera_buffer.current():
            if mode == "presence":
                epoch, frame = self.camera_buffer.latest()
                return (epoch, [frame]) if (epoch and frame is not None) else (0, [])
            epoch, frames = self.camera_buffer.take(active=False)
            if epoch and frames and len(frames) > max_frames:
                frames = frames[-max_frames:]
            return epoch, frames
        epoch = self._active_camera_epoch()
        if not epoch or not self._client_camera_buffered:
            return 0, []
        pull_id = uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._vision_pulls[pull_id] = fut
        try:
            await self.send(type="camera_pull", id=pull_id, mode=mode, max_frames=max_frames)
            pulled_epoch, frames = await asyncio.wait_for(fut, min(self.CAMERA_PULL_TIMEOUT_S, self.cfg.vision_timeout_s))
            if pulled_epoch != epoch:
                return 0, []
            return pulled_epoch, frames[:max_frames]
        except Exception:  # noqa: BLE001 - pull timeout falls back cleanly without blocking voice
            return 0, []
        finally:
            self._vision_pulls.pop(pull_id, None)

    @property
    def camera_available(self) -> bool:
        return self.vision is not None

    @property
    def camera_live(self) -> bool:
        return self._active_camera_epoch() != 0

    def on_camera_frame(self, jpeg: bytes, *, rotation: int = 0) -> bool:
        """Ingest one camera JPEG frame into RAM for this call (ignored when vision is unavailable)."""
        if self.closed or self.vision is None:
            return False
        return self.camera_buffer.push(jpeg, rotation=rotation)

    def on_camera_off(self) -> None:
        """Immediately clear buffered camera frames, observation timeline, and any in-flight vision request."""
        self._cancel_vision()
        self._clear_vision_pulls()
        self._client_camera_buffered = False
        self._client_camera_epoch = 0
        self._client_camera_last_at = 0.0
        self.camera_buffer.reset()
        self.camera_timeline.clear()
        self._vision_epoch = 0
        self._vision_result = None
        self._vision_at = 0.0
        self._vision_plan = "none"
        self._vision_open_until = 0.0
        self._vision_welcome_asked = False
        self._vision_present_until = 0.0
        self._vision_offered = False
        self.rec.write("vision", what="camera_off")

    def _cancel_vision(self) -> None:
        task = self._vision_task
        self._vision_task = None
        self._vision_busy = False
        if task is not None and not task.done():
            task.cancel()

    def _fresh_vision(self, now: float | None = None) -> bool:
        ts = self._now() if now is None else now
        return (
            self._vision_result is not None
            and self._vision_epoch != 0
            and self._vision_epoch == self._active_camera_epoch(ts)
            and ts - self._vision_at < self.cfg.vision_fresh_s
        )

    def _visual_gap(self, quiet_s: float, now: float) -> bool:
        return (
            self._fresh_vision(now)
            and self._vision_result is not None
            and self._vision_result.use == "speak"
            and not self._vision_offered
            and self.utt is None
            and not self.hanging_up
            and not self.safe_hold
            and not self.quiet_mode()
            and not self.speaking
            and not self.generating
            and not self.asleep
            and now >= self.actions.sound_until
            and now >= self._vision_space_until
            and quiet_s >= 2.0
            and self.pace == "normal"
        )

    def can_amuse(self, quiet_s: float) -> bool:
        now = self._now()
        enabled = self.cfg.vision_idle_actions or bool(self.p.extra.get("vision_idle_actions"))
        return (
            enabled
            and quiet_s >= self.cfg.check_min_quiet_s
            and not self._idle_action_tried
            and self.camera_live
            and self.utt is None
            and not self.speaking
            and not self.generating
            and not self.safe_hold
            and not self.quiet_mode()
            and not self.hanging_up
            and not self.asleep
            and not self.actions.pending
            and now >= self.actions.sound_until
            and now >= self._vision_space_until
            and self.pace == "normal"
            and not self._fresh_vision(now)
        )

    def action_snapshot(self) -> dict | None:
        return self.actions.snapshot()

    async def start_character_action(self, kind: str, pcm: bytes | None = None) -> bool:
        """Play a whitelisted local-PCM micro-action (e.g. soft whistle) over the listen channel without TTS."""
        if (
            self.speaking
            or self.generating
            or self.utt is not None
            or self.safe_hold
            or self.hanging_up
            or self._now() < self.actions.sound_until
        ):
            return False
        action_id = uuid.uuid4().hex
        clip = self.actions.begin(kind, action_id, pcm=pcm, sample_rate=self.cfg.sample_rate)
        if clip is None:
            return False
        duration_ms = WHISTLE_MS if (kind == "whistle" and pcm is None) else max(1, len(clip) * 1000 // (self.cfg.sample_rate * 2))
        self.action_audio[action_id] = pcm_to_wav(clip, self.cfg.sample_rate)
        while len(self.action_audio) > 16:
            self.action_audio.pop(next(iter(self.action_audio)))
        self._action_stop_sent = ""
        self.rec.write("character_action", kind=kind, phase="queued", duration_ms=duration_ms)
        await self.send(
            type="listen",
            id=action_id,
            text="",
            kind=kind,
            audio=f"/tts/{action_id}",
            action=True,
            duration_ms=duration_ms,
        )
        return True

    def on_action_playback(self, msg: dict) -> None:
        """Process client playback receipts for standalone character micro-actions."""
        action_id = str(msg.get("id") or "")
        kind = str(msg.get("kind") or "")
        state = str(msg.get("state") or "")
        duration_ms = msg.get("duration_ms")
        elapsed_ms = msg.get("elapsed_ms")
        if type(duration_ms) is not int:
            return
        updated = self.actions.on_playback(
            action_id=action_id,
            kind=kind,
            state=state,
            duration_ms=duration_ms,
            elapsed_ms=elapsed_ms if type(elapsed_ms) is int else None,
            user_active=self.utt is not None,
        )
        if updated:
            self.rec.write("character_action", kind=kind, phase=state, duration_ms=duration_ms)

    async def _watch_camera(self, now: float) -> None:
        """Engine-loop camera watcher: epoch transitions, pruning, active glimpses, camera-opened welcome, visual gap."""
        if self.vision is None:
            return
        epoch = self._active_camera_epoch(now)
        if epoch != self._vision_epoch:
            self._cancel_vision()
            self.camera_timeline.clear()
            self._vision_epoch = epoch
            self._vision_result = None
            self._vision_at = 0.0
            self._vision_plan = "none"
            self._vision_present_until = 0.0
            self._vision_offered = False
            self._vision_welcome_asked = False
            self._vision_open_until = 0.0
            if epoch != 0 and not self.safe_hold and not self.quiet_mode() and now >= self._vision_next_welcome:
                self._vision_open_until = now + 12.0
                self._vision_next_welcome = now + 15.0
            self.rec.write("vision", what="camera_epoch", live=epoch != 0, epoch=epoch)
            await self.send(type="camera", available=True, live=epoch != 0)

        self.camera_timeline.prune(self.ledger.clock())
        if self._vision_result is not None and not self._fresh_vision(now):
            self.rec.write("vision", what="expired")
            self._vision_result = None
            self._vision_offered = False

        if epoch == 0 or self.safe_hold or self.hanging_up or self.asleep:
            return

        # 1) Camera just opened: offer a warm acknowledgment once the line is free.
        if (
            self._vision_open_until
            and now < self._vision_open_until
            and not self._vision_welcome_asked
            and self.utt is None
            and not self.speaking
            and not self.generating
            and "quiet" not in self.busy
            and now - self.idle_since >= 1.2
        ):
            self._vision_welcome_asked = True
            self._spawn(self._ask_camera_opened(epoch, now - self.idle_since))

        # 2) Proactive visual turn in a natural gap (consults visual-floor inside quiet decision).
        quiet_s = now - self.idle_since
        if self._visual_gap(quiet_s, now) and "quiet" not in self.busy:
            self._vision_offered = True
            self._spawn(self.ask("quiet", quiet_s=quiet_s, visual_turn=True))

        # 3) Active motion-triggered glimpse for server-buffered clients (client-buffered pushes camera_frames).
        if self._vision_busy or (self.generating and self._vision_plan == "focusing"):
            return
        if self.camera_buffer.current() == epoch:
            taken_epoch, frames = self.camera_buffer.take(active=True)
            if taken_epoch == epoch and frames:
                self._observe_scene(epoch, frames, detail="")

    async def _ask_camera_opened(self, epoch: int, quiet_s: float) -> None:
        visible = await self._check_presence()
        if self.closed or self._vision_epoch != epoch or self.utt is not None or self.speaking or self.generating:
            return
        await self.ask("quiet", quiet_s=quiet_s, camera_opened=True, visible=visible)

    def _observe_scene(self, epoch: int, frames: list, detail: str = "") -> None:
        if not frames or epoch == 0 or epoch != self._active_camera_epoch() or self.vision is None:
            return
        self._vision_seq += 1
        seq = self._vision_seq
        self._vision_busy = True
        revision = frames[-1].revision
        sample_at = self._now() - frames[-1].age_ms / 1000.0
        gen, utt_id = self.gen, (self.utt.id if self.utt is not None else 0)
        self._vision_task = self._spawn(self._run_observe_scene(epoch, seq, frames, detail, revision, sample_at, gen, utt_id))

    async def _run_observe_scene(
        self,
        epoch: int,
        seq: int,
        frames: list,
        detail: str,
        revision: int,
        sample_at: float,
        gen: int,
        utt_id: int,
    ) -> None:
        try:
            result = await asyncio.wait_for(
                self.vision.observe(VisionRequest(frames=frames, focus_context=detail)),
                self.cfg.vision_timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - vision failure never disrupts the voice call
            self.rec.write("vision", what="observe_error", error=f"{type(exc).__name__}: {str(exc)[:120]}")
            return
        finally:
            if self._vision_seq == seq:
                self._vision_busy = False
                self._vision_task = None

        if self.closed or self._vision_epoch != epoch or self._active_camera_epoch() != epoch:
            return
        ms = max(0, round((self._now() - sample_at) * 1000))
        self.rec.write("vision", what="observed", focused=bool(detail), status=result.status, frames=len(frames), ms=ms)
        if result.status != "observed" or not result.observation.strip():
            return

        action = self.action_snapshot()
        if not action and self.camera_timeline.is_duplicate_played(result.observation):
            decision = {"vision_use": "ignore"}
        else:
            state = vision_decision.state(self, result.observation, action=action)
            qs = vision_decision.questions(needs_detail=result.needs_detail and not detail, action_kind=action["kind"] if action else "")
            answers = await self._ask("vision", qs, state)
            if self.closed or self._vision_epoch != epoch or self._active_camera_epoch() != epoch:
                return
            decision = vision_decision.decide(
                answers,
                needs_detail=result.needs_detail and not detail,
                has_character_action=action is not None,
            )

        now = self._now()
        use = decision.get("vision_use", "hold")
        strategy = decision.get("vision_strategy", "")
        refocus = decision.get("vision_action") == "focus" and result.needs_detail and not detail
        stale = (
            gen != self.gen
            or utt_id != (self.utt.id if self.utt is not None else 0)
            or self.utt is not None
            or self.safe_hold
            or self.hanging_up
            or now - sample_at >= self.cfg.vision_fresh_s
        )
        if refocus and not stale and not self.speaking and now >= self._vision_next_focus:
            latest_epoch, more = await self._pull_camera_frames("detail", 3)
            if latest_epoch == epoch and more and more[-1].revision == revision:
                self._vision_next_focus = now + self.cfg.vision_refocus_cooldown_s
                self._observe_scene(epoch, more[-3:], detail=result.observation)
                return

        if stale and use != "ignore":
            use = "hold"
        if not stale and strategy == "space":
            self._vision_space_until = max(self._vision_space_until, now + 25.0)
            self._vision_result = None
        result.use = use
        result.strategy = strategy
        self.camera_timeline.remember(self.ledger.clock(sample_at), result.observation, use, revision=revision, now=self.ledger.clock())
        self.rec.write("vision", what="attention", use=use, strategy=strategy)
        await self.send(type="decision", what="vision", action=use, strategy=strategy or None)
        if use in ("blend", "speak"):
            self._vision_offered = False
            self._vision_result = result
            self._vision_at = sample_at

    async def _check_presence(self) -> bool:
        """Single-frame CPU presence check (never calls VLM or logs frame data)."""
        if self.vision is None:
            return False
        epoch, frames = await self._pull_camera_frames("presence", 1)
        if epoch == 0 or not frames:
            return False
        try:
            res = await asyncio.wait_for(
                self.vision.observe(VisionRequest(frames=[frames[-1]], presence_only=True)),
                min(2.5, self.cfg.vision_timeout_s),
            )
        except Exception:  # noqa: BLE001 - presence check is best-effort
            return False
        self.rec.write("vision", what="presence", status=res.status)
        if res.status == "present" and self._active_camera_epoch() == epoch:
            self._vision_present_until = self._now() + 12.0
            return True
        return False

    def plan_vision_turn(self, utt_id: int, text: str, answers: dict, *, has_candidate: bool) -> None:
        """Store Jev's turn-time visual plan (`focus`, `reuse`, `history`, or `none`) for commit."""
        self._vision_plan_text = self._norm_words(text)
        self._vision_plan_utt = utt_id
        self._vision_plan = "none"
        vision_probs = P(answers, "vision")
        choice = (answers.get("vision") or {}).get("choice") or (max(vision_probs, key=vision_probs.get) if vision_probs else "talk")
        action = evidence_action(camera=True, answers=answers, has_candidate=has_candidate, glimpse=False)
        if choice == "inspect":
            if vision_probs.get("inspect", 0.0) < 0.75 and not explicit_look(text):
                return
            if action == "reuse" and self.camera_timeline.events:
                self._vision_plan = "reuse"
                self._vision_reuse_at = self.camera_timeline.events[-1].at
            else:
                self._vision_plan = "focus"
        elif choice == "relate":
            self._vision_plan = "history"

    async def _prepare_vision(
        self,
        kind: str,
        user_text: str,
        gen: int,
        *,
        answers_user: bool,
        vision_override: VisionResult | None = None,
    ) -> tuple[dict | None, bool, bool]:
        """Resolve one-turn visual evidence (reuse, passive focus, history relate, proactive speak/blend, or presence)."""
        if self.vision is None or kind in ("safe_word", "hangup"):
            return None, False, False
        epoch = self._active_camera_epoch()
        if epoch == 0:
            return None, False, False
        now = self._now()

        if vision_override is not None and vision_override.use == "opened":
            return (
                {"camera": vision_override.status, "observation": "", "use": "opened"},
                True,
                vision_override.status == "present",
            )

        current_utt = self.utt.id if self.utt is not None else 0
        matched = (
            answers_user
            and current_utt > 0
            and self._vision_plan_utt == current_utt
            and self._vision_epoch == epoch
            and self._vision_plan_text == self._norm_words(user_text)
        )
        plan = self._vision_plan if matched else "none"

        if answers_user and plan == "reuse":
            latest_epoch, latest_rev = self._latest_camera_revision()
            reusable = (
                self.camera_timeline.reusable(
                    self.ledger.clock(),
                    epoch=latest_epoch,
                    active_epoch=epoch,
                    latest_revision=latest_rev,
                    reuse_at=self._vision_reuse_at,
                )
                if latest_rev >= 0
                else None
            )
            if reusable is not None:
                reusable.gen = gen
                self._vision_open_until = 0.0
                self._vision_result = None
                self.rec.write("vision", what="reused")
                return {"camera": "observed", "observation": reusable.observation, "use": "inspect"}, False, False
            plan = "focus"

        if answers_user and user_text and (plan == "focus" or explicit_look(user_text)):
            self._vision_plan = "focusing"
            self._vision_open_until = 0.0
            self._vision_result = None
            self._cancel_vision()
            taken_epoch, frames = await self._pull_camera_frames("focus", 9)
            if taken_epoch != epoch or not frames:
                return {"camera": "unclear", "observation": "", "use": "inspect"}, False, False
            try:
                res = await asyncio.wait_for(
                    self.vision.observe(VisionRequest(frames=frames, question=user_text)),
                    self.cfg.vision_timeout_s,
                )
            except Exception as exc:  # noqa: BLE001 - timeout/error falls back to unclear without breaking voice
                self.rec.write("vision", what="focus_error", error=f"{type(exc).__name__}: {str(exc)[:120]}")
                return {"camera": "unclear", "observation": "", "use": "inspect"}, False, False
            self.rec.write("vision", what="focus", status=res.status, frames=len(frames))
            if self._active_camera_epoch() == epoch and res.status == "observed" and res.observation.strip():
                sample_at = self.ledger.clock(now - frames[-1].age_ms / 1000.0)
                self.camera_timeline.remember(
                    sample_at,
                    res.observation.strip(),
                    "inspect",
                    gen=gen,
                    revision=frames[-1].revision,
                    now=self.ledger.clock(),
                )
                return {"camera": "observed", "observation": res.observation.strip()[:320], "use": "inspect"}, False, False
            return {"camera": "unclear", "observation": "", "use": "inspect"}, False, False

        related = answers_user and plan == "history"
        if answers_user and not related:
            # The user's new topic supersedes an unspent proactive observation.
            self._vision_result = None
            return None, False, False

        blend = related and self._fresh_vision(now) and self._vision_result is not None and self._vision_result.use == "blend"
        if related and not blend:
            earlier = self.camera_timeline.earlier_for_relate(self.ledger.clock())
            self._vision_result = None
            if earlier:
                return {"camera": "history", "observation": "", "use": "relate", "earlier": earlier}, False, False
            return None, False, False

        if blend or (
            self._fresh_vision(now)
            and self._vision_result is not None
            and self._vision_result.use == "speak"
            and kind in ("lead", "check")
        ):
            res = self._vision_result
            self._vision_result = None
            self._vision_offered = False
            self.camera_timeline.attach_gen(res.observation, gen)
            payload = {"camera": res.status, "observation": res.observation[:320], "use": res.use}
            if res.strategy in ("answer", "play", "callback", "share"):
                payload["strategy"] = res.strategy
            return payload, False, False

        if kind == "check" and self._vision_epoch == epoch and now < self._vision_present_until:
            return {"camera": "present", "observation": ""}, False, True

        return None, False, False

    def _with_ephemeral_context(
        self,
        messages: list[dict],
        *,
        kind: str,
        answers_user: bool,
        evidence: dict | None,
        action: dict | None,
    ) -> list[dict]:
        """Inject one-turn camera system framing, JSON visual evidence, and character_action without mutating Ledger."""
        out = [dict(m) for m in messages]
        if self.camera_live and out and out[0].get("role") == "system":
            out[0]["content"] = out[0]["content"] + "\n\n" + prompt_text("camera")
        if not out or out[-1].get("role") != "user":
            return out
        if action and action.get("reaction") != "other" and kind in ("spoke", "trailed", "called", "lead", "check", "aside"):
            prefix, sep, words = out[-1]["content"].partition("\n")
            completed_whistle = action.get("kind") == "whistle" and action.get("phase") == "completed"
            cue = prompt_text("after-whistle" if completed_whistle else "action-live")
            cue += "\n" + json.dumps({"character_action": action}, ensure_ascii=False)
            out[-1]["content"] = f"{prefix}\n{cue}" + (f"{sep}{words}" if words else "")
        if evidence:
            prefix, sep, words = out[-1]["content"].partition("\n")
            if evidence.get("earlier") and answers_user and prefix.endswith("]"):
                prefix = prefix[:-1] + " · " + prompt_text("relate") + "]"
            strategy = evidence.get("strategy") or ""
            if strategy and kind in ("lead", "check", "spoke", "trailed", "called") and evidence.get("observation") and prefix.endswith("]"):
                move = visual_move(strategy)
                if move:
                    prefix = prefix[:-1] + " · " + move + "]"
            record = json.dumps(evidence, ensure_ascii=False)
            out[-1]["content"] = f"{prefix}\n{record}" + (f"{sep}{words}" if words else "")
        return out

    UNPROMPTED = ("lead", "check", "hangup", "settle", "remark")   # lines the agent says into a quiet on its own

    async def respond(self, kind: str, quiet_s: float = 0.0, who: str = "", task_ids: set[int] | None = None,
                      *, vision_override: VisionResult | None = None):
        self.gen += 1
        gen = self.gen
        self.generating = True
        response_task = asyncio.current_task()
        response_state = {"gen": gen, "played": False, "playback_idle": False, "reported": {}}
        self.response_task, self.response_state = response_task, response_state
        self.last_kind = kind
        event = speaking.EVENTS.get(kind, speaking.UNKNOWN)
        user_text = self.utt.text if self.utt is not None and event.answers_user else ""
        if self.utt is not None and event.answers_user:      # the words this reply answers (_already_answering)
            response_state["answering"] = re.sub(r"[\W_]+", "", (self.utt.text or "").lower())
        status_words = self.utt.heard if self.utt is not None and event.answers_user and kind != "hushed" else ""
        status_tasks = T.status_targets(status_words, self.tasks)
        status_line = T.status_answer(status_words, status_tasks, self.speak_language)
        # The recorded state is put in front of the writer, who answers what was actually said: a sentence that only
        # looked like a status question ("我今天状态不太好") was answered with a canned status, and a finished result
        # was marked told after "已经完成。". Whether a result was told is read from the line itself (_told_check).
        status_news: dict = {}
        self.called_response = ({"gen": gen, "started_at": None,
                                 "preplay_until": time.monotonic() + self.CALLED_PREPLAY_S}
                                if kind == "called" else None)
        if self.asleep:
            await self.wake("speak")              # it never talks in its sleep
        evidence, camera_opened, visible = await self._prepare_vision(
            kind, user_text, gen, answers_user=event.answers_user, vision_override=vision_override,
        )
        if gen != self.gen or self.closed:
            self.generating = False
            return
        action_snap = self.action_snapshot()
        if action_snap is not None and action_snap.get("phase") != "playing":
            self.actions.consume()
        news = [t for t in self.tasks if t.news and (task_ids is None or t.id in task_ids)]
        waiting_news = {t.id: (t.status, t.result) for t in news if t.status == T.WAITING}
        # Whoever speaks knows where its work stands: a result that has come back is in front of the responder on every
        # line, told or not (kept back until its own report, it spoke of a finished task as still running). Having
        # told one, it marks it with /reported, so it is not brought up again as news.
        result_ids = {t.id for t in news if t.status != T.RUNNING}
        told_ids = {t.id for t in self.tasks if not t.open and not t.news}
        response_state["reportable"] = result_ids | set(status_news)
        line = self.data_line(kind, quiet_s, who=who, news=True, task_ids=task_ids)
        if kind in ("check", "lead") and camera_opened:
            line = speaking.data_line(self.pace, prompt_text("camera-opened"), self.speak_language)
        elif kind in ("check", "lead") and evidence and evidence.get("camera") == "observed" and evidence.get("observation"):
            line = speaking.data_line(self.pace, prompt_text("notice"), self.speak_language)
        elif kind == "check" and self.camera_live:
            line = speaking.data_line(self.pace, prompt_text("present" if visible else "quiet-camera"), self.speak_language)
        if status_line:
            line += f"\nwhere the work stands, as recorded (for if they are asking about it): {status_line}"
        if self.utt is not None and event.answers_user:
            if self.utt.level is not None:
                self.caller_levels = (self.caller_levels + [self.utt.level])[-20:]
            self._spawn(self._enroll(self.utt))
            text = self.utt.text
            self.ledger.close_open(self.p.short, line)
            await self.send(type="user", text=text, partial=False)
            self.user_turns += 1
            self.stretch_turns += 1
            self.remarks_unanswered = 0
            self.from_beside = self.settled = False   # answered: the words were for it, and the conversation is on
            self.user_pending = False             # this line is the answer to what they said
            self.spoke_into_quiet = 0
            self.utt = None
            self.judged = None
        else:
            self.ledger.user("", line, who=self.p.short).at = self.ledger.clock()   # no words of theirs: the line she was given
        messages = self._with_ephemeral_context(
            [{"role": "system", "content": self.system},
             *self.ledger.messages(self.p.short, task_results=result_ids | told_ids)],
            kind=kind,
            answers_user=event.answers_user,
            evidence=evidence,
            action=action_snap,
        )
        turn = self.ledger.agent("", who=self.p.short)
        self.replies[gen] = turn
        self.rec.write("respond", gen=gen, kind=kind, data_line=line)
        content_spoken = False
        try:
            for attempt, ev in ((1, event), (2, speaking.EVENTS["spoke"])):   # a reply that comes back with nothing is
                error = ""                            # asked for once more with room to speak: a 24-token `hushed`
                try:                                  # line can genuinely be empty, and silence is worse
                    if kind == "no_words":
                        source = _one_line(ASR_MISSED.get((self.speak_language or "en")[:2], ASR_MISSED["en"]))
                    else:
                        source = self.llm.lines(messages, max_tokens=ev.max_tokens)
                    async for text in source:
                        if gen != self.gen:
                            break
                        if T.action(text):                # a line that starts or steers a task: done, kept, not said
                            act = T.written(text)
                            if kind == "task_back" and not act.startswith("/reported "):
                                continue                  # task output can describe work but cannot issue actions
                            if act not in turn.acts:      # (written twice in one reply, it is still one thing to do)
                                turn.acts.append(act)
                                await self._act(act)
                            continue
                        text = speaking.unmarked(text)    # markup is never spoken
                        if not speaking.has_voice(text):  # a tag with no word or sound beside it cannot be voiced: not said
                            self.rec.write("unvoiced", gen=gen, text=text)
                            continue
                        if getattr(self, "finishing", None) == gen:
                            break                         # asked to finish the sentence it was on and then answer: the
                                                          # rest of this reply is not said (it used to talk on through it)
                        line_id = uuid.uuid4().hex
                        self.lines[line_id] = text
                        turn.text = (turn.text + "\n" + text).strip()
                        response_state["playback_idle"] = False
                        # On its way to the client: counts as speaking until it reports idle — or until the line's own
                        # length says it must be over. Without the deadline one missed report left the call believing it
                        # was talking for minutes: no answers, no initiative, until a restart.
                        self.speaking = True
                        # What is still to be played counts too: a reply of three lines sent at once used to be given
                        # only the last line's time, so the fallback ended "speaking" while the audio was still going
                        # and the user's ordinary reply was taken for an interruption.
                        self.speaking_until = (max(self.speaking_until, time.monotonic())
                                               + max(4.0, len(text) * 0.3) + 2.5)
                        if kind == "called" and self.called_response and self.called_response["gen"] == gen:
                            self.called_response["preplay_until"] = time.monotonic() + self.CALLED_PREPLAY_S
                        await self.send(type="line", gen=gen, id=line_id, text=text, audio=f"/tts/{line_id}")
                        content_spoken = kind != "no_words"
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - the provider refused, timed out or dropped the stream
                    error = f"{type(exc).__name__}: {str(exc)[:160]}"
                if turn.text or turn.acts or gen != self.gen:
                    break
                if kind == "remark" and not error:    # it may have nothing to say: that is an answer, not a failure
                    break
                self.rec.write("no_reply", gen=gen, kind=kind, attempt=attempt, error=error)
                if attempt == 2:                      # twice nothing: the page is told, the quiet question takes it from here
                    if kind in ("hushed", "spoke", "called", "check", "listen", "trailed", "cut_in",
                                "overrule", "aside", "jump_in", "safe_word", "pickup", "take_over", "hand_over"):
                        # Empty/error replies need a truthful acknowledgment instead of a vague "嗯?".
                        table = HUSHED if kind == "hushed" else CALLED_BACK if kind == "called" else MODEL_FAILED
                        await self._say(table, gen, turn)
                        break
                    if kind == "task_back":
                        await self._say(TASK_REPORT_FAILED, gen, turn)
                        break
                    # a report that wrote nothing keeps its news: the next quiet brings it up again, result and all
                    await self.send(type="error", what="responder", text=error or "the model wrote nothing")
        finally:
            if gen == self.gen:
                self.user_pending = False             # this reply settles its own turn, not a newer interruption
            had_spoken_text = bool(turn.text)
            delivered_text = content_spoken and (gen == self.gen or response_state["played"])
            actions = [act for act in turn.acts if not act.startswith("/reported ")]
            if not had_spoken_text and actions:
                verb = actions[0].split(" ", 1)[0].lstrip("/")
                await self._say(ACTS_SAID.get(verb, ACTS_SAID["task"]), gen, turn)
            if delivered_text:
                snapshots = {**waiting_news, **status_news, **response_state["reported"]}
                # a result that was in front of it and that it did not mark: Jev reads the line for whether it was told
                unmarked = {t.id: (t.status, t.result) for t in news
                            if t.id in result_ids and t.id not in snapshots and t.news} if had_spoken_text else {}
                if unmarked:
                    self._spawn(self._told_check(gen, turn.text, unmarked))
                if response_state["played"] and response_state["playback_idle"]:
                    self._mark_task_news_reported(gen, snapshots)
                elif gen == self.gen and (snapshots or unmarked):
                    self.pending_task_reports[gen] = {
                        "snapshots": snapshots,
                        "played": response_state["played"],
                    }
                    for old_gen in sorted(self.pending_task_reports)[:-8]:
                        self.pending_task_reports.pop(old_gen, None)
            if gen == self.gen:
                self.generating = False
                if not turn.text:
                    self.speaking = False
                    self.idle_since = time.monotonic()
                    turn.end = self.ledger.clock()
            if self.response_task is response_task:
                self.response_task = None
            if self.response_state is response_state:
                self.response_state = None

    async def _say(self, table: dict, gen: int, turn) -> None:
        """Put one short canned line on the wire, in the language of the call, and count it as the turn's line."""
        if gen != self.gen:                      # the line was stopped while this was being written: nothing to say
            return
        text = table.get((self.speak_language or "en")[:2], table["en"])
        line_id = uuid.uuid4().hex
        self.lines[line_id] = text
        turn.text, self.speaking = text, True
        self.speaking_until = (max(self.speaking_until, time.monotonic())
                               + max(4.0, len(text) * 0.3) + 2.5)
        if self.last_kind == "called" and self.called_response and self.called_response["gen"] == gen:
            self.called_response["preplay_until"] = time.monotonic() + self.CALLED_PREPLAY_S
        await self.send(type="line", gen=gen, id=line_id, text=text, audio=f"/tts/{line_id}")

    async def listen_in(self, why: str = "fits"):
        """What the agent lets slip in while the user talks on. Jev chose the moment (`why`: "due", the user is waiting
        for it, or "fits", it could as well be left out) and the event line says which; the words are the responder's,
        from the same record as every line, and may be none. Voiced beside the line queue and kept in the turn's record
        where it came, as the agent's own words."""
        utt = self.utt
        if utt is None or self.speaking or self.generating or time.monotonic() - self.listen_last < self.cfg.listen_min_gap_s:
            return                                # one at a time, never run together
        self.listen_last = time.monotonic()
        at, line = len(utt.segments), self.data_line("listen", listen=why)
        # the turn so far as it went: what was put in before is the agent's own turn, then the user's words since
        before, heard = self.ledger.open_messages()
        messages = [{"role": "system", "content": self.system},
                    *self.ledger.messages(self.p.short, task_results=set()), *before,
                    {"role": "user", "content": (line + "\n" + heard).strip()}]
        text = ""
        async for said in self.llm.lines(messages, max_tokens=14):
            text = said
            break
        text = speaking.unmarked(text)
        if (T.action(text) or not speaking.has_voice(text) or speaking.units(text) > self.cfg.listen_max_words or self.speaking
                or self.generating or self.utt is not utt):
            return
        line_id = uuid.uuid4().hex
        self.lines[line_id] = text
        utt.asides.append((at, text, line))
        j = self.cfg.listen_gap_jitter
        self.listen_gap = self.cfg.listen_gap_s * random.uniform(1 - j, 1 + j)
        await self.send(type="listen", id=line_id, text=text, kind=why, audio=f"/tts/{line_id}")

    def _maybe_backchannel(self) -> None:
        """Let one brief reaction in after two continuous seconds of voice, no more often than every five seconds."""
        if (self.cfg.listen_facts or self.voice_run_ms < 2000 or self.speaking or self.generating or self.asleep or self.backchannel_busy
                or self._someone_else() or (self.embedder is not None and self.utt and self.utt.who is None)
                or self.backchannel_cooldown_ms > 0):
            return
        self.backchannel_cooldown_ms = 5000
        self.backchannel_busy = True
        self._spawn(self._backchannel())

    async def _backchannel(self) -> None:
        try:
            await asyncio.wait_for(self.listen_in("fits"), 3.0)
        except asyncio.TimeoutError:
            self.rec.write("listen", what="long-speech backchannel timed out")
        except Exception as exc:  # noqa: BLE001 - a failed aside must not interrupt the caller
            self.rec.write("listen", what=f"long-speech backchannel failed: {type(exc).__name__}: {str(exc)[:120]}")
        finally:
            self.backchannel_busy = False

    async def _stop_line(self):
        self.pending_task_reports.pop(self.gen, None)     # an interrupted reply was not fully heard
        self.gen += 1
        self.generating = self.speaking = False
        last = self.ledger.last_agent()
        if last:
            last.cut = True
        self.ledger.agent_ended()
        await self.send(type="stop", gen=self.gen)
        self.stopping = False                     # ready for the next burst

    def _already_answering(self, text: str) -> bool:
        """A recognizer sends the words of a sentence more than once: as it hears them, when it closes them, and now
        and then once more after that. Arriving while the reply to those very words is being written and nothing of it
        has played, such a piece is not the user speaking again: taken for that, it cancelled the reply a tenth of a
        second after it began, twice in a row, and the user was never answered ("哎，人呢？")."""
        state = self.response_state
        if not self.generating or state is None or state.get("gen") != self.gen or state.get("played"):
            return False
        answered = state.get("answering") or ""
        said = re.sub(r"[\W_]+", "", text.lower())
        return bool(answered) and bool(said) and said in answered

    async def _defer_unplayed_response(self) -> bool:
        """A new user turn before the first playback cancels a queued/generated answer and returns to turn-taking."""
        task, state = self.response_task, self.response_state
        if (not self.generating or state is None or state.get("gen") != self.gen or state.get("played")
                or task is None or task.done()):
            return False
        if self.cfg.floor_facts:                  # as our product does: no rule drops a reply because they made a sound.
            return False                          # What their words are goes to Jev (decisions/floor.py, asked while a
                                                  # reply is being written as while it plays): a reaction and it is
                                                  # said, a stop or something of their own and it gives way
        old_gen = self.gen
        task.cancel()
        await self._stop_line()
        self.rec.write("respond", what="user spoke before reply playback; waiting for their turn to finish",
                       gen=old_gen)
        return True

    SAFE_TAIL_S = 2.5
    MOVE_COOLDOWN_S = 2.5
    TAIL_ANSWER_S = 2.5

    def _answer_tail_words(self) -> None:
        """The line has just ended. Words they said over its last moments, with nothing since, were their answer to it
        (they start answering a question as it finishes being asked): a turn, answered now. They used to go on the
        record as talk over the line and were never answered."""
        over, self.last_over = self.last_over, None
        if over is None or self.utt is not None or self.generating or self.safe_hold or self.asleep:
            return
        turn, when = over
        if time.monotonic() - when > self.TAIL_ANSWER_S or not self.ledger.turns or self.ledger.turns[-1] is not turn:
            return
        self.ledger.turns.pop()
        self._open_utterance()
        self.utt.over = False
        self.utt.segments.append((time.monotonic(), turn.text))
        self.rec.write("respond", what="words over the end of the line: answered as a turn", text=turn.text[:80])
        self._spawn(self.respond("spoke"))

    async def safe_word(self, text: str):
        self.safe_hold, self.safe_at = True, time.monotonic()
        self._cancel_vision()
        self._vision_result = None
        self._vision_open_until = 0.0
        await self._stop_line()
        self.utt = None
        self.pace = self.cfg.start_pace
        await self.respond("safe_word")
