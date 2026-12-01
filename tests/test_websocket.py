#!/usr/bin/env python3
"""Offline RFC6455 tests using socket pairs and an ephemeral loopback fake server.

No Codex/Herdr backends, subprocesses, certificates or filesystem artifacts.
"""

import base64
import hashlib
import json
import os
from pathlib import Path
import runpy
import socket
import ssl
import struct
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True

from super_agent import websocket_transport as ws
from super_agent.websocket_transport import MAX_MESSAGE, WebSocketError, WebSocketTransport, validate_url

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def exact(connection, count):
    result = bytearray()
    while len(result) < count:
        chunk = connection.recv(count - len(result))
        if not chunk:
            raise EOFError("fake peer EOF")
        result.extend(chunk)
    return bytes(result)


def frame(payload=b"", opcode=1, fin=True):
    payload = payload.encode("utf-8") if isinstance(payload, str) else payload
    first = (0x80 if fin else 0) | opcode
    if len(payload) < 126:
        return bytes([first, len(payload)]) + payload
    if len(payload) < 65536:
        return bytes([first, 126]) + struct.pack("!H", len(payload)) + payload
    return bytes([first, 127]) + struct.pack("!Q", len(payload)) + payload


def client_frame(connection):
    first, second = exact(connection, 2)
    if not second & 128:
        raise AssertionError("Client frame must be masked")
    length = second & 127
    if length == 126:
        length = struct.unpack("!H", exact(connection, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", exact(connection, 8))[0]
    mask = exact(connection, 4)
    masked = exact(connection, length)
    payload = bytes(value ^ mask[index % 4] for index, value in enumerate(masked))
    return first & 15, payload, mask, second & 127


def upgrade(request):
    key = next(line.split(":", 1)[1].strip() for line in request.split("\r\n")
               if line.lower().startswith("sec-websocket-key:"))
    accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    return ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            "Connection: keep-alive, Upgrade\r\nSec-WebSocket-Accept: " + accept + "\r\n\r\n").encode()


class Peer:
    """Independent fake server sharing no production codec implementation."""

    def __init__(self, test, script=None, response=upgrade):
        self.test = test
        self.client, self.server = socket.socketpair()
        self.client.settimeout(2)
        self.server.settimeout(3)
        self.script, self.response = script, response
        self.errors = []
        self.request = None
        self.transport = None
        self.thread = threading.Thread(target=self._serve, daemon=True)
        test.addCleanup(self.close)
        self.thread.start()

    def _serve(self):
        try:
            header = bytearray()
            while not header.endswith(b"\r\n\r\n"):
                header.extend(exact(self.server, 1))
                if len(header) > 20000:
                    raise AssertionError("Unbounded client handshake")
            self.request = header.decode("ascii")
            self.server.sendall(self.response(self.request))
            if self.script:
                self.script(self.server)
        except Exception as exc:
            self.errors.append(exc)
        finally:
            self.server.close()

    def open(self, url="unix:///offline-websocket.sock", timeout=1):
        def connect(transport):
            transport._socket = self.client
        with patch.object(WebSocketTransport, "_connect", connect):
            self.transport = WebSocketTransport(url, timeout)
        return self.transport

    def wait(self):
        self.thread.join(3)
        self.test.assertFalse(self.thread.is_alive(), "fake server did not finish")
        self.test.assertEqual(self.errors, [])

    def close(self):
        if self.transport is not None:
            self.transport.terminate()
        for connection in (self.client, self.server):
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        self.thread.join(3)


class WebSocketTests(unittest.TestCase):
    def setUp(self):
        for name in ("run", "Popen"):
            guard = patch.object(subprocess, name, side_effect=AssertionError("No real subprocess"))
            guard.start()
            self.addCleanup(guard.stop)

    def test_import_and_invalid_urls_perform_no_io(self):
        with patch.object(ws.socket, "create_connection", side_effect=AssertionError("No TCP")), \
                patch.object(ws.socket, "socket", side_effect=AssertionError("No Unix")), \
                patch.object(ws.socket, "getaddrinfo", side_effect=AssertionError("No DNS")):
            runpy.run_path(str(Path(ws.__file__)), run_name="__main__")
            for url in (None, "", "http://localhost", "ws://example.test", "ws://192.168.1.2",
                        "ws://0.0.0.0", "ws://[::]", "ws://localhost@127.0.0.1", "wss://user:pass@host",
                        "unix://user@host/path", "unix://localhost/socket", "unix://relative",
                        "unix:///sock?x=1", "unix:///sock#frag", "unix:///sock%00", "unix:///",
                        "ws://localhost:0", "ws://localhost:65536", "ws://localhost:",
                        "ws://localhost/\r\nX:1", "wss://host/#", "ws://127.0.0.1%2fexample"):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    WebSocketTransport(url)

    def test_valid_endpoint_shapes(self):
        self.assertEqual(validate_url("unix:///absolute/socket")['path'], "/absolute/socket")
        self.assertEqual(validate_url("unix:///absolute/socket%20name")['path'], "/absolute/socket name")
        self.assertEqual(validate_url("ws://[::1]:321/path?x=1")['host_header'], "[::1]:321")
        self.assertEqual(validate_url("wss://example.test/path")['port'], 443)
        self.assertEqual(validate_url("ws://localhost")['resource'], "/")

    def test_handshake_buffered_first_frame_and_text_iteration(self):
        peer = Peer(self, response=lambda request: upgrade(request) + frame('{"value":"中文"}'))
        transport = peer.open()
        self.assertEqual(next(transport.stdout), '{"value":"中文"}\n')
        self.assertIn("GET / HTTP/1.1\r\n", peer.request)
        self.assertIn("Sec-WebSocket-Version: 13\r\n", peer.request)
        self.assertEqual(transport.stderr.read(), "")
        peer.wait()

    def test_bad_handshake_status_accept_headers_extensions_and_limits(self):
        changes = [lambda r: upgrade(r).replace(b"101 Switching", b"200 Switching"),
                   lambda r: upgrade(r).replace(b"Sec-WebSocket-Accept:", b"Wrong-Accept:"),
                   lambda r: upgrade(r).replace(b"Sec-WebSocket-Accept: ", b"Sec-WebSocket-Accept: \xff"),
                   lambda r: upgrade(r).replace(b"Upgrade: websocket", b"Upgrade: other"),
                   lambda r: upgrade(r).replace(b"keep-alive, Upgrade", b"keep-alive"),
                   lambda r: upgrade(r).replace(b"\r\n\r\n", b"\r\nSec-WebSocket-Extensions: permessage-deflate\r\n\r\n"),
                   lambda r: upgrade(r).replace(b"\r\n\r\n", b"\r\nSec-WebSocket-Protocol: unrequested\r\n\r\n"),
                   lambda r: upgrade(r).replace(b"\r\n\r\n", b"\r\n malformed header\r\n\r\n"),
                   lambda r: b"HTTP/1.1 101\r\nX: " + b"a" * (ws.MAX_HEADER + 1) + b"\r\n\r\n",
                   lambda r: b"HTTP/1.1 101\r\nX: " + b"a" * (ws.MAX_HEADER + 1)]
        for response in changes:
            peer = Peer(self, response=response)
            with self.assertRaises(WebSocketError):
                peer.open()
            self.assertEqual(peer.client.fileno(), -1)
        def wrong_accept(request):
            response = upgrade(request)
            return response.replace(b"Sec-WebSocket-Accept: ", b"Sec-WebSocket-Accept: wrong-")
        peer = Peer(self, response=wrong_accept)
        with self.assertRaises(WebSocketError):
            peer.open()
        peer = Peer(self, response=lambda r: upgrade(r).replace(
            b"\r\n\r\n", b"\r\nSec-WebSocket-Accept: duplicate\r\n\r\n"))
        with self.assertRaises(WebSocketError):
            peer.open()

    def test_handshake_timeout_and_eof_no_reconnect(self):
        wait = threading.Event()
        peer = Peer(self, response=lambda request: (wait.wait(0.1) and b"") or b"")
        with self.assertRaises(TimeoutError):
            peer.open(timeout=0.02)
        wait.set()
        peer = Peer(self, response=lambda request: b"")
        with self.assertRaises(WebSocketError):
            peer.open()

    def test_client_mask_extended_lengths_and_partial_writes_flush(self):
        payloads = ["small", "a" * 126, "b" * 65536, "中文"]
        received = []
        def script(connection):
            for expected in payloads:
                opcode, payload, mask, length_code = client_frame(connection)
                self.assertEqual(opcode, 1)
                self.assertEqual(payload.decode(), expected)
                received.append((mask, length_code))
            connection.sendall(frame("ok"))
        peer = Peer(self, script)
        transport = peer.open()
        self.assertEqual(transport.stdin.write("sm"), 2)
        transport.stdin.write("all\n" + payloads[1] + "\n" + payloads[2] + "\n")
        transport.stdin.write("中文")
        transport.stdin.flush()
        self.assertEqual(transport.stdout.read(), "ok\n")
        peer.wait()
        self.assertEqual([code for _, code in received], [5, 126, 127, 6])
        self.assertEqual(len({mask for mask, _ in received}), 4)

    def test_server_extended_lengths_and_partial_record_reads(self):
        def script(connection):
            for payload in ("x" * 126, "y" * 65536, "hello"):
                connection.sendall(frame(payload))
        peer = Peer(self, script)
        transport = peer.open()
        self.assertEqual(next(transport.stdout), "x" * 126 + "\n")
        self.assertEqual(next(transport.stdout), "y" * 65536 + "\n")
        self.assertEqual(transport.stdout.read(2), "he")
        self.assertEqual(transport.stdout.readline(), "llo\n")
        peer.wait()

    def test_fragmented_multibyte_text_ping_pong_and_close(self):
        text = '{"value":"中文"}'.encode()
        split = text.index("中".encode()) + 1
        close_payload = struct.pack("!H", 1000) + "bye".encode()
        def script(connection):
            connection.sendall(frame(text[:split], fin=False) + frame(b"check", opcode=9))
            opcode, payload, _, _ = client_frame(connection)
            self.assertEqual((opcode, payload), (10, b"check"))
            connection.sendall(frame(b"ignored", opcode=10) + frame(text[split:], opcode=0))
            connection.sendall(frame(close_payload, opcode=8))
            opcode, payload, _, _ = client_frame(connection)
            self.assertEqual((opcode, payload), (8, close_payload))
        peer = Peer(self, script)
        transport = peer.open()
        self.assertEqual(list(transport.stdout), ['{"value":"中文"}\n'])
        self.assertEqual(transport.wait(0.1), 0)
        peer.wait()

    def test_invalid_frames_fail_closed(self):
        malformed = [b"\xc1\x00", b"\x81\x80", frame(b"binary", opcode=2),
                     frame(opcode=3), frame(b"unexpected", opcode=0),
                     frame(b"first", fin=False) + frame(b"second"),
                     frame(b"ping", opcode=9, fin=False), b"\x89\x7e\x00\x7e",
                     b"\x81\x7e\x00\x01", b"\x81\x7f" + struct.pack("!Q", 126),
                     b"\x81\x7f" + struct.pack("!Q", 1 << 63), frame(b"\xff"),
                     frame(b"x", opcode=8), frame(struct.pack("!H", 1005), opcode=8),
                     frame(struct.pack("!H", 1000) + b"\xff", opcode=8)]
        for data in malformed:
            peer = Peer(self, lambda connection: connection.sendall(data))
            transport = peer.open()
            with self.subTest(data=data[:20]), self.assertRaises(WebSocketError):
                next(transport.stdout)
            self.assertEqual(transport.poll(), 1)
            self.assertEqual(transport._socket.fileno(), -1)

    def test_message_limits_before_payload_and_across_fragments(self):
        peer = Peer(self, lambda connection: connection.sendall(frame(b"x" * MAX_MESSAGE)))
        transport = peer.open(timeout=2)
        record = next(transport.stdout)
        self.assertEqual(len(record), MAX_MESSAGE + 1)
        self.assertTrue(record.endswith("\n"))
        peer.wait()
        peer = Peer(self, lambda connection: connection.sendall(
            b"\x81\x7f" + struct.pack("!Q", MAX_MESSAGE + 1)))
        transport = peer.open()
        with self.assertRaises(WebSocketError) as caught:
            next(transport.stdout)
        self.assertEqual(caught.exception.code, 1009)
        # Small test cap demonstrates cumulative bounds independent of frame cap.
        peer = Peer(self, lambda connection: connection.sendall(frame(b"a" * 20, fin=False) + frame(b"b" * 20, opcode=0)))
        transport = peer.open()
        with patch.object(ws, "MAX_MESSAGE", 32), self.assertRaises(WebSocketError):
            next(transport.stdout)
        peer = Peer(self, lambda connection: connection.sendall(frame("ready")))
        transport = peer.open()
        for value in ("a" * (MAX_MESSAGE + 1), "中" * (MAX_MESSAGE // 3 + 1)):
            with self.assertRaises(ValueError):
                transport.stdin.write(value)
            self.assertLessEqual(len(transport.stdin._buffer), MAX_MESSAGE)

    def test_partial_frame_timeout_and_abrupt_eof(self):
        gate = threading.Event()
        def script(connection):
            connection.sendall(b"\x81\x05a")
            gate.wait(0.2)
        peer = Peer(self, script)
        transport = peer.open(timeout=0.02)
        with self.assertRaises(TimeoutError):
            next(transport.stdout)
        gate.set()
        self.assertEqual(transport.poll(), 1)
        peer = Peer(self, lambda connection: connection.sendall(b"\x81\x05a"))
        transport = peer.open()
        with self.assertRaises(WebSocketError):
            next(transport.stdout)

    def test_local_terminate_kill_wait_only_close_connection(self):
        closed = []
        def script(connection):
            opcode, payload, _, _ = client_frame(connection)
            closed.append((opcode, payload))
        peer = Peer(self, script)
        transport = peer.open()
        with self.assertRaises(subprocess.TimeoutExpired):
            transport.wait(0.01)
        transport.terminate()
        transport.terminate()
        transport.kill()
        self.assertEqual(transport.wait(0.1), 0)
        self.assertEqual(transport.stdout.read(), "")
        with self.assertRaises(BrokenPipeError):
            transport.stdin.write("{}\n")
        peer.wait()
        self.assertEqual(closed, [(8, struct.pack("!H", 1000))])

    def test_idle_reader_wakes_on_local_close_and_blocked_writes_timeout(self):
        gate = threading.Event()
        peer = Peer(self, lambda connection: gate.wait(1))
        transport = peer.open()
        results, errors = [], []
        started = threading.Event()
        def read():
            try:
                started.set()
                results.append(transport.stdout.read())
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        self.assertTrue(started.wait(1))
        transport.kill()
        thread.join(1)
        gate.set()
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, [""])
        peer.wait()
        gate = threading.Event()
        peer = Peer(self, lambda connection: gate.wait(1))
        peer.client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        transport = peer.open(timeout=0.03)
        with self.assertRaises(TimeoutError):
            transport.stdin.write("x" * 65536 + "\n")
        self.assertEqual(transport.wait(0.1), 1)
        gate.set()
        peer.wait()

    @unittest.skipUnless(hasattr(socket, "SO_PEERCRED") and hasattr(os, "getuid"), "No peer UID API")
    def test_unix_checks_peer_uid_before_http_upgrade(self):
        for uid in (os.getuid(), os.getuid() + 1):
            peer = Peer(self, response=lambda request: upgrade(request) + frame("hello"))
            wrapped = Mock(wraps=peer.client)
            wrapped.connect = Mock()
            wrapped.getsockopt = Mock(return_value=struct.pack("3i", 123, uid, 456))
            with patch.object(ws.socket, "socket", return_value=wrapped):
                if uid == os.getuid():
                    transport = WebSocketTransport("unix:///fake/socket", 1)
                    peer.transport = transport
                    self.assertEqual(next(transport.stdout), "hello\n")
                else:
                    with self.assertRaises(WebSocketError):
                        WebSocketTransport("unix:///fake/socket", 1)
                    self.assertIsNone(peer.request)
            wrapped.connect.assert_called_once_with("/fake/socket")
            wrapped.getsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))

    def test_tls_uses_default_verified_context_and_sni_failure_has_no_fallback(self):
        peer = Peer(self, response=lambda request: upgrade(request) + frame("secure"))
        context = Mock()
        context.wrap_socket.return_value = peer.client
        with patch.object(ws.socket, "create_connection", return_value=peer.client) as connect, \
                patch.object(ws.ssl, "create_default_context", return_value=context) as default:
            transport = WebSocketTransport("wss://example.test/path?x=1", 1)
            peer.transport = transport
            self.assertEqual(next(transport.stdout), "secure\n")
        default.assert_called_once_with()
        context.wrap_socket.assert_called_once_with(peer.client, server_hostname="example.test")
        connect.assert_called_once_with(("example.test", 443), 1)
        self.assertIn("GET /path?x=1 HTTP/1.1", peer.request)
        client, server = socket.socketpair()
        self.addCleanup(server.close)
        context.wrap_socket.side_effect = ssl.SSLCertVerificationError("certificate rejected")
        with patch.object(ws.socket, "create_connection", return_value=client) as connect, \
                patch.object(ws.ssl, "create_default_context", return_value=context):
            with self.assertRaises(ssl.SSLCertVerificationError):
                WebSocketTransport("wss://example.test", 1)
        connect.assert_called_once()
        self.assertEqual(client.fileno(), -1)

    def test_localhost_dns_is_vetted_no_nonloopback_dial(self):
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("203.0.113.1", 80))]
        with patch.object(ws.socket, "getaddrinfo", return_value=addresses), \
                patch.object(ws.socket, "create_connection", side_effect=AssertionError("Unsafe dial")):
            with self.assertRaises(WebSocketError):
                WebSocketTransport("ws://localhost", 1)

    def test_real_loopback_fake_server_no_backend_access(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(2)
        self.addCleanup(listener.close)
        errors = []
        def serve():
            try:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(2)
                    request = bytearray()
                    while not request.endswith(b"\r\n\r\n"):
                        request.extend(exact(connection, 1))
                    connection.sendall(upgrade(request.decode()) + frame("fake server"))
                    opcode, _, _, _ = client_frame(connection)
                    self.assertEqual(opcode, 8)
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        transport = WebSocketTransport("ws://127.0.0.1:" + str(listener.getsockname()[1]) + "/rpc", 1)
        self.addCleanup(transport.terminate)
        self.assertEqual(next(transport.stdout), "fake server\n")
        transport.terminate()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
