# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.
"""Holoscan viewer for the Hailo-15 HSB sender (HSB 3.0, Holoscan SDK 5).

Receives the H15's 1280x720 NV12 stream over COE (IEEE 1722B) with the Holoscan Sensor
Bridge LinuxCoeReceiverOp, converts it to RGB on the GPU, checks each frame (size,
frame-number sequence, CRC), draws the detections the H15 publishes on ZMQ, and shows
the result with Holoviz.

    H15 --COE--> LinuxCoeReceiverOp --> H15FrameOp (NV12->RGB, checks) --> Holoviz
    H15 --ZMQ--> subscriber thread ------^ (joined by ISP timestamp)

When the stream stops (cable pulled, sender restarted) the receiver fails the run after
--stall-timeout-ms; the viewer then waits for the H15 to announce itself again and
starts a new session. Ctrl+C or closing the window ends the viewer.

Needs HSB 3.0 (hololink, capture_metadata), Holoscan SDK 5, cupy, cuda-python and the
hsb_tools package from tools/hsb-dev-receiver; pyzmq for --detections. COE uses a raw
socket, so run as root.
"""

from __future__ import annotations

import argparse
import enum
import logging
import signal
import sys
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import capture_metadata
import cupy as cp
import hololink as hl
import holoscan as hs
import holoscan_visualization  # noqa: F401 -- registers holoscan.visualization.HolovizOp
from cuda.bindings import driver as cuda_driver

from frame_overlay import (
    Box,
    DetectionCache,
    FrameChecker,
    boxes_from_detections,
    draw_boxes,
    isp_timestamp_ns,
    nv12_to_rgb,
)
from hsb_tools.detections import MetadataDecodeError, decode_frame
from hsb_tools.metadata_feed import MetadataSubscriber
from hsb_tools.patterns import nv12_frame_size

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
DEFAULT_ZMQ_PORT = 7000
DEFAULT_STALL_TIMEOUT_MS = 3000
DISCOVERY_TIMEOUT_S = 5.0
COE_CHANNEL = 0
CUDA_DEVICE_ORDINAL = 0
RGB_CHANNELS = 3
QUEUE_DEPTH = 4
DETECTION_MAX_AGE_NS = 100_000_000
METADATA_PAIRING_WINDOW = timedelta(microseconds=500)
RGB8 = hs.tensor.DLDataType(1, 8, 1)
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

logger = logging.getLogger(__name__)


class SessionOutcome(enum.Enum):
    """How one receive session ended."""

    ABSENT = "the H15 did not announce itself"
    LOST = "the stream stalled"
    DONE = "the run ended (frame limit or window closed)"
    STOPPED = "Ctrl+C"


@dataclass
class ViewerState:
    """What H15FrameOp needs that is not a Holoscan parameter; lives across sessions."""

    width: int
    height: int
    display: bool
    checker: FrameChecker
    stream: Any = None
    cache: DetectionCache | None = None
    subscriber: MetadataSubscriber | None = None


