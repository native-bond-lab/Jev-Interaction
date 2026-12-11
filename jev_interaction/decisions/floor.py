"""Both talk at once: carry on, yield, finish the sentence, take the floor back, react, or answer in a word.

Asked on every segment of words heard while the agent is speaking or about to, and earlier, on the words so far, once
the user's voice has been over the line for Config.overlap_ask_ms (`Session._over`): asked early, only "the user needs
the floor" does anything (the line stops); every other answer waits for the words to close. No clock touches the line:
it plays until Jev says stop. Which choices are offered depends on the pace (judge/questions.py: floor_criteria). A
judge that fails leaves the agent carrying on.
"""
from __future__ import annotations

import os
import time

from ..judge import bailian as B
from ..judge import questions as Q
from ..judge.client import probs as P
from ..policy import ThresholdPolicy
from .base import Decision

STOPS = ("yield", "overrule", "aside", "jump_in")       # every answer that drops the line the agent is on
MAY_TAKE = ("yield", "finish_first", "jump_in")         # what a deployment may set JEV_FLOOR_FALLBACK to


def no_answer() -> str:
    """What to do when the judge gave no answer at all (it failed): carry on, as documented — unless the deployment
    said otherwise (`JEV_FLOOR_FALLBACK=yield`). Without a judge nothing else can stop a line, so a call on a judge
    that is down is otherwise impossible to talk over."""
    said = (os.getenv("JEV_FLOOR_FALLBACK") or "").strip().lower()
    return said if said in MAY_TAKE else "carry_on"


