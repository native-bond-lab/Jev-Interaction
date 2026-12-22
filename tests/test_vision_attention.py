"""Tests for CameraTimeline, Jev visual attention logic, and CharacterAction lifecycle."""
from __future__ import annotations

import io
import wave

from jev_interaction.ledger import Turn
from jev_interaction.vision import (
    ActionTracker,
    CameraTimeline,
    breath_whistle,
    decide_glimpse,
    evidence_action,
    explicit_look,
    pcm_to_wav,
    validate_action_payload,
)


def _ans(**choices) -> dict:
    """Helper to build Jev-shaped answer dicts from {key: choice_or_probs}."""
    out = {}
    for k, v in choices.items():
        if isinstance(v, str):
            out[k] = {"choice": v, "probabilities": {v: 0.9}}
        else:
            out[k] = {"choice": max(v, key=v.get), "probabilities": v}
    return out


def test_camera_timeline_window_played_and_reusability():
    tl = CameraTimeline(max_age_s=60.0, max_items=12, reuse_s=4.0)
    ev1 = tl.remember(10.0, "Holding a red mug.", "hold", revision=1, now=10.0)
    assert tl.fresh_candidate(12.0)["observation"] == "Holding a red mug."
    # Exact match passes commit-time reuse check
    assert tl.reusable(12.0, epoch=1, active_epoch=1, latest_revision=1, reuse_at=ev1.at) is ev1
    # Scene revision change blocks reuse
    assert tl.reusable(12.0, epoch=1, active_epoch=1, latest_revision=2, reuse_at=ev1.at) is None
    # Epoch change blocks reuse
    assert tl.reusable(12.0, epoch=1, active_epoch=2, latest_revision=1, reuse_at=ev1.at) is None
    # >= 4 s blocks reuse
    assert tl.reusable(14.1, epoch=1, active_epoch=1, latest_revision=1, reuse_at=ev1.at) is None

    # Mark played and check duplicate detection
    tl.attach_gen("Holding a red mug.", gen=3)
    assert not tl.is_duplicate_played("Holding a red mug.")
    tl.mark_played(3)
    assert tl.is_duplicate_played("holding a red mug.")

    # Unified timeline interleaves user utterances oldest-first
    turns = [Turn("user", "Look at this", at=11.0)]
    recent = tl.recent(13.0, turns)
    assert recent[0]["observation"] == "Holding a red mug." and recent[0]["ago_s"] == 3.0
    assert recent[1]["user"] == "Look at this" and recent[1]["ago_s"] == 2.0

    # Pruning removes observations >= 60 s old and caps at 12
    for i in range(15):
        tl.remember(20.0 + i, f"obs {i}", "hold", now=20.0 + i)
    assert len(tl.events) == 12
    tl.prune(95.0)
    assert tl.events == []


def test_evidence_action_and_explicit_look():
    assert evidence_action(camera=False, answers=_ans(vision="inspect")) == "none"
    assert evidence_action(camera=True, answers=_ans(vision="relate")) == "history"
    assert evidence_action(camera=True, answers=_ans(vision="inspect", evidence="enough"), has_candidate=True) == "reuse"
    assert evidence_action(camera=True, answers=_ans(vision="inspect", evidence="enough"), has_candidate=False) == "focus"
    assert evidence_action(camera=True, answers=_ans(vision="inspect", evidence="focus"), has_candidate=True) == "focus"
    assert evidence_action(camera=True, answers=_ans(evidence="focus"), glimpse=True, needs_detail=True) == "focus"
    assert evidence_action(camera=True, answers=_ans(evidence="focus"), glimpse=True, needs_detail=False) == "use"

    assert explicit_look("What am I holding?")
    assert explicit_look("I mean, what am I doing?!")
    assert explicit_look("我手里拿的是什么？")
    assert not explicit_look("What am")
    assert not explicit_look("I'm just testing the camera")


