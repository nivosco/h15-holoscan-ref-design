# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.
"""Minimal Holoscan Sensor Bridge host for bring-up without a Jetson.

Discovers an HSB Emulator and configures its data plane towards this machine.

RoCEv2: receives over plain UDP, reassembles NV12 frames, verifies every frame
against the synthetic sender's test pattern and protocol contract, and optionally
displays or saves them. With --detections it also subscribes to the sender's
detection metadata, checks it, joins it to the frames by ISP timestamp and draws it.

COE: only configures the stream towards --host-mac and holds it for --seconds. It does
not receive or verify anything: capture the stream (for example with tcpdump on the
board) and check the capture with hsb_pcap_check.py.
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from collections import deque
from pathlib import Path

from hsb_tools import host
from hsb_tools.assembler import FrameAssembler, StreamExpectations
from hsb_tools.checks import StreamChecker
from hsb_tools.metadata_feed import MetadataJoiner, MetadataSubscriber
from hsb_tools.patterns import nv12_frame_size
from hsb_tools.protocol import (
    DEFAULT_MTU,
    DEFAULT_QP,
    DEFAULT_RKEY,
    RocePacket,
    roce_page_size,
)
from hsb_tools.viewer import FrameSink

RECEIVE_BUFFER_BYTES = 128 * 1024 * 1024
MAX_DATAGRAM = 9000
STATS_INTERVAL_S = 1.0
BITS_PER_BYTE = 8
MEGA = 1e6
DEFAULT_ZMQ_PORT = 7000
# Detection metadata trails its frame by the inference latency; frames wait this long
# before they are drawn so their own detections can be overlaid.
DISPLAY_DELAY_S = 0.3
# Polling the metadata queue on every packet costs enough to drop packets at 720p60.
METADATA_DRAIN_INTERVAL_S = 0.01
COE_HOLD_POLL_S = 0.2
# Options that act on received frames, which COE mode does not receive.
ROCE_ONLY_OPTIONS = {
    "show": "--show",
    "save_dir": "--save-dir",
    "save_failed": "--save-failed",
    "detections": "--detections",
    "report": "--report",
    "check_crc": "--check-crc",
    "no_verify": "--no-verify",
    "allow_loss": "--allow-loss",
}


def parse_arguments() -> argparse.Namespace:
    """Parses the command line.

    Returns:
        Parsed arguments.
    """
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--device-ip", help="accept only this device (default: first discovered)"
    )
    parser.add_argument(
        "--transport",
        choices=("roce", "coe"),
        default="roce",
        help="roce: receive and verify; coe: only configure and hold the stream "
        "for an external capture (default: roce)",
    )
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--mtu", type=int, default=DEFAULT_MTU)
    parser.add_argument(
        "--port", type=int, default=0, help="local UDP port (default: ephemeral)"
    )
    parser.add_argument(
        "--host-mac", help="COE destination MAC (required for --transport coe)"
    )
    parser.add_argument("--seconds", type=float, default=0, help="stop after N seconds")
    parser.add_argument("--discover-timeout", type=float, default=10)
    parser.add_argument(
        "--no-verify", action="store_true", help="skip test-pattern comparison"
    )
    parser.add_argument(
        "--check-crc",
        action="store_true",
        help="verify each complete frame against the CRC-32 in its metadata",
    )
    parser.add_argument("--show", action="store_true", help="display frames (OpenCV)")
    parser.add_argument(
        "--save-dir", type=Path, help="save frames as .nv12 and .png here"
    )
    parser.add_argument(
        "--save-every", type=int, default=60, help="save one frame in N"
    )
    parser.add_argument(
        "--save-failed", action="store_true", help="also save every failed frame"
    )
    parser.add_argument(
        "--detections",
        action="store_true",
        help="subscribe to detection metadata, check it, join and draw it",
    )
    parser.add_argument("--zmq-port", type=int, default=DEFAULT_ZMQ_PORT)
    parser.add_argument("--report", type=Path, help="write a JSON summary here")
    parser.add_argument(
        "--allow-loss",
        action="store_true",
        help="pass if every complete frame was correct (lossy links such as a laptop)",
    )
    args = parser.parse_args()
    if args.transport == "coe":
        if not args.host_mac:
            parser.error("--transport coe needs --host-mac")
        rejected = [
            flag for name, flag in ROCE_ONLY_OPTIONS.items() if getattr(args, name)
        ]
        if rejected:
            parser.error(
                f"{', '.join(rejected)} not supported with --transport coe, which only "
                "holds the stream; check a capture with hsb_pcap_check.py instead"
            )
    return args


def print_interval(stats: dict[str, int], elapsed_s: float) -> None:
    """Prints one stats line.

    Args:
        stats: Interval counters.
        elapsed_s: Interval length in seconds.
    """
    print(
        f"fps={stats['frames'] / elapsed_s:.1f}  "
        f"Mbit/s={stats['bytes'] * BITS_PER_BYTE / MEGA / elapsed_s:.1f}  "
        f"pkts/s={stats['packets'] / elapsed_s:.0f}  "
        f"ok={stats['ok']}  bad={stats['bad']}",
        flush=True,
    )


def hold_coe_stream(
    args: argparse.Namespace, control: host.ControlChannel, frame_size: int
) -> int:
    """Configures COE towards --host-mac and keeps it enabled.

    Args:
        args: Parsed arguments.
        control: Control channel to the device.
        frame_size: Frame size in bytes.

    Returns:
        Process exit code.
    """
    payload = host.configure_coe(
        control,
        host.parse_mac(args.host_mac),
        frame_size,
        bytes_per_line=args.width,
        mtu=args.mtu,
    )
    print(
        f"COE streaming to {args.host_mac}, {payload} bytes/packet; "
        "Ctrl-C or --seconds to stop"
    )
    deadline = time.monotonic() + args.seconds if args.seconds else None
    try:
        while deadline is None or time.monotonic() < deadline:
            time.sleep(COE_HOLD_POLL_S)
    except KeyboardInterrupt:
        pass
    return 0


def receive_roce(
    args: argparse.Namespace, control: host.ControlChannel, device_ip: str
) -> int:
    """Receives and verifies a RoCEv2 stream.

    Args:
        args: Parsed arguments.
        control: Control channel to the device.
        device_ip: Device IP address.

    Returns:
        Process exit code: 0 when every frame passed.
    """
    frame_size = nv12_frame_size(args.width, args.height)
    host_ip = host.local_address_towards(device_ip)
    data_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    data_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RECEIVE_BUFFER_BYTES)
    data_sock.bind((host_ip, args.port))
    data_sock.settimeout(STATS_INTERVAL_S)
    host_port = data_sock.getsockname()[1]
    granted_kib = data_sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF) // 1024
    print(f"receiving on {host_ip}:{host_port}, SO_RCVBUF={granted_kib} KiB")

    payload_size = host.configure_roce(
        control, host_ip, host_port, frame_size, args.mtu
    )
    expectations = StreamExpectations(
        frame_size=frame_size,
        payload_size=payload_size,
        qp=DEFAULT_QP,
        rkey=DEFAULT_RKEY,
        page_increment=roce_page_size(frame_size),
    )
    assembler = FrameAssembler(expectations)
    checker = StreamChecker(
        args.width,
        args.height,
        verify_pattern=not args.no_verify,
        verify_crc=args.check_crc,
    )
    sink = FrameSink(
        args.width,
        args.height,
        args.show,
        args.save_dir,
        args.save_every,
        args.save_failed,
    )
    print(
        f"configured {args.width}x{args.height} NV12 ({frame_size} bytes), "
        f"{payload_size} bytes/packet"
    )
    joiner = MetadataJoiner() if args.detections else None
    subscriber = None
    if joiner is not None:
        address = f"tcp://{device_ip}:{args.zmq_port}"
        subscriber = MetadataSubscriber(address)
        print(f"detections from {address}")
    delayed: deque[tuple[float, bytes, int, int, bool]] = deque()
    last_drain = 0.0

    buffer = bytearray(MAX_DATAGRAM)
    view = memoryview(buffer)
    interval = {"frames": 0, "bytes": 0, "packets": 0, "ok": 0, "bad": 0}
    start = interval_start = time.monotonic()
    try:
        while not args.seconds or time.monotonic() - start < args.seconds:
            try:
                length = data_sock.recv_into(buffer)
            except TimeoutError:
                length = 0
            packet = RocePacket.parse(view[:length]) if length else None
            frame = assembler.handle(packet) if packet else None
            interval["packets"] += 1 if packet else 0
            now = time.monotonic()
            if subscriber is not None and now - last_drain >= METADATA_DRAIN_INTERVAL_S:
                for message in subscriber.drain():
                    joiner.add_message(message)
                last_drain = now
            if frame is not None:
                ok = checker.add(frame)
                interval["frames"] += 1
                interval["bytes"] += frame.bytes_received
                interval["ok" if ok else "bad"] += 1
                metadata = frame.metadata
                if joiner is not None:
                    joiner.add_frame(metadata.timestamp_ns, metadata.frame_number)
                    if sink.active:
                        delayed.append(
                            (
                                now,
                                frame.data,
                                metadata.frame_number,
                                metadata.timestamp_ns,
                                ok,
                            )
                        )
                else:
                    sink.handle(frame.data, metadata.frame_number, ok)
            while delayed and now - delayed[0][0] >= DISPLAY_DELAY_S:
                _, data, number, timestamp_ns, ok = delayed.popleft()
                sink.handle(data, number, ok, joiner.detections_at(timestamp_ns))
            if now - interval_start >= STATS_INTERVAL_S:
                print_interval(interval, now - interval_start)
                interval = dict.fromkeys(interval, 0)
                interval_start = now
    except KeyboardInterrupt:
        pass
    finally:
        sink.close()
        data_sock.close()
        if subscriber is not None:
            for message in subscriber.drain():
                joiner.add_message(message)
            subscriber.close()

    report = checker.report
    summary = report.summary()
    summary["partial_frames_dropped"] = assembler.partial_frames_dropped
    summary["passed_strict"] = report.passed
    summary["passed_allowing_loss"] = report.passed_allowing_loss
    passed = report.passed_allowing_loss if args.allow_loss else report.passed
    if joiner is not None:
        joiner.finish()
        summary["detections"] = joiner.report.summary()
        passed = passed and joiner.report.passed
    summary["passed"] = passed
    expected_frames = report.frames + report.frames_lost
    if expected_frames:
        summary["frame_loss_percent"] = round(
            100.0 * (expected_frames - report.frames_complete) / expected_frames, 2
        )
    printed = {key: value for key, value in summary.items() if key != "issues"}
    if joiner is not None:
        printed["detections"] = {
            key: value
            for key, value in summary["detections"].items()
            if key != "issues"
        }
    print(json.dumps(printed, indent=2))
    for issue in checker.report.issues[:10]:
        print(f"  issue: {issue}")
    if joiner is not None:
        for issue in joiner.report.issues[:10]:
            print(f"  detections issue: {issue}")
    if args.report:
        args.report.write_text(json.dumps(summary, indent=2))
    return 0 if passed else 1


def main() -> int:
    """Runs discovery, configuration and the selected mode.

    Returns:
        Process exit code.
    """
    args = parse_arguments()
    device = host.discover(args.discover_timeout, args.device_ip)
    print(f"found HSB device {device.ip_address} ({device.mac_address.hex(':')})")
    control = host.ControlChannel(device.ip_address)
    try:
        if args.transport == "coe":
            return hold_coe_stream(
                args, control, nv12_frame_size(args.width, args.height)
            )
        return receive_roce(args, control, device.ip_address)
    finally:
        if not host.stop_streaming_if_reachable(control):
            print("device no longer answering; stream already stopped")
        control.close()


if __name__ == "__main__":
    sys.exit(main())
