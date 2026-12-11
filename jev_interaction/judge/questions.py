"""The interaction decisions, each a plain-language multiple-choice question for Jev.

Adding a behaviour is adding a question here and a module in decisions/ that asks it; changing one is editing its
words and re-asking recorded moments (`jev-interaction replay`). Which choices are offered can depend on the pace. `name` is the
agent's short name.

    when                                   question    choices
    the user pauses while talking          turn        done (finished / continuing); one yes/no fact per pace
                                           listen      due / fits / quiet / answer_due
    both talk at once                      floor       carry_on / yield / finish_first / overrule / jump_in / aside
    the user talks, the agent leads        spar        sparring / telling (a fact; cutting in follows from it)
    quiet since the agent's last line      quiet       small facts (decisions/quiet.py), not one question
    someone else can be put on the line    who         stay / one of the others (rides in the turn request)
"""
from __future__ import annotations

import re

# what a real "no" is: about what the user wants to happen, never about tone or swearing
REAL_NO = ("they want what is happening to end: they tell the agent to stop, quit or leave them alone, or say they do not "
           "want this; anger, swearing, arguing, refusing a request or venting are the user still in the conversation")


def done(name: str) -> dict:
    return {"type": "choice", "instructions": "Has the user finished speaking for now?", "criteria": {
        "finished": f"the user has said their piece for now and is waiting for {name}",
        "continuing": "the user is mid-thought: pausing to breathe or think, and will go on"}}


def asked_quiet(name: str) -> dict:
    """Not a pause: they are asking for the silence itself. Asked in the turn request, beside the rest, so a word Jev
    reads costs no extra round trip; the engine's own word list (Session.quiet_words) is the fast, free path."""
    return {"type": "choice", "instructions": (
        f"Look only at `user_last_words`. Is the user asking {name} to stop talking, to be quiet, to leave them alone, "
        "or saying they are busy and do not want to be interrupted?"), "criteria": {
        "quiet": "yes: be quiet, stop talking, don't interrupt, I'm busy, leave me alone, hush",
        "not_quiet": "no: anything else, a pause to think included"}}


def asked_quiet_p(answers: dict) -> float:
    """p(they asked for quiet) from a turn answer: the question under its name, and under the reversed twin when the
    judge was given both (judge/bailian.py)."""
    ps = [(answers.get(k) or {}).get("probabilities", {}).get("quiet") for k in ("asked_quiet", "asked_quiet__r") if k in answers]
    ps = [p for p in ps if p is not None]
    return sum(ps) / len(ps) if ps else 0.0


PACE = "pace_"      # a pace's own question is asked under this and its name: pace_patient, pace_narrate, ...


def pace_facts(paces: dict[str, str], base: str) -> dict:
    """Which pace the call is in, asked as one yes/no fact for each pace but the one a call starts in (`base`): is this
    what is going on right now, or what the user has just asked for? The fact is the pace's own description, so a pace
    you add is asked the same way. Each goes out with its options in both orders. The state must carry
    `user_latest_words` (judge/state.py: with_last_words).

    Asked as one question with every pace as a choice (`turn` below), Jev kept the pace a call was in: it was right on
    81% of the written moments and 71% of those kept apart, missing most calls for a story and most games. As facts,
    100% on both, and on 18 moments of staying in a pace and leaving it (tools/judge_bench.py --decisions)."""
    out = {}
    for name, description in paces.items():
        if name != base:
            q = {"type": "choice", "instructions": (
                "Look at `user_latest_words` and the recent call. Is this what is going on right now, or what the user has "
                f"just asked for? {description[:1].upper() + description[1:]}."), "criteria": {
                "yes": "yes: that is going on, or the user has just asked for it",
                "no": "no: something else is going on, or the user has just moved on from it"}}
            out[PACE + name] = q
            out[PACE + name + "__r"] = {**q, "criteria": dict(reversed(list(q["criteria"].items())))}
    return out


