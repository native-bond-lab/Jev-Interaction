"""Quiet on the line since the agent's last line: pick the thread up, check on them, let it be, or hang up.

Jev is asked facts, each small and about one thing on the record: whose move the agent's last line leaves, whether the
user said they need a moment, whether goodbyes were said, whether the agent has already been calling out with no answer
(`facts`; the wordings are measured ones, in judge/bailian.py). How long the quiet has lasted is not a question: the
engine has the clock. What the agent does follows from the facts and the time (`probs`, `allowed`):

    the call has ended (goodbyes, or calling out with no answer)   hang up, once Config.hangup_min_quiet_s has passed
                                                                   and something has already been said into the quiet
    the next move is the agent's own (its line was a statement)    pick the thread up, after the pace's lead_after_s
    the next move is the user's (asked something, or they are      let it be; after Config.check_min_quiet_s, check on
    busy with something)                                           them

The policy under "quiet" turns that into the one action. By default it is a threshold, so the same quiet goes the same
way every time; what varies from one quiet to the next is when it is asked (Config.quiet_marks_s, jittered). A judge
that fails says nothing.

While a background task is unfinished (tasks.py) the call has something to wait for: it is not hung up, and once the
quiet has lasted Config.sleep_after_s the session goes to sleep and this question is not asked again until it wakes
(Session.sleep). Under Config.sleep_when_idle the agent stays on a desk all day: it may check on the user once in a
quiet and not again, and where a call would be hung up it goes to sleep instead.

Asked as one question about the whole quiet ("would the agent, being who they are, say something now?"), Jev answered
"let it be" to nearly every written moment (33% right on tools/judge_bench.py --decisions); asked the facts, 100%.
"""
from __future__ import annotations

import os

from ..judge import bailian as B
from ..judge.client import probs as P
from .base import Decision

LINES = {"go_on": "lead", "check": "check", "hang_up": "hangup"}     # choice -> the kind of line the agent says


def facts() -> dict:
    """The questions, each asked with its options in both orders (a judge that leans to the first cancels out)."""
    return {**B.both("turn", B.TURN), **B.both("busy", B.BUSY), **B.both("bye", B.BYE), **B.both("gone", B.GONE)}


def probs(answers: dict, *, long: bool, may_hang_up: bool = True) -> dict[str, float]:
    """How likely each thing to do is, from the facts (merged answers). The move is the user's when the agent's line
    left them something or they said they are busy; the call has ended on goodbyes or on calling out with no answer.
    The clock is the engine's, not the judge's: `long`, the quiet has lasted long enough to check on them;
    `may_hang_up`, hanging up is open. An ended call that may not be hung up yet is a quiet that is theirs: let it be,
    then check on them, and the hang-up follows that."""
    if "turn" not in answers:
        return {}
    yes = lambda name, choice: P(answers, name).get(choice, 0.0)  # noqa: E731
    theirs = 1 - (1 - yes("turn", "theirs")) * (1 - yes("busy", "busy"))
    ended = 1 - (1 - yes("bye", "goodbye")) * (1 - yes("gone", "unanswered"))
    waiting = (1 - ended) * theirs + (0.0 if may_hang_up else ended)
    return {"go_on": (1 - ended) * (1 - theirs), "wait": 0.0 if long else waiting, "check": waiting if long else 0.0,
            "hang_up": ended if may_hang_up else 0.0}


def allowed(quiet_s: float, spoke: int, *, lead_after_s: float, check_after_s: float, hangup_after_s: float) -> list[str]:
    """What the clock opens: letting it be always, the rest once the quiet has lasted long enough."""
    out = ["wait"]
    if quiet_s >= lead_after_s:
        out.append("go_on")
    if quiet_s >= check_after_s:
        out.append("check")
    if quiet_s >= hangup_after_s and spoke:        # never the first thing said into a quiet
        out.append("hang_up")
    return out


def lead_enabled() -> bool:
    """May the agent pick a quiet up or check on them on its own (`JEV_LEAD`, on unless set to 0/off/no)?"""
    return (os.getenv("JEV_LEAD") or "1").strip().lower() not in ("0", "off", "false", "no")


class Quiet(Decision):
    name = "quiet"
    policy = "quiet"

    async def on_tick(self, s, now):
        if (s.utt is None and not s.speaking and not s.generating and s.quiet_marks and not s.asleep
                and not s.settled):               # it has stepped back: the quiet is theirs until they speak
            quiet_s = now - s.idle_since
            if quiet_s >= s.quiet_marks[0]:
                s.quiet_marks.pop(0)
                s._spawn(self.ask(s, quiet_s=quiet_s))
        return False

    def questions(self, s, ctx):
        return facts()

    def state(self, s, ctx):
        """The same account as every state, with what the questions point at in fields of their own."""
        text, m = super().state(s, ctx), ctx["now"]
        said = B.earlier_user_lines(s.ledger, s.cfg.judge_turns)
        return B.quiet_state(text, m.agent_line, said[-1] if said else "", m.quiet_s, m.spoke_into_quiet, s.pace)

    def allowed(self, s, ctx):
        if s.safe_hold:                        # the safe word: nothing is said until they speak again
            return ["wait"]
        if s.quiet_mode():                     # they asked for quiet: the silence is theirs, nothing is said into it
            return ["wait"]
        if not lead_enabled():                 # a companion on a desk: nothing is said into a silence of its own accord
            return ["wait"]                    # (a finished task is reported by _tasks_tick, not by this question)
        if s.open_tasks():                     # work is going on and they are not talking: keep the quiet, no check-ins
            return ["wait"]
        out = allowed(ctx["quiet_s"], s.spoke_into_quiet, lead_after_s=s.params().lead_after_s,
                      check_after_s=s.cfg.check_min_quiet_s, hangup_after_s=s.cfg.hangup_min_quiet_s)
        if s.cfg.sleep_when_idle:              # beside them all day: it never asks whether they are still there (it is
            if s.typing() or s.last_kind == "remark":   # the one that stays), says nothing while they are at the
                return ["wait"]                # keyboard or after a word of its own they let pass, and "the call has
                                               # ended" steps it back instead of hanging up
            return [x for x in out if x != "check"]
        return [x for x in out if x != "hang_up"] if s.open_tasks() else out

    def current(self, s, ctx):
        return ctx["gen"] == s.gen and not s.speaking and not s.generating and s.utt is None and not s.asleep

    async def apply(self, s, answers, ctx):
        quiet_s = ctx["quiet_s"]
        ps = probs(B.merge(answers), long=quiet_s >= s.cfg.check_min_quiet_s, may_hang_up="hang_up" in self.allowed(s, ctx))
        choice = self.choose(s, {"quiet": {"probabilities": ps}}, "quiet", ctx)
        await s.send(type="decision", what="quiet", action=choice, quiet_s=round(quiet_s, 1), probs=ps)
        if s.cfg.sleep_when_idle:
            busy = P(B.merge(answers), "busy")
            if choice == "hang_up" or busy.get("busy", 0.0) > busy.get("not_busy", 1.0):
                await s.sleep("quiet")         # goodbyes, or they said they are off to something: it steps back at
                return                         # once, with no more words, and is there when they next speak
        if choice in LINES:
            s.spoke_into_quiet += 1
            s.hanging_up = choice == "hang_up"
            await s.respond(LINES[choice], quiet_s=quiet_s)


QUIET = Quiet()
