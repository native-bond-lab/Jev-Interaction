"""Everything a deployment tunes, in one object. Defaults are the settings the framework was built on."""
from __future__ import annotations

import os
import re
import warnings
from dataclasses import dataclass, field

from .policy import Policy, ThresholdPolicy


def barge_stop_after_ms() -> int:
    """The voice-over safety ceiling, optionally tuned with JEV_BARGE_STOP_MS."""
    try:
        return max(0, int(float(os.getenv("JEV_BARGE_STOP_MS") or 1200)))
    except ValueError:
        return 1200


def turn_cap_after_ms(pace: Pace, turn_last_ms: int) -> float:
    """The hard ceiling after a pause; JEV_TURN_CAP_MS may shorten but never extend it."""
    try:
        value = float(os.getenv("JEV_TURN_CAP_MS") or 0)
        if value > 0:
            return min(max(value, float(pace.max_wait_ms)), float(pace.max_wait_ms + turn_last_ms))
    except ValueError:
        pass
    return float(pace.max_wait_ms + turn_last_ms)


@dataclass
class Pace:
    """Who holds the floor right now. Timing values are blended across paces by Jev's probabilities (see Session.params)."""
    name: str
    description: str                   # what Jev is asked about this pace: is this going on, or has the user just asked for it
    max_wait_ms: int = 1200            # answered anyway after this much quiet
    yield_p: float = 0.5               # p(user takes the floor) that stops the agent's line
    leads: bool = False                # the agent may talk over the user's sounds; the floor question offers overrule / aside
    lead_after_s: float = 6.0          # quiet after a line of the agent's that asked nothing: it picks its own thread up
                                       # once this much has passed (asked at the next of Config.quiet_marks_s)
    cut_in: bool = False               # the agent may cut in over the user's words


DEFAULT_PACES = [
    Pace("normal", "even back-and-forth: chatting, asking and answering, light teasing between equals"),
    Pace("patient", "the user needs room: upset, venting, thinking aloud, tired; the agent says little and lets them go on",
         max_wait_ms=2500, yield_p=0.35, lead_after_s=15.0),
    Pace("narrate", "the agent carries the call for a while: the user has asked for a story, a long explanation or a whole "
         "account to listen to, or the agent is in the middle of one; not a question that a sentence or two answers",
         leads=True, lead_after_s=2.5),
    Pace("eager", "the agent presses and holds the floor: a quarrel, a game, heated teasing; short and fast",
         max_wait_ms=1500, yield_p=0.6, leads=True, cut_in=True, lead_after_s=2.5),
]