def pace_probs(answers: dict, paces, base: str) -> dict[str, float]:
    """How likely each pace is, from the facts (the two orders already merged): each pace as its own "yes", the base
    pace as none of them being so, the whole made to sum to one (timing is blended by these). {} when none was answered."""
    yes = {name: (answers.get(PACE + name) or {}).get("probabilities", {}).get("yes") for name in paces if name != base}
    yes = {k: v for k, v in yes.items() if v is not None}
    if not yes:
        return {}
    none = 1.0
    for v in yes.values():
        none *= 1 - v
    total = none + sum(yes.values())
    return {base: none / total, **{k: v / total for k, v in yes.items()}}


def turn(name: str, pace: str, paces: dict[str, str], opening: bool = False) -> dict:
    """The turn request as it was asked until 0.3, the pace as one question: kept so logs recorded with it can be
    replayed. The engine asks `done` and `pace_facts`."""
    lead = (f"The call is in the {pace} pace now. A pace is who holds the floor and how turns go, not the topic. Which pace "
            f"fits what is happening now? Keep {pace} if the last lines still fit it; one line's mood alone does not change it.")
    if opening:
        lead += " The call has only just begun: it stays as it is unless the user plainly asks for something else."
    return {
        "done": {"type": "choice", "instructions": "Has the user finished speaking for now?", "criteria": {
            "finished": f"the user has said their piece for now and is waiting for {name}",
            "continuing": "the user is mid-thought: pausing to breathe or think, and will go on"}},
        "pace": {"type": "choice", "instructions": lead, "criteria": dict(paces)},
    }


LAST_WORDS = "Look only at `user_latest_words`. Is that a complete utterance, or is it cut off mid-sentence?"
WHOLE = "a complete sentence, question or request: nothing is missing"
CUT_OFF = "cut off: the sentence is left hanging and needs more words to make sense"


def last_words() -> dict:
    """ "Have they finished" put as a question about the user's own words (Config.turn_question = "last_words", with the
    state from judge/state.py `with_last_words`). It is asked twice in the one request, the options in both orders: a
    judge that leans to whichever option comes first cancels out when the two answers are averaged (`finished`).
    The wording is measured, not tidied: on one judge a few changed words in the options moved the result by twenty
    points. Run tools/judge_bench.py --last-words before and after any edit."""
    return {"done": {"type": "choice", "instructions": LAST_WORDS, "criteria": {"finished": WHOLE, "continuing": CUT_OFF}},
            "done_again": {"type": "choice", "instructions": LAST_WORDS, "criteria": {"continuing": CUT_OFF, "finished": WHOLE}}}


def finished(answers: dict) -> float:
    """p(the user has finished) from a turn answer: `done`, averaged with `done_again` when that was asked too."""
    ps = [(answers.get(k) or {}).get("probabilities", {}).get("finished") for k in ("done", "done_again") if k in answers]
    ps = [p for p in ps if p is not None]
    return sum(ps) / len(ps) if ps else 0.0


def kind(name: str) -> dict:
    """Who the words are for. Asked only when "not said to me" is offered (Config.not_for_me): decisions/turn.py adds
    the `elsewhere` choice to it. Without that choice nothing reads the answer, so the question is not sent."""
    return {"type": "choice", "instructions": f"What does the user's latest sound or words ask of {name}?", "criteria": {
        "reply": f"it is addressed to {name} and asks for words back",
        "sound": "a sound or filler along the way; a voice response or none is enough"}}


