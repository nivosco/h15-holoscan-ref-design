# Camera geometry and calibration

This page covers what a robot needs to know to turn pixels into directions: shutter type,
field of view, intrinsics and distortion, and how to calibrate your own unit.

**The camera is not calibrated for robotics.** Lens distortion correction (dewarp) is off by
default because it adds about 23 ms of latency, so the image on the host is distorted: straight
lines bend towards the edges. The numbers below come from the generic calibration for this
sensor and lens in the Hailo-15 BSP. They were not measured on your unit, and they have not
been checked against images taken with dewarp off. Use them as a starting point, and
[calibrate your own camera](#calibrating-your-camera) before measuring with it.

## Nominal geometry

IMX678 sensor with the Theia SL410M lens, dewarp off, 1280x720 stream. The stream is the full
3840x2160 sensor image scaled down by three, with no crop.

| Property | Value |
|---|---|
| Horizontal field of view | 115° |
| Vertical field of view | 62° |
| Diagonal field of view | 136° |
| Projection model | Fisheye (equidistant, OpenCV `cv2.fisheye`) |
| Focal length `fx`, `fy` | 683.9 px |
| Optical center `cx`, `cy` | 650.3 px, 356.8 px |
| Distortion `k1`, `k2`, `k3`, `k4` | -0.07512, 0.02485, -0.02526, 0.00843 |

The BSP stores the lens as a table of angle against image radius
(`/etc/imaging/cfg/<soc>/imx678/theia_sl410m/4k/shared/calibration/cam_intrinsics.txt`). The
coefficients are a fit of the OpenCV fisheye model to that table, within 0.3 px at 720p over
the whole image. The optical center uses OpenCV's convention, where the center of the
top-left pixel is (0, 0).

Do not use OpenCV's standard pinhole model (`cv2.calibrateCamera`, `cv2.undistort`) with these
values. At this field of view a pinhole image would place the left edge at about 1120 px from
the center instead of 650 px.

With `--dewarp`, the Hailo-15 outputs a corrected pinhole image. None of the values above apply
to it; calibrate that image separately.

## Rolling shutter

The IMX678 is a **rolling shutter** sensor. In the 4K 60 fps mode used here it reads the image
from top to bottom in about 16 ms, so the bottom row is captured about 16 ms after the top
row. When the camera or the object moves, shapes lean or stretch.

For example, when the robot turns at 1 rad/s (57°/s), a vertical edge at the image center
shifts by about 11 px between the top and the bottom of the 720p image. The longest default
exposure, 8 ms, adds up to 5 px of motion blur.

| Use | Fit |
|---|---|
| Object detection and tracking, obstacle awareness, person following | Good |
| Teleoperation and remote monitoring | Good |
| Slow or stop-and-look inspection and manipulation | Good |
| Visual odometry or SLAM | Only with an algorithm that models rolling shutter, or at low speed |
| Precise measurement of fast objects, fast rotation, high vibration | Poor: use a global shutter sensor |

This design supports only the IMX678. A global shutter sensor needs its own driver, ISP tuning
and lens calibration.

## Calibrating your camera

Calibrate again whenever the lens is refocused or replaced, or when dewarp or the stream size
changes.

1. Print a chessboard with 10x7 squares (9x6 inner corners) and fix it to a flat, rigid
   board. Measure the square size.
2. Set the sender to the development transport. In `/etc/default/h15-hsb-sender` on the board,
   set `HSB_SENDER_OPTS="--transport roce"`, then run `/etc/init.d/h15-hsb-sender restart`.
3. On a Linux PC on the board's link, save one frame per second while you show the board to
   the camera:

   ```bash
   python3 -m pip install -e "tools/hsb-dev-receiver[display]"
   python3 tools/hsb-dev-receiver/hsb_dev_receiver.py --no-verify --check-crc --allow-loss \
       --seconds 60 --save-dir calibration --save-every 60
   ```

   Hold the board still for each picture, because of the rolling shutter. Take 20 to 40
   pictures at different distances and angles, and cover the edges and corners of the image.
4. Save the script below as `calibrate.py` and run it with your square size in meters, for
   example `python3 calibrate.py calibration 0.025`. It reads the `.nv12` files, because the
   `.png` files have text drawn on them.
5. Aim for an RMS error below 0.5 px. If it is higher, remove blurred pictures and add more
   near the edges.
6. Restore `HSB_SENDER_OPTS="--transport coe"` and restart the sender.

```python
import sys
from pathlib import Path

import cv2
import numpy as np

WIDTH, HEIGHT = 1280, 720
CORNERS = (9, 6)
MIN_VIEWS = 10

folder, square_m = Path(sys.argv[1]), float(sys.argv[2])
board = np.zeros((1, CORNERS[0] * CORNERS[1], 3), np.float64)
board[0, :, :2] = np.mgrid[0 : CORNERS[0], 0 : CORNERS[1]].T.reshape(-1, 2) * square_m

views = []
for path in sorted(folder.glob("*_ok.nv12")):
    luma = np.fromfile(path, np.uint8)[: WIDTH * HEIGHT].reshape(HEIGHT, WIDTH)
    found, corners = cv2.findChessboardCornersSB(luma, CORNERS)
    print(path.name, "found" if found else "no board")
    if found:
        views.append(corners.reshape(1, -1, 2).astype(np.float64))
if len(views) < MIN_VIEWS:
    sys.exit(f"{len(views)} usable pictures; need at least {MIN_VIEWS}")

# Nominal values for the IMX678 with the SL410M lens as the starting point.
camera = np.array([[683.9, 0, 650.3], [0, 683.9, 356.8], [0, 0, 1]])
distortion = np.array([[-0.07512], [0.02485], [-0.02526], [0.00843]])
flags = (
    cv2.fisheye.CALIB_USE_INTRINSIC_GUESS
    | cv2.fisheye.CALIB_RECOMPUTE_EXTRINSIC
    | cv2.fisheye.CALIB_FIX_SKEW
)
rms, camera, distortion, _, _ = cv2.fisheye.calibrate(
    [board] * len(views), views, (WIDTH, HEIGHT), camera, distortion, flags=flags
)
print(f"RMS error {rms:.3f} px from {len(views)} pictures")
print("camera matrix\n", camera)
print("distortion k1..k4", distortion.ravel())
```

To convert detections or features to directions, use `cv2.fisheye.undistortPoints`. It works
on single points, so it avoids the cost of correcting the whole image.
