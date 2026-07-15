import logging

from miplay.airplay.audio_stream import AudioStreamServer
from miplay.airplay.diagnostics import RTPDiagnostics, parse_rtp_info


def test_parse_rtp_info_extracts_only_valid_anchors():
    assert parse_rtp_info("seq=1234;rtptime=987654") == (1234, 987654)
    assert parse_rtp_info("url=rtsp://example/stream;rtptime=9;seq=7") == (7, 9)
    assert parse_rtp_info("seq=invalid;rtptime=4294967296") == (None, None)
    assert parse_rtp_info(None) == (None, None)


def test_rtp_diagnostics_tracks_continuous_packets_and_wraparound():
    diagnostics = RTPDiagnostics()

    assert diagnostics.observe(65534, 1000, None, 0) == "initial"
    assert diagnostics.observe(65535, 1352, 65535, 0) == "expected"
    assert diagnostics.observe(0, 1704, 0, 0) == "expected"
    assert diagnostics.observe(1, 2056, 1, 0) == "expected"

    snapshot = diagnostics.snapshot(expected_sequence=2, buffer_size=0)
    assert snapshot.received_packets == 4
    assert snapshot.duplicate_packets == 0
    assert snapshot.ahead_packets == 0
    assert snapshot.late_packets == 0
    assert snapshot.gap_packets == 0


def test_rtp_diagnostics_distinguishes_duplicate_reorder_late_and_gap():
    diagnostics = RTPDiagnostics()

    assert diagnostics.observe(10, 1000, None, 0) == "initial"
    assert diagnostics.observe(12, 1704, 11, 0) == "ahead"
    assert diagnostics.observe(11, 1352, 11, 1) == "expected"
    assert diagnostics.observe(12, 1704, 13, 0) == "duplicate"
    assert diagnostics.observe(9, 648, 13, 3) == "late"
    assert diagnostics.note_gap(13, 15) == 2

    snapshot = diagnostics.snapshot(expected_sequence=15, buffer_size=3)
    assert snapshot.received_packets == 5
    assert snapshot.duplicate_packets == 1
    assert snapshot.ahead_packets == 1
    assert snapshot.late_packets == 1
    assert snapshot.gap_events == 1
    assert snapshot.gap_packets == 2
    assert snapshot.buffer_size == 3
    assert snapshot.max_buffer_size == 3


def test_rtp_diagnostics_rejects_backward_jump_as_gap_but_accepts_wraparound():
    diagnostics = RTPDiagnostics()

    assert diagnostics.note_gap(100, 99) is None
    assert diagnostics.note_gap(65535, 0) == 1

    snapshot = diagnostics.snapshot(expected_sequence=0, buffer_size=0)
    assert snapshot.invalid_gap_jumps == 1
    assert snapshot.gap_events == 1
    assert snapshot.gap_packets == 1


def test_rtp_diagnostics_recent_history_is_bounded():
    diagnostics = RTPDiagnostics(recent_window=2)

    diagnostics.observe(1, 1000, None, 0)
    diagnostics.observe(2, 1352, 2, 0)
    diagnostics.observe(3, 1704, 3, 0)

    assert diagnostics.observe(1, 2056, 1, 0) == "expected"
    assert diagnostics.snapshot(2, 0).duplicate_packets == 0


def test_stream_diagnostics_track_clients_and_pending_bytes_without_consuming_audio():
    stream = AudioStreamServer("127.0.0.1")

    started = stream._diagnostic_client_started("client-1", "wav")
    stream._diagnostic_pending_changed("client-1", 4096)
    snapshot = stream.diagnostic_snapshot()

    assert started["client_count"] == 1
    assert snapshot["client_count"] == 1
    assert snapshot["pending_bytes"] == 4096
    assert snapshot["generation_pending_high_water_bytes"] == 4096
    assert snapshot["queue_size"] == 0

    ended = stream._diagnostic_client_ended("client-1")
    assert ended["pending_high_water_bytes"] == 4096
    assert ended["remaining_clients"] == 0


def test_stream_generation_high_water_resets_when_stream_restarts(caplog):
    stream = AudioStreamServer("127.0.0.1")
    stream._diagnostic_client_started("client-1", "wav")
    stream._diagnostic_pending_changed("client-1", 4096)
    stream._diagnostic_pending_changed("client-1", -4096)
    assert stream.diagnostic_snapshot()["generation_pending_high_water_bytes"] == 4096

    with caplog.at_level(logging.DEBUG, logger="miplay"):
        stream.start_streaming()

    snapshot = stream.diagnostic_snapshot()
    assert snapshot["generation_pending_high_water_bytes"] == 0
    assert "previous_generation_pending_high_water_bytes=4096" in caplog.text
    assert "generation_pending_baseline_bytes=0" in caplog.text
    stream._diagnostic_client_ended("client-1")