def listen(name: str) -> dict:
    """Only the moment is asked: whether something from the agent belongs here. What it is (a sound, a word said back,
    a count the user asked for) is the responder's to write from the same record."""
    return {"type": "choice", "instructions": (
        f"The user has the floor and {name} is listening. People on the phone let things slip in while the other talks: a "
        "sound that says go on, a reaction, a word of theirs picked up, a piece said back, something the other asked them "
        f"to say when a certain thing comes up. Is this a moment for {name} to put something in, given what the user has "
        f"just said, what they asked for earlier in the call, what {name} has already put in, and who {name} is? Or does "
        "what the user just said call for an answer, so that slipping something in would be wrong?"), "criteria": {
        "due": (f"something from {name} is expected right here and would be missed: earlier in the call they asked {name} to "
                "say something each time a certain thing comes up while they talk (count it, call it out, mark it) and it has "
                "just come up in their last words (the words that make the request are not a case of it), or they are "
                "handing something over piece by piece (items of a list, a "
                f"number in groups, an address, steps) and a piece has just landed; {name} has not put anything in for it yet"),
        "fits": (f"a spot where a listener like {name} might let a small sound or a word slip in to show they are there; "
                 "nothing is lost without it"),
        "quiet": (f"{name} stays silent here: they are in full flow, {name} has only just put something in, they asked "
                  f"{name} to say nothing else while they talk, or {name} is the kind who listens without a sound"),
        "answer_due": "they have asked something or are waiting for a reply: an answer, when they finish"}}


def listen_facts(name: str) -> dict:
    """A listening sound that could be left out, asked as facts about the user's words (as our product asks it): a sound
    belongs at a point a listener reacts to, and where they have stopped partway through a thought and are looking for
    how to go on. Asked only "point or middle", a halting sentence was the middle, and a long hesitant talk got a
    quarter of the sounds it had before. What the sound is stays the responder's."""
    return {
        "listen_asks": {"type": "choice", "instructions": "Look only at what the user is saying right now. Is it a question or a "
                        f"request to {name} that waits for an answer, or are they telling something?", "criteria": {
                            "asks": f"a question or a request to {name}: it wants an answer when they finish",
                            "tells": "they are telling something: a story, an account, a feeling, a list"}},
        "listen_point": {"type": "choice", "instructions": "Where is the user in what they are saying, at this very moment?",
                         "criteria": {
                             "point": ("they have just reached a point a listener reacts to: the gist of what they are telling, "
                                       "something funny, sad, surprising or intimate"),
                             "searching": ("they have stopped partway through a thought and are looking for how to go on: a "
                                           "sentence left open, a trailing-off, a pause after a few words; a small sound from "
                                           "the listener tells them there is no hurry"),
                             "flowing": ("they are in full flow: the words are coming, and nothing in them waits for a sign "
                                         "from the listener")}}}


def listen_sound_p(answers: dict, paused: bool) -> float:
    """How sure it is that a listening sound belongs here: a point reached or a thought left hanging, and nothing asked
    that waits for an answer. A hanging thought counts only while they are quiet: "Um, I think..." is searching while
    the voice still goes, and a sound there lands on their next words."""
    def p(q, c):
        return ((answers.get(q) or {}).get("probabilities") or {}).get(c, 0.0)
    here = p("listen_point", "point") + (p("listen_point", "searching") if paused else 0.0)
    return round(min(1.0, here) * (1 - p("listen_asks", "asks")), 4)


def who(name: str, cast: dict[str, tuple[str, str]]) -> dict:
    """`cast`: the others who can be put on this line, id -> (name, what they are for)."""
    listed = "; ".join(f"{n} ({task})" for n, task in cast.values())
    criteria = {"stay": (f"the user is talking with {name} and wants to go on with {name}; naming or talking about someone "
                         "else is not asking for them")}
    for pid, (n, _) in cast.items():
        criteria[pid] = f"the user asks for {n} to come on the line now, in {name}'s place"
    return {"type": "choice", "instructions": (
        f"{name} is on the line. Others can be put on it in {name}'s place: {listed}. In what the user has just said, are "
        f"they asking for one of them now?"), "criteria": criteria}


