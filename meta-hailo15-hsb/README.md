# meta-hailo15-hsb

Yocto layer that builds the Hailo-15 side of the Hailo-15 Holoscan Sensor Bridge reference
design into the Hailo-15 BSP image.

| Item | Value |
|---|---|
| Layer collection | `hailo15-hsb` |
| Yocto series | kirkstone |
| Depends on | [meta-hailo-soc](https://github.com/hailo-ai/meta-hailo-soc) v1.13.0 (Hailo Media Library recipes) |
| Machines | `hailo15l-sbc`, `hailo15-sbc-rev3-1` |

## Recipes

| Recipe | Contents |
|---|---|
| `h15-hsb-sender` | The sender, `h15-hsb-make-config`, the init script `/etc/init.d/h15-hsb-sender` and its settings `/etc/default/h15-hsb-sender` |
| `hsb-emulator` | NVIDIA HSB Emulator 3.0.0, built without CUDA, with the patches in `files/` |
| `hsb-synthetic-sender` | Test-pattern sender for data-path verification |
| `dlpack` | DLPack header, needed by the HSB Emulator |
| `packagegroup-hailo15-hsb` | All of the above |

`recipes-core/images/core-image-hailo-dev.bbappend` adds `packagegroup-hailo15-hsb` to
`core-image-hailo-dev`. To add the design to another image, add the package group to its
`IMAGE_INSTALL`.

## Usage

Add the layer to a meta-hailo-soc v1.13.0 build, as the top-level
[README](../README.md#building-from-source) shows:

```bash
bitbake-layers add-layer <path-to-repository>/meta-hailo15-hsb
bitbake core-image-hailo-dev hailo-update-image
```

The sender and synthetic sender recipes build their sources from `h15/` in this repository,
not from a fetched archive. Keep the layer inside the repository checkout.

## Runtime behavior

The sender starts at boot and takes over the camera. To keep it from starting, set
`HSB_SENDER_ENABLED=0` in `/etc/default/h15-hsb-sender`, then run
`/etc/init.d/h15-hsb-sender stop`. The same file holds the interface and the sender options.
