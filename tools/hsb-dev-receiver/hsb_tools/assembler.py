# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Microchip Technology Inc. and its subsidiaries.
"""Reassembles RoCEv2 RDMA WRITE packets into frames and checks per-packet context.

The frame buffer, issue recording and resynchronization shared with the COE
assembler live in ``AssemblerBase``.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .protocol import (
    ALIGNMENT,
    IMMEDIATE_PAGE_MASK,
    METADATA_LENGTH,
    PSN_MODULO,
    FrameMetadata,
    RocePacket,
    roundup,
)

MAX_ISSUES_PER_FRAME = 8


@dataclass
class StreamExpectations:
    """What the host configured, used to validate every packet."""

    frame_size: int
    payload_size: int
    qp: int
    rkey: int
    page_base: int = 0
    page_increment: int = 0


@dataclass
class AssembledFrame:
    """A RoCEv2 or COE frame closed by its metadata packet."""

    data: bytes
    metadata: FrameMetadata
    packets: int
    bytes_received: int
    psn_gaps: int
    issues: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """True when every byte the sender reported arrived exactly once."""
        return self.bytes_received == self.metadata.bytes_written and not self.issues


class AssemblerBase:
    """Frame buffer and per-frame bookkeeping shared by the RoCEv2 and COE assemblers.

    A packet that starts a frame while another frame is still open means the open
    frame lost its frame-end packet. That frame is dropped, counted in
    ``partial_frames_dropped``, and assembly starts again with the new packet.

    Attributes:
        frame_size: Expected frame size in bytes.
        partial_frames_dropped: Frames abandoned because the next frame started
            before their frame-end packet arrived.
    """

    def __init__(self, frame_size: int, psn_modulo: int) -> None:
        """Allocates the frame buffer.

        Args:
            frame_size: Expected frame size in bytes.
            psn_modulo: Packet sequence numbers wrap at this value.
        """
        self.frame_size = frame_size
        self.partial_frames_dropped = 0
        self._psn_modulo = psn_modulo
        self._metadata_offset = roundup(frame_size, ALIGNMENT)
        self._buffer = bytearray(self._metadata_offset + METADATA_LENGTH)
        self._view = memoryview(self._buffer)
        self._next_psn: int | None = None
        self._synchronized = False
        self._reset_frame()

    def _reset_frame(self) -> None:
        self._bytes_received = 0
        self._packets = 0
        self._psn_gaps = 0
        self._next_offset = 0
        self._issues: list[str] = []

    def _issue(self, text: str) -> None:
        if len(self._issues) < MAX_ISSUES_PER_FRAME:
            self._issues.append(text)

    def _begin_packet(self, starts_frame: bool) -> None:
        if starts_frame and self._packets:
            self.partial_frames_dropped += 1
            self._reset_frame()
        self._packets += 1

    def _check_psn(self, psn: int) -> None:
        # A gap before the first packet of a frame means the previous frame lost its
        # tail: it is counted, but not held against the new frame.
        if self._next_psn is not None and psn != self._next_psn:
            self._psn_gaps += 1
            if self._packets > 1:
                self._issue(f"psn {psn}: expected {self._next_psn}")
        self._next_psn = (psn + 1) % self._psn_modulo

    def _store(self, psn: int, offset: int, payload: memoryview, length: int) -> None:
        if offset != self._next_offset:
            self._issue(
                f"psn {psn}: write at offset {offset}, expected {self._next_offset}"
            )
        end = offset + length
        if offset < 0 or end > self.frame_size:
            self._issue(f"psn {psn}: write [{offset}, {end}) outside frame")
            return
        self._view[offset:end] = payload[:length]
        self._bytes_received += length
        self._next_offset = end

    def _check_padding(self, payload: memoryview, data_length: int) -> None:
        if any(payload[data_length : len(payload) - METADATA_LENGTH]):
            self._issue("non-zero padding before metadata")

    def _check_byte_counts(self, metadata: FrameMetadata) -> None:
        if metadata.bytes_written != self.frame_size:
            self._issue(f"bytes_written {metadata.bytes_written} != {self.frame_size}")
        if self._bytes_received != metadata.bytes_written:
            self._issue(
                f"received {self._bytes_received} of {metadata.bytes_written} bytes"
            )

    def _close_frame(self, metadata: FrameMetadata) -> AssembledFrame:
        frame = AssembledFrame(
            data=bytes(self._view[: self.frame_size]),
            metadata=metadata,
            packets=self._packets,
            bytes_received=self._bytes_received,
            psn_gaps=self._psn_gaps,
            issues=self._issues,
        )
        self._reset_frame()
        return frame


class FrameAssembler(AssemblerBase):
    """Turns RoCEv2 packets into frames, recording any protocol inconsistency."""

    def __init__(self, expectations: StreamExpectations) -> None:
        """Allocates the frame buffer.

        Args:
            expectations: Configured stream parameters.
        """
        super().__init__(expectations.frame_size, PSN_MODULO)
        self.expectations = expectations

    def handle(self, packet: RocePacket) -> AssembledFrame | None:
        """Processes one packet.

        Args:
            packet: Parsed RoCEv2 packet.

        Returns:
            The frame this packet closed, or None.
        """
        starts_frame = packet.virtual_address == self._page_base(packet)
        if not self._synchronized:
            # Captures and late joins start mid-frame: skip until a frame starts.
            if packet.is_frame_end or not starts_frame:
                self._next_psn = None
                return None
            self._synchronized = True
        self._begin_packet(starts_frame)
        self._check_header(packet)

        offset = packet.virtual_address - self.expectations.page_base
        data_length = packet.dma_length
        if packet.is_frame_end:
            if packet.dma_length < METADATA_LENGTH:
                self._issue(f"psn {packet.psn}: frame-end packet shorter than metadata")
                self._reset_frame()
                return None
            # Zero padding up to the 128-byte boundary separates data and metadata.
            data_length = max(
                0, min(packet.dma_length - METADATA_LENGTH, self.frame_size - offset)
            )
        if data_length > 0:
            self._store(packet.psn, offset, packet.payload, data_length)
        if not packet.is_frame_end:
            return None

        metadata = FrameMetadata.parse(
            packet.payload, packet.dma_length - METADATA_LENGTH
        )
        self._check_padding(packet.payload, data_length)
        self._check_frame_end(packet, metadata)
        return self._close_frame(metadata)

    def _check_header(self, packet: RocePacket) -> None:
        self._check_psn(packet.psn)
        if packet.qp != self.expectations.qp:
            self._issue(
                f"psn {packet.psn}: qp 0x{packet.qp:x} != 0x{self.expectations.qp:x}"
            )
        if packet.rkey != self.expectations.rkey:
            self._issue(
                f"psn {packet.psn}: rkey 0x{packet.rkey:x} "
                f"!= 0x{self.expectations.rkey:x}"
            )
        if packet.dma_length > self.expectations.payload_size:
            self._issue(f"psn {packet.psn}: dmalen {packet.dma_length} > payload size")

    def _page_base(self, packet: RocePacket) -> int:
        page = (packet.immediate or 0) & IMMEDIATE_PAGE_MASK
        return self.expectations.page_base + page * self.expectations.page_increment

    def _check_frame_end(self, packet: RocePacket, metadata: FrameMetadata) -> None:
        # The metadata is always the last 128 bytes of the frame-end payload and must
        # land at page_base + roundup(frame_size, 128), embedded or sent alone.
        metadata_address = packet.virtual_address + packet.dma_length - METADATA_LENGTH
        expected_address = self._page_base(packet) + self._metadata_offset
        if metadata_address != expected_address:
            self._issue(
                f"metadata at 0x{metadata_address:x}, expected 0x{expected_address:x}"
            )
        if metadata.psn != packet.psn:
            self._issue(f"metadata psn {metadata.psn} != packet psn {packet.psn}")
        self._check_byte_counts(metadata)