def floor_criteria(name: str, *, finish: bool, overrule: bool, aside: bool, jump: bool) -> dict:
    c = {"carry_on": f"the user is reacting, agreeing, laughing or playing along with {name}; {name} carries on",
         "yield": (f"the user needs the floor now: asking {name} to stop or wait ({REAL_NO}), bringing a question or a "
                   f"remark of their own, or a change of subject; {name} stops mid-sentence and listens")}
    if finish:
        c["finish_first"] = (f"the user is fine with {name} finishing the sentence it is on before they are answered "
                             f"('go on', 'finish that', 'say the rest', '你先把这句说完'): {name} finishes it, then answers")
    if overrule:
        c["overrule"] = (f"the user talks back inside the scene, not asking for anything different and not a real no; {name}, "
                         "who holds the floor here, takes it back, then goes on")
    if jump:
        c["jump_in"] = (f"what they broke in with lights {name} up and cannot wait: a thing they turn out to share, news, a laugh "
                        f"at the same thing; {name} drops the line and reacts at once in a few excited words")
    if aside:
        c["carry_on"] = f"the user only makes listening sounds or one-word reactions; {name} carries on telling"
        c["aside"] = f"the user comments or asks about what {name} is telling; {name} answers in a word or two, then goes on"
    return c


def addressed(name: str) -> dict:
    """Who the words are for (Config.not_for_me; always asked beside the user all day, where the microphone hears the
    room). A fact of its own beside the turn and floor questions: decided `someone_else` at Config.elsewhere_min, the
    words are not answered and not kept. The state says what the voiceprint made of the voice, when there is one."""
    return {"type": "choice", "instructions": (
        f"{name} listens through an open microphone in a room where the user also talks with other people and other "
        f"people talk. Look at the latest words and, if given, `voice_check`. Who are they said to?"), "criteria": {
        "agent": (f"to {name}, or they may well be: they go on from the conversation with {name}, ask or tell {name} "
                  "something, or nothing shows they are meant for anyone else"),
        "someone_else": (f"not to {name}: the words call another person by name (any name that is not {name}'s), talk "
                         f"with someone about a matter {name} was never part of, belong to another call, or come in "
                         "another person's voice")}}


def elsewhere(name: str) -> str:
    """The "not said to me" choice (Config.not_for_me), offered in the turn and floor questions."""
    return (f"the words are not meant for {name}: the user is talking to someone else in the room (often by name), or it is "
            f"another voice in the background; {name} carries on as if nothing was said to them")


FILLERS = re.compile(r"(?:ah+|a+h|oh+|uh+|um+|mm+|hm+|mhm|ha+|he+|yeah|嗯|啊|哦|噢|唔|呃|哈|呀|嘿)", re.I)


def only_a_sound(text: str) -> bool:
    """The recognizer put letters to it and none of them are words ("Mm-hmm.", "嗯", "Um...", "Haha.")."""
    letters = re.sub(r"[\W_]+", "", (text or "").lower())
    return bool(letters) and not FILLERS.sub("", letters)


def sound(name: str) -> dict:
    """The user's utterance is only a sound (`only_a_sound`), asked with the turn questions, as our product does: a
    filler goes to Jev, not to a rule or a clock. `done` does not tell a reply from a hesitation (on moments cut from a
    real call it gave "Um..." after a question 0.59-0.70 and "Mm-hmm." after one 0.69-0.79); this fact gave the replies
    reply 0.62-0.94 and the hesitations starting 0.65-0.94. The agent takes the sound up when `reply` reaches
    Config.sound_reply_min, and otherwise goes on listening."""
    return {"type": "choice", "instructions": (
        f"The user has made only a short sound, no words. Coming right after {name}'s last line, what is it?"),
        "criteria": {
            "reply": (f"their reply to {name}: it answers, agrees, reacts or shows a feeling about what {name} just said, "
                      f"and now they wait for {name}"),
            "starting": ("the start of something they are about to say: a hesitation or a thinking sound (um, uh, a "
                         "drawn-out mm), and they will go on"),
            "passing": f"not meant for {name}: a cough, a sigh to themselves, a sound at something else on their end"}}


FLOOR_FACTS = ("reaction", "stop", "question", "backtalk")


