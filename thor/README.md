# Holoscan viewer

`h15_hsb_viewer.py` is the Holoscan application on the host side: an NVIDIA Jetson AGX Thor or
an x86 PC with an NVIDIA GPU. It receives the Hailo-15 video over the Holoscan Sensor Bridge,
checks each frame, draws the detections on it, and displays it.

```
H15 --COE (IEEE 1722B)--> LinuxCoeReceiverOp --> H15FrameOp --> HolovizOp
H15 --ZMQ detections----> detection thread ----^
```

-   `LinuxCoeReceiverOp` is the stock HSB receiver. It configures the H15's HSB data plane and
    reassembles each 1280x720 NV12 frame into GPU memory, with the frame metadata
    (`CaptureMetadata`) on a second port.
-   `H15FrameOp` checks the frame size and frame-number sequence, optionally checks the CRC
    against the frame metadata, converts NV12 to RGB on the GPU, and draws the detection
    boxes.
-   Detections are matched to frames by ISP timestamp. The H15 sender writes that timestamp
    into the HSB frame metadata, and the detection message carries the same value. When a
    frame's detections have not arrived yet, the newest message from the last 100 ms is
    drawn.

The frame checks, NV12 conversion, box drawing and detection matching live in
`frame_overlay.py`. That module has no Holoscan dependency, so its tests run on any host
once `hsb_tools` is installed (see Requirements):

```
pytest thor/tests
```

## Requirements

-   Holoscan Sensor Bridge 3.0.0 host software, which needs Holoscan SDK 5. Either build it
    natively or use its demo container, as the HSB host setup guide describes for your
    platform:
    -   Jetson AGX Thor with JetPack 7.2.1.
    -   x86_64 Linux with an NVIDIA GPU.

    Both provide `holoscan`, `hololink`, `capture_metadata`, `cupy` and `cuda-python`.
-   The `hsb_tools` package from this repository, which decodes the detection metadata and
    receives it over ZMQ. Install it, with `pyzmq` for `--detections`, into the Python
    that runs the viewer:

    ```
    python3 -m pip install -e "tools/hsb-dev-receiver[detections]"
    ```

-   A 1GbE-capable host port wired to the H15, with an address in the H15's subnet:

    ```
    sudo nmcli con add con-name hsb-h15 ifname <nic> type ethernet ip4 10.0.0.2/24
    sudo nmcli con up hsb-h15
    ```

    The H15 sends COE without a VLAN tag, so no VLAN interface is needed.

## Running

From the repository root (COE needs a raw socket, so run as root):

```
python3 thor/h15_hsb_viewer.py --coe-interface <nic> --detections
```

| Option                       | Purpose                                                  |
| ---------------------------- | -------------------------------------------------------- |
| `--hololink 10.0.0.1`        | H15 address                                              |
| `--detections`               | Draw the detections the H15 publishes on ZMQ             |
| `--check-crc N`              | Verify the CRC of every Nth frame on the CPU (1: all)    |
| `--no-display`               | Receive and check only, no window                        |
| `--headless`, `--fullscreen` | Holoviz window modes                                     |
| `--frame-limit N`            | Exit after N frames                                      |
| `--stall-timeout-ms MS`      | Treat the stream as lost after MS without a frame (3000) |
| `--no-reconnect`             | Exit when the stream is lost instead of reconnecting     |
| `--reset`                    | Reset the HSB device before streaming                    |
| `--log-level LEVEL`          | `DEBUG`, `INFO` (default), `WARNING`, `ERROR`            |

The application prints one line per second, for example
`fps=60.0 short=0 gaps=0 crc_bad=0 det_msgs=3412 decode_errors=0 exact=58 recent=2 boxes=120`:

-   `short`: frames that arrived incomplete.
-   `gaps`: jumps in the sender's frame number. Each jump counts once, however many frames
    it skipped.
-   `crc_bad`: frames whose CRC did not match. The metadata carries CRC-32/JAMCRC, as the HSB
    FPGA does, so the check is `zlib.crc32(frame) == crc ^ 0xFFFFFFFF`. It reads `off`
    without `--check-crc`.
-   `det_msgs` and `decode_errors` (with `--detections`): detection messages received and
    messages that could not be decoded, since the viewer started.
-   `exact` and `recent`: frames matched to their own detections, or to the newest earlier
    message. They are counted with `--no-display` too.
-   `boxes`: detection boxes matched to the frames.

When the stream stops, for example because the cable is pulled or the sender restarts, the
receiver ends the session after `--stall-timeout-ms`. The viewer then waits for the H15 to
announce itself again and starts a new session. The frame-number check starts again with each
session, so the outage itself is not counted as gaps.

At exit the viewer prints the run totals, which include `detection_messages`,
`decode_errors`, `joined` (exact matches) and `reconnects`. The exit code is 0 when frames
arrived and none were short or failed the CRC.
