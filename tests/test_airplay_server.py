import logging
import socket
from unittest.mock import Mock, patch

import pytest

from miplay.airplay.server import AP1Security, AirPlayServer


class FakeRTPSocket:
    def __init__(self, packets: list[bytes]):
        self._packets = iter(packets)
        self.closed = False

    def recvfrom(self, _size: int) -> tuple[bytes, tuple[str, int]]:
        try:
            return next(self._packets), ("127.0.0.1", 7000)
        except StopIteration as error:
            raise OSError("test stream complete") from error

    def close(self) -> None:
        self.closed = True


def build_rtp_packet(sequence: int, timestamp: int, payload: bytes) -> bytes:
    return (
        b"\x80\x60"
        + sequence.to_bytes(2, "big")
        + timestamp.to_bytes(4, "big")
        + b"\x00\x00\x00\x00"
        + payload
    )


def test_options_probe_disconnect_does_not_stop_active_session():
    server = AirPlayServer("127.0.0.1")
    server._running = True
    server._is_playing = True
    server.on_play_stop = Mock()
    server_sock, client_sock = socket.socketpair()

    try:
        client_sock.sendall(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n")
        client_sock.shutdown(socket.SHUT_WR)

        server._handle_rtsp_client(server_sock, ("local", 0))

        assert b"RTSP/1.0 200 OK" in client_sock.recv(4096)
        assert server.is_playing is True
        server.on_play_stop.assert_not_called()
    finally:
        client_sock.close()


def test_record_advertises_classic_airplay_latency():
    server = AirPlayServer("127.0.0.1")
    server._stream_server = Mock()
    server._stream_server.stream_url = "http://127.0.0.1/stream.wav"
    server.on_play_start = None
    sock = Mock()

    server._handle_record(sock, "3")

    response = sock.sendall.call_args.args[0]
    assert b"RTSP/1.0 200 OK" in response
    assert b"Audio-Latency: 11025\r\n" in response


def test_flush_diagnostic_logs_anchor_without_changing_flush_behavior(caplog):
    server = AirPlayServer("127.0.0.1")
    server._running = True
    server._stream_server = Mock()
    server._stream_server.diagnostic_snapshot.return_value = {
        "session_id": 123,
        "queue_size": 4,
        "client_count": 1,
        "pending_bytes": 4096,
    }
    server_sock, client_sock = socket.socketpair()

    try:
        client_sock.sendall(
            b"FLUSH * RTSP/1.0\r\n"
            b"CSeq: 25\r\n"
            b"rtp-info: seq=321;rtptime=654321\r\n\r\n"
        )
        client_sock.shutdown(socket.SHUT_WR)

        with caplog.at_level(logging.DEBUG, logger="miplay"):
            server._handle_rtsp_client(server_sock, ("local", 0))

        response = client_sock.recv(4096)
        assert b"RTSP/1.0 200 OK" in response
        server._stream_server.start_streaming.assert_called_once_with()
        assert "event=flush" in caplog.text
        assert "method=FLUSH" in caplog.text
        assert "cseq=25" in caplog.text
        assert "anchor_seq=321" in caplog.text
        assert "anchor_rtptime=654321" in caplog.text
        assert "queue_size=4" in caplog.text
        assert "http_pending_bytes=4096" in caplog.text
    finally:
        client_sock.close()


def test_flushbuffered_is_observed_without_changing_current_noop_behavior(caplog):
    server = AirPlayServer("127.0.0.1")
    server._running = True
    server._stream_server = Mock()
    server._stream_server.diagnostic_snapshot.return_value = {
        "session_id": 123,
        "queue_size": 4,
        "client_count": 1,
        "pending_bytes": 4096,
    }
    server_sock, client_sock = socket.socketpair()

    try:
        client_sock.sendall(
            b"FLUSHBUFFERED * RTSP/1.0\r\n"
            b"CSeq: 26\r\n"
            b"RTP-Info: seq=322;rtptime=654673\r\n\r\n"
        )
        client_sock.shutdown(socket.SHUT_WR)

        with caplog.at_level(logging.DEBUG, logger="miplay"):
            server._handle_rtsp_client(server_sock, ("local", 0))

        assert b"RTSP/1.0 200 OK" in client_sock.recv(4096)
        server._stream_server.start_streaming.assert_not_called()
        assert "event=flush" in caplog.text
        assert "method=FLUSHBUFFERED" in caplog.text
        assert "anchor_seq=322" in caplog.text
        assert "anchor_rtptime=654673" in caplog.text
    finally:
        client_sock.close()


def test_flush_diagnostics_do_not_collect_stream_state_at_info_level(caplog):
    server = AirPlayServer("127.0.0.1")
    server._stream_server = Mock()

    with caplog.at_level(logging.INFO, logger="miplay"):
        server._log_flush_diagnostics(
            "FLUSH",
            {"RTP-Info": "seq=321;rtptime=654321"},
            "25",
            "test-session",
        )

    server._stream_server.diagnostic_snapshot.assert_not_called()
    assert "AirPlayDiag event=flush" not in caplog.text


@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
@pytest.mark.parametrize(
    ("packets", "expected_payloads"),
    [
        ([(1, b"1"), (2, b"2"), (3, b"3")], [b"1", b"2", b"3"]),
        ([(1, b"1"), (3, b"3"), (2, b"2")], [b"1", b"2", b"3"]),
        ([(1, b"1"), (2, b"2"), (2, b"2-duplicate"), (3, b"3")], [b"1", b"2", b"3"]),
        ([(1, b"1"), (3, b"3"), (4, b"4"), (5, b"5")], [b"1", b"3", b"4", b"5"]),
        ([(65534, b"a"), (65535, b"b"), (0, b"c"), (1, b"d")], [b"a", b"b", b"c", b"d"]),
    ],
)
def test_rtp_diagnostics_do_not_change_existing_packet_output(
    caplog,
    log_level,
    packets,
    expected_payloads,
):
    server = AirPlayServer("127.0.0.1")
    server._running = True
    server._stream_server = Mock()
    server._stream_server._active = True
    rtp_socket = FakeRTPSocket(
        [
            build_rtp_packet(sequence, index * 352, payload)
            for index, (sequence, payload) in enumerate(packets)
        ]
    )

    with caplog.at_level(log_level, logger="miplay"):
        server._rtp_receive_loop(rtp_socket, "test-session")

    written_payloads = [
        call.args[0]
        for call in server._stream_server.write_pcm.call_args_list
    ]
    assert written_payloads == expected_payloads
    assert rtp_socket.closed is True


def test_options_diagnostic_does_not_log_authentication_values(caplog):
    server = AirPlayServer("127.0.0.1")
    server._running = True
    server_sock, client_sock = socket.socketpair()
    rtsp_sock = Mock(wraps=server_sock)
    rtsp_sock.getsockname.return_value = ("127.0.0.1", 7000)

    try:
        client_sock.sendall(
            b"OPTIONS * RTSP/1.0\r\n"
            b"CSeq: 1\r\n"
            b"Apple-Challenge: secret-challenge-value\r\n\r\n"
        )
        client_sock.shutdown(socket.SHUT_WR)

        with patch.object(AP1Security, "compute_apple_response", return_value="secret-response-value"):
            with caplog.at_level(logging.DEBUG, logger="miplay"):
                server._handle_rtsp_client(rtsp_sock, ("local", 0))

        assert b"Apple-Response: secret-response-value" in client_sock.recv(4096)
        assert "Apple-Challenge: present" in caplog.text
        assert "Apple-Response: generated" in caplog.text
        assert "secret-challenge-value" not in caplog.text
        assert "secret-response-value" not in caplog.text
    finally:
        client_sock.close()
