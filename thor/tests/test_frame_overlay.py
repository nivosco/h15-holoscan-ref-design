# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.
"""Frame checks, NV12 conversion, box drawing and detection matching of the viewer."""

from __future__ import annotations

import zlib
from types import SimpleNamespace

import numpy as np
import pytest

from frame_overlay import (
    LABEL_COLORS,
    Box,
    DetectionCache,
    FrameChecker,
    boxes_from_detections,
    draw_boxes,
    isp_timestamp_ns,
    nv12_to_rgb,
)
from hsb_tools.detections import Bbox, Detection, DetectionFrame
from hsb_tools.patterns import nv12_frame_size
from hsb_tools.protocol import JAMCRC_XOR

WIDTH = 64
HEIGHT = 32


@pytest.fixture
def random_nv12() -> np.ndarray:
    rng = np.random.default_rng(seed=7)
    return rng.integers(0, 256, nv12_frame_size(WIDTH, HEIGHT), dtype=np.uint8)


def test_nv12_to_rgb_matches_opencv(random_nv12: np.ndarray) -> None:
    cv2 = pytest.importorskip("cv2")
    expected = cv2.cvtColor(
        random_nv12.reshape(HEIGHT * 3 // 2, WIDTH), cv2.COLOR_YUV2RGB_NV12
    )

    rgb = nv12_to_rgb(np, random_nv12, WIDTH, HEIGHT)

    assert rgb.shape == (HEIGHT, WIDTH, 3)
    difference = np.abs(rgb.astype(int) - expected.astype(int))
    assert difference.max() <= 3


def test_nv12_to_rgb_writes_into_the_given_buffer(random_nv12: np.ndarray) -> None:
    out = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)

    result = nv12_to_rgb(np, random_nv12, WIDTH, HEIGHT, out=out)

    assert result is out
    assert out.any()


def test_nv12_to_rgb_rejects_a_wrong_output_shape(random_nv12: np.ndarray) -> None:
    out = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)

    with pytest.raises(ValueError, match="shape"):
        nv12_to_rgb(np, random_nv12, WIDTH, HEIGHT, out=out)


def test_nv12_to_rgb_rejects_a_short_frame() -> None:
    with pytest.raises(ValueError, match="needs"):
        nv12_to_rgb(np, np.zeros(10, dtype=np.uint8), WIDTH, HEIGHT)


def test_nv12_to_rgb_rejects_an_odd_size(random_nv12: np.ndarray) -> None:
    with pytest.raises(ValueError, match="even"):
        nv12_to_rgb(np, random_nv12, WIDTH - 1, HEIGHT)


def test_draw_boxes_draws_the_outline_only() -> None:
    rgb = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)

    draw_boxes(np, rgb, [Box(10, 5, 40, 25, "person")])

    color = LABEL_COLORS["person"]
    assert tuple(rgb[5, 20]) == color
    assert tuple(rgb[24, 20]) == color
    assert tuple(rgb[15, 10]) == color
    assert tuple(rgb[15, 39]) == color
    assert tuple(rgb[15, 25]) == (0, 0, 0)


