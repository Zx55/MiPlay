"""Playback diagnostics that do not participate in packet handling decisions."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Literal


RTPPacketEvent = Literal["initial", "expected", "ahead", "late", "duplicate"]


def parse_rtp_info(value: str | None) -> tuple[int | None, int | None]:
    """Extract the non-sensitive sequence and RTP timestamp anchors."""
    if not value:
        return None, None

    seq: int | None = None
    rtptime: int | None = None
    for item in value.replace(",", ";").split(";"):
        key, separator, raw_value = item.partition("=")
        if not separator:
            continue
        key = key.strip().lower()
        raw_value = raw_value.strip()
        try:
            parsed = int(raw_value, 10)
        except ValueError:
            continue
        if key == "seq" and 0 <= parsed <= 0xFFFF:
            seq = parsed
        elif key == "rtptime" and 0 <= parsed <= 0xFFFFFFFF:
            rtptime = parsed
    return seq, rtptime


@dataclass(frozen=True)
class RTPDiagnosticSnapshot:
    received_packets: int
    duplicate_packets: int
    ahead_packets: int
    late_packets: int
    gap_events: int
    gap_packets: int
    invalid_gap_jumps: int
    last_sequence: int | None
    last_timestamp: int | None
    expected_sequence: int | None
    buffer_size: int
    max_buffer_size: int


class RTPDiagnostics:
    """Maintain bounded RTP counters without changing packet ordering or output."""

    def __init__(self, recent_window: int = 512) -> None:
        if recent_window <= 0:
            raise ValueError("recent_window must be positive")
        self._recent_window = recent_window
        self._recent_sequences: deque[int] = deque()
        self._recent_sequence_set: set[int] = set()
        self._received_packets = 0
        self._duplicate_packets = 0
        self._ahead_packets = 0
        self._late_packets = 0
        self._gap_events = 0
        self._gap_packets = 0
        self._invalid_gap_jumps = 0
        self._last_sequence: int | None = None
        self._last_timestamp: int | None = None
        self._max_buffer_size = 0

    def observe(
        self,
        sequence: int,
        timestamp: int,
        expected_sequence: int | None,
        buffer_size: int,
    ) -> RTPPacketEvent:
        """Observe one received packet and classify it relative to current output."""
        sequence &= 0xFFFF
        timestamp &= 0xFFFFFFFF
        self._received_packets += 1
        self._last_sequence = sequence
        self._last_timestamp = timestamp
        self._max_buffer_size = max(self._max_buffer_size, buffer_size)

        if sequence in self._recent_sequence_set:
            self._duplicate_packets += 1
            return "duplicate"

        self._remember(sequence)
        if expected_sequence is None:
            return "initial"

        expected_sequence &= 0xFFFF
        if sequence == expected_sequence:
            return "expected"

        forward_distance = (sequence - expected_sequence) & 0xFFFF
        if forward_distance < 0x8000:
            self._ahead_packets += 1
            return "ahead"

        self._late_packets += 1
        return "late"

    def note_gap(self, expected_sequence: int, resumed_sequence: int) -> int | None:
        """Record a gap only when the existing jitter loop skips to a new packet."""
        gap_packets = (resumed_sequence - expected_sequence) & 0xFFFF
        if gap_packets >= 0x8000:
            self._invalid_gap_jumps += 1
            return None
        if gap_packets:
            self._gap_events += 1
            self._gap_packets += gap_packets
        return gap_packets

    def snapshot(
        self,
        expected_sequence: int | None,
        buffer_size: int,
    ) -> RTPDiagnosticSnapshot:
        return RTPDiagnosticSnapshot(
            received_packets=self._received_packets,
            duplicate_packets=self._duplicate_packets,
            ahead_packets=self._ahead_packets,
            late_packets=self._late_packets,
            gap_events=self._gap_events,
            gap_packets=self._gap_packets,
            invalid_gap_jumps=self._invalid_gap_jumps,
            last_sequence=self._last_sequence,
            last_timestamp=self._last_timestamp,
            expected_sequence=expected_sequence,
            buffer_size=buffer_size,
            max_buffer_size=self._max_buffer_size,
        )

    def _remember(self, sequence: int) -> None:
        self._recent_sequences.append(sequence)
        self._recent_sequence_set.add(sequence)
        while len(self._recent_sequences) > self._recent_window:
            expired = self._recent_sequences.popleft()
            self._recent_sequence_set.discard(expired)
