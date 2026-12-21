# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.

SUMMARY = "Hailo-15 Holoscan Sensor Bridge reference design"
LICENSE = "MIT"

inherit packagegroup

RDEPENDS:${PN} = " \
    h15-hsb-sender \
    hsb-emulator-examples \
    hsb-synthetic-sender \
"
