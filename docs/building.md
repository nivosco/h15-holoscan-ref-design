# Building and flashing the Hailo-15 image

You need this page only to change the Hailo-15 software or to flash a board. To try the
design, use the pre-built image from the [Quick Start](../README.md#quick-start) and go
straight to [Flashing the image](#flashing-the-image).

## Building from source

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
[meta-hailo15-hsb/README.md](../meta-hailo15-hsb/README.md) for the layer contents.

## Flashing the image

A board that runs a Hailo-15 BSP image can update itself over TFTP:

1. Serve the `.swu` file from a TFTP server on a host on the board's network, under the name
   `hailo-update-image-<machine>.swu`. U-Boot asks for exactly that name. `<machine>` is
   `hailo15l-sbc` or `hailo15-sbc` (Hailo-15H).
2. On the board, run `/etc/run_swupdate.sh --batch --server <tftp-server-ip>`. The board
   reboots, writes the image and boots into it.
3. Check `/etc/build-info` on the board for the expected `BUILD_TIME`.

The update replaces the root file system, including `/home/root` and `authorized_keys`. For
the first installation on a new board, follow the Hailo-15 SBC documentation in the
[Hailo Developer Zone](https://hailo.ai/developer-zone/documentation/).
