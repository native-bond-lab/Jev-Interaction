"""Build one offline, human-labelled training window from authorized, ordered test frames.

Only process test footage where every person on camera has explicitly consented to training use.
Enabling a camera during a live call never authorizes training. Outputs grayscale 160x90 frames,
int16 temporal frame differences, and the human label without invoking any model.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path

LABELS = ("still", "body", "object", "presence", "camera", "light")


def build(frames: list[Path], label: str, output: Path) -> None:
    """Create a compressed .npz clip containing 8 ordered grayscale frames, 7 deltas, and label."""
    import numpy as np
    from PIL import Image, ImageOps

    if label not in LABELS:
        raise ValueError(f"label must be one of {LABELS}")
    if len(frames) != 8:
        raise ValueError("expected exactly 8 ordered frames")

    gray = []
    for path in frames:
        with Image.open(path) as image:
            gray.append(np.asarray(ImageOps.exif_transpose(image).convert("L").resize((160, 90))))
    clip = np.stack(gray)[:, None]
    delta = np.diff(clip.astype(np.int16), axis=0)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(output, flags, 0o600), "wb") as handle:
        np.savez_compressed(handle, gray=clip, delta=delta, label=label)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--training-consent",
        action="store_true",
        required=True,
        help="Confirm separate training permission for every person in this test clip",
    )
    parser.add_argument("--label", required=True, choices=list(LABELS))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("frames", type=Path, nargs=8)
    args = parser.parse_args(argv)
    build(args.frames, args.label, args.output)


if __name__ == "__main__":
    main()
