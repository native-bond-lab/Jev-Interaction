"""Jev visual attention policy, evidence actions, and explicit visual-request fallback.

Design:
- Unified evidence policy (`evidence_action`) shared between spoken user turns (`look` + `focus`)
  and proactive camera updates (`attention` + `visual-strategy` + optional `focus`).
- Conservative proactive decision logic (`decide_glimpse`) returning `vision_use` (`ignore`, `hold`,
  `blend`, `speak`), optional `vision_strategy` (`answer`, `play`, `callback`, `share`, `space`),
  and optional `vision_action` (`focus`) for a single bounded closer-look pass.
- Short-phrase `explicit_look()` fallback when the turn timer commits before Jev finishes.
"""
from __future__ import annotations

from ..judge.client import probs as P
from .prompts import prompt_json

EXPLICIT_LOOK_PHRASES = frozenset((
    "what am i holding",
    "what am i wearing",
    "what am i doing",
    "look at me",
    "look at this",
    "can you see me",
    "did you see that",
    "你看我在做什么",
    "你看我在干嘛",
    "你能看到我吗",
    "我手里拿的是什么",
    "我在干嘛",
))

VALID_USES = frozenset(("ignore", "hold", "blend", "speak"))
VALID_STRATEGIES = frozenset(("answer", "play", "callback", "share"))


def _choice(answers: dict, key: str) -> str:
    entry = answers.get(key)
    if not isinstance(entry, dict):
        return ""
    if entry.get("choice"):
        return str(entry["choice"])
    ps = P(answers, key)
    return max(ps, key=ps.get) if ps else ""


def explicit_look(text: str) -> bool:
    """Exact short-phrase fallback for explicit visual requests when a turn commits before Jev returns."""
    t = (text or "").strip().lower().rstrip("?!.。？！ ")
    if t.startswith("i mean, "):
        t = t[len("i mean, "):]
    return t in EXPLICIT_LOOK_PHRASES


def look_question() -> dict:
    return prompt_json("look")


def focus_question() -> dict:
    return prompt_json("focus")


def attention_questions(*, needs_detail: bool = False, action_kind: str = "") -> dict:
    """Build the Jev question bundle for evaluating a proactive camera glimpse."""
    questions = prompt_json("attention")
    questions["strategy"] = prompt_json("visual-strategy")
    if action_kind:
        questions["reaction"] = prompt_json("whistle-reaction" if action_kind == "whistle" else "action-reaction")
    if needs_detail:
        questions["evidence"] = focus_question()
    return questions


def visual_floor_question() -> dict:
    return prompt_json("visual-floor")


def camera_invitation_question() -> dict:
    return prompt_json("camera-invitation")


def idle_choice_question() -> dict:
    return prompt_json("idle-choice")


def action_turn_question() -> dict:
    return prompt_json("action-turn")


def visual_move(strategy: str) -> str:
    """Responder cue for a chosen visual strategy (`answer`, `play`, `callback`, `share`), or empty string."""
    if strategy not in VALID_STRATEGIES:
        return ""
    return str(prompt_json("visual-moves").get(strategy) or "")


def evidence_action(
    *,
    camera: bool,
    answers: dict,
    has_candidate: bool = False,
    glimpse: bool = False,
    needs_detail: bool = False,
) -> str:
    """Unified evidence acquisition policy for both spoken turns and proactive camera glimpses."""
    if not camera:
        return "none"
    decision = _choice(answers, "evidence")
    if glimpse:
        return "focus" if needs_detail and decision == "focus" else "use"
    intent = _choice(answers, "vision")
    if intent == "relate":
        return "history"
    if intent == "inspect":
        return "reuse" if decision == "enough" and has_candidate else "focus"
    return "none"


def decide_glimpse(
    answers: dict,
    *,
    needs_detail: bool = False,
    has_character_action: bool = False,
) -> dict[str, str]:
    """Map Jev's glimpse judgements to {vision_use, vision_strategy?, vision_action?}."""
    if not answers:
        return {"vision_use": "hold"}

    reaction = P(answers, "reaction")
    if has_character_action and reaction.get("caught", 0.0) >= 0.8:
        return {"vision_use": "speak", "vision_strategy": "callback"}

    strategy = _choice(answers, "strategy")
    if strategy == "space":
        return {"vision_use": "hold", "vision_strategy": "space"}

    confidence = P(answers, "strategy")
    intent = _choice(answers, "intent")
    link = _choice(answers, "link")
    value = _choice(answers, "value")
    use = _choice(answers, "response")

    # A subtle but clear answer or callback can be physically incidental; still consults the floor judge later.
    if (
        not needs_detail
        and link == "connected"
        and (
            (strategy == "answer" and confidence.get("answer", 0.0) >= 0.85)
            or (has_character_action and strategy == "callback" and confidence.get("callback", 0.0) >= 0.7)
        )
    ):
        return {"vision_use": "speak", "vision_strategy": strategy}

    if intent == "incidental" or value == "redundant":
        use = "ignore"
    elif use not in VALID_USES or value != "useful":
        use = "hold"
    elif use == "speak" and intent not in ("show", "change"):
        use = "hold"
    elif use == "blend" and link != "connected":
        use = "hold"

    # An intentional social cue is a reason to ask for the floor, never permission to interrupt.
    invited = strategy in VALID_STRATEGIES and intent == "show"
    if invited and value == "useful" and (use == "blend" or (strategy == "answer" and link == "connected")):
        use = "speak"

    if (
        (invited or (use != "ignore" and value == "useful"))
        and intent in ("show", "change")
        and (intent == "show" or link == "connected")
        and evidence_action(camera=True, answers=answers, glimpse=True, needs_detail=needs_detail) == "focus"
    ):
        return {"vision_use": "hold", "vision_action": "focus"}

    if use in ("blend", "speak") and strategy in VALID_STRATEGIES:
        return {"vision_use": use, "vision_strategy": strategy}
    return {"vision_use": use}
