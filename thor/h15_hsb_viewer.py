# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.
"""Holoscan viewer for the Hailo-15 HSB sender (HSB 3.0, Holoscan SDK 5).

Receives the H15's 1280x720 NV12 stream over COE (IEEE 1722B) with the Holoscan Sensor
Bridge LinuxCoeReceiverOp, converts it to RGB on the GPU, checks each frame (size,
frame-number sequence, CRC), draws the detections the H15 publishes on ZMQ, and shows
the result with Holoviz.

    H15 --COE--> LinuxCoeReceiverOp --> H15FrameOp (NV12->RGB, checks, boxes) --> Holoviz
    H15 --ZMQ--> detection thread -------^ (joined by ISP timestamp)

When the stream stops (cable pulled, sender restarted) the receiver fails the run after
--stall-timeout-ms; the viewer then waits for the H15 to announce itself again and starts
a new session. Ctrl+C or closing the window ends the viewer.

Needs HSB 3.0 (hololink, capture_metadata), Holoscan SDK 5, cupy and cuda-python;
pyzmq for --detections. COE uses a raw socket, so run as root.
"""

from __future__ import annotations

import argparse
import enum
import logging
import signal
import sys
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import capture_metadata
import cupy as cp
import holoscan as hs
import holoscan_visualization  # noqa: F401 -- registers holoscan.visualization.HolovizOp
from cuda.bindings import driver as cuda_driver

import hololink as hl

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "tools" / "hsb-dev-receiver")
)

from frame_overlay import (  # noqa: E402
    DetectionCache,
    FrameChecker,
    boxes_from_detections,
    draw_boxes,
    isp_timestamp_ns,
    nv12_frame_size,
    nv12_to_rgb,
)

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
ZMQ_RECEIVE_TIMEOUT_MS = 500
METADATA_PAIRING_WINDOW = timedelta(microseconds=500)
RGB8 = hs.tensor.DLDataType(1, 8, 1)


class SessionOutcome(enum.Enum):
    """How one receive session ended."""

    ABSENT = "the H15 did not announce itself"
    LOST = "the stream stalled"
    DONE = "the run ended (frame limit or window closed)"
    STOPPED = "Ctrl+C"


class DetectionSubscriber:
    """Background ZMQ subscriber that fills a DetectionCache."""

    def __init__(self, address: str, cache: DetectionCache) -> None:
        """Connects to the sender's metadata publisher.

        Args:
            address: ZMQ endpoint, e.g. tcp://10.0.0.1:7000.
            cache: Where decoded messages go.
        """
        import zmq
        from hsb_tools.detections import decode_frame

        self._decode = decode_frame
        self._cache = cache
        self._socket = zmq.Context.instance().socket(zmq.SUB)
        self._socket.setsockopt(zmq.SUBSCRIBE, b"")
        self._socket.setsockopt(zmq.RCVTIMEO, ZMQ_RECEIVE_TIMEOUT_MS)
        self._socket.connect(address)
        self._again = zmq.Again
        self._running = True
        self.messages = 0
        self.decode_errors = 0
        self._thread = threading.Thread(target=self._run, name="zmq", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while self._running:
            try:
                message = self._socket.recv()
            except self._again:
                continue
            try:
                detection_frame = self._decode(message)
            except Exception:
                self.decode_errors += 1
                continue
            self.messages += 1
            self._cache.add(detection_frame.isp_timestamp_ns, detection_frame)

    def stop(self) -> None:
        """Stops the thread and closes the socket."""
        self._running = False
        self._thread.join()
        self._socket.close()


@dataclass
class ViewerState:
    """What H15FrameOp needs that is not a Holoscan parameter; lives across sessions."""

    width: int
    height: int
    display: bool
    checker: FrameChecker
    cache: DetectionCache | None = None
    subscriber: DetectionSubscriber | None = None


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
        tensor_sample = self.in_tensor.receive()
        metadata_sample = self.in_metadata.receive()
        if tensor_sample.is_missing or metadata_sample.is_missing:
            return
        state = self._state()
        metadata = metadata_sample.data
        complete = state.checker.observe(
            int(metadata.frame_number), int(tensor_sample.data.nbytes)
        )
        if complete:
            with cp.cuda.Stream(non_blocking=True) as stream:
                try:
                    self._process(state, tensor_sample, metadata, stream)
                finally:
                    stream.synchronize()
        self._report(state)

    def _process(
        self, state: ViewerState, tensor_sample: Any, metadata: Any, stream: Any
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
            self._emit_rgb(state, frame, metadata, tensor_sample.metadata, stream)

    def _emit_rgb(
        self,
        state: ViewerState,
        frame: Any,
        metadata: Any,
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
            draw_boxes(rgb, self._boxes_for(state, metadata))
            stream.synchronize()

    def _boxes_for(self, state: ViewerState, metadata: Any) -> list:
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
        messages = state.subscriber.messages if state.subscriber else None
        line = state.checker.report(time.monotonic(), messages)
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
        spec.input(self.input, queue_depth=1)

    def contract(self) -> Any:
        return hs.Contract().trigger(hs.OnEach(self.input))

    def compute(self, context: Any) -> None:
        self.input.receive_data()


def _no_device_action() -> None:
    """The H15 sender needs no sensor start or stop from the host."""


def _cuda_check(result: tuple) -> Any:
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
            logging.warning("stream lost:\n%s", session.summary())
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
            logging.info("waiting for the H15 at %s", args.hololink)
            continue
        reset = False
        if outcome is not SessionOutcome.LOST or args.no_reconnect:
            return
        state.checker.totals.reconnects += 1
        logging.info("reconnecting to the H15 at %s", args.hololink)


def parse_args() -> argparse.Namespace:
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
    parser.add_argument("--log-level", type=int, default=logging.INFO)
    return parser.parse_args()


def main() -> int:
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
        state.subscriber = DetectionSubscriber(
            f"tcp://{args.hololink}:{args.zmq_port}", state.cache
        )

    _cuda_check(cuda_driver.cuInit(0))
    device = _cuda_check(cuda_driver.cuDeviceGet(CUDA_DEVICE_ORDINAL))
    cuda_context = _cuda_check(cuda_driver.cuDevicePrimaryCtxRetain(device))
    try:
        cuda_driver.cuCtxSetCurrent(cuda_context)
        receive(args, cuda_context, state)
    except KeyboardInterrupt:
        pass
    finally:
        if state.subscriber is not None:
            state.subscriber.stop()
        _cuda_check(cuda_driver.cuDevicePrimaryCtxRelease(device))

    totals = state.checker.totals
    print(f"totals: {totals}")
    return 0 if totals.frames and not totals.failures() else 1


if __name__ == "__main__":
    sys.exit(main())
