"""Proactive camera glimpse judgement: should a new visual observation be ignored, held, blended, spoken, or refocused?

Follows the same helper-decision pattern as `decisions/remark.py` and `decisions/report.py`: builds a self-contained
state dict and Jev question bundle recorded under `purpose="vision"` so recorded calls can be re-evaluated offline
with `jev-interaction replay runs/call-*.jsonl --purpose vision`.
"""
from __future__ import annotations

from ..judge import bailian as B
from ..vision import attention_questions, decide_glimpse


def questions(*, needs_detail: bool = False, action_kind: str = "") -> dict:
    """Build the Jev question bundle for evaluating a proactive camera glimpse."""
    return attention_questions(needs_detail=needs_detail, action_kind=action_kind)


def state(session, observation: str, *, action: dict | None = None) -> dict:
    """Build the replayable Jev state for a proactive camera glimpse (text-only, never raw images)."""
    last_agent = session.ledger.last_agent()
    payload = {
        "recent_call": (
            session.ledger.recent_text(session.p.short, session.cfg.judge_turns, session.cfg.judge_turn_chars)
            or "(the call just started)"
        ),
        "timeline": session.camera_timeline.recent(session.ledger.clock(), session.ledger.turns),
        "new_glimpse": observation,
        "speaking": session.speaking or session.generating,
        "agent_last_line": (last_agent.text or "")[:300] if last_agent else "",
    }
    if action is not None:
        payload["character_action"] = action
    return payload


def decide(answers: dict, *, needs_detail: bool = False, has_character_action: bool = False) -> dict[str, str]:
    """Map Jev's glimpse answers to {vision_use, vision_strategy?, vision_action?}."""
    return decide_glimpse(
        B.merge(answers),
        needs_detail=needs_detail,
        has_character_action=has_character_action,
    )
