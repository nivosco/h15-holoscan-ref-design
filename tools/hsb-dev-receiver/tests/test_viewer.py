# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.
"""Tests for the frame sink."""

from __future__ import annotations

from pathlib import Path

import pytest

from hsb_tools.viewer import FrameSink

pytest.importorskip("cv2")

WIDTH, HEIGHT = 16, 8
FRAME = bytes(WIDTH * HEIGHT * 3 // 2)


def _saved_frame_numbers(save_dir: Path, save_every: int, frames: int) -> list[int]:
    sink = FrameSink(WIDTH, HEIGHT, False, save_dir, save_every, False)
    for frame_number in range(1, frames + 1):
        sink.handle(FRAME, frame_number, True)
    return sorted(int(path.stem.split("_")[1]) for path in save_dir.glob("*.nv12"))


@pytest.mark.parametrize(
    ("save_every", "expected"),
    [(1, [1, 2, 3, 4, 5]), (2, [1, 3, 5]), (3, [1, 4])],
)
def test_frame_sink_saves_the_first_frame_of_every_n(
    tmp_path: Path, save_every: int, expected: list[int]
) -> None:
    assert _saved_frame_numbers(tmp_path, save_every, frames=5) == expected
