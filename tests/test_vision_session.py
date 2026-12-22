"""End-to-end scripted Session tests for call vision and idle CharacterAction."""
from __future__ import annotations

import asyncio
import io
import json
import time

import pytest
from PIL import Image

from jev_interaction.adapters.base import Segment
from jev_interaction.testing import FakeVisionObserver, scripted_session
from jev_interaction.vision import VisionResult


def _jpeg(bg: int = 70, *, box: tuple[int, int, int, int] | None = None, box_color: int = 230) -> bytes:
    im = Image.new("RGB", (160, 90), (bg, bg, bg))
    if box is not None:
        x0, y0, x1, y1 = box
        for x in range(x0, x1):
            for y in range(y0, y1):
                im.putpixel((x, y), (box_color, box_color, box_color))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def _seed_camera(session, jpeg: bytes, *, count: int = 4) -> None:
    """Push frames spaced by 250 ms into the session's FrameBuffer using monotonic offsets."""
    base = time.monotonic() - count * 0.25
    for i in range(count):
        session.camera_buffer.push(jpeg, now=base + i * 0.25)
    session._vision_epoch = session.camera_buffer.current()


@pytest.mark.asyncio
async def test_passive_focused_look_and_ephemeral_ledger_hygiene():
    observer = FakeVisionObserver([VisionResult(status="observed", observation="The user holds up a blue mug.")])
    session, events, _ = scripted_session(
        {
            "done": {"finished": 0.95, "continuing": 0.05},
            "vision": {"inspect": 0.92, "relate": 0.04, "talk": 0.04},
        },
        vision=observer,
    )
    _seed_camera(session, _jpeg(80))

    session._open_utterance()
    await session.on_segment(Segment("What am I holding?"))
    await asyncio.sleep(0.05)
    assert session._vision_plan == "focus"

    await session.respond("spoke")
    assert len(observer.seen) == 1
    assert observer.seen[0].question == "What am I holding?"
    assert 1 <= len(observer.seen[0].frames) <= 9

    # Responder received the camera framing and ephemeral JSON record
    sent = session.llm.seen[-1]
    assert "They have shared their camera." in sent[0]["content"]
    assert '"observation": "The user holds up a blue mug."' in sent[-1]["content"]

    # Ledger must NOT persist the ephemeral JSON camera record
    for turn in session.ledger.turns:
        assert "The user holds up a blue mug." not in turn.text
        assert "The user holds up a blue mug." not in turn.data_line


@pytest.mark.asyncio
async def test_fresh_observation_reuse_vs_scene_revision_invalidation():
    observer = FakeVisionObserver([VisionResult(status="observed", observation="The user now holds a notebook.")])
    session, _, _ = scripted_session(
        {
            "done": {"finished": 0.95, "continuing": 0.05},
            "vision": {"inspect": 0.95, "relate": 0.03, "talk": 0.02},
            "evidence": {"enough": 0.9, "focus": 0.05, "skip": 0.05},
        },
        vision=observer,
    )
    still = _jpeg(60)
    _seed_camera(session, still)
    _, latest = session.camera_buffer.latest()
    session.camera_timeline.remember(
        session.ledger.clock(),
        "The user is holding a ceramic cup.",
        "hold",
        revision=latest.revision,
        now=session.ledger.clock(),
    )

    # First ask: scene unchanged and < 4 s old -> reuses observation with zero VLM calls
    session._open_utterance()
    await session.on_segment(Segment("What am I holding?"))
    await asyncio.sleep(0.05)
    assert session._vision_plan == "reuse"
    await session.respond("spoke")
    assert len(observer.seen) == 0
    assert "The user is holding a ceramic cup." in session.llm.seen[-1][-1]["content"]
    await session.on_client({"type": "playback", "state": "idle", "gen": session.gen})

    # Second ask: scene revision bumps -> commit-time recheck forces fresh focus call
    changed = _jpeg(60, box=(20, 10, 140, 80), box_color=230)
    assert session.camera_buffer.push(changed, now=time.monotonic())
    session._open_utterance()
    await session.on_segment(Segment("What am I holding?"))
    await asyncio.sleep(0.05)
    await session.respond("spoke")
    assert len(observer.seen) == 1
    assert "The user now holds a notebook." in session.llm.seen[-1][-1]["content"]