def test_draw_boxes_clips_boxes_outside_the_image() -> None:
    rgb = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)

    draw_boxes(np, rgb, [Box(-20, -20, 500, 500, "face"), Box(100, 100, 120, 120, "x")])

    assert tuple(rgb[0, 0]) == LABEL_COLORS["face"]
    assert tuple(rgb[HEIGHT // 2, WIDTH // 2]) == (0, 0, 0)


def test_boxes_from_detections_scales_to_the_output_frame() -> None:
    child = Detection(label="face", bbox=Bbox(100, 50, 200, 150), tracking_id=4)
    parent = Detection(
        label="person", bbox=Bbox(0, 0, 640, 360), tracking_id=3, detections=(child,)
    )
    detection_frame = DetectionFrame(
        isp_timestamp_ns=1, frame_width=640, frame_height=360, detections=(parent,)
    )

    boxes = boxes_from_detections(detection_frame, 1280, 720)

    assert sorted(boxes, key=lambda box: box.label) == [
        Box(200, 100, 400, 300, "face", 4),
        Box(0, 0, 1280, 720, "person", 3),
    ]


def test_boxes_from_detections_ignores_a_message_without_frame_size() -> None:
    assert boxes_from_detections(DetectionFrame(), 1280, 720) == []


def test_isp_timestamp_combines_seconds_and_nanoseconds() -> None:
    metadata = SimpleNamespace(timestamp_s=12, timestamp_ns=345)

    assert isp_timestamp_ns(metadata) == 12_000_000_345
    assert isp_timestamp_ns(SimpleNamespace()) == 0


def test_detection_cache_prefers_the_exact_frame() -> None:
    cache = DetectionCache()
    cache.add(1000, "older")
    cache.add(2000, "exact")

    assert cache.find(2000, max_age_ns=500) == ("exact", True)


def test_detection_cache_falls_back_to_a_recent_earlier_message() -> None:
    cache = DetectionCache()
    cache.add(1000, "recent")

    assert cache.find(1400, max_age_ns=500) == ("recent", False)
    assert cache.find(1600, max_age_ns=500) == (None, False)
    assert cache.find(900, max_age_ns=500) == (None, False)


def test_detection_cache_drops_the_oldest_when_full() -> None:
    cache = DetectionCache(capacity=2)
    for timestamp in (1, 2, 3):
        cache.add(timestamp, timestamp)

    assert len(cache) == 2
    assert cache.find(1, max_age_ns=0) == (None, False)
    assert cache.find(3, max_age_ns=0) == (3, True)


FRAME_SIZE = 100


@pytest.fixture
def checker() -> FrameChecker:
    frame_checker = FrameChecker(frame_size=FRAME_SIZE, crc_every=1)
    frame_checker.start_interval(now_s=0.0)
    return frame_checker


def test_frame_checker_counts_a_short_frame(checker: FrameChecker) -> None:
    assert checker.observe(frame_number=1, size=FRAME_SIZE)
    assert not checker.observe(frame_number=2, size=FRAME_SIZE - 1)

    assert checker.totals.frames == 2
    assert checker.totals.short == 1
    assert checker.totals.failures() == 1


def test_frame_checker_counts_frame_number_gaps(checker: FrameChecker) -> None:
    for frame_number in (1, 2, 5, 6):
        checker.observe(frame_number, FRAME_SIZE)

    assert checker.totals.gaps == 1


def test_frame_checker_ignores_the_gap_across_a_reconnect(
    checker: FrameChecker,
) -> None:
    checker.observe(10, FRAME_SIZE)
    checker.start_interval(now_s=5.0)
    checker.observe(500, FRAME_SIZE)

    assert checker.totals.gaps == 0


def test_frame_checker_accepts_a_jamcrc(checker: FrameChecker) -> None:
    payload = bytes(range(FRAME_SIZE))

    assert checker.check_crc(payload, zlib.crc32(payload) ^ JAMCRC_XOR)
    assert not checker.check_crc(payload, zlib.crc32(payload))

    assert checker.totals.crc_checked == 2
    assert checker.totals.crc_bad == 1


def test_frame_checker_samples_the_crc() -> None:
    frame_checker = FrameChecker(frame_size=FRAME_SIZE, crc_every=4)

    assert [n for n in range(10) if frame_checker.wants_crc(n)] == [0, 4, 8]
    assert not FrameChecker(frame_size=FRAME_SIZE).wants_crc(0)


def test_frame_checker_reports_once_per_interval(checker: FrameChecker) -> None:
    for frame_number in range(30):
        checker.observe(frame_number, FRAME_SIZE)
    checker.observe_detections(exact=True, box_count=2)
    checker.observe_detections(exact=False, box_count=1)
    checker.observe_detections(exact=None, box_count=0)
    for decoded in (True, True, False):
        checker.observe_detection_message(decoded)

    assert checker.report(now_s=0.5) is None
    line = checker.report(now_s=1.0, with_detections=True)

    assert line == (
        "fps=30.0 short=0 gaps=0 crc_bad=0 det_msgs=3 decode_errors=1"
        " exact=1 recent=1 boxes=3"
    )
    assert checker.totals.decode_errors == 1
    assert checker.totals.joined == 1
    assert checker.report(now_s=1.5) is None