class Floor(Decision):
    name = "floor"
    policy = "floor"

    def on_words(self, s):
        if s.speaking or s.generating:
            s._spawn(self.ask(s, gen=s.gen))

    async def ask(self, s, **ctx):
        await super().ask(s, **ctx)
        if (ctx.get("early") and s.utt is not None and len(s.utt.segments) > ctx.get("closed", 0)
                and (s.speaking or s.generating)):
            await super().ask(s, gen=s.gen)       # the words closed while Jev was reading them unclosed: asked as they stand

    def ready(self, s, ctx):
        """A voice alone is not an interruption: wait until the recognizer has words for the floor question."""
        return s.utt is not None and bool(s.utt.heard)

    def questions(self, s, ctx):
        pace = ctx["pace"] = s.params()
        free = s.gen != s.moved_gen and not s.safe_hold     # a line that took the floor back is not itself taken back
        criteria = Q.floor_criteria(s.p.short, finish=not pace.leads, overrule=pace.cut_in and free,
                                    aside=pace.leads and not pace.cut_in, jump=free)
        if s.cfg.judge_provider == "bailian" and s._offer_elsewhere():
            criteria["elsewhere"] = Q.elsewhere(s.p.short)
        ctx["facts"] = s.cfg.floor_facts and s.cfg.judge_provider != "bailian"
        if ctx["facts"]:                          # what their words are; what is done about it is the pace's (fact_action)
            ctx["criteria"] = criteria
            return self.with_addressed(s, {"floor": Q.floor_facts(s.p.short)})
        if s.cfg.judge_provider == "bailian":
            questions = B.floor(criteria)
            ctx["criteria"] = questions["floor"]["criteria"]
            return questions
        ctx["criteria"] = criteria
        return self.with_addressed(s, {"floor": Q.floor(s.p.short, criteria)})

    @staticmethod
    def with_addressed(s, questions: dict) -> dict:
        if s._offer_elsewhere():                  # who the words are for rides along, a fact of its own
            questions["addressed"] = Q.addressed(s.p.short)
        return questions

    def state(self, s, ctx):
        text, m = super().state(s, ctx), ctx["now"]
        heard = m.heard or "(they have started talking over you, but no words have been recognized yet)"
        if ctx.get("facts"):
            state = {"call": text, "agent_line": m.agent_line, "user_words_over_it": heard}
            if s.voice_reading():
                state["voice_check"] = s.voice_reading()
            return state
        return B.floor_state(text, m.agent_line, heard) if s.cfg.judge_provider == "bailian" else text

    def allowed(self, s, ctx):
        return ctx["criteria"]                    # the choices this pace was offered

    def policy_for(self, s, ctx):
        policy = super().policy_for(s, ctx)
        if isinstance(policy, ThresholdPolicy):   # how sure Jev must be before the line stops comes from the (blended) pace
            policy = ThresholdPolicy({**policy.thresholds, "yield": ctx["pace"].yield_p}, policy.default,
                                     policy.fallback or "carry_on")
        return policy

    def split_stop(self, s, probs, action, ctx):
        """Jev is sure the line should stop but split on what comes next ("yield" 0.43, "overrule" 0.48: neither reaches
        its own threshold, and the agent used to talk on over "let me finish!"). When the ways of stopping together
        outweigh going on and reach the pace's yield threshold, the likeliest of them is taken."""
        policy = self.policy_for(s, ctx)
        if ctx.get("facts") or action != "carry_on" or not isinstance(policy, ThresholdPolicy):
            return action
        stops = {k: probs.get(k, 0.0) for k in STOPS if k in ctx["criteria"]}
        mass = sum(stops.values())
        if mass >= ctx["pace"].yield_p and mass > probs.get("carry_on", 0.0) + probs.get("finish_first", 0.0):
            return max(stops, key=stops.get)
        return action

    @staticmethod
    def fact_action(probs: dict, criteria: dict, yield_p: float) -> str:
        """What is done about the likeliest fact, by what this pace can do (`criteria`: the actions it was offered).
        Nothing they say is left hanging: unless it is a reaction, it is answered.

            reaction   carry on
            stop       the line stops, once Jev is as sure as this pace asks (yield_p); less sure, the sentence is
                       finished and then they are answered
            question   a pace that tells answers in a word and goes on (aside); the others finish the sentence, then answer
            backtalk   a pace that holds the floor takes it back (overrule); telling, a word and on; else as a question"""
        fact = max(Q.FLOOR_FACTS, key=lambda k: probs.get(k, 0.0))
        after = "finish_first" if "finish_first" in criteria else "yield"
        if fact == "stop":
            return "yield" if probs.get("stop", 0.0) >= yield_p else after
        if fact == "question":
            return "aside" if "aside" in criteria else after
        if fact == "backtalk":
            return "overrule" if "overrule" in criteria else "aside" if "aside" in criteria else after
        return "carry_on"

    def decided(self, s, answers, probs, ctx) -> str:
        """The policy's choice; and, when the judge answered nothing at all, what the deployment says instead."""
        if ctx.get("facts"):
            return self.fact_action(probs, ctx["criteria"], ctx["pace"].yield_p) if probs else no_answer()
        action = self.choose(s, answers, "floor", ctx) or "carry_on"
        return no_answer() if not probs and action == "carry_on" else action

    async def apply(self, s, answers, ctx):
        candidate = s.utt
        if candidate is not None:
            await s._wait_for_voice_identity(candidate, continue_until_verdict=True)
            if s.utt is not candidate or ctx.get("gen", s.gen) != s.gen:
                return
        probs = P(answers, "floor")
        elsewhere = bool(s._someone_else()) or s.said_elsewhere(answers)
        if ctx.get("early"):                                # on words not closed yet: only a user who needs the floor
            action = None if elsewhere else self.split_stop(s, probs, self.decided(s, answers, probs, ctx), ctx)
            if action == "yield":                           # stops the line now; the rest is decided when the words close
                if s._called_floor_protected():
                    await s.send(type="decision", what="floor", action="carry_on", early=True,
                                 probs=probs, shielded=True)
                    return
                await s.send(type="decision", what="floor", action=action, early=True, probs=probs)
                await s._stop_line()
            return
        if elsewhere:
            await s.send(type="decision", what="floor", action="carry_on", probs=probs)
            await s._not_for_me(s._someone_else() or "jev")
            return
        action = self.decided(s, answers, probs, ctx)
        if action == "elsewhere":                           # drawn but not the likeliest: not enough to treat as an aside
            action = "carry_on"
        action = self.split_stop(s, probs, action, ctx)
        if action == "yield" and s._called_floor_protected():
            await s.send(type="decision", what="floor", action="carry_on", probs=probs, shielded=True)
            return
        await s.send(type="decision", what="floor", action=action, probs=probs)
        if action == "carry_on":
            if s.speaking and s.utt is not None:            # said over a line that goes on: into the call's record at once
                over = s.ledger.said_over(s.utt.text, s.utt)   # (not a turn to answer, unless the line ends right
                s.last_over = (over, time.monotonic())         # after: Session._answer_tail_words)
                s.utt, s.judged = None, None
            elif s.utt is not None:
                s.utt.over_ms = s.utt.over_ask_at = 0
        elif action == "finish_first":
            if s.utt is not None:
                s.utt.over_ms = s.utt.over_ask_at = 0
            s.finishing = s.gen                             # ... and no more of this reply is written (Session.respond)
            await s.send(type="finish_line", gen=s.gen)     # the queued lines are dropped; their turn comes after
        elif action == "yield":
            await s._stop_line()                            # the utterance goes on and is answered when it ends
        else:                                               # overrule / aside / jump_in: a word now
            await s._stop_line()
            if action in ("overrule", "jump_in"):
                s.moved_gen, s.last_move = s.gen, time.monotonic()
            await s.respond(action)


FLOOR = Floor()
