"""What the responder is told before it speaks: one bracketed line with the pace, what just happened, and the language.

Each kind of line the agent can say has an Event: the words that describe the moment, whether the line answers the
user's open utterance, and how long it may be. A new decision that makes the agent speak adds its own with `event()`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_TAG = re.compile(r"\[[^\]]*\]")


_MARKUP = re.compile(r"</?[A-Za-z_][\w:.-]*(?:\s[^<>]*)?>")


def unmarked(text: str) -> str:
    """A written line without markup in angle brackets: a model that calls tools elsewhere sometimes leaves pieces of
    that syntax in what it writes here ("</invoke>"), and none of it is ever to be said."""
    return re.sub(r"[ \t]+", " ", _MARKUP.sub(" ", text or "")).strip()


def has_voice(text: str) -> bool:
    """Whether a written line has anything a voice can say. A line of audio tags alone ("[laughs]") has not: a tag
    shapes the words beside it, and the synthesizers refuse a text that is nothing else."""
    return bool(re.search(r"\w", _TAG.sub(" ", text or "")))

def plain(text: str) -> str:
    """The words of a line as they are heard and shown, audio tags taken out ("[softly] I'm here." -> "I'm here."); one
    line of the reply per line."""
    return "\n".join(re.sub(r"[ \t]+", " ", _TAG.sub(" ", x)).strip() for x in (text or "").split("\n")).strip()

_UNIT = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]|[^\W_]+(?:['’-][^\W_]+)*")


def units(text: str) -> int:
    """How long a written line is to the ear: its words, with each Chinese, Japanese or Korean character counted as one
    (a Chinese sentence has no spaces to split on). Audio tags do not count."""
    return len(_UNIT.findall(_TAG.sub(" ", text or "")))


LANGUAGES = {"en": "English", "zh": "Chinese", "ja": "Japanese"}
# what is put in while listening: the event says which moment Jev saw (as every event does), the words are the
# responder's, from the record. Nothing of the user's is quoted and nothing is said about what to say.
LISTEN_EVENTS = {
    "due": ("it is still their turn and they will go on; what they are waiting to hear from you has just come up in "
            "their words: say it, as they asked, a few words at most; or nothing"),
    "fits": ("it is still their turn and they will go on; a spot where you might let a small sound or a word slip in to "
             "show you are there, a few words at most, not an answer; or nothing"),
}


@dataclass(frozen=True)
class Event:
    text: str                   # may use {last} (the agent's last line), {quiet_s} (seconds of quiet), {who} (the other)
    answers_user: bool = False  # the line answers the open utterance, which then goes into the history as the user's turn
    max_tokens: int = 160       # 60 for the lines that must be a few words


EVENTS: dict[str, Event] = {
    "pickup": Event("the call was just picked up"),
    "spoke": Event("they spoke", answers_user=True),
    "no_words": Event("the call woke on a voice but the recognizer found no words; ask them to repeat in one short line",
                      max_tokens=60),
    "called": Event("they called for you; answer at once in a short line", answers_user=True, max_tokens=60),
    "trailed": Event("they said this and have now been silent for {quiet_s:.0f} s; it is not clear they had finished",
                     answers_user=True),
    "cut_in": Event("they are still talking and you cut in", answers_user=True),
    "hushed": Event("they have just asked you to stop talking: one short line and stop, do not go back to what you were "
                    "saying", answers_user=True, max_tokens=24),
    "overrule": Event('they cut in while you were saying "{last}"; take the floor back', answers_user=True, max_tokens=60),
    "aside": Event("they chimed in while you were telling something; answer in a word, then the story waits",
                   answers_user=True, max_tokens=60),
    "jump_in": Event("they broke in with something that lights you up; react right now in a few words",
                     answers_user=True, max_tokens=60),
    "lead": Event("they have been quiet for {quiet_s:.0f} s since your last line"),
    "check": Event("they have been quiet for {quiet_s:.0f} s; you check on them", max_tokens=60),
    "settle": Event("they have been quiet for {quiet_s:.0f} s and have turned to something else. You stay beside them: "
                    "in a few words let them know you are still here whenever they speak, then say nothing more",
                    max_tokens=40),
    "remark": Event("something has happened in the session they are working in, in parentheses above; they can read it "
                    "on their screen. If there is something in it you would say to them out loud, sitting beside them, "
                    "say it in one short line, your own way; if not, write nothing", max_tokens=60),
    "hangup": Event("they have been quiet for {quiet_s:.0f} s and you are ending the call"),
    "hand_over": Event("they asked for {who}; tell them in a few words that you are putting {who} on, nothing more: you "
                       "are off the line after this", answers_user=True, max_tokens=60),
    "take_over": Event("you have just been put on this call: the user was talking with {who} and asked for you, so {who} "
                       "is off the line and the user is the one you are talking to now; the call so far is above. Come "
                       "on the line in your own way, a line or two"),
    "task_back": Event("a background task of yours has news, in parentheses above; give the result that matters to the current conversation in a sentence or two"),
    "safe_word": Event("the safe word: everything stops; step out in one or two calm lines and ask if they are all right"),
}
UNKNOWN = Event("")             # a kind nobody registered: its name is the event text, and it is an ordinary line


def event(kind: str, text: str, *, answers_user: bool = False, max_tokens: int = 160) -> None:
    """Register the kind of line a decision makes the agent say with `session.respond(kind)`."""
    EVENTS[kind] = Event(text, answers_user, max_tokens)


def event_text(kind: str, *, last: str = "", quiet_s: float = 0.0, listen: str = "", who: str = "") -> str:
    if kind == "listen":
        return LISTEN_EVENTS.get(listen, LISTEN_EVENTS["fits"])
    if kind not in EVENTS:
        return kind
    return EVENTS[kind].text.format(last=last, quiet_s=quiet_s, who=who)


def user_clock(zone: str, now=None) -> str:
    """The moment on the user's own clock, e.g. "2026-11-10 Tue 12:05 PM": `zone` is "local" (this machine's clock) or
    an IANA zone; "" for none or one that is not known. Without it a call at lunch was answered with "quiet tonight"
    and ended on "goodnight", and a dated note ("leaving on the 11th") was read a day off."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    if not zone:
        return ""
    try:
        at = (now or datetime.now().astimezone()).astimezone(None if zone == "local" else ZoneInfo(zone))
    except (KeyError, ValueError, OSError):
        return ""
    return f"{at:%Y-%m-%d %a} {at.hour % 12 or 12}:{at:%M %p}"


def data_line(pace: str, event: str, language: str, tasks: str = "", clock: str = "") -> str:
    """`tasks`: the background tasks still going and the ones with news not told yet (tasks.line); left out when none.
    `clock`: the moment on the user's clock (user_clock), when it is told."""
    work = f" · tasks: {tasks}" if tasks else ""
    when = f" · time: {clock} on the user's clock" if clock else ""
    return f"[pace: {pace} · event: {event}{when}{work} · speak: {LANGUAGES.get(language, language)}]"