class H15FrameOp(hs.Operator):
    """Checks each frame, converts NV12 to RGB, draws detections and prints stats.

    The graph builds the operator itself, so its Python state comes from the class
    attribute ``state``, set by run_session() before the graph is compiled.
    """

    state: ViewerState | None = None

    in_tensor = hs.Input("in_tensor", hs.payload.Tensor)
    in_metadata = hs.Input("in_metadata", capture_metadata.CaptureMetadata)
    output = hs.Output("output", hs.schema.Image)

    def setup(self, spec: Any) -> None:
        """Declares the input queues and the RGB output tensor.

        Args:
            spec: The operator spec Holoscan passes in.
        """
        state = self._state()
        spec.input(self.in_tensor, queue_depth=QUEUE_DEPTH)
        spec.input(self.in_metadata, queue_depth=QUEUE_DEPTH)
        spec.output(self.output).produces_tensor(
            hs.tensor.OutputSpec(
                storage="runtime_pool",
                memory_kind=hs.tensor.MemoryKind.CUDA_DEVICE,
                dtype=RGB8,
                rank=3,
            ),
            hs.tensor.byte_span(state.width * state.height * RGB_CHANNELS),
            field="data",
        )

    def contract(self) -> Any:
        """Runs compute once a frame and its metadata are aligned.

        Returns:
            The execution contract.
        """
        return (
            hs.Contract()
            .trigger(
                hs.OnAligned(
                    ports=[self.in_tensor, self.in_metadata],
                    window=METADATA_PAIRING_WINDOW,
                )
            )
            .input(self.in_tensor, hs.Exact())
            .input(self.in_metadata, hs.Exact())
        )

    def compute(self, context: Any) -> None:
        """Checks one frame and, when it is complete, converts and draws it.

        Args:
            context: The Holoscan execution context (unused).
        """
        tensor_sample = self.in_tensor.receive()
        metadata_sample = self.in_metadata.receive()
        if tensor_sample.is_missing or metadata_sample.is_missing:
            return
        state = self._state()
        self._ingest_detections(state)
        metadata = metadata_sample.data
        complete = state.checker.observe(
            int(metadata.frame_number), int(tensor_sample.data.nbytes)
        )
        if complete:
            boxes = self._boxes_for(state, metadata)
            with state.stream as stream:
                try:
                    self._process(state, tensor_sample, metadata, boxes, stream)
                finally:
                    stream.synchronize()
        self._report(state)

    def _ingest_detections(self, state: ViewerState) -> None:
        if state.subscriber is None or state.cache is None:
            return
        for message in state.subscriber.drain():
            try:
                detection_frame = decode_frame(message)
            except MetadataDecodeError:
                state.checker.observe_detection_message(decoded=False)
                continue
            state.checker.observe_detection_message(decoded=True)
            state.cache.add(detection_frame.isp_timestamp_ns, detection_frame)

    def _process(
        self,
        state: ViewerState,
        tensor_sample: Any,
        metadata: Any,
        boxes: list[Box],
        stream: Any,
    ) -> None:
        frame_size = state.checker.frame_size
        capsule = tensor_sample.data.__dlpack__(
            stream=stream.ptr, max_version=(1, 0), copy=False
        )
        frame = cp.from_dlpack(capsule).reshape(-1)[:frame_size]
        if state.checker.wants_crc(int(metadata.frame_number)):
            payload = cp.asnumpy(frame, stream=stream)
            stream.synchronize()
            state.checker.check_crc(payload.tobytes(), int(metadata.crc))
        if state.display:
            self._emit_rgb(state, frame, boxes, tensor_sample.metadata, stream)

    def _emit_rgb(
        self,
        state: ViewerState,
        frame: Any,
        boxes: list[Box],
        sample_metadata: Any,
        stream: Any,
    ) -> None:
        shape = (state.height, state.width, RGB_CHANNELS)
        descriptor = hs.schema.Image(
            height=state.height,
            width=state.width,
            encoding=hs.schema.image.ImageEncoding.RGB8,
        )
        request = hs.tensor.LoanRequest(shape=shape, dtype=RGB8)
        provenance = hs.sensor_io.ProvenanceAccumulator()
        provenance.observe(sample_metadata)
        options = provenance.emit_options(hs.sensor_io.CaptureTimePolicy.EARLIEST)
        with self.output.allocate_tensors(
            descriptor, {"data": request}, options=options
        ) as loan:
            tensor = loan.tensors["data"]
            size = state.height * state.width * RGB_CHANNELS
            memory = cp.cuda.UnownedMemory(tensor.data, size, tensor)
            rgb = cp.ndarray(
                shape, dtype=cp.uint8, memptr=cp.cuda.MemoryPointer(memory, 0)
            )
            nv12_to_rgb(cp, frame, state.width, state.height, out=rgb)
            draw_boxes(cp, rgb, boxes)
            stream.synchronize()

    def _boxes_for(self, state: ViewerState, metadata: Any) -> list[Box]:
        if state.cache is None:
            return []
        detection_frame, exact = state.cache.find(
            isp_timestamp_ns(metadata), DETECTION_MAX_AGE_NS
        )
        if detection_frame is None:
            return []
        boxes = boxes_from_detections(detection_frame, state.width, state.height)
        state.checker.observe_detections(exact, len(boxes))
        return boxes

    def _report(self, state: ViewerState) -> None:
        line = state.checker.report(
            time.monotonic(), with_detections=state.subscriber is not None
        )
        if line:
            print(line, flush=True)

    @classmethod
    def _state(cls) -> ViewerState:
        if cls.state is None:
            raise RuntimeError("H15FrameOp.state must be set before the graph runs")
        return cls.state


class DiscardImageOp(hs.Operator):
    """Consumes the frames Holoviz renders in --headless mode."""

    input = hs.Input("input", hs.schema.Image)

    def setup(self, spec: Any) -> None:
        """Declares a one-deep input queue.

        Args:
            spec: The operator spec Holoscan passes in.
        """
        spec.input(self.input, queue_depth=1)

    def contract(self) -> Any:
        """Runs compute for every rendered frame.

        Returns:
            The execution contract.
        """
        return hs.Contract().trigger(hs.OnEach(self.input))

    def compute(self, context: Any) -> None:
        """Takes one rendered frame and drops it.

        Args:
            context: The Holoscan execution context (unused).
        """
        self.input.receive_data()


def _no_device_action() -> None:
    """The H15 sender needs no sensor start or stop from the host."""


