"""Small RFC6455 text transport exposing the streams used by CodexAdapter.

No discovery, redirects, reconnects, subprocesses or third-party dependencies.
Each incoming WebSocket message is one stdout record; stdin accepts NDJSON
records (or one incomplete record completed by flush). Idle reads can wait for
notifications indefinitely; connect, handshake, partial frames and writes are
bounded by timeout. terminate/kill affect only this connection, never the server.
"""

import base64
import hashlib
import hmac
import io
import ipaddress
import math
import os
import re
import select
import socket
import ssl
import struct
import subprocess
import threading
import time
from urllib.parse import quote, unquote, urlsplit

MAX_MESSAGE = 4 * 1024 * 1024
MAX_HEADER = 16 * 1024
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocketError(OSError):
    def __init__(self, message, code=1002):
        super().__init__(message)
        self.code = code


def validate_url(url):
    """Validate without I/O; return the one explicitly selected endpoint."""
    if (not isinstance(url, str) or not url
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
        raise ValueError("WebSocket URL must be nonempty and contain no controls/whitespace")
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"unix", "ws", "wss"}:
            raise ValueError("Expected unix://, ws:// or wss:// URL")
        if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
            raise ValueError("URI credentials are forbidden")
        if "#" in url:
            raise ValueError("URL fragments are forbidden")
        if parsed.scheme == "unix":
            path = unquote(parsed.path, errors="strict")
            if (parsed.netloc or parsed.query or "?" in url or not path.startswith("/")
                    or path == "/" or any(ord(c) < 32 or ord(c) == 127 for c in path)):
                raise ValueError("unix URL requires only an absolute socket path")
            return {"scheme": "unix", "path": path, "host_header": "localhost", "resource": "/"}
        host = parsed.hostname
        if not host or "%" in host or parsed.netloc.endswith(":"):
            raise ValueError("Invalid WebSocket hostname")
        host = host.encode("idna").decode("ascii")
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "wss" else 80)
        if not 0 < port <= 65535:
            raise ValueError("Invalid WebSocket port")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
            if (len(host) > 253 or not re.fullmatch(r"[a-zA-Z0-9.-]+", host)
                    or any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
                           for label in host.rstrip(".").split("."))):
                raise ValueError("Invalid DNS hostname")
        if (parsed.scheme == "ws" and not (address is not None and address.is_loopback)
                and host.lower().rstrip(".") != "localhost"):
            raise ValueError("Plain ws is permitted only on loopback")
        authority = "[" + host + "]" if address is not None and address.version == 6 else host
        authority += ":" + str(port)
        resource = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if parsed.query:
            resource += "?" + quote(parsed.query, safe="/%?:@!$&'()*+,;=-._~")
        return {"scheme": parsed.scheme, "host": host, "port": port,
                "host_header": authority, "resource": resource}
    except (UnicodeError, ValueError) as exc:
        raise ValueError("Invalid WebSocket URL: " + str(exc)) from exc


class _Input:
    def __init__(self, owner):
        self.owner = owner
        self.closed = False
        self._buffer = bytearray()
        self._lock = threading.Lock()

    def write(self, text):
        if not isinstance(text, str):
            raise TypeError("WebSocket stdin accepts text")
        with self._lock:
            if self.closed or self.owner.poll() is not None:
                raise BrokenPipeError("WebSocket connection is closed")
            start = 0
            while start < len(text):
                end = text.find("\n", start)
                piece = text[start:] if end < 0 else text[start:end]
                if len(piece) > MAX_MESSAGE:
                    raise ValueError("Outgoing WebSocket message exceeds 4 MiB")
                data = piece.encode("utf-8")
                if len(self._buffer) + len(data) > MAX_MESSAGE:
                    raise ValueError("Outgoing WebSocket message exceeds 4 MiB")
                self._buffer.extend(data)
                if end < 0:
                    break
                if self._buffer:
                    self.owner._send_frame(1, bytes(self._buffer))
                self._buffer.clear()
                start = end + 1
        return len(text)

    def flush(self):
        with self._lock:
            if self.closed or self.owner.poll() is not None:
                raise BrokenPipeError("WebSocket connection is closed")
            if self._buffer:
                self.owner._send_frame(1, bytes(self._buffer))
                self._buffer.clear()

    def close(self):
        with self._lock:
            self.closed = True
            self._buffer.clear()