@pytest.mark.asyncio
async def test_relate_uses_history_without_calling_observer_and_camera_off_wipes():
    observer = FakeVisionObserver()
    session, _, _ = scripted_session(
        {
            "done": {"finished": 0.95, "continuing": 0.05},
            "vision": {"relate": 0.9, "inspect": 0.05, "talk": 0.05},
        },
        vision=observer,
    )
    _seed_camera(session, _jpeg(90))
    session.camera_timeline.remember(session.ledger.clock(), "The user waved at the camera.", "hold", now=session.ledger.clock())

    session._open_utterance()
    await session.on_segment(Segment("I am testing the camera"))
    await asyncio.sleep(0.05)
    assert session._vision_plan == "history"
    await session.respond("spoke")
    assert len(observer.seen) == 0
    last_msg = session.llm.seen[-1][-1]["content"]
    assert '"use": "relate"' in last_msg
    assert "The user waved at the camera." in last_msg

    # Turning camera off wipes frames and observation history immediately
    session.on_camera_off()
    assert not session.camera_live
    assert session.camera_timeline.events == []


@pytest.mark.asyncio
async def test_proactive_glimpse_refocus_and_visual_gap_speak():
    observer = FakeVisionObserver([
        VisionResult(status="observed", observation="The user holds up a mug with small writing.", needs_detail=True),
        VisionResult(status="observed", observation="The mug reads Good Morning.", needs_detail=False),
    ])
    session, events, _ = scripted_session(
        {
            "intent": {"show": 0.9, "change": 0.05, "incidental": 0.05},
            "link": {"connected": 0.9, "separate": 0.1},
            "value": {"useful": 0.9, "redundant": 0.1},
            "response": {"speak": 0.85, "blend": 0.05, "hold": 0.05, "ignore": 0.05},
            "strategy": {"share": 0.85, "play": 0.05, "answer": 0.05, "callback": 0.02, "space": 0.02, "none": 0.01},
            "evidence": {"focus": 0.9, "enough": 0.05, "skip": 0.05},
            "turn": {"ours": 0.9, "theirs": 0.1},
            "busy": {"not_busy": 0.95, "busy": 0.05},
            "bye": {"going_on": 0.95, "goodbye": 0.05},
            "gone": {"still_there": 0.95, "unanswered": 0.05},
        },
        vision=observer,
    )
    still = _jpeg(40)
    moved = _jpeg(40, box=(20, 10, 130, 80), box_color=230)
    t0 = time.monotonic() - 1.5
    session.camera_buffer.push(still, now=t0)
    session.camera_buffer.push(still, now=t0 + 0.25)
    session.camera_buffer.push(moved, now=t0 + 0.50)
    session.camera_buffer.push(moved, now=t0 + 1.40)
    session._vision_epoch = session.camera_buffer.current()
    session.idle_since = time.monotonic() - 3.0

    # First watch triggers active glimpse -> needs_detail refocus (3 frames) -> speak
    await session._watch_camera(time.monotonic())
    await asyncio.sleep(0.1)
    assert len(observer.seen) == 2
    assert observer.seen[1].focus_context == "The user holds up a mug with small writing."
    assert len(observer.seen[1].frames) <= 3
    assert session._vision_result is not None
    assert session._vision_result.use == "speak"
    assert session._vision_result.strategy == "share"

    # Second watch in natural gap triggers visual-floor check and speaks with strategy cue
    await session._watch_camera(time.monotonic())
    await asyncio.sleep(0.1)
    assert any(e.get("type") == "line" for e in events)
    assert "The mug reads Good Morning." in session.llm.seen[-1][-1]["content"]


