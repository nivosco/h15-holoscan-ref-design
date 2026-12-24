[![MCHP](images/microchip.png)](https://www.microchip.com)

# Hailo-15 Holoscan Sensor Bridge Reference Design

## Table of Contents
- [Description](#description)
- [Latency](#latency)
- [Hardware Used](#hardware-used)
- [Software Used](#software-used)
- [Block Diagram](#block-diagram)
- [Quick Start](#quick-start)
- [Building from Source](#building-from-source)
  - [Flashing the Image](#flashing-the-image)
- [Design Description](#design-description)
- [Testing without a Jetson](#testing-without-a-jetson)
- [Release Notes](#release-notes)
- [Known Issues and Limitations](#known-issues-and-limitations)
- [Licensing](#licensing)
- [Related Documentation](#related-documentation)

## Description
This reference design connects a Hailo-15 vision processor to an NVIDIA® Jetson™ AGX Thor™ through NVIDIA Holoscan™ Sensor Bridge (HSB).

The Hailo-15 runs the whole camera pipeline:
- image capture
- ISP, denoise and resize
- object detection and tracking on the integrated Hailo AI accelerator

The configuration is tuned for robotics: it gets each frame to the host as fast as possible
(see [Latency](#latency)).

It then sends **raw (unencoded) 720p (1280x720) NV12 video at 60 fps** over **1 Gigabit Ethernet**, using the HSB protocol. Detection results travel alongside the video as a metadata stream: bounding box, class, confidence and track ID for each object.

On the Jetson side, a Holoscan application ([thor/](thor/README.md)) receives the video, checks every frame, and displays it with the detections overlaid. This application is the starting point for robot perception software.

The design is tied to the exact hardware and software versions listed below.

## Latency
**A complete 720p frame is on the host 19 ms after the image is captured (median), 27 ms in the
99th percentile.** The detections for that frame arrive before it, 12 ms after capture.

| Stage | Median | 99th percentile |
|---|---|---|
| Hailo-15 processing: resize, packing and checksum, up to the first packet on the wire | 7 ms | 14 ms |
| 1GbE transfer of the complete 720p NV12 frame (1.4 MB) | 12 ms | 14 ms |
| **Image captured to complete frame on the host** | **19 ms** | **27 ms** |
| Image captured to detections on the host | 12 ms | 15 ms |

The ISP processes the image while the sensor reads it out, so "captured" is the ISP timestamp
in the frame metadata: the end of the sensor readout. The frame latency was measured on a
Hailo-15L with a packet capture on the host's network interface, over 1,200 consecutive frames
at 60 fps with no frame lost. The detection latency was measured on a Hailo-15H. Both use the
default configuration ([Configuration options](#configuration-options)).

Most of the time is the network: a 1GbE link needs 12 ms for one uncompressed 720p frame.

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
Pre-built images are not released yet. Once they are, the steps are:

1. Download the pre-built image for your board from the release page (link added at release).
2. Flash the image to the Hailo-15 SBC. See [Flashing the Image](#flashing-the-image).
3. Connect the Hailo-15 SBC to the NVIDIA Jetson AGX Thor over the 1GbE link listed in
   [Hardware Used](#hardware-used).
4. Power on the Hailo-15 SBC. The sender starts automatically and waits for the Jetson.
5. Start the receiver application on the Jetson. See [thor/README.md](thor/README.md).

## Building from Source
The image is the Hailo-15 BSP v1.13.0 development image (`core-image-hailo-dev`) with the
`meta-hailo15-hsb` layer from this repository added. The build needs a Linux host set up for
Yocto kirkstone and the [kas](https://pypi.org/project/kas/) tool, as the
[meta-hailo-soc](https://github.com/hailo-ai/meta-hailo-soc) README describes.

```bash
git clone --branch v1.13.0 https://github.com/hailo-ai/meta-hailo-soc.git
git clone https://github.com/nivosco/h15-holoscan-ref-design.git
cd meta-hailo-soc
kas checkout kas/hailo15l-sbc.yml        # Hailo-15H SBC: kas/hailo15-sbc.yml
source poky/oe-init-build-env
bitbake-layers add-layer ../../h15-holoscan-ref-design/meta-hailo15-hsb
bitbake core-image-hailo-dev hailo-update-image
```

The layer adds `packagegroup-hailo15-hsb` to `core-image-hailo-dev`. The update image is
`build/tmp/deploy/images/<machine>/hailo-update-image-<machine>.swu`. Running `kas` again
rewrites `build/conf/bblayers.conf`, so run `bitbake-layers add-layer` again after it. See
[meta-hailo15-hsb/README.md](meta-hailo15-hsb/README.md) for the layer contents.

### Flashing the Image
A board that runs a Hailo-15 BSP image can update itself over TFTP:

1. Serve the `.swu` file from a TFTP server on a host on the board's network, under the name
   `hailo-update-image-<machine>.swu`. U-Boot asks for exactly that name.
2. On the board, run `/etc/run_swupdate.sh --batch --server <tftp-server-ip>`. The board
   reboots, writes the image and boots into it.
3. Check `/etc/build-info` on the board for the expected `BUILD_TIME`.

The update replaces the root file system, including `/home/root` and `authorized_keys`. For
the first installation on a new board, follow the Hailo-15 SBC documentation in the
[Hailo Developer Zone](https://hailo.ai/developer-zone/documentation/).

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
  frame and sends it with the HSB Emulator over COE (IEEE 1722B, the Jetson AGX Thor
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
| Lens distortion correction (dewarp) | off | `h15-hsb-make-config --dewarp` | Straight lines at the image edges; about 23 ms more latency |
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
| `docs/` | Data verification guide |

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

## Licensing
This project is licensed under the MIT License. See [LICENSE.md](LICENSE.md). Third-party components are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Related Documentation
- [Hailo-15](https://hailo.ai/developer-zone/documentation/)
- [NVIDIA Holoscan Sensor Bridge](https://github.com/nvidia-holoscan/holoscan-sensor-bridge)
- [HSB Emulator](https://github.com/nvidia-holoscan/holoscan-sensor-bridge/tree/3.0.0/src/hololink/emulation)

NVIDIA, Jetson, Thor and Holoscan are trademarks of NVIDIA Corporation.