def _cuda_check(result: tuple) -> Any:
    """Raises on a failed cuda-python driver call and returns its value(s)."""
    error = result[0]
    if error != cuda_driver.CUresult.CUDA_SUCCESS:
        _, description = cuda_driver.cuGetErrorString(error)
        raise RuntimeError(f"CUDA error: {description}")
    return result[1] if len(result) == 2 else result[1:]


def _add_display(
    graph: Any, frame_op: Any, args: argparse.Namespace, options: Any
) -> None:
    device = hs.execution.DeviceId(CUDA_DEVICE_ORDINAL)
    options.deployment.bind_tensor_output_device(
        operator_path="h15_frame", output_port="output", device=device
    )
    sink: dict[str, Any] = {"width": args.width, "height": args.height}
    if args.headless:
        sink.update(kind="cuda", format="rgba8_unorm")
    else:
        sink.update(
            kind="window",
            title="Hailo-15 over Holoscan Sensor Bridge",
            fullscreen=args.fullscreen,
            close_on_escape=True,
        )
    viewer = graph.op(
        "holoscan.visualization.HolovizOp",
        "holoviz",
        layers=[
            {
                "port_name": "video",
                "kind": "image",
                "format": "rgb8_unorm",
                "max_width": args.width,
                "max_height": args.height,
            }
        ],
        sink=sink,
        trigger={"kind": "layer"},
    )
    graph.add_flow(
        frame_op.output,
        viewer.video,
        queue_policy=hs.QueuePolicy.DROP_OLDEST,
        queue_depth=1,
    )
    if not args.headless:
        return
    discard = graph.op(DiscardImageOp, "discard")
    graph.add_flow(
        viewer.output,
        discard.input,
        queue_policy=hs.QueuePolicy.DROP_OLDEST,
        queue_depth=1,
    )
    options.deployment.bind_tensor_output_device(
        operator_path="holoviz", output_port="output", device=device
    )


def build_graph(
    args: argparse.Namespace, channel: Any, cuda_context: Any, frame_limit: int
) -> tuple[Any, Any]:
    """Builds the COE receiver -> H15FrameOp [-> Holoviz] graph.

    Args:
        args: Command-line arguments.
        channel: hololink DataChannel of the H15.
        cuda_context: Primary CUDA context.
        frame_limit: Frames to receive in this session (0: no limit).

    Returns:
        (graph, compile options).
    """
    graph = hs.Graph("h15_hsb_viewer")
    receiver = graph.op(
        hl.operators.LinuxCoeReceiverOp,
        "rx",
        data_channel=channel,
        frame_context=int(cuda_context),
        device_start=_no_device_action,
        device_stop=_no_device_action,
        frame_size=nv12_frame_size(args.width, args.height),
        coe_interface=args.coe_interface,
        pixel_width=args.width,
        coe_channel=COE_CHANNEL,
        frame_limit=frame_limit,
        frame_limit_ends_run=frame_limit > 0,
        stall_timeout_ms=args.stall_timeout_ms,
    )
    frame_op = graph.op(H15FrameOp, "h15_frame")
    graph.add_flow(receiver.tensor, frame_op.in_tensor, queue_depth=QUEUE_DEPTH)
    graph.add_flow(receiver.metadata, frame_op.in_metadata, queue_depth=QUEUE_DEPTH)

    options = hs.CompileOptions()
    options.deployment.bind_tensor_output_device(
        operator_path="rx",
        output_port="tensor",
        device=hs.execution.DeviceId(CUDA_DEVICE_ORDINAL),
    )
    if not args.no_display:
        _add_display(graph, frame_op, args, options)
    graph.set_default_clock(graph.add_clock(hs.RealtimeClock, "clock"))
    return graph, options


def run_session(
    args: argparse.Namespace, cuda_context: Any, state: ViewerState, reset: bool
) -> SessionOutcome:
    """Connects to the H15 and runs one receive session.

    Args:
        args: Command-line arguments.
        cuda_context: Primary CUDA context.
        state: Viewer state shared with H15FrameOp.
        reset: Reset the HSB device before streaming.

    Returns:
        How the session ended.

    Raises:
        RuntimeError: The graph does not compile.
    """
    try:
        channel_metadata = hl.find_channel(
            args.hololink, timeout=hl.Timeout(DISCOVERY_TIMEOUT_S)
        )
    except RuntimeError:
        return SessionOutcome.ABSENT
    channel = hl.DataChannel(channel_metadata)
    hololink = channel.hololink()
    hololink.start()
    try:
        if reset:
            hololink.reset()
        remaining = 0
        if args.frame_limit:
            remaining = max(1, args.frame_limit - state.checker.totals.frames)
        H15FrameOp.state = state
        graph, options = build_graph(args, channel, cuda_context, remaining)
        plan = hs.compile(graph, options)
        if not plan.ok:
            details = "\n".join(f"  {diagnostic}" for diagnostic in plan.diagnostics)
            raise RuntimeError(f"graph compilation failed:\n{details}")
        state.checker.start_interval(time.monotonic())
        outcome = SessionOutcome.DONE
        with hs.run_async(plan) as session:
            try:
                session.wait()
            except KeyboardInterrupt:
                outcome = SessionOutcome.STOPPED
        if (
            outcome is SessionOutcome.DONE
            and session.termination == hs.RunTermination.FAILED
        ):
            outcome = SessionOutcome.LOST
            logger.warning("stream lost:\n%s", session.summary())
        return outcome
    finally:
        hololink.stop()


