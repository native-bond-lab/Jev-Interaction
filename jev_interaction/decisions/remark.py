"""Beside the user all day: is what just happened in their session worth a word out loud?

The voice sees the session the user works in (what they typed, what the harness wrote back, how its steps went:
`Session.observe`). At a pause in that work (a turn of the session has ended) Jev is asked one fact about it. What is
said, and whether anything is said at all, is the responder's: it reads the same account and may write nothing.
"""
from __future__ import annotations

from ..judge import bailian as B
from ..judge.client import probs as P

REMARK_LINE = 0.6

QUESTION = B.both("remark", {
    "type": "choice",
    "instructions": ("Look at `session_activity`: what happened in the session the user is working in, which they can "
                     "also read on their screen. Is there something in it a person sitting beside them would say out "
                     "loud now?"),
    "criteria": {
        "worth_saying": ("yes: something they were waiting for has come back, something failed or needs them, or it "
                         "took a turn they would want to hear of"),
        "routine": "no: ordinary steps of work going as expected; they can read it when they look",
    },
})


def state(session) -> dict:
    """The session's activity since the agent last spoke of it, apart from the call so far."""
    recent = session.ledger.recent_text(session.p.short, session.cfg.judge_turns, session.cfg.judge_turn_chars)
    return {
        "recent_call": recent,
        "session_activity": "\n".join(session.seen_lines()),
        "user_quiet_seconds": round(session.user_idle_s(), 1),
        "remarks_left_unanswered": session.remarks_unanswered,
    }


def worth_saying(answers: dict) -> bool:
    """An unavailable or uncertain judge keeps the quiet."""
    p = P(B.merge(answers), "remark")
    return p.get("worth_saying", 0.0) >= REMARK_LINE and p.get("worth_saying", 0.0) > p.get("routine", 0.0)
