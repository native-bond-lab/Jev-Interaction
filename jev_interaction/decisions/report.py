"""Whether completed task news still belongs in the conversation right now."""
from __future__ import annotations

import time

from ..judge import bailian as B
from ..judge.client import probs as P

REPORT_LINE = 0.7

QUESTION = B.both("task_report", {
    "type": "choice",
    "instructions": ("Look at `user_latest_words`, `user_quiet_seconds`, `task_request`, `task_result` and "
                     "`recent_call`. Is this a good time to tell the user this result? "
                     "A result getting old does not by itself make it relevant."),
    "criteria": {
        "still_waiting": "the result answers a request or question the user is still focused on",
        "moved_on": "the user has moved on, asked to wait or stop, or it is unclear that they want this result now",
    },
})


def state(session, tasks: list) -> dict:
    """Give Jev the live topic and result separately, with recent call context for disambiguation."""
    recent = session.ledger.recent_text(session.p.short, session.cfg.judge_turns, session.cfg.judge_turn_chars)
    users = B.earlier_user_lines(session.ledger, session.cfg.judge_turns)
    return {
        "recent_call": recent,
        "user_latest_words": users[-1] if users else "",
        "task_request": "\n".join(f'{task.id}: {task.about}' for task in tasks),
        "task_result": "\n".join(f'{task.id}: {task.result[:session.cfg.task_result_chars]}' for task in tasks),
        "user_quiet_seconds": round(session.user_idle_s(), 1),
        "seconds_since_result": round(max(0.0, time.monotonic() - min(
            (task.news_at or time.monotonic()) for task in tasks)), 1),
    }


def probabilities(answers: dict) -> dict[str, float]:
    """Merge the two option orders so the judge's first-choice bias cancels out."""
    return P(B.merge(answers), "task_report")


def should_report(answers: dict) -> bool:
    """They asked for this result, so it is told unless Jev is sure they have moved on (REPORT_LINE): an even answer
    is not a reason to sit on it (0.455 held one back while the user waited). A judge that gave no answer at all
    authorizes nothing."""
    p = probabilities(answers)
    return bool(p) and p.get("moved_on", 0.0) < REPORT_LINE


TOLD_LINE = 0.5


def told_question() -> dict:
    """Did the line just said tell them this result? A fact about the line, so that whoever writes it does not have to
    mark its own work (asked to add `/reported`, it told the result every time and marked it one time in six)."""
    return {"told": {
        "type": "choice", "instructions": (
        "Look only at `agent_line`, what the agent just said aloud, and `task_result`, what a background task found. "
        "Did the line tell the user that result?"), "criteria": {
            "told": "yes: the line gives what the task found, in its own words or in part",
            "not_told": ("no: the line is about something else, or only mentions that the task exists, is running or has "
                         "finished, without saying what it found")}}}


def was_told(answers: dict) -> bool:
    return P(answers, "told").get("told", 0.0) >= TOLD_LINE