def receive(args: argparse.Namespace, cuda_context: Any, state: ViewerState) -> None:
    """Runs sessions until the run ends, reconnecting after a lost stream.

    Args:
        args: Command-line arguments.
        cuda_context: Primary CUDA context.
        state: Viewer state shared with H15FrameOp.
    """
    reset = args.reset
    while True:
        outcome = run_session(args, cuda_context, state, reset)
        if outcome is SessionOutcome.ABSENT:
            logger.info("waiting for the H15 at %s", args.hololink)
            continue
        reset = False
        if outcome is not SessionOutcome.LOST or args.no_reconnect:
            return
        state.checker.totals.reconnects += 1
        logger.info("reconnecting to the H15 at %s", args.hololink)


def parse_args() -> argparse.Namespace:
    """Parses the command line.

    Returns:
        Parsed arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--coe-interface", required=True, help="host NIC wired to the H15"
    )
    parser.add_argument("--hololink", default="10.0.0.1", help="H15 IP address")
    parser.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    parser.add_argument("--height", type=int, default=DEFAULT_HEIGHT)
    parser.add_argument(
        "--detections", action="store_true", help="draw the H15's ZMQ detections"
    )
    parser.add_argument("--zmq-port", type=int, default=DEFAULT_ZMQ_PORT)
    parser.add_argument(
        "--check-crc",
        type=int,
        default=0,
        metavar="N",
        help="verify the CRC of every Nth frame on the CPU (0: off, 1: all)",
    )
    parser.add_argument("--headless", action="store_true", help="Holoviz headless")
    parser.add_argument("--fullscreen", action="store_true")
    parser.add_argument(
        "--no-display", action="store_true", help="receive and check only, no Holoviz"
    )
    parser.add_argument(
        "--frame-limit", type=int, default=0, help="exit after this many frames"
    )
    parser.add_argument(
        "--stall-timeout-ms",
        type=int,
        default=DEFAULT_STALL_TIMEOUT_MS,
        help="treat the stream as lost after this long without a frame",
    )
    parser.add_argument(
        "--no-reconnect", action="store_true", help="exit when the stream is lost"
    )
    parser.add_argument(
        "--reset", action="store_true", help="reset the HSB device before streaming"
    )
    parser.add_argument(
        "--log-level", type=str.upper, choices=LOG_LEVELS, default="INFO"
    )
    return parser.parse_args()


def main() -> int:
    """Runs the viewer until the run ends.

    Returns:
        0 when frames arrived and none was short or failed the CRC.
    """
    args = parse_args()
    logging.basicConfig(level=args.log_level)
    signal.signal(signal.SIGTERM, signal.default_int_handler)

    state = ViewerState(
        width=args.width,
        height=args.height,
        display=not args.no_display,
        checker=FrameChecker(
            frame_size=nv12_frame_size(args.width, args.height),
            crc_every=args.check_crc,
        ),
    )
    if args.detections:
        state.cache = DetectionCache()
        state.subscriber = MetadataSubscriber(f"tcp://{args.hololink}:{args.zmq_port}")

    _cuda_check(cuda_driver.cuInit(0))
    device = _cuda_check(cuda_driver.cuDeviceGet(CUDA_DEVICE_ORDINAL))
    cuda_context = _cuda_check(cuda_driver.cuDevicePrimaryCtxRetain(device))
    try:
        _cuda_check(cuda_driver.cuCtxSetCurrent(cuda_context))
        state.stream = cp.cuda.Stream(non_blocking=True)
        receive(args, cuda_context, state)
    except KeyboardInterrupt:
        pass
    finally:
        if state.subscriber is not None:
            state.subscriber.close()
        # The stream must go before the context it was created in.
        state.stream = None
        _cuda_check(cuda_driver.cuDevicePrimaryCtxRelease(device))

    totals = state.checker.totals
    print(f"totals: {totals}")
    return 0 if totals.frames and not totals.failures() else 1


if __name__ == "__main__":
    sys.exit(main())