@pytest.mark.asyncio
async def test_quiet_presence_and_idle_whistle_character_action():
    # Default config keeps idle micro-actions disabled for non-companion profiles
    default_session, _, _ = scripted_session(vision=FakeVisionObserver([VisionResult(status="present")]))
    _seed_camera(default_session, _jpeg(90))
    assert default_session.can_amuse(12.0) is False

    # A profile can opt in explicitly via YAML extra without enabling globally
    from jev_interaction.profile import Profile
    playful = Profile("Playful", task="Companion.", extra={"vision_idle_actions": True})
    profile_session, _, _ = scripted_session(profile=playful, vision=FakeVisionObserver([VisionResult(status="present")]))
    _seed_camera(profile_session, _jpeg(90))
    assert profile_session.can_amuse(12.0) is True

    observer = FakeVisionObserver([VisionResult(status="present")])
    session, events, _ = scripted_session(
        {
            "turn": {"theirs": 0.9, "ours": 0.1},
            "busy": {"not_busy": 0.9, "busy": 0.1},
            "bye": {"going_on": 0.95, "goodbye": 0.05},
            "gone": {"unanswered": 0.9, "still_there": 0.1},
            "idle": {"whistle": 0.85, "space": 0.05, "normal": 0.1},
            "done": {"finished": 0.9, "continuing": 0.1},
            "action_turn": {"caught": 0.92, "stop": 0.04, "other": 0.04},
        },
        vision=observer,
        vision_idle_actions=True,
    )
    _seed_camera(session, _jpeg(90))
    session.idle_since = time.monotonic() - 12.0

    # Quiet check >= 10 s runs presence_only check and triggers local-PCM whistle (no TTS lines spoken)
    await session.ask("quiet", quiet_s=12.0)
    assert any(r.presence_only for r in observer.seen)
    listen_events = [e for e in events if e.get("type") == "listen" and e.get("action") is True]
    assert len(listen_events) == 1
    action_id = listen_events[0]["id"]
    assert action_id in session.action_audio
    assert session.action_audio[action_id][:4] == b"RIFF"

    # Client reports playback started -> completed
    await session.on_client({"type": "action_playback", "id": action_id, "kind": "whistle", "state": "playing", "duration_ms": 710})
    await session.on_client({"type": "action_playback", "id": action_id, "kind": "whistle", "state": "completed", "duration_ms": 710})

    # User laughs ("Haha.") -> action_turn=caught promotes sound reply and injects after-whistle cue
    session._open_utterance()
    await session.on_segment(Segment("Haha."))
    await asyncio.sleep(0.05)
    assert session.judged is not None and session.judged["finished"] == 1.0
    await session.respond("spoke")
    last_msg = session.llm.seen[-1][-1]["content"]
    assert "brief little whistle" in last_msg
    assert '"reaction": "caught"' in json.dumps(json.loads(last_msg.split("\n")[2])) or '"reaction": "caught"' in last_msg
    # Consumed once used
    assert session.action_snapshot() is None


@pytest.mark.asyncio
async def test_user_speech_interrupts_playing_character_action():
    session, events, _ = scripted_session()
    assert await session.start_character_action("whistle")
    action_id = next(e["id"] for e in events if e.get("type") == "listen" and e.get("action"))
    await session.on_client({"type": "action_playback", "id": action_id, "kind": "whistle", "state": "playing", "duration_ms": 710})

    session.vad.voice = True
    await session.on_audio(b"\x01\x00" * 3200)
    assert any(e.get("type") == "stop_action" and e.get("id") == action_id for e in events)
    assert session.action_snapshot()["user_started_during"] is True


@pytest.mark.asyncio
async def test_camera_opened_welcome_and_observer_timeout_fallback():
    observer = FakeVisionObserver([VisionResult(status="present")])
    session, events, _ = scripted_session(
        {
            "invitation": {"welcome": 0.88, "wait": 0.12},
            "busy": {"not_busy": 0.95, "busy": 0.05},
            "bye": {"going_on": 0.95, "goodbye": 0.05},
        },
        vision=observer,
    )
    _seed_camera(session, _jpeg(95))
    session._vision_epoch = 0  # trigger fresh epoch transition in _watch_camera
    session.idle_since = time.monotonic() - 2.0

    await session._watch_camera(time.monotonic())
    await asyncio.sleep(0.1)
    assert any(e.get("type") == "camera" and e.get("live") is True for e in events)
    assert any(e.get("type") == "decision" and e.get("what") == "vision" and e.get("action") == "welcome" for e in events)
    assert any(e.get("type") == "line" for e in events)
    assert '"use": "opened"' in session.llm.seen[-1][-1]["content"]
    await session.on_client({"type": "playback", "state": "idle", "gen": session.gen})

    # Observer failure during explicit look falls back gracefully to unclear and keeps voice call alive
    class FailingObserver:
        async def observe(self, request):
            raise RuntimeError("vision backend down")

    session.vision = FailingObserver()
    session._open_utterance()
    await session.on_segment(Segment("What am I holding?"))
    await session.respond("spoke")
    assert '"camera": "unclear"' in session.llm.seen[-1][-1]["content"]


