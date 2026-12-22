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
from ..vision import (
    VisionResult,
    camera_invitation_question,
    idle_choice_question,
    prompt_text,
    visual_floor_question,
)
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
                if s.camera_live and now < s._vision_space_until:
                    return False
                s._spawn(self.ask(s, quiet_s=quiet_s))
        return False

    async def ask(self, s, **ctx):
        if (
            s.camera_live
            and not ctx.get("camera_opened")
            and not ctx.get("visual_turn")
            and ctx.get("quiet_s", 0.0) >= s.cfg.check_min_quiet_s
            and "visible" not in ctx
        ):
            ctx["visible"] = await s._check_presence()
        await super().ask(s, **ctx)

    def questions(self, s, ctx):
        qs = facts()
        if ctx.get("camera_opened"):
            qs["invitation"] = camera_invitation_question()
        if ctx.get("visual_turn"):
            qs.pop("turn", None)
            qs.pop("turn__r", None)
            qs["turn"] = visual_floor_question()
        if (
            s.can_amuse(ctx.get("quiet_s", 0.0))
            and not ctx.get("visual_turn")
            and not ctx.get("camera_opened")
        ):
            ctx["idle_offered"] = True
            qs["idle"] = idle_choice_question()
        return qs

    def state(self, s, ctx):
        """The same account as every state, with what the questions point at in fields of their own."""
        text, m = super().state(s, ctx), ctx["now"]
        if ctx.get("visible"):
            text += "\n" + prompt_text("present").partition(".")[0] + "."
        said = B.earlier_user_lines(s.ledger, s.cfg.judge_turns)
        st = B.quiet_state(text, m.agent_line, said[-1] if said else "", m.quiet_s, m.spoke_into_quiet, s.pace)
        if s.camera_live:
            recent = s.camera_timeline.recent(s.ledger.clock(), s.ledger.turns)
            if recent:
                st["recent_camera"] = recent
            if ctx.get("camera_opened"):
                st["camera_opened"] = "present" if ctx.get("visible") else "unknown"
            if ctx.get("visual_turn") and s._vision_result is not None:
                res = s._vision_result
                st["visual_response"] = {
                    "camera": res.status,
                    "observation": res.observation,
                    "use": res.use,
                    "strategy": res.strategy,
                }
        action = s.action_snapshot()
        if action is not None:
            st["character_action"] = action
        return st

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
        merged = B.merge(answers)
        busy_p = P(merged, "busy").get("busy", 0.0)
        bye_p = P(merged, "bye").get("goodbye", 0.0)

        if ctx.get("camera_opened"):
            welcome_p = P(merged, "invitation").get("welcome", 0.0)
            welcome = welcome_p >= 0.55 and busy_p < 0.5 and bye_p < 0.5
            await s.send(
                type="decision",
                what="vision",
                action="welcome" if welcome else "wait",
                probs=P(merged, "invitation"),
            )
            if welcome:
                s._vision_open_until = 0.0
                await s.respond(
                    "lead",
                    quiet_s=quiet_s,
                    vision_override=VisionResult(
                        status="present" if ctx.get("visible") else "unknown",
                        use="opened",
                    ),
                )
            return

        if ctx.get("idle_offered") and "idle" in merged and bye_p < 0.5:
            idle_probs = P(merged, "idle")
            if idle_probs.get("space", 0.0) >= 0.55:
                s._vision_space_until = max(s._vision_space_until, s._now() + 20.0)
                await s.send(type="decision", what="idle_action", action="space", probs=idle_probs)
                return
            if idle_probs.get("whistle", 0.0) >= 0.65 and busy_p < 0.5:
                if await s.start_character_action("whistle"):
                    s._idle_action_tried = True
                    s._vision_space_until = max(s._vision_space_until, s._now() + 12.0)
                    await s.send(type="decision", what="idle_action", action="whistle", probs=idle_probs)
                    return

        if ctx.get("visible") or ctx.get("visual_turn"):
            # A visible or gesturing caller is not an unanswered absence; explicit goodbyes still stand.
            merged = {**merged, "gone": {}}

        if ctx.get("visual_turn"):
            # A proactive visual turn respects floor ownership: wait unless Jev grants ours and no quiet/busy block.
            theirs = P(merged, "turn").get("theirs", 0.0)
            ours = P(merged, "turn").get("ours", 0.0)
            go = ours > theirs and busy_p < 0.5 and bye_p < 0.5 and "go_on" in self.allowed(s, {**ctx, "quiet_s": max(quiet_s, s.params().lead_after_s)})
            await s.send(
                type="decision",
                what="vision",
                action="speak" if go else "wait",
                probs=P(merged, "turn"),
            )
            if go:
                s.spoke_into_quiet += 1
                await s.respond("lead", quiet_s=quiet_s)
            return

        ps = probs(merged, long=quiet_s >= s.cfg.check_min_quiet_s, may_hang_up="hang_up" in self.allowed(s, ctx))
        choice = self.choose(s, {"quiet": {"probabilities": ps}}, "quiet", ctx)
        await s.send(type="decision", what="quiet", action=choice, quiet_s=round(quiet_s, 1), probs=ps)
        if s.cfg.sleep_when_idle:
            busy = P(merged, "busy")
            if choice == "hang_up" or busy.get("busy", 0.0) > busy.get("not_busy", 1.0):
                await s.sleep("quiet")         # goodbyes, or they said they are off to something: it steps back at
                return                         # once, with no more words, and is there when they next speak
        if choice in LINES:
            s.spoke_into_quiet += 1
            s.hanging_up = choice == "hang_up"
            await s.respond(LINES[choice], quiet_s=quiet_s)


QUIET = Quiet()
