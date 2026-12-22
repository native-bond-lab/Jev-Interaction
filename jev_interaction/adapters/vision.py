"""Stateless call vision observer: frame decoding, motion/presence pre-checks, and OpenAI-compatible VLM calls.

Design:
- Validates frame counts (1..9), strictly decreasing `age_ms` within [0, 8500), rotations (0/90/180/270),
  JPEG byte limits (<=128 KB), and pixel dimensions (min >= 8, max <= 1280, area <= 921600).
- Runs an exposure-compensated 160x90 local frame-difference check (plus optional MediaPipe Pose Lite
  upper-body landmarks when `mediapipe` and `VISION_POSE_MODEL` are available) before calling the VLM on
  routine glimpses, skipping the model call when there is no meaningful local change.
- Supports `presence_only` CPU checks returning `"present"` or `"unknown"` without calling the VLM.
- Never logs raw camera frames or base64 image payloads; logs only mode, frame count, status, and token usage.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import math
import os
import threading
from functools import lru_cache

import numpy as np

from ..vision.prompts import prompt_text
from ..vision.types import CameraFrame, VisionRequest, VisionResult
from .http import client
from .openai_compat import no_reasoning

LOG = logging.getLogger(__name__)
_POSE_LOCK = threading.Lock()
_VALID_ROTATIONS = frozenset((0, 90, 180, 270))


@lru_cache(maxsize=2)
def _pose_landmarker(model_path: str):
    """Lazily initialize MediaPipe Pose Lite when installed and a model file exists."""
    if not model_path or not os.path.isfile(model_path):
        return None
    try:
        from mediapipe.tasks.python import BaseOptions, vision
    except ImportError:
        return None
    return vision.PoseLandmarker.create_from_options(
        vision.PoseLandmarkerOptions(base_options=BaseOptions(model_asset_path=model_path))
    )


def pose_landmarks(image, model_path: str | None = None) -> dict[int, tuple[float, float]]:
    """Return visible upper-body MediaPipe Pose landmarks (indices 0..24, visibility > 0.55), or {}."""
    path = model_path if model_path is not None else os.getenv("VISION_POSE_MODEL", "/app/pose_lite.task")
    landmarker = _pose_landmarker(path)
    if landmarker is None:
        return {}
    try:
        import mediapipe as mp
    except ImportError:
        return {}
    frame = mp.Image(image_format=mp.ImageFormat.SRGB, data=np.asarray(image))
    with _POSE_LOCK:
        poses = landmarker.detect(frame).pose_landmarks
    if not poses:
        return {}
    return {i: (p.x, p.y) for i, p in enumerate(poses[0]) if i <= 24 and (p.visibility or 0) > 0.55}


def is_present(image, *, model_path: str | None = None) -> bool:
    """True when MediaPipe Pose Lite finds at least 3 visible upper-body landmarks inside the frame."""
    points = pose_landmarks(image, model_path=model_path)
    return sum(0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 for x, y in points.values()) >= 3


def has_motion(images: list, *, model_path: str | None = None) -> bool:
    """Exposure-compensated local pixel motion plus optional MediaPipe pose displacement check."""
    if len(images) < 2:
        return False
    gray = [np.asarray(im.convert("L").resize((160, 90)), dtype=np.int16) for im in images]
    local = False
    for frame in gray[1:]:
        diff = frame - gray[0]
        fraction = float(np.mean(np.abs(diff - np.median(diff)) > 26))
        if 0.055 < fraction < 0.65:
            local = True
            break
    if local:
        return True
    first = pose_landmarks(images[0], model_path=model_path)
    last = pose_landmarks(images[-1], model_path=model_path)
    return bool(first) != bool(last) or any(math.dist(first[k], last[k]) > 0.09 for k in first.keys() & last.keys())


def decode_frames(
    frames: list[CameraFrame] | list[dict],
    *,
    question: str = "",
    focus_context: str = "",
) -> tuple[list[tuple[int, object]], str, str]:
    """Validate and decode ordered JPEG frames (oldest first) for routine glimpses or focused looks."""
    from PIL import Image

    if not isinstance(focus_context, str) or len(focus_context) > 320 or (focus_context and question):
        raise ValueError("focus_context and question are mutually exclusive and bounded")
    if not isinstance(question, str) or len(question) > 2000:
        raise ValueError("invalid question")
    if not isinstance(frames, list) or not 1 <= len(frames) <= 9:
        raise ValueError("frames must contain between 1 and 9 items")

    focused = bool(question or focus_context)
    limit = 768 if focused else 448
    images: list[tuple[int, object]] = []
    prev_age = 8500
    for item in frames:
        if isinstance(item, CameraFrame):
            age, angle, raw_bytes = item.age_ms, item.rotation, item.jpeg
            if len(raw_bytes) > 128000:
                raise ValueError("frame exceeds size limit")
        elif isinstance(item, dict):
            age, angle, raw = item.get("age_ms"), item.get("rotation", 0), item.get("jpeg")
            if not isinstance(raw, str) or len(raw) > 128000:
                raise ValueError("invalid base64 frame")
            raw_bytes = base64.b64decode(raw, validate=True)
        else:
            raise ValueError("invalid frame entry")
        if type(age) is not int or not 0 <= age < prev_age or angle not in _VALID_ROTATIONS:
            raise ValueError("invalid age_ms or rotation")
        with Image.open(io.BytesIO(raw_bytes), formats=["JPEG"]) as im:
            if max(im.size) > 1280 or min(im.size) < 8 or im.width * im.height > 921600:
                raise ValueError("frame dimensions out of bounds")
            im.thumbnail((limit, limit))
            rgb = im.convert("RGB")
            if angle:
                rgb = rgb.rotate(-angle, expand=True)
            images.append((age, rgb))
        prev_age = age
    return images, question, focus_context


def decode_payload(body: dict) -> tuple[list[tuple[int, object]], str, str, bool]:
    """Decode an HTTP JSON payload for POST /api/call/vision."""
    if not isinstance(body, dict):
        raise ValueError("payload must be an object")
    presence_only = body.get("presence_only") is True
    frames = body.get("frames")
    question = body.get("question", "")
    focus_context = body.get("focus_context", "")
    if presence_only:
        if not isinstance(frames, list) or len(frames) != 1:
            raise ValueError("presence_only requires exactly 1 frame")
        images, _, _ = decode_frames(frames, question="", focus_context="")
        return images, "", "", True
    images, q, detail = decode_frames(frames, question=question, focus_context=focus_context)
    return images, q, detail, False


class OpenAIVisionObserver:
    """OpenAI-compatible multimodal VLM observer for call vision.

    Reads VISION_BASE_URL (fallback LLM_BASE_URL), VISION_API_KEY (fallback LLM_API_KEY), and VISION_MODEL.
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        *,
        timeout: float | None = None,
        max_concurrency: int = 4,
        pose_model: str | None = None,
    ):
        self.base_url = (base_url or os.getenv("VISION_BASE_URL") or os.getenv("LLM_BASE_URL", "")).rstrip("/")
        self.key = api_key or os.getenv("VISION_API_KEY") or os.getenv("LLM_API_KEY", "")
        self.model = model or os.getenv("VISION_MODEL", "")
        if not self.base_url or not self.model:
            raise ValueError("set VISION_MODEL (and VISION_BASE_URL unless LLM_BASE_URL serves it)")
        self.timeout = timeout if timeout is not None else float(os.getenv("VISION_TIMEOUT_S", "3.2"))
        self.pose_model = pose_model
        self.extra = {**no_reasoning(self.base_url), **json.loads(os.getenv("VISION_EXTRA_BODY", "") or "{}")}
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self._http = client("VISION_PROXY")

    async def aclose(self) -> None:
        await self._http.aclose()

    def _encode_content(self, images: list[tuple[int, object]], question: str, focus_context: str) -> list[dict]:
        content: list[dict] = [
            {"type": "text", "text": json.dumps({"question": question, "check_detail_of": focus_context}, ensure_ascii=False)}
        ]
        for age_ms, image in images:
            out = io.BytesIO()
            image.save(out, "JPEG", quality=80)
            encoded = base64.b64encode(out.getvalue()).decode("ascii")
            content.append({"type": "text", "text": json.dumps({"age_ms": age_ms})})
            content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}})
        return content

    async def observe(self, request: VisionRequest) -> VisionResult:
        """Decode frames, run motion/presence pre-checks, and query the multimodal VLM when needed."""
        async with self._sem:
            if request.presence_only:
                if len(request.frames) != 1:
                    raise ValueError("presence_only requires exactly 1 frame")
                images, _, _ = await asyncio.to_thread(decode_frames, request.frames)
                present = await asyncio.to_thread(is_present, images[0][1], model_path=self.pose_model)
                return VisionResult(status="present" if present else "unknown")

            images, question, detail = await asyncio.to_thread(
                decode_frames,
                request.frames,
                question=request.question,
                focus_context=request.focus_context,
            )
            focused = bool(question or detail)
            if not focused:
                moved = await asyncio.to_thread(has_motion, [im for _, im in images], model_path=self.pose_model)
                if not moved:
                    return VisionResult(status="ignored")

            content = await asyncio.to_thread(self._encode_content, images, question, detail)
            payload = {
                "model": self.model,
                "temperature": 0,
                "max_tokens": 128,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": prompt_text("vision")},
                    {"role": "user", "content": content},
                ],
            }
            headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
            reply = None
            for attempt in (0, 1):
                reply = await self._http.post(
                    f"{self.base_url}/chat/completions",
                    json={**payload, **self.extra},
                    headers=headers,
                    timeout=self.timeout,
                )
                if reply.status_code == 400 and self.extra and attempt == 0:
                    self.extra = {}
                    continue
                reply.raise_for_status()
                break

            body = reply.json()
            usage = body.get("usage") or {}
            LOG.info(
                "call vision mode=%s frames=%d input=%s output=%s",
                "focus" if focused else "glimpse",
                len(images),
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
            )
            raw_content = ((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "{}"
            try:
                parsed = json.loads(raw_content)
            except ValueError:
                return VisionResult(status="unclear")
            if not isinstance(parsed, dict):
                return VisionResult(status="unclear")
            if not focused and parsed.get("significant") is not True:
                return VisionResult(status="ignored")
            text = parsed.get("observation")
            if not isinstance(text, str) or not text.strip():
                return VisionResult(status="unclear")
            return VisionResult(
                status="observed",
                observation=text.strip()[:320],
                needs_detail=(not focused and parsed.get("needs_detail") is True),
            )
