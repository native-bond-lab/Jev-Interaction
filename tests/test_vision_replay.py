"""Tests for offline replay (`jev-interaction replay --purpose vision|turn`) on recorded video calls."""
from __future__ import annotations

import asyncio
import io
import time

import pytest
from PIL import Image

from jev_interaction import replay as R
from jev_interaction.adapters.base import Segment
from jev_interaction.recorder import Recorder
from jev_interaction.testing import FakeJudge, FakeVisionObserver, scripted_session
from jev_interaction.vision import VisionResult


def _jpeg(bg: int = 40, *, box: tuple[int, int, int, int] | None = None, box_color: int = 230) -> bytes:
    im = Image.new("RGB", (160, 90), (bg, bg, bg))
    if box is not None:
        x0, y0, x1, y1 = box
        for x in range(x0, x1):
            for y in range(y0, y1):
                im.putpixel((x, y), (box_color, box_color, box_color))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=80)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_replay_vision_and_turn_records_handle_dict_state_and_edits(tmp_path):
    observer = FakeVisionObserver([VisionResult(status="observed", observation="The user holds up a yellow mug.")])
    session, _, _ = scripted_session(
        {
            "intent": {"show": 0.9, "change": 0.05, "incidental": 0.05},
            "link": {"connected": 0.9, "separate": 0.1},
            "value": {"useful": 0.9, "redundant": 0.1},
            "response": {"speak": 0.85, "hold": 0.1, "blend": 0.03, "ignore": 0.02},
            "strategy": {"share": 0.85, "none": 0.15},
            "done": {"finished": 0.95, "continuing": 0.05},
            "vision": {"inspect": 0.9, "relate": 0.05, "talk": 0.05},
            "evidence": {"enough": 0.85, "focus": 0.1, "skip": 0.05},
        },
        vision=observer,
    )
    log_path = tmp_path / "video-call.jsonl"
    session.rec = Recorder(log_path)

    # 1) Trigger a proactive vision judgement
    still = _jpeg(40)
    moved = _jpeg(40, box=(20, 10, 130, 80), box_color=230)
    t0 = time.monotonic() - 1.5
    session.camera_buffer.push(still, now=t0)
    session.camera_buffer.push(still, now=t0 + 0.25)
    session.camera_buffer.push(moved, now=t0 + 0.50)
    session.camera_buffer.push(moved, now=t0 + 1.40)
    session._vision_epoch = session.camera_buffer.current()
    await session._watch_camera(time.monotonic())
    await asyncio.sleep(0.1)

    # 2) Trigger a turn judgement carrying visual questions
    session._open_utterance()
    await session.on_segment(Segment("What color is this?"))
    await asyncio.sleep(0.05)
    session.rec.close()

    # Replay --purpose vision with a candidate judge that flips response speak -> hold and edits wording
    edited_purposes: list[str] = []

    def edit(purpose: str, qs: dict) -> dict:
        edited_purposes.append(purpose)
        return {**qs, "response": {**qs["response"], "instructions": qs["response"]["instructions"] + " (edited)"}}

    vision_entries = list(R.records([log_path], "vision"))
    assert len(vision_entries) == 1
    candidate = FakeJudge({
        "intent": {"show": 0.9, "change": 0.05, "incidental": 0.05},
        "link": {"connected": 0.9, "separate": 0.1},
        "value": {"useful": 0.9, "redundant": 0.1},
        "response": {"hold": 0.8, "speak": 0.1, "blend": 0.05, "ignore": 0.05},
        "strategy": {"share": 0.85, "none": 0.15},
    })
    lines: list[str] = []
    compared, flips = await R.replay(candidate, vision_entries, edit=edit, out=lines.append)
    assert edited_purposes == ["vision"]
    assert compared == 5 and flips == 1
    assert any("FLIP response: speak -> hold" in line and "yellow mug" in line for line in lines)

    # Replay --purpose turn with dict state also reports visual choice flips without crashing
    turn_entries = list(R.records([log_path], "turn"))
    assert len(turn_entries) == 1
    candidate_turn = FakeJudge({
        "done": {"finished": 0.95, "continuing": 0.05},
        "vision": {"talk": 0.85, "inspect": 0.1, "relate": 0.05},
        "evidence": {"focus": 0.85, "enough": 0.1, "skip": 0.05},
    })
    turn_lines: list[str] = []
    t_compared, t_flips = await R.replay(candidate_turn, turn_entries, out=turn_lines.append)
    assert t_compared >= 3 and t_flips == 2
    assert any("FLIP vision: inspect -> talk" in line and "What color is this?" in line for line in turn_lines)
