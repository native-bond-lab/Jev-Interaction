"""Tests for server vision routes, local-PCM action WAV delivery, and offline sample builder."""
from __future__ import annotations

import base64
import importlib.util
import io
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from jev_interaction.server import app as server_app
from jev_interaction.testing import FakeVisionObserver
from jev_interaction.vision import VisionResult, breath_whistle, pcm_to_wav


def _jpeg_b64(color: int = 100) -> str:
    im = Image.new("RGB", (160, 90), (color, color, color))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_health_exposes_camera_availability_and_serves_camera_js(monkeypatch):
    client = TestClient(server_app.app)
    monkeypatch.setattr(server_app, "VISION", None)
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["camera_available"] is False
    assert body["vision"] == "off"

    monkeypatch.setattr(server_app, "VISION", FakeVisionObserver())
    r2 = client.get("/api/health")
    assert r2.status_code == 200
    assert r2.json()["camera_available"] is True
    assert r2.json()["vision"] == "ready"

    js = client.get("/camera.js")
    assert js.status_code == 200
    assert "JevCamera" in js.text


def test_tts_route_serves_local_action_wav_with_range_support():
    wav = pcm_to_wav(breath_whistle(16000), 16000)
    server_app.ACTION_AUDIO["act-test"] = wav
    try:
        client = TestClient(server_app.app)
        full = client.get("/tts/act-test")
        assert full.status_code == 200
        assert full.headers["content-type"] == "audio/wav"
        assert full.content == wav

        partial = client.get("/tts/act-test", headers={"Range": "bytes=0-15"})
        assert partial.status_code == 206
        assert partial.content == wav[:16]
        assert partial.headers["content-range"] == f"bytes 0-15/{len(wav)}"
    finally:
        server_app.ACTION_AUDIO.pop("act-test", None)


def test_call_vision_endpoint_auth_validation_and_dispatch(monkeypatch):
    client = TestClient(server_app.app)
    observer = FakeVisionObserver([
        VisionResult(status="present"),
        VisionResult(status="observed", observation="A mug on the desk.", needs_detail=True),
    ])

    # Disabled when token missing
    monkeypatch.delenv("JEV_CALL_VISION_TOKEN", raising=False)
    monkeypatch.setattr(server_app, "VISION", observer)
    assert client.post("/api/call/vision", json={"frames": []}).status_code == 503

    # Enabled with Bearer token
    monkeypatch.setenv("JEV_CALL_VISION_TOKEN", "s3cret")
    assert client.post("/api/call/vision", json={"frames": []}).status_code == 401
    assert client.post("/api/call/vision", json={"frames": []}, headers={"Authorization": "Bearer wrong"}).status_code == 401

    headers = {"Authorization": "Bearer s3cret"}
    assert client.post("/api/call/vision", json={"frames": []}, headers=headers).status_code == 400

    # Presence-only check
    r1 = client.post(
        "/api/call/vision",
        json={"presence_only": True, "frames": [{"jpeg": _jpeg_b64(), "age_ms": 0}]},
        headers=headers,
    )
    assert r1.status_code == 200
    assert r1.json() == {"status": "present"}

    # Framed observation
    r2 = client.post(
        "/api/call/vision",
        json={"frames": [{"jpeg": _jpeg_b64(40), "age_ms": 400}, {"jpeg": _jpeg_b64(180), "age_ms": 0}]},
        headers=headers,
    )
    assert r2.status_code == 200
    assert r2.json() == {"status": "observed", "observation": "A mug on the desk.", "needs_detail": True}


def test_offline_call_vision_sample_builder(tmp_path: Path):
    spec = importlib.util.spec_from_file_location("call_vision_sample", Path("tools/call_vision_sample.py"))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)

    frames = []
    for i in range(8):
        p = tmp_path / f"frame-{i}.jpg"
        Image.new("RGB", (320, 180), (i * 20, i * 20, i * 20)).save(p, "JPEG")
        frames.append(p)
    out = tmp_path / "clip.npz"
    mod.build(frames, "body", out)
    assert out.is_file()

    with np.load(out) as data:
        assert data["gray"].shape == (8, 1, 90, 160)
        assert data["delta"].shape == (7, 1, 90, 160)
        assert data["delta"].dtype == np.int16
        assert str(data["label"]) == "body"

    # Exclusive creation refuses to overwrite an existing sample file
    with pytest.raises(FileExistsError):
        mod.build(frames, "body", out)
