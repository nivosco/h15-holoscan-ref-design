[![MCHP](images/microchip.png)](https://www.microchip.com)

# Hailo-15 Holoscan Sensor Bridge Reference Design

**A smart camera for robots: low-latency video and on-camera object detection for NVIDIA® Jetson™ AGX Thor™.**

Hailo-15 handles the ISP, detection and tracking, so Thor receives ready-to-use frames and tracked objects.

- Uncompressed 720p at 60 fps, with no codec delay or artifacts
- Complete frame on the host 17 ms after sensor readout (median)
- 30 Hz detection, 60 Hz tracked output
- Tracked objects matched to each frame by timestamp
- Works with the standard NVIDIA Holoscan™ Sensor Bridge receiver

To try it, see the [Quick Start](#quick-start). Before using it on a robot, read
[Camera](#camera) (rolling shutter, lens distortion) and
[Known Issues and Limitations](#known-issues-and-limitations) (no clock synchronization).

## Table of Contents
- [Description](#description)
- [Latency](#latency)
- [Camera](#camera)
- [Detection](#detection)
- [Hardware Used](#hardware-used)
- [Software Used](#software-used)
- [Block Diagram](#block-diagram)
- [Quick Start](#quick-start)
- [Design Description](#design-description)
- [Testing without a Jetson](#testing-without-a-jetson)
- [Release Notes](#release-notes)
- [Known Issues and Limitations](#known-issues-and-limitations)
- [Licensing](#licensing)
- [Related Documentation](#related-documentation)

## Description
This reference design connects a Hailo-15 vision processor to an NVIDIA Jetson AGX Thor through
NVIDIA Holoscan Sensor Bridge (HSB).

The Hailo-15 runs the whole camera pipeline:
- image capture
- ISP, denoise and resize
- object detection and tracking on the integrated Hailo AI accelerator

It sends **raw (unencoded) 720p (1280x720) NV12 video at 60 fps** over **1 Gigabit Ethernet**,
using the HSB protocol. The tracked objects travel alongside the video as a metadata stream:
bounding box, class, confidence and track ID for each object.

On the Jetson side, a Holoscan application ([thor/](thor/README.md)) receives the video, checks
every frame, and displays it with the detections overlaid. This application is the starting
point for robot perception software.

The configuration is tuned for low latency. The design is tied to the exact hardware and
software versions listed below.

## Latency
**A complete 720p frame is on the host 17 ms after the end of the sensor readout (median), 27 ms
in the 99th percentile.** The detection message for that frame arrives before it, 12 ms after
the readout.

| Stage | Median | 99th percentile |
|---|---|---|
| Hailo-15 processing: ISP handoff and resize, up to the first packet on the wire | 5 ms | 14 ms |
| 1GbE transfer of the complete 720p NV12 frame (1.4 MB) | 12 ms | 14 ms |
| **End of sensor readout to complete frame on the host** | **17 ms** | **27 ms** |
| End of sensor readout to detection message on the host | 12 ms | 15 ms |

Most of the time is the network: a 1GbE link needs 12 ms for one uncompressed 720p frame.
The sender packs and checksums the frame while it sends it, so the first packet leaves as soon
as the resize is done.

### What is measured
The start point is the ISP timestamp in the frame metadata. The ISP processes the image while
the sensor reads it out, so this timestamp marks the end of the sensor readout. The numbers do
not include the exposure (up to 8 ms by default) or the readout itself (about 16 ms from the
top row to the bottom row). See [Light to host](#light-to-host) for the total.

The frame latency was measured on a Hailo-15L with a packet capture on the host's network
interface, over 1,200 consecutive frames at 60 fps with no frame lost. The detection latency
was measured on a Hailo-15H. Both use the default configuration
([Configuration options](#configuration-options)).

### Light to host
**A change in the scene is on the host, in a complete frame, 38 ms later (median), 49 ms in the
99th percentile.** The fastest case was 27 ms. This includes the exposure, the sensor readout and
the wait for the next frame, which is up to 17 ms at 60 fps.

This was measured with an LED on a Hailo-15H SBC, filmed by the design's own camera. The board
switched the LED at random times and recorded each switch on the clock that the ISP timestamps
use. The result covers 215 switches. A switch counts as visible in the first frame that shows at
least half of the brightness change. The receiver was a laptop using the RoCEv2 development
transport, not a Jetson with COE. From the ISP timestamp to the complete frame it took 19 ms
(median) in this test.

The test also confirms what the ISP timestamp marks. The LED was 63% of the way down the image,
and its exposure ended 6.1 ms before the timestamp. Reading out the rows below it takes 6.0 ms.
The measured exposure was 8.0 ms, the configured maximum.

The result depends on the position in the image: rows are read from top to bottom, so an object
at the top is about 10 ms older than the LED was, and one at the bottom about 6 ms newer.

### How the two clocks were aligned
The start of each measurement is a Hailo-15 timestamp and the end is a host timestamp. The two
clocks are not synchronized, so the offset between them was measured:

1. **On the Hailo-15.** The ISP timestamp uses `CLOCK_MONOTONIC`, and the send timestamp in each
   COE packet uses `CLOCK_REALTIME`. The difference between these two clocks was read on the
   board during the capture. It stayed constant within 0.2 µs.
2. **Between the Hailo-15 and the host.** For the first packet of every frame, the capture gives
   the arrival time on the host clock and the send time on the Hailo-15 clock. The smallest
   difference over the capture is the clock offset, because the fastest packet has almost no
   queueing delay.
3. **Frame latency** = arrival of the last packet - clock offset - ISP timestamp.

This method has two known errors, and both are small compared to 17 ms:

- The travel time of the fastest packet is counted as zero, which makes the result slightly too
  low. One full-size packet takes 12 µs on a 1GbE link, plus the time in the network drivers.
- The two clocks drifted apart by 0.4 ms during the 20-second capture, which makes the result
  slightly too high. Correcting for the drift lowers the median by about 0.2 ms and the 99th
  percentile by about 0.4 ms.

For the detection and light-to-host latency, the host asked the board for its `CLOCK_MONOTONIC` time over UDP and
used the exchange with the shortest round trip, as NTP does. The error is at most half of that
round trip.

## Camera
| Property | Value |
|---|---|
| Sensor | Sony IMX678, **rolling shutter**, about 16 ms readout |
| Lens | Theia SL410M |
| Field of view | 115° horizontal, 62° vertical (nominal) |
| Longest exposure | 8 ms by default |
| Lens distortion | Not corrected by default |

- **Rolling shutter.** Suits detection, tracking, obstacle awareness, teleoperation and
  slow-moving inspection. For fast rotation, high vibration, precise measurement of fast objects,
  or visual odometry that does not model rolling shutter, use a global shutter sensor.
- **Not calibrated for robotics.** Dewarp is off to save about 12 ms, so the image is distorted,
  and the camera has not been calibrated in this mode. Nominal intrinsics and distortion
  coefficients are available as a starting point. Calibrate your own unit before you measure with
  the camera.

See [docs/camera.md](docs/camera.md) for the intrinsics, the distortion coefficients, the
rolling shutter effects and a calibration guide.

## Detection
Detection runs at 30 Hz, on every second frame. The tracker publishes objects at 60 Hz, for every
frame. The boxes sent with a frame are the tracker's prediction for that frame, based on
detections from earlier frames. A new object therefore appears at least one frame after it is
first detected, and the box of an object that changes direction suddenly can lag behind it.

The included model detects `person`, `vehicle`, `face` and `license_plate`. It is a general demo
model, not a robotics model. To detect the objects your robot needs, load your own model: see
[docs/custom-model.md](docs/custom-model.md).

## Hardware Used
| Item | Validated |
|---|---|
| Vision processor board | Hailo-15L SBC (`hailo15l-sbc`), Hailo-15H SBC (`hailo15-sbc`) |
| Image sensor + lens | IMX678 + Theia SL410M |
| Host | NVIDIA Jetson AGX Thor Developer Kit |
| Network | 1GbE link (Ethernet cable) |

## Software Used
| Component | Version |
|---|---|
| Hailo-15 Yocto BSP | [meta-hailo-soc](https://github.com/hailo-ai/meta-hailo-soc) `v1.13.0` (kirkstone) |
| Hailo Media Library | [hailo-media-library](https://github.com/hailo-ai/hailo-media-library) `1.13.0` (`fc452a16`) |
| NVIDIA JetPack | 7.2.1 |
| NVIDIA Holoscan Sensor Bridge | 3.0.0 |
| NVIDIA Holoscan SDK | 5.0 |

## Block Diagram

![Hailo-15 Holoscan Sensor Bridge Block Diagram](diagrams/block_diagram.png)

## Quick Start
You do not need to build anything to try the design.

1. Download the pre-built image for your board: **TBD** (link to be added).
2. Flash the image to the Hailo-15 SBC. See
   [Flashing the image](docs/building.md#flashing-the-image).
3. Connect the Hailo-15 SBC to the NVIDIA Jetson AGX Thor over the 1GbE link listed in
   [Hardware Used](#hardware-used).
4. Power on the Hailo-15 SBC. The sender starts automatically and waits for the Jetson.
5. Start the receiver application on the Jetson. See [thor/README.md](thor/README.md).

To build the image yourself with Yocto, see [docs/building.md](docs/building.md).

## Design Description

### Hailo-15 sender
`h15-hsb-sender` (`h15/app/hsb_od_sender/`) is one media library application:

- The frontend produces one stream from the IMX678: `sink0`, 1280x720 NV12, sent over HSB.
- `sink0` also feeds Hailo's detection and tracking pipeline, the one in the Hailo analytics
  detection case study: YOLOv8s on Hailo-15H, YOLOv8n on Hailo-15L. Detection runs on every
  second frame, on the whole frame as one tile, and the tracker fills in the frames between.
  The detections of each frame are published as a `hailo_analytics.Frame` protobuf message on
  a ZMQ PUB socket, port 7000. With tiled detection (below), a second stream, `sink1`
  (1920x1080), is the detection input instead.
- The HSB stage packs each `sink0` frame (separate Y and UV buffers) into one contiguous NV12
  frame and sends it, piece by piece while packing, with the HSB Emulator over COE (IEEE 1722B, the Jetson AGX Thor
  transport) or RoCEv2. The frame metadata carries the frame's ISP timestamp and its
  CRC-32/JAMCRC, as an HSB FPGA sends them. The detection message carries the same ISP
  timestamp, so the host matches detections to frames exactly.
- The sender is the HSB device: the host discovers it by its BOOTP broadcasts on the link,
  configures the stream, and receives frames only after that. Frames before then are dropped.

### Configuration options
The defaults favour low latency. Set the options in `/etc/default/h15-hsb-sender`
(`HSB_MAKE_CONFIG_OPTS` and `HSB_SENDER_OPTS`).

| Setting | Default | Option | Effect of the option |
|---|---|---|---|
| Lens distortion correction (dewarp) | off | `h15-hsb-make-config --dewarp` | Straight lines at the image edges; about 12 ms more latency |
| Longest auto exposure time | 8 ms | `h15-hsb-make-config --max-exposure-ms MS` | Longer: less noise in dim scenes, more motion blur and latency. Never above 90% of the frame period |
| Tiled detection | off | `h15-hsb-make-config --tiled-detection` | Adds a 1920x1080 stream that detection splits into five tiles (four overlapping quadrants and the whole frame): finds smaller, more distant objects. Detections arrive about 10 ms later and the processing load rises |
| Detection | on | `h15-hsb-sender --no-detection` | Video only: the AI accelerator stays idle and nothing is published on ZMQ port 7000 (the port is not opened) |

Two safeguards keep the stream at 60 fps and recoverable:

- **Frame-rate guard.** It measures the camera frame rate and corrects the IMX678 exposure
  when the driver leaves the sensor slower than the target (see Issue 002).
- **Send watchdog.** A send that stays blocked for 5 seconds, for example after a link outage,
  makes the sender exit so the init script restarts it (see Issue 003).

### Service
`/etc/init.d/h15-hsb-sender` starts the sender at boot and restarts it whenever it exits. Its
settings, including how to disable it, are in `/etc/default/h15-hsb-sender`. Before each start,
`h15-hsb-make-config` writes the media library configuration to `/run/h15-hsb/`. It derives it
from the board's stock daylight profile and the detected SoC, and leaves the stock files
unchanged. The sender logs to syslog with the tag `h15-hsb-sender`.

### Host
The Holoscan application in [thor/](thor/README.md) receives the stream with the stock HSB
`LinuxCoeReceiverOp`, checks each frame (size, frame number sequence, optionally CRC), draws
the detections and displays the result with Holoviz. It reconnects by itself after the sender
restarts.

### Repository layout
| Path | Contents |
|---|---|
| `h15/app/hsb_od_sender/` | Hailo-15 sender and its configuration script |
| `h15/common/` | Header-only code shared by the Hailo-15 programs |
| `h15/tools/hsb_synthetic_sender/` | Test-pattern sender for data-path verification |
| `h15/third_party/hsb-emulator/` | Notes on the patched HSB Emulator |
| `meta-hailo15-hsb/` | Yocto layer that builds all Hailo-15 software into the image |
| `thor/` | Holoscan viewer for the Jetson AGX Thor or an x86 GPU host |
| `tools/hsb-dev-receiver/` | Python host tools and checkers for development without a Jetson |
| `scripts/` | Data-path test runner |
| `docs/` | Building and flashing, camera calibration, custom models, data verification |

## Testing without a Jetson
The data path can be verified with only a Linux PC (or WSL) on the same 1GbE link: synthetic test
patterns are checked byte-for-byte live over RoCEv2 and offline from captures of both RoCEv2 and
COE (IEEE 1722B), the transport the Jetson AGX Thor uses. See
[docs/data-verification.md](docs/data-verification.md).

```bash
scripts/run_data_tests.sh -b 10.0.0.1
```

## Release Notes
See [CHANGELOG.md](CHANGELOG.md).

## Known Issues and Limitations

**Issue 001: occasional skipped frames.**
The camera pipeline on the Hailo-15 skips a single frame about once or twice an hour at 60 fps. The gap shows as a missing ISP timestamp interval; the network and the sender do not lose frames.

**Issue 002: the camera starts at 58 fps after boot.**
The IMX678 driver in BSP v1.13.0 sets a frame length for the default exposure that gives about 58 fps on the first stream after boot. The sender measures the frame rate and, within about 10 seconds, shortens the exposure to bring the camera to 60 fps (at most 3 attempts per run). It logs this as `sensor frame rate guard` in syslog.

**Issue 003: the receiver must reconnect after a link outage.**
If a send stays blocked for 5 seconds after a link outage, the sender exits and the init script restarts it. The restarted sender is a new HSB device session, so the Jetson application must enumerate and configure it again. The application in [thor/](thor/README.md) does this automatically.

**Issue 004: no clock synchronization with the robot.**
The timestamps cannot be aligned with the robot's clock through PTP. The Hailo-15 network interface has no PTP hardware clock, and the image includes no PTP software. The frame and detection timestamps count from the Hailo-15's boot (`CLOCK_MONOTONIC`), not from a shared time base. They match detections to frames exactly, but fusing the camera with other sensors needs the offset to the robot's clock. The host can estimate it from packet arrival times, as in [How the two clocks were aligned](#how-the-two-clocks-were-aligned). The clocks drift apart (0.4 ms in 20 seconds in our measurement), so repeat the estimate continuously. The included viewer does not do this.

**Issue 005: rolling shutter and uncalibrated lens.**
The IMX678 has a rolling shutter, and the default image has uncorrected lens distortion with only nominal calibration values. See [Camera](#camera).

## Licensing
This project is licensed under the MIT License. See [LICENSE.md](LICENSE.md). Third-party components are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Related Documentation
- [Building and flashing](docs/building.md)
- [Camera geometry and calibration](docs/camera.md)
- [Running your own detection model](docs/custom-model.md)
- [Hailo-15](https://hailo.ai/developer-zone/documentation/)
- [NVIDIA Holoscan Sensor Bridge](https://github.com/nvidia-holoscan/holoscan-sensor-bridge)
- [HSB Emulator](https://github.com/nvidia-holoscan/holoscan-sensor-bridge/tree/3.0.0/src/hololink/emulation)

NVIDIA, Jetson, Thor and Holoscan are trademarks of NVIDIA Corporation.