def test_decide_glimpse_rules():
    # Incidental / redundant -> ignore
    assert decide_glimpse(_ans(intent="incidental", link="separate", value="useful", response="speak", strategy="none")) == {
        "vision_use": "ignore"
    }
    assert decide_glimpse(_ans(intent="show", link="connected", value="redundant", response="speak", strategy="share")) == {
        "vision_use": "ignore"
    }
    # Space strategy -> hold + space
    assert decide_glimpse(_ans(intent="change", link="separate", value="useful", response="hold", strategy="space")) == {
        "vision_use": "hold",
        "vision_strategy": "space",
    }
    # High-confidence connected nonverbal answer shortcut -> speak
    assert decide_glimpse(
        _ans(intent="incidental", link="connected", value="useful", response="hold", strategy={"answer": 0.9, "none": 0.1})
    ) == {"vision_use": "speak", "vision_strategy": "answer"}
    # Invited show with blend upgrades to speak
    assert decide_glimpse(_ans(intent="show", link="connected", value="useful", response="blend", strategy="share")) == {
        "vision_use": "speak",
        "vision_strategy": "share",
    }
    # Needs detail + focus triggers single refocus pass
    assert decide_glimpse(
        _ans(intent="show", link="connected", value="useful", response="hold", strategy="share", evidence="focus"),
        needs_detail=True,
    ) == {"vision_use": "hold", "vision_action": "focus"}
    # Caught laughing at character action >= 0.8 -> speak + callback
    assert decide_glimpse(
        _ans(intent="incidental", link="separate", value="redundant", response="ignore", strategy="none", reaction={"caught": 0.85, "unknown": 0.15}),
        has_character_action=True,
    ) == {"vision_use": "speak", "vision_strategy": "callback"}


def test_character_action_whistle_pcm_and_receipt_lifecycle():
    pcm = breath_whistle(16000)
    assert len(pcm) == 16000 * 710 // 1000 * 2
    wav_bytes = pcm_to_wav(pcm, 16000)
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1 and wf.getsampwidth() == 2 and wf.getframerate() == 16000

    now = [50.0]
    tracker = ActionTracker(clock=lambda: now[0])
    # Whitelist enforcement
    assert tracker.begin("random_sound", "a1") is None
    assert tracker.begin("sip", "a1") is None  # sip requires explicit local PCM
    clip = tracker.begin("whistle", "a1")
    assert clip is not None and tracker.pending

    # Wrong ID ignored
    assert not tracker.on_playback(action_id="old", kind="whistle", state="playing", duration_ms=710)
    assert tracker.snapshot() is None

    # Onset transitions to playing
    assert tracker.on_playback(action_id="a1", kind="whistle", state="playing", duration_ms=710)
    now[0] = 50.3
    snap = tracker.snapshot()
    assert snap is not None and snap["phase"] == "playing" and snap["elapsed_ms"] == 300

    # User speaks during playback -> marks overlap and returns id to stop
    assert tracker.mark_user_overlap() == "a1"
    now[0] = 50.42
    assert tracker.on_playback(action_id="a1", kind="whistle", state="interrupted", duration_ms=710, elapsed_ms=420)
    snap2 = tracker.snapshot()
    assert snap2["phase"] == "interrupted" and snap2["elapsed_ms"] == 420 and snap2["user_started_during"] is True

    # Reaction backfill matches sequence
    tracker.set_reaction("caught", tracker.seq)
    assert tracker.snapshot()["reaction"] == "caught"
    tracker.set_reaction("stop", tracker.seq + 99)  # wrong seq ignored
    assert tracker.snapshot()["reaction"] == "caught"

    # Expires after 15 s TTL
    now[0] = 66.0
    assert tracker.snapshot() is None

    # Validate payload sanitization
    assert validate_action_payload(None, recent_action="whistle") == {"kind": "whistle", "phase": "completed"}
    assert validate_action_payload({"kind": "evil", "phase": "playing", "duration_ms": 500, "elapsed_ms": 100}) is None
