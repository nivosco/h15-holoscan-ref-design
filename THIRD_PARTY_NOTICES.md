# Third-Party Notices

The code in this repository is licensed under the MIT License (see [LICENSE.md](LICENSE.md)).
This file lists the third-party material that the repository contains or that the design uses.

## Included in this repository

| Material | Origin | License |
|---|---|---|
| Patches `0001`-`0005` in `meta-hailo15-hsb/recipes-hsb/hsb-emulator/files/` | Changes to the HSB Emulator of [NVIDIA Holoscan Sensor Bridge](https://github.com/nvidia-holoscan/holoscan-sensor-bridge) 3.0.0 | Apache-2.0 |
| `hailo_analytics.Frame` field numbers in `tools/hsb-dev-receiver/hsb_tools/detections.py` | `analytics_metadata.proto` in [Hailo Media Library](https://github.com/hailo-ai/hailo-media-library) 1.13.0 | MIT |

## Built into the Hailo-15 image

The recipes in `meta-hailo15-hsb` fetch and build these:

| Component | Use | License |
|---|---|---|
| [NVIDIA Holoscan Sensor Bridge](https://github.com/nvidia-holoscan/holoscan-sensor-bridge) 3.0.0 (HSB Emulator) | HSB protocol stack of the sender | Apache-2.0 |
| [DLPack](https://github.com/dmlc/dlpack) | Tensor header used by the HSB Emulator | Apache-2.0 |
| [Hailo Media Library](https://github.com/hailo-ai/hailo-media-library) 1.13.0 | Camera pipeline, detection and tracking | MIT |
| [cxxopts](https://github.com/jarro2783/cxxopts) | Sender command line | MIT |
| [Protocol Buffers](https://github.com/protocolbuffers/protobuf) | Detection metadata encoding | BSD-3-Clause |
| [ZeroMQ](https://github.com/zeromq/libzmq), through the media library | Detection metadata transport | MPL-2.0 |
| [zlib](https://zlib.net) | Frame CRC | Zlib |

All other packages in the image come from the Hailo-15 BSP
([meta-hailo-soc](https://github.com/hailo-ai/meta-hailo-soc) v1.13.0) and Yocto kirkstone. A
Yocto build writes the license of every package in an image to `build/tmp/deploy/licenses/`.

## Used by the host software

The host tools (`tools/`) and the Holoscan viewer (`thor/`) use these. They are installed
separately and are not part of this repository:

| Component | Use | License |
|---|---|---|
| [NVIDIA Holoscan SDK](https://github.com/nvidia-holoscan/holoscan-sdk) 5.0 | Viewer application framework | Apache-2.0 |
| [NVIDIA Holoscan Sensor Bridge](https://github.com/nvidia-holoscan/holoscan-sensor-bridge) 3.0.0 | Viewer COE receiver | Apache-2.0 |
| [CUDA Python](https://github.com/NVIDIA/cuda-python) | Viewer CUDA context | NVIDIA Software License |
| [CuPy](https://github.com/cupy/cupy) | Viewer GPU color conversion | MIT |
| [NumPy](https://github.com/numpy/numpy) | Host tools | BSD-3-Clause |
| [OpenCV](https://github.com/opencv/opencv-python) (optional) | Host tools live view | Apache-2.0 |
| [pyzmq](https://github.com/zeromq/pyzmq) (optional) | Detection metadata receiver | BSD-3-Clause |
| [pytest](https://github.com/pytest-dev/pytest) (tests only) | Unit tests | MIT |

NVIDIA, Jetson, Thor and Holoscan are trademarks of NVIDIA Corporation.