class _Output:
    def __init__(self, owner):
        self.owner = owner
        self.closed = False
        self._pending = ""

    def __iter__(self):
        return self

    def __next__(self):
        record = self.readline()
        if not record:
            raise StopIteration
        return record

    def readline(self, size=-1):
        if self.closed or size == 0:
            return ""
        if not self._pending:
            try:
                message = self.owner._message()
            except WebSocketError as exc:
                if self.owner.poll() is not None:
                    return ""
                self.owner._finish(1, exc.code)
                raise
            except OSError:
                if self.owner.poll() is not None:
                    return ""
                self.owner._finish(1)
                raise
            if message is None:
                return ""
            self._pending = message + "\n"
        # Preserve message boundaries, even for pretty-printed JSON text.
        result = self._pending if size < 0 else self._pending[:size]
        self._pending = self._pending[len(result):]
        return result

    def read(self, size=-1):
        # One bounded record, not an unbounded whole-connection accumulation.
        return self.readline(size)

    def close(self):
        self.closed = True
        self._pending = ""


class WebSocketTransport:
    def __init__(self, url, timeout=10):
        self.endpoint = validate_url(url)
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be finite and positive")
        self.timeout = timeout
        self._socket = None
        self._incoming = bytearray()
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._done = threading.Event()
        self.returncode = None
        self.stdin, self.stdout, self.stderr = _Input(self), _Output(self), io.StringIO("")
        try:
            self._connect()
            self._handshake()
            self._socket.setblocking(False)
        except Exception:
            if self._socket is not None:
                self._socket.close()
            raise

    def _connect(self):
        endpoint = self.endpoint
        if endpoint["scheme"] == "unix":
            self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._socket.settimeout(self.timeout)
            self._socket.connect(endpoint["path"])
            if hasattr(socket, "SO_PEERCRED") and hasattr(os, "getuid"):
                credentials = self._socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                     struct.calcsize("3i"))
                _, uid, _ = struct.unpack("3i", credentials)
                if uid != os.getuid():
                    raise WebSocketError("Unix WebSocket peer UID does not match current UID")
            return
        host = endpoint["host"]
        if endpoint["scheme"] == "ws" and host.lower().rstrip(".") == "localhost":
            addresses = socket.getaddrinfo(host, endpoint["port"], type=socket.SOCK_STREAM)
            if not addresses or any(not ipaddress.ip_address(item[4][0]).is_loopback for item in addresses):
                raise WebSocketError("localhost resolved to a non-loopback address")
            # Pin the vetted numeric address, never resolve it again as a name.
            host = addresses[0][4][0]
        self._socket = socket.create_connection((host, endpoint["port"]), self.timeout)
        if endpoint["scheme"] == "ws":
            if not ipaddress.ip_address(self._socket.getpeername()[0]).is_loopback:
                raise WebSocketError("Plain ws peer is not loopback")
        else:
            context = ssl.create_default_context()
            self._socket = context.wrap_socket(self._socket, server_hostname=endpoint["host"])

    def _handshake(self):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = ("GET " + self.endpoint["resource"] + " HTTP/1.1\r\n"
                   "Host: " + self.endpoint["host_header"] + "\r\n"
                   "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   "Sec-WebSocket-Key: " + key + "\r\nSec-WebSocket-Version: 13\r\n\r\n")
        deadline = time.monotonic() + self.timeout
        self._socket.sendall(request.encode("ascii"))
        while b"\r\n\r\n" not in self._incoming:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("WebSocket handshake timeout")
            self._socket.settimeout(remaining)
            data = self._socket.recv(4096)
            if not data:
                raise WebSocketError("EOF during WebSocket handshake")
            self._incoming.extend(data)
            if len(self._incoming) > MAX_HEADER and b"\r\n\r\n" not in self._incoming:
                raise WebSocketError("WebSocket handshake headers exceed limit")
        end = self._incoming.index(b"\r\n\r\n")
        if end + 4 > MAX_HEADER:
            raise WebSocketError("WebSocket handshake headers exceed limit")
        lines = bytes(self._incoming[:end]).decode("latin-1").split("\r\n")
        del self._incoming[:end + 4]
        status = lines[0].split(" ", 2)
        if len(status) < 2 or status[:2] != ["HTTP/1.1", "101"]:
            raise WebSocketError("Expected HTTP 101 upgrade, received " + lines[0])
        headers = {}
        for line in lines[1:]:
            name, separator, value = line.partition(":")
            if not separator or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
                raise WebSocketError("Malformed WebSocket handshake header")
            headers.setdefault(name.lower(), []).append(value.strip())
        expected = base64.b64encode(hashlib.sha1((key + _GUID).encode("ascii")).digest()).decode("ascii")
        accepts = headers.get("sec-websocket-accept", [])
        if len(accepts) != 1 or not accepts[0].isascii() or not hmac.compare_digest(accepts[0], expected):
            raise WebSocketError("Invalid Sec-WebSocket-Accept")
        if [x.lower() for x in headers.get("upgrade", [])] != ["websocket"]:
            raise WebSocketError("Missing WebSocket Upgrade header")
        connections = ",".join(headers.get("connection", [])).lower().split(",")
        if "upgrade" not in {x.strip() for x in connections}:
            raise WebSocketError("Missing Connection: Upgrade")
        if "sec-websocket-extensions" in headers or "sec-websocket-protocol" in headers:
            raise WebSocketError("Server selected unrequested WebSocket extensions/protocol")

    def _wait(self, reading, deadline):
        if self.poll() is not None:
            raise BrokenPipeError("WebSocket connection is closed")
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise TimeoutError("WebSocket I/O timeout")
        # Closing a descriptor concurrently does not reliably wake select on
        # every platform. Bound each readiness wait so idle reads notice close.
        interval = 0.1 if remaining is None else min(remaining, 0.1)
        try:
            readable, writable, _ = select.select([self._socket] if reading else [],
                                                 [] if reading else [self._socket], [], interval)
        except (OSError, ValueError) as exc:
            raise BrokenPipeError("WebSocket socket closed during I/O") from exc
        if self.poll() is not None:
            raise BrokenPipeError("WebSocket connection is closed")
        if not readable and not writable and deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("WebSocket I/O timeout")

    def _exact(self, size, deadline=None):
        data = bytearray(self._incoming[:size])
        del self._incoming[:len(data)]
        while len(data) < size:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("WebSocket frame timeout")
            try:
                chunk = self._socket.recv(min(size - len(data), 65536))
                if not chunk:
                    raise WebSocketError("Unexpected WebSocket EOF")
                data.extend(chunk)
            except (BlockingIOError, ssl.SSLWantReadError):
                self._wait(True, deadline)
            except ssl.SSLWantWriteError:
                self._wait(False, deadline)
        return bytes(data)

    def _send_frame(self, opcode, payload, deadline=None, locked=False):
        if len(payload) > MAX_MESSAGE:
            raise ValueError("Outgoing WebSocket message exceeds 4 MiB")
        deadline = time.monotonic() + self.timeout if deadline is None else deadline
        if not locked and not self._send_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise TimeoutError("WebSocket write lock timeout")
        try:
            mask = os.urandom(4)
            length = len(payload)
            if length < 126:
                header = bytes([0x80 | opcode, 0x80 | length])
            elif length < 65536:
                header = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack("!H", length)
            else:
                header = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack("!Q", length)
            masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
            packet = memoryview(header + mask + masked)
            while packet:
                if time.monotonic() >= deadline:
                    raise TimeoutError("WebSocket write timeout")
                try:
                    sent = self._socket.send(packet)
                    if not sent:
                        raise BrokenPipeError("WebSocket write EOF")
                    packet = packet[sent:]
                except (BlockingIOError, ssl.SSLWantWriteError):
                    self._wait(False, deadline)
                except ssl.SSLWantReadError:
                    self._wait(True, deadline)
        except OSError:
            if not locked:
                self._finish(1)
            raise
        finally:
            if not locked:
                self._send_lock.release()

    def _message(self):
        message = bytearray()
        fragmented = False
        message_deadline = None
        while self.poll() is None:
            first = self._exact(1, message_deadline)[0]
            deadline = message_deadline or time.monotonic() + self.timeout
            second = self._exact(1, deadline)[0]
            fin, opcode = bool(first & 0x80), first & 15
            if first & 0x70 or second & 0x80:
                raise WebSocketError("RSV bits or masked server frame are forbidden")
            if opcode not in {0, 1, 8, 9, 10}:
                raise WebSocketError("Unsupported WebSocket opcode (text only)")
            length = second & 127
            if opcode >= 8 and (not fin or length > 125):
                raise WebSocketError("Invalid WebSocket control frame")
            if length == 126:
                length = struct.unpack("!H", self._exact(2, deadline))[0]
                if length < 126:
                    raise WebSocketError("Noncanonical WebSocket length")
            elif length == 127:
                length = struct.unpack("!Q", self._exact(8, deadline))[0]
                if length < 65536 or length & (1 << 63):
                    raise WebSocketError("Invalid WebSocket 64-bit length")
            if opcode < 8 and length > MAX_MESSAGE - len(message):
                raise WebSocketError("Incoming WebSocket message exceeds 4 MiB", 1009)
            if (opcode == 0 and not fragmented) or (opcode == 1 and fragmented):
                raise WebSocketError("Invalid WebSocket continuation sequence")
            payload = self._exact(length, deadline)
            if opcode == 9:
                self._send_frame(10, payload)
                continue
            if opcode == 10:
                continue
            if opcode == 8:
                if len(payload) == 1:
                    raise WebSocketError("Invalid close payload")
                if payload:
                    code = struct.unpack("!H", payload[:2])[0]
                    if code not in {1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014} and not 3000 <= code <= 4999:
                        raise WebSocketError("Invalid WebSocket close code")
                    try:
                        payload[2:].decode("utf-8")
                    except UnicodeError as exc:
                        raise WebSocketError("Invalid UTF-8 close reason", 1007) from exc
                self._finish(0, payload=payload)
                return None
            message.extend(payload)
            if not fin:
                fragmented = True
                message_deadline = deadline
                continue
            try:
                return message.decode("utf-8")
            except UnicodeError as exc:
                raise WebSocketError("Invalid UTF-8 text message", 1007) from exc
        return None

    def poll(self):
        return self.returncode

    def _finish(self, returncode, code=None, payload=None):
        with self._state_lock:
            if self.returncode is not None:
                return
            # A close frame is best-effort and bounded; never wait for the peer.
            if code is not None or payload is not None:
                deadline = time.monotonic() + min(self.timeout, 0.1)
                if self._send_lock.acquire(timeout=max(0, deadline - time.monotonic())):
                    try:
                        self._send_frame(8, struct.pack("!H", code) if payload is None else payload,
                                         deadline=deadline, locked=True)
                    except OSError:
                        pass
                    finally:
                        self._send_lock.release()
            self.returncode = returncode
            try:
                self._socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._socket.close()
            self._done.set()

    def terminate(self):
        self._finish(0, 1000)

    def kill(self):
        self._finish(0)

    def wait(self, timeout=None):
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired("websocket-connection", timeout)
        return self.returncode