@dataclass
class Config:
    language: str = "en"
    frame_ms: int = 200
    sample_rate: int = 16000
    paces: list[Pace] = field(default_factory=lambda: list(DEFAULT_PACES))
    start_pace: str = "normal"
    opening_turns: int = 2             # the pace holds through the first turns unless the user asks for something else

    # one policy per decision (see policy.py). Thresholds by default: the same moment goes the same way, and what
    # varies is when a thing may happen (quiet_jitter, listen_gap_jitter). SamplePolicy draws instead, for whoever
    # wants that
    policies: dict[str, Policy] = field(default_factory=lambda: {
        "end_of_turn": ThresholdPolicy(), "listen": ThresholdPolicy(),
        "floor": ThresholdPolicy(fallback="carry_on"),   # yield's threshold comes from the (blended) pace
        "cut_in": ThresholdPolicy(),
        "quiet": ThresholdPolicy(fallback="wait"),       # the same quiet goes the same way: the marks are jittered instead
        "who": ThresholdPolicy(fallback="stay")})        # someone else is put on the line only when Jev is sure

    voice_min_ms: int = 60             # a frame with this much voice in it is the user making sound
    overlap_ask_ms: int = 400          # the user talks over the agent this long: the words so far, closed or not, go to the
                                       # floor question (and again each time as much voice has passed). The line plays on
                                       # until Jev says the user needs the floor: no clock pauses it
    pause_mark_ms: int = 600           # the user's voice stops this long inside their turn and comes back: kept in the
                                       # call's record as a pause of theirs (Turn.pauses). Nothing is decided on it
    echo_tail_s: float = 2.0           # the agent's own words heard this long after its line stopped playing are its echo
    echo_same: float = 0.8             # ... when this share of what was recognized runs in order through one of its recent
                                       # lines (a recognizer mishears an echo a little). The call on the computer's own
                                       # speakers, where nothing cancels the echo, sets 0.7 and a tail of 3 s (server/app.py)
    sound_close_ms: int = 1500         # a sound with no words behind it is over after this much quiet (a cough, a breath)
    listen_gap_s: float = 3.0          # at least this long between two listening sounds that could as well be left out
    listen_gap_jitter: float = 0.3     # after each one the gap to the next moves by up to this share, so they do not come
                                       # on a beat
    listen_min_gap_s: float = 1.0      # and no two things put in closer than this, whatever they are: they would run together
    listen_due_min: float = 0.5        # what the user is waiting for is put in when Jev is this sure, never left to a draw
    turn_reask_ms: tuple = (1000, 2000, 4000)   # quiet after words not judged finished: the turn question is asked again
    turn_question: str = "engine"      # how "have they finished" is put to the judge. "last_words": the state is sent as an
                                       # object with the user's words in a field of their own and the question is about that
                                       # field, asked with its options in both orders. Some judges read that far better
                                       # (cookbook/stacks.md, tools/judge_bench.py); Jev reads both well
    judge_provider: str = "jev"        # whose wording of the questions: "jev", the engine's own (judge/questions.py), or
                                       # "bailian" for Alibaba Cloud Bailian's decision model (judge/bailian.py): the
                                       # last_words turn question, and both talking, quiet and "something is due" put as
                                       # small questions about fields of their own. Leave "jev" for Jev
    finished_min: dict = field(default_factory=lambda: {"jev": 0.5, "bailian": 0.725})   # "have they finished": the turn is
                                       # taken at or over this p(finished), by judge_provider (the end_of_turn policy's
                                       # line unless you give a policy of your own). Bailian's numbers sit nearer the
                                       # middle (about 0.35 on a sentence cut off mid-thought, where Jev says 0.1)
    sparring_min: dict = field(default_factory=lambda: {"jev": 0.5, "bailian": 0.2})   # cutting in (in a pace that does):
                                       # at or over this p(sparring), by judge_provider (the default cut_in policy's line).
                                       # Bailian ranks the moments right but says 0.2 to 0.8 on real sparring
    turn_last_ms: int = 3000           # one extra uncertain-turn grace after the pace's ordinary wait
    listen_finished_max: float = 0.65  # no listening sound once Jev is this sure the user has finished
    quiet_marks_s: tuple = (1.5, 4.0, 10.0, 25.0, 60.0, 120.0)   # when the quiet question is asked (jittered)
    quiet_jitter: float = 0.3
    check_min_quiet_s: float = 10.0    # "are you there?" only after this much quiet
    hangup_min_quiet_s: float = 25.0   # a hang-up only after this much quiet, and never as the first thing said into it
    sleep_after_s: float | None = 60.0   # a background task is unfinished and it has been this long since the user and the
                                       # agent last exchanged anything (a line the agent says into the quiet on its own
                                       # does not start the count again): the session sleeps (Session.sleep). Nothing is
                                       # asked of Jev and no audio goes to the recognizer until the user's voice or the
                                       # task wakes it. None: it never sleeps
    sleep_when_idle: bool = False      # a companion that stays on a desk all day, not a phone call: it sleeps after
                                       # sleep_after_s with no task either, checks on the user at most once in a quiet,
                                       # and goes to sleep where a call would be hung up
    wake_voice_ms: int = 400           # asleep, this much voice in a row wakes it
    listen_facts: bool = False         # a listening sound that could be left out: ask where the user is in what they are
                                       # saying (a point reached / looking for how to go on / in full flow) and whether
                                       # they ask or tell, as our product does, in place of "would the agent let one slip in"
    listen_sound_min: float = 0.5      # ... and make one when those facts are this sure it belongs
    user_clock: str = ""               # the moment on the user's clock, told to the responder when the call is picked up
                                       # and every half hour after: "local" (this machine's clock), an IANA zone, "" = not told
    floor_facts: bool = False          # both talking: ask what the user's words are (reaction / stop / question / backtalk)
                                       # and let the pace turn the likeliest into the one thing done, as our product does;
                                       # False: the older question that mixes what they do with what the agent does
    beside_stop_ms: int = 0            # beside its owner (a kept print): this much of their voice over its line stops the
                                       # line at once, before any words are made out (a call waits for 1200 ms, or for Jev). 0: off
    settle_grace_s: float = 5.0        # beside the user all day (sleep_when_idle): after the few words it says on stepping
                                       # back from a conversation, this long for them to go on with it before it is quiet
    remark_gap_s: float = 120.0        # beside them all day: at least this long between two things it says of its own
                                       # accord about their session; doubled for each one they let pass, and after
                                       # two in a row left unanswered it says none until they speak
    typing_hold_s: float = 30.0        # they typed to the harness this recently: they are here and at the keyboard, so
                                       # nothing is said into the quiet of its own accord
    sleep_preroll_ms: int = 1200       # asleep, the last of the audio is kept this far back and heard on waking, so the
                                       # words that woke it are not lost
    task_report_after_s: float = 1.0   # a task's news is checked against the current topic once the line has been quiet
                                       # this long (the user may be about to answer the line just said)
    task_result_chars: int = 1200      # what came back from a task is kept on the record up to this length
    judge_timeout_s: float = 3.0       # a judge answer slower than this is dropped and the decision takes its fallback
    judge_turns: int = 8               # recent turns in every Jev state
    judge_turn_chars: int = 300
    safe_words: tuple = ("red",)       # stop everything, no judgement involved (JEV_SAFE_WORDS, comma-separated, replaces it)
    listen_max_words: int = 6          # anything longer put in while listening is dropped: it would be a turn (tested at 3:
                                       # benchmarks count 4+ words as a turn). Words, or characters where words have no
                                       # spaces (Chinese, Japanese, Korean)

    # the sound of the voice (adapters/smart_turn.py), used when the session has a sound model ("jev-interaction[sound]"):
    # a second opinion on "have they finished", scored on the last 8 s of audio at each frame of the pause
    sound_rule: str = "and"            # "and": the turn is taken only when the words and the sound both say finished (cutting
                                       # someone off is the worse mistake); "or": either one; "off": the words alone
    sound_min: dict = field(default_factory=lambda: {"zh": 0.8, "en": 0.4, "": 0.5})   # the sound's line, by language ("" any
                                       # other). eot-bench v1.0 at 2% cut-offs with "and": en 0.40, zh 0.82
    words_min: float = 0.8             # the words' line while the sound has a say (eot-bench: en 0.81, zh 0.91); words alone go
                                       # by the end_of_turn policy
    sound_reply_min: float = 0.5       # an utterance that is only a sound ("mm-hmm", "um..."): Jev this sure it is their reply
                                       # and the agent takes it up; less, and it goes on listening
    sound_wait_ms: int = 2000          # words judged finished and the sound still says no: answered anyway after this much quiet

    # the caller's voiceprint (voiceprint.py), used when the session has an embedder (pip install "jev-interaction[voiceprint]")
    voice_same: float = 0.45           # cosine to the caller's print at or above this: the caller
    voice_other: float = 0.25          # at or below this: someone else, not answered (between: as if there were no print)
    voice_verdict_ms: int = 1500       # a voice shorter than this is never called someone else
    voice_enroll_ms: int = 2000        # an answered utterance at least this long teaches the print

    # tested knobs, off by default (README: "Tested knobs")
    elsewhere_min: float = 0.7         # who the words are for (not_for_me; always asked beside the user all day): Jev this
                                       # sure they are for someone else, and they are neither answered nor kept
    not_for_me: bool = False           # a "not said to me" choice in the turn and floor questions; picked, the words are
                                       # someone else's and are not answered; never offered before the first answer
    far_db: float | None = None        # a voice this many dB under the caller's answered words is someone else's (tested at 10;
                                       # pair it with a voiceprint, or a quiet caller can be dropped)

    # call vision (vision/): active only when a VisionObserver is attached and the caller enables their camera
    vision_cooldown_s: float = 8.0          # minimum gap between active motion-triggered glimpses
    vision_refocus_cooldown_s: float = 20.0 # minimum gap between autonomous needs_detail closer looks
    vision_fresh_s: float = 8.0             # how long a proactive observation stays eligible as current evidence
    vision_reuse_s: float = 4.0             # maximum age of the latest observation reusable for an inspect turn
    vision_history_s: float = 60.0          # rolling text-only observation window within one camera epoch
    vision_history_max: int = 12            # maximum text observations retained in camera_history
    vision_timeout_s: float = 4.0           # maximum wait on the vision observer before falling back to voice-only
    vision_idle_actions: bool = False       # opt-in local-PCM idle micro-actions (e.g. soft whistle) for playful profiles

    # 0.1 names, accepted with a warning: hold_after_ms is now overlap_ask_ms (it paused the audio then; now it only
    # asks), hold_release_ms has nothing left to do (the line is never paused)
    hold_after_ms: int | None = None
    hold_release_ms: int | None = None

    def __post_init__(self):
        if self.hold_after_ms is not None:
            warnings.warn("Config(hold_after_ms=...) is now overlap_ask_ms", DeprecationWarning, stacklevel=3)
            if self.overlap_ask_ms == 400:                  # an overlap_ask_ms given alongside it wins
                self.overlap_ask_ms = self.hold_after_ms
            self.hold_after_ms = None
        if self.hold_release_ms is not None:
            warnings.warn("Config(hold_release_ms=...) is gone: the line is no longer paused", DeprecationWarning, stacklevel=3)
            self.hold_release_ms = None
        if self.policies.get("end_of_turn") == ThresholdPolicy():   # the default policies: at the judge's own lines
            self.policies["end_of_turn"] = ThresholdPolicy(default=self.finished_line())
        if self.policies.get("cut_in") == ThresholdPolicy():
            self.policies["cut_in"] = ThresholdPolicy(default=self.sparring_line())
        # a deployment's own clock knobs, read here so a .env can move them without a code change
        if (v := (os.getenv("JEV_SLEEP_WHEN_IDLE") or "").strip()):
            self.sleep_when_idle = v.lower() in ("1", "true", "yes", "on")
        if (v := (os.getenv("JEV_SLEEP_AFTER_S") or "").strip()):
            try:
                self.sleep_after_s = float(v)
            except ValueError:
                pass
        if (v := (os.getenv("JEV_TURN_REASK_MS") or "").strip()):
            marks = tuple(int(x) for x in re.split(r"[,;，、 ]+", v) if x.strip().isdigit())
            if marks:                                   # the silence marks at which "have they finished" is asked again
                self.turn_reask_ms = marks

    def finished_line(self) -> float:
        """Where "have they finished" is taken: the judge's own line by provider, unless the deployment sets
        JEV_FINISHED_MIN. Lower answers sooner and risks answering into a pause; higher waits out the pace's longest
        quiet (2.5 s on the patient pace) instead."""
        override = (os.getenv("JEV_FINISHED_MIN") or "").strip()
        if override:
            try:
                return min(0.99, max(0.05, float(override)))
            except ValueError:
                pass
        return self.finished_min.get(self.judge_provider, self.finished_min.get("jev", 0.5))

    def sparring_line(self) -> float:
        return self.sparring_min.get(self.judge_provider, self.sparring_min.get("jev", 0.5))

    def sound_line(self) -> float:
        return self.sound_min.get(self.language, self.sound_min.get("", 0.5))

    def pace(self, name: str) -> Pace:
        return next(p for p in self.paces if p.name == name)
