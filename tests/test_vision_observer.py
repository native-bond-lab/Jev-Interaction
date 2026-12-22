"""Tests for frame decoding, motion/presence pre-checks, and OpenAIVisionObserver."""
from __future__ import annotations

import base64
import io
import json
import logging

import httpx
import pytest
from PIL import Image

from jev_interaction.adapters.vision import OpenAIVisionObserver, decode_frames, decode_payload, has_motion
from jev_interaction.vision import CameraFrame, VisionRequest


def _jpeg(bg: int = 80, *, box: tuple[int, int, int, int] | None = None, box_color: int = 230,
          size: tuple[int, int] = (320, 180)) -> bytes:
    im = Image.new("RGB", size, (bg, bg, bg))
    if box is not None:
        x0, y0, x1, y1 = box
        for x in range(x0, x1):
            for y in range(y0, y1):
                im.putpixel((x, y), (box_color, box_color, box_color))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def test_decode_frames_validates_ordering_bounds_and_mutual_exclusion():
    raw = _jpeg()
    imgs, q, detail = decode_frames([CameraFrame(raw, age_ms=500, rotation=90), CameraFrame(raw, age_ms=0, rotation=0)],
                                    question="What am I holding?")
    assert len(imgs) == 2
    assert q == "What am I holding?" and detail == ""
    # Rotation 90 swaps dimensions (320x180 -> 180x320)
    assert imgs[0][1].size == (180, 320)

    # question and focus_context are mutually exclusive
    with pytest.raises(ValueError):
        decode_frames([CameraFrame(raw, age_ms=0)], question="hi", focus_context="holding cup")

    # Non-decreasing ages rejected
    with pytest.raises(ValueError):
        decode_frames([CameraFrame(raw, age_ms=100), CameraFrame(raw, age_ms=100)])

    # Invalid rotation rejected
    with pytest.raises(ValueError):
        decode_frames([CameraFrame(raw, age_ms=0, rotation=45)])

    # > 9 frames rejected
    with pytest.raises(ValueError):
        decode_frames([CameraFrame(raw, age_ms=1000 - i * 50) for i in range(10)])


def test_decode_payload_presence_only():
    b64 = base64.b64encode(_jpeg()).decode("ascii")
    images, q, detail, presence_only = decode_payload({"presence_only": True, "frames": [{"jpeg": b64, "age_ms": 0}]})
    assert presence_only is True and len(images) == 1 and q == "" and detail == ""

    with pytest.raises(ValueError):
        decode_payload({"presence_only": True, "frames": [{"jpeg": b64, "age_ms": 200}, {"jpeg": b64, "age_ms": 0}]})


def test_exposure_compensated_motion_ignores_global_light_shift_and_catches_local_object():
    dark = Image.open(io.BytesIO(_jpeg(40))).convert("RGB")
    bright = Image.open(io.BytesIO(_jpeg(160))).convert("RGB")
    with_cup = Image.open(io.BytesIO(_jpeg(40, box=(60, 30, 170, 140), box_color=230))).convert("RGB")

    # Uniform brightness jump across the entire frame is subtracted by median compensation
    assert not has_motion([dark, bright], model_path="")
    # Local object covering ~20% of the frame crosses (0.055, 0.65)
    assert has_motion([dark, with_cup], model_path="")


@pytest.mark.asyncio
async def test_observer_skips_vlm_on_static_glimpse_and_calls_on_motion_or_focus(caplog):
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps({"observation": "The user holds up a blue mug.", "significant": True, "needs_detail": True})}}
                ],
                "usage": {"prompt_tokens": 900, "completion_tokens": 24},
            },
        )

    observer = OpenAIVisionObserver("https://api.x.ai/v1", "test-key", "grok-4.3", pose_model="")
    observer._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        still = _jpeg(80)
        moved = _jpeg(80, box=(60, 30, 170, 140), box_color=230)

        # Static glimpse is ignored before calling the VLM
        res = await observer.observe(VisionRequest(frames=[CameraFrame(still, 400), CameraFrame(still, 0)]))
        assert res.status == "ignored"
        assert len(calls) == 0

        # Motion glimpse calls the VLM and preserves needs_detail
        with caplog.at_level(logging.INFO):
            res2 = await observer.observe(VisionRequest(frames=[CameraFrame(still, 400), CameraFrame(moved, 0)]))
        assert res2.status == "observed"
        assert res2.observation == "The user holds up a blue mug."
        assert res2.needs_detail is True
        assert len(calls) == 1
        assert calls[0]["reasoning_effort"] == "none"
        # Privacy check: no base64 image payload in logs
        assert "data:image/jpeg" not in caplog.text

        # Focused question bypasses motion pre-check and never propagates needs_detail
        res3 = await observer.observe(VisionRequest(frames=[CameraFrame(still, 0)], question="What am I holding?"))
        assert res3.status == "observed"
        assert res3.needs_detail is False
        assert len(calls) == 2

        # Presence-only check returns unknown without pose model and never calls VLM
        res4 = await observer.observe(VisionRequest(frames=[CameraFrame(still, 0)], presence_only=True))
        assert res4.status == "unknown"
        assert len(calls) == 2
    finally:
        await observer.aclose()


@pytest.mark.asyncio
async def test_observer_marks_insignificant_glimpse_ignored_and_empty_unclear():
    responses = [
        {"observation": "They blinked.", "significant": False, "needs_detail": False},
        {"observation": "   ", "significant": True, "needs_detail": False},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        item = responses.pop(0)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(item)}}]})

    observer = OpenAIVisionObserver("https://api.example.invalid/v1", "test-key", "vlm", pose_model="")
    observer._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        still = _jpeg(80)
        moved = _jpeg(80, box=(60, 30, 170, 140), box_color=230)
        r1 = await observer.observe(VisionRequest(frames=[CameraFrame(still, 400), CameraFrame(moved, 0)]))
        assert r1.status == "ignored"
        r2 = await observer.observe(VisionRequest(frames=[CameraFrame(still, 0)], question="Can you read this?"))
        assert r2.status == "unclear"
    finally:
        await observer.aclose()
