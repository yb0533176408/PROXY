#!/usr/bin/env python3
"""Alt proxy server - WebSocket tunnel exit.

Runs on a GitHub-Actions runner, listens as a plain HTTP server on
127.0.0.1:8080, and is exposed to the internet by serveo over HTTPS
(https://<name>.serveo.net). The browser client opens one WebSocket per
TCP connection; each carries CONNECT host:port in the request, and the
server dials that host and bridges the bytes.

Why WebSocket over serveo: the client's filter (NetFree) MITM-inspects
TLS by SNI and blocks tunnelling hosts (bore.pub, *.trycloudflare.com,
*.onrender.com ...). serveo.net is currently allowed, and an ordinary
WebSocket upgrade over :443 rides through the filter as normal HTTPS.

Auth: a shared secret sent in the X-Pxy-Auth header gates use of the exit
so a found serveo URL is not an open proxy. It is symmetric (baked into
the client), so it stops casual abuse, not a client holder. Real browsing
is HTTPS end to end; this tunnel only carries it through the filter.
"""
import base64
import hashlib
import os
import socket
import struct
import sys
import threading
import time
from urllib.parse import urlparse, parse_qs

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
SECRET = os.environ.get("ALT_PROXY_AUTH", "")
WS_MAGIC = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
IDLE = 300


def log(m):
    print(m, flush=True)


def recv_headers(sock):
    buf = b""
    while b"\r\n\r\n" not in buf:
        d = sock.recv(4096)
        if not d:
            return None, b""
        buf += d
        if len(buf) > 65536:
            return None, b""
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head.decode("latin-1"), rest


def parse_request(head):
    lines = head.split("\r\n")
    method, path, _ = (lines[0].split(" ") + ["", "", ""])[:3]
    headers = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return method, path, headers


def ws_accept(key):
    return base64.b64encode(hashlib.sha1(key.encode() + WS_MAGIC).digest()).decode()


def ws_send(sock, data):
    """Send one unmasked binary frame (server->client)."""
    n = len(data)
    if n < 126:
        hdr = struct.pack("!BB", 0x82, n)
    elif n < 65536:
        hdr = struct.pack("!BBH", 0x82, 126, n)
    else:
        hdr = struct.pack("!BBQ", 0x82, 127, n)
    sock.sendall(hdr + data)


class WSReader:
    """Read WS frames (masked client frames), yield payload bytes.
    Handles ping/close. Returns b'' on close."""
    def __init__(self, sock, initial=b""):
        self.s = sock
        self.buf = initial

    def _need(self, n):
        while len(self.buf) < n:
            d = self.s.recv(65536)
            if not d:
                raise ConnectionError("peer closed")
            self.buf += d

    def read(self):
        while True:
            self._need(2)
            b0, b1 = self.buf[0], self.buf[1]
            opcode = b0 & 0x0F
            masked = b1 & 0x80
            ln = b1 & 0x7F
            off = 2
            if ln == 126:
                self._need(4); ln = struct.unpack("!H", self.buf[2:4])[0]; off = 4
            elif ln == 127:
                self._need(10); ln = struct.unpack("!Q", self.buf[2:10])[0]; off = 10
            if masked:
                self._need(off + 4); mask = self.buf[off:off + 4]; off += 4
            self._need(off + ln)
            payload = bytearray(self.buf[off:off + ln])
            self.buf = self.buf[off + ln:]
            if masked:
                for i in range(ln):
                    payload[i] ^= mask[i & 3]
            payload = bytes(payload)
            if opcode == 0x8:      # close
                return b""
            if opcode == 0x9:      # ping -> pong
                self.s.sendall(struct.pack("!BB", 0x8A, 0))
                continue
            if opcode == 0xA:      # pong
                continue
            return payload         # 0x1/0x2/0x0 data


def pump_up(reader, dst):
    try:
        while True:
            d = reader.read()
            if not d:
                break
            dst.sendall(d)
    except OSError:
        pass
    finally:
        try: dst.shutdown(socket.SHUT_WR)
        except OSError: pass


def pump_down(src, client):
    try:
        while True:
            d = src.recv(65536)
            if not d:
                break
            ws_send(client, d)
    except OSError:
        pass
    finally:
        try: client.sendall(struct.pack("!BB", 0x88, 0))  # close
        except OSError: pass


def handle(client):
    client.settimeout(30)
    try:
        head, rest = recv_headers(client)
        if head is None:
            return
        method, path, h = parse_request(head)
        # health check
        if "upgrade" not in h.get("connection", "").lower() or h.get("upgrade", "").lower() != "websocket":
            body = b"alt-proxy ok\n"
            client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nContent-Type: text/plain\r\n\r\n%s" % (len(body), body))
            return
        if SECRET and h.get("x-pxy-auth", "") != SECRET:
            client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        q = parse_qs(urlparse(path).query)
        host = (q.get("h") or [""])[0]
        port = int((q.get("p") or ["0"])[0])
        if not host or not port:
            client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            return
        key = h.get("sec-websocket-key", "")
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Accept: %s\r\n\r\n" % ws_accept(key)
        )
        client.sendall(resp.encode())
        client.settimeout(IDLE)
        try:
            target = socket.create_connection((host, port), timeout=15)
        except OSError as e:
            try: client.sendall(struct.pack("!BB", 0x88, 0))
            except OSError: pass
            return
        target.settimeout(IDLE)
        reader = WSReader(client, rest)
        t = threading.Thread(target=pump_down, args=(target, client), daemon=True)
        t.start()
        pump_up(reader, target)
        t.join(5)
        target.close()
    except (OSError, ConnectionError, ValueError):
        pass
    finally:
        try: client.close()
        except OSError: pass


def main():
    if not SECRET:
        log("[!] ALT_PROXY_AUTH not set - refusing to run an open proxy")
        sys.exit(1)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", PORT))
    srv.listen(256)
    log("[+] alt-proxy server on 127.0.0.1:%d" % PORT)
    while True:
        try:
            c, _ = srv.accept()
        except OSError:
            continue
        threading.Thread(target=handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    main()
