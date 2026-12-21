# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.

SUMMARY = "Test-pattern NV12 sender for Holoscan Sensor Bridge data-path verification"
LICENSE = "MIT"
LIC_FILES_CHKSUM = "file://${WORKDIR}/LICENSE.md;md5=1666e82d89db999991fa8608cb30e243"

# The sources live outside the layer: h15/ for the code and the repository root for LICENSE.md.
FILESEXTRAPATHS:prepend := "${THISDIR}/../../../h15:${THISDIR}/../../..:"
SRC_URI = "file://tools/hsb_synthetic_sender file://common file://LICENSE.md"
S = "${WORKDIR}/tools/hsb_synthetic_sender"

DEPENDS = "hsb-emulator dlpack zlib"

inherit meson pkgconfig

# Emulator headers include each other by bare name.
CXXFLAGS += "-I${STAGING_INCDIR}/hololink/emulation"
