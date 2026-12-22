# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.
"""Frame helpers for the Thor viewer that run on NumPy or CuPy arrays.

Every function takes the array module (``numpy`` or ``cupy``) as ``xp`` so the same
code runs on the GPU in the viewer and on the CPU in the unit tests.
"""

from __future__ import annotations

import threading
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

from hsb_tools.patterns import nv12_frame_size
from hsb_tools.protocol import JAMCRC_XOR

NANOSECONDS_PER_SECOND = 1_000_000_000
RGB_CHANNELS = 3
BOX_THICKNESS = 3
MAX_CACHED_FRAMES = 240
STATS_INTERVAL_S = 1.0
CRC32_MASK = 0xFFFFFFFF

# BT.601 limited-range YUV -> RGB, the conversion OpenCV's COLOR_YUV2RGB_NV12 uses.
LUMA_OFFSET = 16.0
CHROMA_OFFSET = 128.0
LUMA_GAIN = 1.164
RED_FROM_V = 1.596
GREEN_FROM_U = 0.392
GREEN_FROM_V = 0.813
BLUE_FROM_U = 2.017

LABEL_COLORS = {
    "person": (0, 255, 0),
    "face": (255, 200, 0),
}
DEFAULT_COLOR = (0, 160, 255)


@dataclass(frozen=True)
class Box:
    """A detection box in output-frame pixels."""

    x_min: int
    y_min: int
    x_max: int
    y_max: int
    label: str
    tracking_id: int | None = None


def isp_timestamp_ns(metadata: Any) -> int:
    """Returns the ISP timestamp the H15 sender stores in the HSB frame metadata.

    Args:
        metadata: The receiver's CaptureMetadata (or any object with timestamp_s
            and timestamp_ns attributes).

    Returns:
        Timestamp in nanoseconds, or 0 when absent.
    """
    seconds = int(getattr(metadata, "timestamp_s", 0) or 0)
    nanoseconds = int(getattr(metadata, "timestamp_ns", 0) or 0)
    return seconds * NANOSECONDS_PER_SECOND + nanoseconds


def nv12_to_rgb(
    xp: ModuleType, frame: Any, width: int, height: int, out: Any | None = None
) -> Any:
    """Converts a packed NV12 frame to RGB.

    Args:
        xp: Array module (numpy or cupy).
        frame: 1-D uint8 array of at least nv12_frame_size(width, height) bytes.
        width: Frame width in pixels (even).
        height: Frame height in pixels (even).
        out: Optional (height, width, 3) uint8 array to write into.

    Returns:
        (height, width, 3) uint8 array (out when given).

    Raises:
        ValueError: The frame is too short, the size is odd or out has the wrong
            shape.
    """
    if width % 2 or height % 2:
        raise ValueError(f"NV12 needs an even size, got {width}x{height}")
    luma_size = width * height
    if frame.size < nv12_frame_size(width, height):
        raise ValueError(
            f"frame has {frame.size} bytes, NV12 {width}x{height} needs "
            f"{nv12_frame_size(width, height)}"
        )
    if out is None:
        out = xp.empty((height, width, RGB_CHANNELS), dtype=xp.uint8)
    elif out.shape != (height, width, RGB_CHANNELS):
        raise ValueError(f"out has shape {out.shape}, needs {(height, width, 3)}")
    luma = frame[:luma_size].reshape(height, width).astype(xp.float32)
    chroma = frame[luma_size : luma_size + luma_size // 2].reshape(
        height // 2, width // 2, 2
    )
    chroma = chroma.repeat(2, axis=0).repeat(2, axis=1).astype(xp.float32)
    u = chroma[:, :, 0] - CHROMA_OFFSET
    v = chroma[:, :, 1] - CHROMA_OFFSET
    y = xp.maximum(luma - LUMA_OFFSET, 0) * LUMA_GAIN

    out[:, :, 0] = xp.clip(y + RED_FROM_V * v, 0, 255).astype(xp.uint8)
    out[:, :, 1] = xp.clip(y - GREEN_FROM_U * u - GREEN_FROM_V * v, 0, 255).astype(
        xp.uint8
    )
    out[:, :, 2] = xp.clip(y + BLUE_FROM_U * u, 0, 255).astype(xp.uint8)
    return out


