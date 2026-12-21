# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.
"""Command-line validation of hsb_dev_receiver.py (no device needed)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "hsb_dev_receiver.py"
HOST_MAC = "02:00:5e:10:00:01"
USAGE_ERROR = 2


def run_receiver(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(TOOL), *args], capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize(
    "option",
    [
        ["--show"],
        ["--save-dir", "frames"],
        ["--detections"],
        ["--report", "report.json"],
        ["--check-crc"],
        ["--allow-loss"],
    ],
)
def test_coe_rejects_options_that_need_received_frames(option: list[str]) -> None:
    result = run_receiver("--transport", "coe", "--host-mac", HOST_MAC, *option)

    assert result.returncode == USAGE_ERROR
    assert option[0] in result.stderr
    assert "hsb_pcap_check.py" in result.stderr


def test_coe_needs_a_host_mac() -> None:
    result = run_receiver("--transport", "coe")

    assert result.returncode == USAGE_ERROR
    assert "--host-mac" in result.stderr