def floor_facts(name: str) -> dict:
    """Both talk at once, as one fact: what the user's words over the line are (Config.floor_facts). Four answers that
    do not overlap and leave nothing out; the engine takes the likeliest, and the pace turns it into the one thing done
    (decisions/floor.py). The question it stands in for mixes facts and actions, each action with its own line: words
    that reached none of them were left unanswered while the agent talked on ("喂喂喂" over a story: carry_on 0.78).
    The state is sent as an object, with the words in `user_words_over_it` and the line in `agent_line`."""
    return {"type": "choice", "instructions": (
        f"Look only at `user_words_over_it`, what the user said while {name} was talking (`agent_line`). What is it?"),
        "criteria": {
            "reaction": "a listening sound or a reaction that needs no answer: mm, yes, right, ok, a laugh, a gasp, playing along",
            "stop": (f"the user wants {name} to stop: asks {name} to stop or wait, a real no ({REAL_NO}), or asks for something "
                     "else: a different kind of talk, another subject, to take the lead themselves"),
            "question": (f"something of the user's own that wants an answer from {name}: a question, an answer to what {name} "
                         "asked, news, a remark about what is being said, calling for their attention"),
            "backtalk": ("talking back inside the play: teasing, a dare, cheeky back-talk, a protest that is part of it; not "
                         "asking for anything different and not a real no")}}


def floor(name: str, criteria: dict) -> dict:
    return {"type": "choice", "instructions": f"Both are talking at once. What is the user doing, and what does {name} do?",
            "criteria": criteria}


SPARRING = "Look only at `user_words_so_far`, what the user is saying right now. What are they doing?"


def sparring() -> dict:
    """What the user's words are doing, asked in a pace that cuts in (decisions/cut_in.py): a fact about the words,
    put to the field they are in (the state is sent as an object with `user_words_so_far`). Whether the agent then
    cuts in is the pace's and the policy's, not the judge's. Asked as "does the agent cut in now?" (`cut_in` below),
    Jev ranked the written moments right but sat under one half on most of them: 69% right. As this fact, 94% on the
    moments it was worded on and 100% on the ones kept apart (tools/judge_bench.py --decisions)."""
    return {"type": "choice", "instructions": SPARRING, "criteria": {
        "sparring": ("teasing, taunting, boasting or daring the agent, or going round in circles with nothing new: "
                     "it invites the agent to come back at them"),
        "telling": "telling the agent something, asking something, or wanting what is happening to stop: it has to be heard out"}}


def cut_in(name: str) -> dict:
    """The cut-in as it was asked until 0.3: kept so logs recorded with it can be replayed. The engine asks `sparring`."""
    return {"type": "choice", "instructions": f"The user is still talking and {name} is quiet. Does {name} cut in now?", "criteria": {
        "cut_in": f"{name}, who holds the floor here, cuts in over them now: they are rambling, provoking, or it is the moment to take over",
        "let_finish": f"{name} lets them finish: they are telling something, asking something, or saying a real no ({REAL_NO})"}}


def quiet(name: str, pace: str) -> dict:
    """The quiet as one question, as it was asked until 0.3: kept so logs recorded with it can be replayed. The engine
    now asks facts and maps them (decisions/quiet.py)."""
    return {"type": "choice", "instructions": (
        f"It has been quiet on the line since {name}'s last line. The call is in the {pace} pace. Would {name}, being who they "
        f"are, say something now, or let the quiet be? If the last line asked the user something, the quiet is theirs; if it was "
        "a statement or a story, a pause is where people pick their own thread up. After a long quiet a person on the phone "
        "checks whether the other is still there, and after checking with no answer, or when the call has plainly ended, hangs up."),
        "criteria": {
            "go_on": f"{name} picks the thread up now: adds to what they said or brings up something new",
            "check": f"{name} checks on them: are you there, are you all right, in a few words",
            "wait": f"{name} lets the quiet be: the user is answering in their own time, thinking or busy, or it is too soon",
            "hang_up": f"{name} says goodbye and ends the call: the user has gone, or the call has reached its end"}}