def draw_boxes(xp: ModuleType, rgb: Any, boxes: list[Box]) -> None:
    """Draws box outlines into an RGB image in place.

    Args:
        xp: Array module of rgb (numpy or cupy).
        rgb: (height, width, 3) uint8 array.
        boxes: Boxes in image pixels; parts outside the image are clipped.
    """
    height, width = rgb.shape[:2]
    for box in boxes:
        x_min, x_max = max(0, box.x_min), min(width, box.x_max)
        y_min, y_max = max(0, box.y_min), min(height, box.y_max)
        if x_min >= x_max or y_min >= y_max:
            continue
        # CuPy fills a slice only from a scalar or an array of its own module.
        color = xp.asarray(LABEL_COLORS.get(box.label, DEFAULT_COLOR), dtype=rgb.dtype)
        edge = min(BOX_THICKNESS, x_max - x_min, y_max - y_min)
        rgb[y_min : y_min + edge, x_min:x_max] = color
        rgb[y_max - edge : y_max, x_min:x_max] = color
        rgb[y_min:y_max, x_min : x_min + edge] = color
        rgb[y_min:y_max, x_max - edge : x_max] = color


def boxes_from_detections(
    detection_frame: Any, output_width: int, output_height: int
) -> list[Box]:
    """Scales a decoded detection message to output-frame pixels.

    Args:
        detection_frame: hsb_tools.detections.DetectionFrame; its boxes are in pixels
            of frame_width x frame_height (the analytics frame).
        output_width: Width of the video frame the boxes are drawn on.
        output_height: Height of the video frame the boxes are drawn on.

    Returns:
        Top-level detections and their children, in output pixels.
    """
    if not detection_frame.frame_width or not detection_frame.frame_height:
        return []
    scale_x = output_width / detection_frame.frame_width
    scale_y = output_height / detection_frame.frame_height
    boxes: list[Box] = []
    pending = list(detection_frame.detections)
    while pending:
        detection = pending.pop()
        pending.extend(detection.detections)
        bbox = detection.bbox
        boxes.append(
            Box(
                x_min=round(bbox.xmin * scale_x),
                y_min=round(bbox.ymin * scale_y),
                x_max=round(bbox.xmax * scale_x),
                y_max=round(bbox.ymax * scale_y),
                label=detection.label,
                tracking_id=detection.tracking_id,
            )
        )
    return boxes


class DetectionCache:
    """Thread-safe store of recent detection messages keyed by ISP timestamp.

    The ZMQ thread adds messages and the pipeline thread takes the one whose
    timestamp equals the frame's. Old entries are dropped once the cache is full.
    """

    def __init__(self, capacity: int = MAX_CACHED_FRAMES) -> None:
        """Creates an empty cache.

        Args:
            capacity: Maximum number of messages kept.
        """
        self._capacity = capacity
        self._entries: OrderedDict[int, Any] = OrderedDict()
        self._lock = threading.Lock()

    def add(self, timestamp_ns: int, detection_frame: Any) -> None:
        """Stores one message.

        Args:
            timestamp_ns: ISP timestamp of the frame the message describes.
            detection_frame: The decoded message.
        """
        with self._lock:
            self._entries[timestamp_ns] = detection_frame
            self._entries.move_to_end(timestamp_ns)
            while len(self._entries) > self._capacity:
                self._entries.popitem(last=False)

    def find(self, timestamp_ns: int, max_age_ns: int) -> tuple[Any | None, bool]:
        """Returns the message for a frame, or the newest earlier one within max_age_ns.

        Detections can arrive a few frames after their video frame, so a recent
        earlier message keeps the boxes on screen instead of flickering.

        Args:
            timestamp_ns: ISP timestamp of the frame.
            max_age_ns: How much older than the frame a fallback message may be.

        Returns:
            (message or None, True when the timestamps match exactly).
        """
        with self._lock:
            exact = self._entries.get(timestamp_ns)
            if exact is not None:
                return exact, True
            for entry_ns in reversed(self._entries):
                if entry_ns <= timestamp_ns:
                    if timestamp_ns - entry_ns <= max_age_ns:
                        return self._entries[entry_ns], False
                    break
            return None, False

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


@dataclass
class FrameTotals:
    """Counters over a whole viewer run.

    ``gaps`` counts jumps in the sender's frame number, not the frames skipped.
    """

    frames: int = 0
    short: int = 0
    crc_checked: int = 0
    crc_bad: int = 0
    gaps: int = 0
    joined: int = 0
    detection_messages: int = 0
    decode_errors: int = 0
    reconnects: int = 0

    def failures(self) -> int:
        """Returns the number of bad frames (short, CRC mismatch)."""
        return self.short + self.crc_bad


