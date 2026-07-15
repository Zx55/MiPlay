import socket
from unittest.mock import Mock

from miplay.airplay.server import AirPlayServer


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