@pytest.mark.asyncio
async def test_proactive_vision_records_replayable_judge_entry_without_images(tmp_path):
    from jev_interaction.recorder import Recorder

    observer = FakeVisionObserver([VisionResult(status="observed", observation="The user waves at the camera.")])
    session, _, _ = scripted_session(
        {
            "intent": {"show": 0.9, "change": 0.05, "incidental": 0.05},
            "link": {"connected": 0.9, "separate": 0.1},
            "value": {"useful": 0.9, "redundant": 0.1},
            "response": {"hold": 0.9, "speak": 0.05, "blend": 0.03, "ignore": 0.02},
            "strategy": {"play": 0.85, "none": 0.15},
        },
        vision=observer,
    )
    log_path = tmp_path / "call.jsonl"
    session.rec = Recorder(log_path)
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
    session.rec.close()

    raw_log = log_path.read_text(encoding="utf-8")
    assert "data:image/jpeg" not in raw_log
    records = [json.loads(line) for line in raw_log.splitlines() if line.strip()]
    vision_judges = [r for r in records if r.get("event") == "judge" and r.get("purpose") == "vision"]
    assert len(vision_judges) == 1
    assert vision_judges[0]["state"]["new_glimpse"] == "The user waves at the camera."
    assert "agent_last_line" in vision_judges[0]["state"]
    assert "intent" in vision_judges[0]["questions"]


@pytest.mark.asyncio
async def test_client_buffered_camera_pull_glimpse_and_revision_invalidation():
    import base64

    observer = FakeVisionObserver([
        VisionResult(status="observed", observation="The user holds up a green bottle."),
        VisionResult(status="observed", observation="The user now holds up a pair of glasses."),
    ])
    b64_a = base64.b64encode(_jpeg(80)).decode("ascii")
    b64_b = base64.b64encode(_jpeg(80, box=(20, 10, 140, 80), box_color=230)).decode("ascii")

    # Simulate a client-buffered browser responding immediately to camera_pull
    session_box: list = []

    async def responder_client(ev: dict) -> None:
        if ev.get("type") == "camera_pull" and session_box:
            s = session_box[0]
            await s.on_client({
                "type": "camera_frames",
                "pull_id": ev["id"],
                "mode": ev["mode"],
                "revision": s._client_camera_revision,
                "frames": [{"jpeg": b64_b, "age_ms": 400, "rotation": 0}, {"jpeg": b64_b, "age_ms": 0, "rotation": 0}],
            })

    session, events, _ = scripted_session(
        {
            "done": {"finished": 0.95, "continuing": 0.05},
            "vision": {"inspect": 0.95, "relate": 0.03, "talk": 0.02},
            "evidence": {"enough": 0.9, "focus": 0.05, "skip": 0.05},
            "intent": {"show": 0.9, "change": 0.05, "incidental": 0.05},
            "link": {"connected": 0.9, "separate": 0.1},
            "value": {"useful": 0.9, "redundant": 0.1},
            "response": {"hold": 0.9, "speak": 0.05, "blend": 0.03, "ignore": 0.02},
            "strategy": {"share": 0.8, "none": 0.2},
        },
        send=responder_client,
        vision=observer,
    )
    session_box.append(session)

    # Browser enables client-buffered camera (zero raw JPEG stream while still)
    await session.on_client({"type": "camera", "state": "on", "buffered": True, "revision": 1})
    assert session.camera_live
    assert session.camera_buffer.current() == 0

    # Browser pushes a motion-triggered glimpse batch directly
    await session.on_client({
        "type": "camera_frames",
        "mode": "glimpse",
        "revision": 1,
        "frames": [{"jpeg": b64_a, "age_ms": 500, "rotation": 0}, {"jpeg": b64_b, "age_ms": 0, "rotation": 0}],
    })
    await asyncio.sleep(0.05)
    assert len(observer.seen) == 1
    assert len(session.camera_timeline.events) == 1

    # Ask while revision is still 1 -> reuses fresh observation with zero camera_pull
    session._open_utterance()
    await session.on_segment(Segment("What am I holding?"))
    await asyncio.sleep(0.05)
    await session.respond("spoke")
    assert not any(e.get("type") == "camera_pull" for e in events)
    assert "green bottle" in session.llm.seen[-1][-1]["content"]
    await session.on_client({"type": "playback", "state": "idle", "gen": session.gen})

    # Browser sends lightweight ~50-byte live heartbeat with bumped revision -> invalidates reuse & triggers camera_pull
    await session.on_client({"type": "camera", "state": "live", "revision": 2})
    session._open_utterance()
    await session.on_segment(Segment("What am I holding?"))
    await asyncio.sleep(0.05)
    await session.respond("spoke")
    assert any(e.get("type") == "camera_pull" and e.get("mode") == "focus" for e in events)
    assert len(observer.seen) == 2
    assert "pair of glasses" in session.llm.seen[-1][-1]["content"]