@dataclass
class _Interval:
    start_s: float
    frames: int = 0
    short: int = 0
    crc_bad: int = 0
    gaps: int = 0
    exact: int = 0
    recent: int = 0
    boxes: int = 0


@dataclass
class FrameChecker:
    """Checks received frames and keeps run totals and per-second stats.

    Attributes:
        frame_size: Expected payload size in bytes.
        crc_every: Check the CRC of every Nth frame (0: never, 1: all).
        totals: Run totals.
    """

    frame_size: int
    crc_every: int = 0
    totals: FrameTotals = field(default_factory=FrameTotals)
    _previous_frame_number: int | None = field(default=None, repr=False)
    _interval: _Interval | None = field(default=None, repr=False)

    def start_interval(self, now_s: float) -> None:
        """Starts a new stats interval and forgets the last frame number.

        Call it when a (re)connected stream starts, so the reconnect gap is not
        counted as lost frames.

        Args:
            now_s: Monotonic time in seconds.
        """
        self._interval = _Interval(start_s=now_s)
        self._previous_frame_number = None

    def observe(self, frame_number: int, size: int) -> bool:
        """Counts one frame and checks its size and sequence.

        Args:
            frame_number: The sender's frame number from the metadata.
            size: Received payload size in bytes.

        Returns:
            True when the frame is complete.
        """
        interval = self._current_interval()
        self.totals.frames += 1
        interval.frames += 1
        previous = self._previous_frame_number
        if previous is not None and frame_number != previous + 1:
            self.totals.gaps += 1
            interval.gaps += 1
        self._previous_frame_number = frame_number
        if size < self.frame_size:
            self.totals.short += 1
            interval.short += 1
            return False
        return True

    def wants_crc(self, frame_number: int) -> bool:
        """Returns True when this frame's CRC should be checked."""
        return self.crc_every > 0 and frame_number % self.crc_every == 0

    def check_crc(self, payload: bytes, metadata_crc: int) -> bool:
        """Compares a frame against the CRC-32/JAMCRC in its metadata.

        Args:
            payload: The first frame_size bytes of the frame.
            metadata_crc: The crc field of the frame metadata.

        Returns:
            True when they match.
        """
        self.totals.crc_checked += 1
        # The HSB metadata carries CRC-32/JAMCRC, the bitwise inverse of zlib.crc32.
        if zlib.crc32(payload) == (metadata_crc ^ JAMCRC_XOR) & CRC32_MASK:
            return True
        self.totals.crc_bad += 1
        self._current_interval().crc_bad += 1
        return False

    def observe_detection_message(self, decoded: bool) -> None:
        """Counts one ZMQ detection message.

        Args:
            decoded: False when the message could not be decoded.
        """
        self.totals.detection_messages += 1
        if not decoded:
            self.totals.decode_errors += 1

    def observe_detections(self, exact: bool | None, box_count: int) -> None:
        """Counts the detection join of one frame.

        Args:
            exact: True for a timestamp match, False for a recent earlier
                message, None when no message was used.
            box_count: Boxes drawn on the frame.
        """
        interval = self._current_interval()
        if exact is None:
            return
        if exact:
            self.totals.joined += 1
            interval.exact += 1
        else:
            interval.recent += 1
        interval.boxes += box_count

    def report(self, now_s: float, with_detections: bool = False) -> str | None:
        """Returns a stats line once per STATS_INTERVAL_S and starts a new interval.

        Args:
            now_s: Monotonic time in seconds.
            with_detections: Add the detection counters: run totals of ZMQ
                messages and undecodable messages, and this interval's joins.

        Returns:
            The line, or None when the interval is not over yet.
        """
        interval = self._current_interval(now_s)
        elapsed = now_s - interval.start_s
        if elapsed < STATS_INTERVAL_S:
            return None
        crc = interval.crc_bad if self.crc_every else "off"
        line = (
            f"fps={interval.frames / elapsed:.1f} short={interval.short} "
            f"gaps={interval.gaps} crc_bad={crc}"
        )
        if with_detections:
            line += (
                f" det_msgs={self.totals.detection_messages}"
                f" decode_errors={self.totals.decode_errors} exact={interval.exact}"
                f" recent={interval.recent} boxes={interval.boxes}"
            )
        self._interval = _Interval(start_s=now_s)
        return line

    def _current_interval(self, now_s: float | None = None) -> _Interval:
        if self._interval is None:
            self._interval = _Interval(
                start_s=time.monotonic() if now_s is None else now_s
            )
        return self._interval
