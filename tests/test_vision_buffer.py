"""Tests for the bounded in-memory camera FrameBuffer (jev_interaction/vision/buffer.py)."""
from __future__ import annotations

import io

from PIL import Image

from jev_interaction.vision import FrameBuffer


def _make_jpeg(color: int = 80, *, box: tuple[int, int, int, int] | None = None, box_color: int = 230,
               size: tuple[int, int] = (160, 90)) -> bytes:
    img = Image.new("RGB", size, (color, color, color))
    if box is not None:
        x0, y0, x1, y1 = box
        for x in range(x0, x1):
            for y in range(y0, y1):
                img.putpixel((x, y), (box_color, box_color, box_color))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def test_rate_limit_retention_and_stall_reset():
    now = [10.0]
    buf = FrameBuffer(clock=lambda: now[0])
    frame = _make_jpeg(60)

    assert buf.current() == 0
    assert buf.push(frame)
    epoch1 = buf.current()
    assert epoch1 == 1

    # Too soon (< 190 ms): dropped
    now[0] = 10.10
    assert not buf.push(frame)

    # Next valid frame
    now[0] = 10.25
    assert buf.push(frame)
    assert buf.current() == epoch1

    # > 1.5 s stall resets buffer and advances epoch
    now[0] = 12.0
    assert buf.current() == 0
    assert buf.push(frame)
    assert buf.current() == epoch1 + 1

    # Reset and close clear frames immediately
    buf.reset()
    assert buf.current() == 0
    buf.close()
    now[0] = 12.3
    assert not buf.push(frame)
    assert buf.current() == 0


def test_motion_detection_revision_bump_and_cooldown():
    now = [100.0]
    buf = FrameBuffer(clock=lambda: now[0])
    still = _make_jpeg(50)
    moved = _make_jpeg(50, box=(20, 10, 120, 75), box_color=220)

    # Push 2 still frames
    assert buf.push(still)
    now[0] += 0.2
    assert buf.push(still)
    assert buf.take(active=True) == (0, [])

    # Scene changes -> revision bumps, motion timer starts
    now[0] += 0.2
    assert buf.push(moved)
    _, latest = buf.latest()
    assert latest is not None and latest.revision == 1

    # Before 800 ms settle, active take returns empty
    now[0] += 0.4
    assert buf.push(moved)
    assert buf.take(active=True) == (0, [])

    # After >= 800 ms settle, active take returns up to 6 oldest-first frames
    now[0] += 0.5
    assert buf.push(moved)
    epoch, frames = buf.take(active=True)
    assert epoch == 1
    assert 1 <= len(frames) <= 6
    assert [f.age_ms for f in frames] == sorted((f.age_ms for f in frames), reverse=True)

    # During 8 s cooldown, another scene change still bumps revision (invalidating reuse) without triggering active glimpse
    now[0] += 0.5
    assert buf.push(still)
    _, latest2 = buf.latest()
    assert latest2 is not None and latest2.revision == 2
    now[0] += 1.0
    assert buf.push(still)
    assert buf.take(active=True) == (0, [])


def test_passive_sampling_returns_up_to_nine_frames_oldest_first():
    now = [0.0]
    buf = FrameBuffer(clock=lambda: now[0])
    frame = _make_jpeg(100)
    for i in range(45):
        now[0] = i * 0.2
        assert buf.push(frame, rotation=90)
    epoch, frames = buf.take(active=False)
    assert epoch == 1
    assert 6 <= len(frames) <= 9
    assert all(f.rotation == 90 for f in frames)
    assert [f.age_ms for f in frames] == sorted((f.age_ms for f in frames), reverse=True)
    # Retention window <= 8 s
    assert frames[0].age_ms <= 8000


def test_invalid_inputs_rejected():
    buf = FrameBuffer(max_jpeg_bytes=100)
    assert not buf.push(b"")
    assert not buf.push(b"x" * 101)
    assert not buf.push(b"abc", rotation=45)
