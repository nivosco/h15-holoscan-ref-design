#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.
"""Builds the h15-hsb-sender media library configuration for this board.

Starts from Hailo's stock daylight profile for the detected SoC and the IMX678
sensor, and tunes it for low latency (robotics) rather than for a security camera:

* the sensor runs at the HSB frame rate, and auto exposure keeps it there;
* auto exposure uses at most --max-exposure-ms of shutter time (default 8 ms),
  which shortens motion blur and capture latency at the cost of more gain in
  dim scenes;
* lens distortion correction (dewarp) is off unless --dewarp is given; on the
  4K sensor frame it adds about 23 ms of latency;
* autofocus is off (the lens has fixed focus);
* frontend stream ``sink0`` is the raw NV12 stream sent over HSB, and the
  sender runs detection on it as a single tile; --tiled-detection adds a
  1920x1080 stream ``sink1``, on which the sender runs detection in five tiles;
* no frontend stream is encoded.

The stock files are not modified; the generated configuration is written to
--output-dir and every path inside it points into that directory.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

IMAGING_ROOT = Path("/etc/imaging/cfg")
SOC_MACHINE_FILE = Path("/sys/devices/soc0/machine")
I2C_DRIVERS = Path("/sys/bus/i2c/drivers")
DEFAULT_OUTPUT_DIR = Path("/run/h15-hsb")
# Only the sensor, ISP tuning, calibration and frontend settings of the base profile are
# kept; its streams, encoders and frame rate are replaced below. Pick another stock
# daylight profile with --base-profile.
DEFAULT_BASE_PROFILE = "face_landmarks_daylight"
# The design needs 60 fps, and it is validated only with the IMX678 running its
# 4K 60 fps mode.
SUPPORTED_SENSOR = "imx678"
HSB_STREAM_ID = "sink0"
TILED_DETECTION_STREAM_ID = "sink1"
TILED_DETECTION_WIDTH, TILED_DETECTION_HEIGHT = 1920, 1080
STREAM_POOL_BUFFERS = 20
# Share of the frame period auto exposure may use as shutter time. The sensor
# lengthens the frame to fit a longer exposure, which lowers the frame rate.
MAX_SHUTTER_FRACTION = 0.9
DEFAULT_MAX_EXPOSURE_MS = 8.0
MS_PER_S = 1000.0
SOC_BY_MACHINE = {
    "HAILO-15": "hailo15h",
    "HAILO-15H": "hailo15h",
    "HAILO-15L": "hailo15l",
}


@dataclass(frozen=True)
class StreamSpec:
    """Width, height and frame rate of a frontend stream."""

    width: int
    height: int
    fps: int

    @classmethod
    def parse(cls, text: str) -> StreamSpec:
        """Parses ``WIDTHxHEIGHT@FPS``.

        Args:
            text: Stream description, for example ``1280x720@60``.

        Returns:
            The parsed stream specification.

        Raises:
            ValueError: The text is not in ``WIDTHxHEIGHT@FPS`` form, or a value is
                zero.
        """
        size, _, fps = text.partition("@")
        width, _, height = size.partition("x")
        if not (width.isdigit() and height.isdigit() and fps.isdigit()):
            raise ValueError(f"expected WIDTHxHEIGHT@FPS, got {text!r}")
        spec = cls(int(width), int(height), int(fps))
        if min(spec.width, spec.height, spec.fps) <= 0:
            raise ValueError(f"width, height and frame rate must be positive: {text!r}")
        return spec


def detect_soc(machine_file: Path = SOC_MACHINE_FILE) -> str:
    """Returns the imaging-config SoC directory name for this board.

    Args:
        machine_file: The SoC machine name file.

    Returns:
        ``hailo15h`` or ``hailo15l``.

    Raises:
        RuntimeError: The machine name is not a known Hailo-15 variant.
    """
    machine = machine_file.read_text().strip("\0\n ")
    try:
        return SOC_BY_MACHINE[machine.upper()]
    except KeyError:
        raise RuntimeError(f"unknown SoC machine name {machine!r}") from None


def detect_sensor(drivers_dir: Path = I2C_DRIVERS) -> str:
    """Returns the name of the bound Sony image sensor driver.

    Args:
        drivers_dir: The I2C drivers directory in sysfs.

    Returns:
        The sensor name, for example ``imx678``.

    Raises:
        RuntimeError: No image sensor driver has a bound device.
    """
    for driver in sorted(drivers_dir.glob("imx*")):
        if any("-" in entry.name for entry in driver.iterdir()):
            return driver.name
    raise RuntimeError(f"no image sensor bound under {drivers_dir}")


def check_sensor(sensor: str) -> None:
    """Rejects image sensors this design does not support.

    Args:
        sensor: Sensor driver name, for example ``imx678``.

    Raises:
        RuntimeError: The sensor is not the IMX678.
    """
    if sensor != SUPPORTED_SENSOR:
        raise RuntimeError(
            f"image sensor {sensor} is not supported; this design needs an "
            f"{SUPPORTED_SENSOR.upper()} for 60 fps"
        )


def find_profile_dir(root: Path, soc: str, sensor: str, base_profile: str) -> Path:
    """Finds the stock daylight profile directory for a SoC and sensor.

    Args:
        root: Imaging configuration root.
        soc: SoC directory name.
        sensor: Sensor directory name.
        base_profile: Profile directory name under ``profiles/daylight``.

    Returns:
        The profile directory.

    Raises:
        RuntimeError: No such profile is installed.
    """
    pattern = f"{soc}/{sensor}/*/*/profiles/daylight/{base_profile}"
    matches = sorted(root.glob(pattern))
    if not matches:
        raise RuntimeError(f"no stock profile matching {root / pattern}")
    return matches[0]


def _edit_json(path: Path, edit: Callable[[Any], object]) -> None:
    data = json.loads(path.read_text())
    edit(data)
    path.write_text(json.dumps(data, indent=2) + "\n")


def limit_auto_exposure(
    iq_settings: dict, fps: int, max_exposure_s: float | None = None
) -> None:
    """Caps the auto exposure shutter time.

    Caps every shutter range in the adaptive auto exposure priority tables to
    max_exposure_s, and never above MAX_SHUTTER_FRACTION of the frame period, so
    darker scenes get more gain instead of longer shutter times or longer frames.
    Also turns off automatic frame rate reduction.

    Args:
        iq_settings: Parsed ``iq_settings.json``; edited in place.
        fps: Sensor frame rate.
        max_exposure_s: Longest shutter time in seconds, or None for the frame
            period limit only.

    Raises:
        ValueError: ``fps`` or ``max_exposure_s`` is not positive.
        KeyError: ``iq_settings`` has no adaptive auto exposure settings.
    """
    if fps <= 0:
        raise ValueError(f"frame rate must be positive, got {fps}")
    if max_exposure_s is not None and max_exposure_s <= 0:
        raise ValueError(f"exposure time must be positive, got {max_exposure_s}")
    auto_exposure = iq_settings["automatic_algorithms"]["AdaptiveAe"]
    max_shutter_s = MAX_SHUTTER_FRACTION / fps
    if max_exposure_s is not None:
        max_shutter_s = min(max_shutter_s, max_exposure_s)
    for table in ("priority", "priorityHdr"):
        for entry in auto_exposure.get(table, []):
            entry[0] = [min(limit, max_shutter_s) for limit in entry[0]]
    auto_exposure["antiFlickerAfps"] = False


def set_lens_correction(iq_settings: dict, dewarp: bool) -> None:
    """Turns dewarp on or off, and turns off autofocus.

    Args:
        iq_settings: Parsed ``iq_settings.json``; edited in place.
        dewarp: Whether the frontend corrects lens distortion.

    Raises:
        KeyError: ``iq_settings`` has no dewarp settings.
    """
    iq_settings["dewarp"]["enabled"] = dewarp
    autofocus = iq_settings.get("automatic_algorithms", {}).get("Afv1")
    if autofocus is not None:
        autofocus["enable"] = False


def _rewrite_paths(directory: Path, old_prefix: str, new_prefix: str) -> None:
    for path in directory.glob("*.json"):
        path.write_text(path.read_text().replace(old_prefix, new_prefix))


def build_config(
    profile_dir: Path,
    output_dir: Path,
    soc: str,
    hsb: StreamSpec,
    tiled_detection: bool = False,
    dewarp: bool = False,
    max_exposure_s: float | None = DEFAULT_MAX_EXPOSURE_MS / MS_PER_S,
) -> Path:
    """Writes the sender configuration derived from a stock profile.

    Args:
        profile_dir: Stock profile directory.
        output_dir: Directory for the generated configuration.
        soc: SoC directory name, recorded as the configuration architecture.
        hsb: HSB stream; its frame rate is also the sensor frame rate.
        tiled_detection: Whether to add the 1920x1080 stream for tiled detection.
        dewarp: Whether the frontend corrects lens distortion.
        max_exposure_s: Longest auto exposure shutter time in seconds, or None
            for the frame period limit only.

    Returns:
        Path of the generated top-level media library configuration.

    Raises:
        OSError: A file cannot be read or written.
        KeyError: A stock configuration file lacks an expected setting.
        ValueError: A stock configuration file is not valid JSON.
    """
    profile_out = output_dir / "profile"
    if profile_out.exists():
        shutil.rmtree(profile_out)
    shutil.copytree(profile_dir, profile_out)
    _rewrite_paths(profile_out, str(profile_dir), str(profile_out))

    _edit_json(
        profile_out / "sensor_config.json",
        lambda data: data["input_video"]["resolution"].update(framerate=hsb.fps),
    )

    def tune_iq(data: dict) -> None:
        limit_auto_exposure(data, hsb.fps, max_exposure_s)
        set_lens_correction(data, dewarp)

    _edit_json(profile_out / "iq_settings.json", tune_iq)

    def set_streams(data: dict) -> None:
        streams = data["application_input_streams"]
        streams["resolutions"] = [_stream_entry(HSB_STREAM_ID, hsb)]
        if tiled_detection:
            tiled = StreamSpec(TILED_DETECTION_WIDTH, TILED_DETECTION_HEIGHT, hsb.fps)
            streams["resolutions"].append(
                _stream_entry(TILED_DETECTION_STREAM_ID, tiled)
            )

    _edit_json(profile_out / "application_settings.json", set_streams)

    profile_file = profile_out / f"{profile_dir.name}_profile.json"
    _edit_json(profile_file, lambda data: data.update(encoded_output_streams=[]))

    top = {
        "version": "2.0.0",
        "metadata": {
            **json.loads(profile_file.read_text())["metadata"],
            "architecture": soc,
        },
        "backup_folder_path": str(output_dir / "backup"),
        "default_profile": "Daylight",
        "profiles": [{"name": "Daylight", "config_file": str(profile_file)}],
    }
    config_path = output_dir / "medialib_config.json"
    config_path.write_text(json.dumps(top, indent=2) + "\n")
    return config_path


def _stream_entry(stream_id: str, spec: StreamSpec) -> dict:
    return {
        "stream_id": stream_id,
        "width": spec.width,
        "height": spec.height,
        "framerate": spec.fps,
        "pool_max_buffers": STREAM_POOL_BUFFERS,
    }


def parse_arguments() -> argparse.Namespace:
    """Parses the command line.

    Returns:
        Parsed arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--soc", help="hailo15h or hailo15l (default: detect)")
    parser.add_argument("--base-profile", default=DEFAULT_BASE_PROFILE)
    parser.add_argument(
        "--hsb-stream",
        type=StreamSpec.parse,
        default=StreamSpec(1280, 720, 60),
        help="HSB stream as WIDTHxHEIGHT@FPS (default 1280x720@60)",
    )
    parser.add_argument(
        "--tiled-detection",
        action="store_true",
        help="add a 1920x1080 detection stream, which the sender splits into five "
        "tiles: finds smaller and more distant objects, at a higher processing load "
        "(default: detection on the 720p HSB stream as one tile)",
    )
    parser.add_argument(
        "--dewarp",
        action="store_true",
        help="correct lens distortion (adds about 23 ms of latency)",
    )
    parser.add_argument(
        "--max-exposure-ms",
        type=float,
        default=DEFAULT_MAX_EXPOSURE_MS,
        help="longest auto exposure shutter time in ms "
        f"(default {DEFAULT_MAX_EXPOSURE_MS:g}; never above 90%% of the frame period)",
    )
    return parser.parse_args()


def main() -> int:
    """Generates the configuration and prints its path.

    Returns:
        Process exit code.
    """
    args = parse_arguments()
    try:
        soc = args.soc or detect_soc()
        sensor = detect_sensor()
        check_sensor(sensor)
        profile_dir = find_profile_dir(IMAGING_ROOT, soc, sensor, args.base_profile)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        config_path = build_config(
            profile_dir,
            args.output_dir,
            soc,
            args.hsb_stream,
            tiled_detection=args.tiled_detection,
            dewarp=args.dewarp,
            max_exposure_s=args.max_exposure_ms / MS_PER_S,
        )
    except KeyError as error:
        print(
            f"h15-hsb-make-config: stock configuration lacks setting {error}",
            file=sys.stderr,
        )
        return 1
    except (OSError, RuntimeError, ValueError) as error:
        print(f"h15-hsb-make-config: {error}", file=sys.stderr)
        return 1
    print(config_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
