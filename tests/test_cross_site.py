import json
import os
import socket
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from termux_mcp import handler as handler_mod
from termux_mcp import origin, websocket
from termux_mcp.mcp_transport_http import MCPRequestHandler
from termux_mcp.server import ThreadingHTTPServer

GOOD = "https://panel.example"
KEY = "dGhlIHNhbXBsZSBub25jZQ=="


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def rest(monkeypatch):
    ran = []

    def fake_stream(h, cmd, stdin_data=None):
        ran.append(cmd)
        handler_mod.json_response(h, 200, {"ran": cmd})

    monkeypatch.setattr(handler_mod, "execute_streaming", fake_stream)
    monkeypatch.setenv("TERMUX_NATIVE_MCP_ORIGIN", GOOD)
    server = serve(handler_mod.MCPHandler)
    yield server.server_address[1], ran
    server.shutdown()
    server.server_close()


def raw(port, method, path, headers=None, body=b"", host="127.0.0.1"):
    lines = [f"{method} {path} HTTP/1.1", f"Host: {host}"]
    lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
    if body:
        lines.append(f"Content-Length: {len(body)}")
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall("\r\n".join(lines).encode() + b"\r\n\r\n" + body)
    sock.settimeout(1.0)
    data = b""
    try:
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    except socket.timeout:
        pass
    finally:
        sock.close()
    return int(data.split(b" ", 2)[1]), data


def upgrade(extra=None):
    headers = {"Upgrade": "websocket", "Connection": "Upgrade",
               "Sec-WebSocket-Key": KEY, "Sec-WebSocket-Version": "13"}
    headers.update(extra or {})
    return headers


RUN = json.dumps({"cmd": "echo hi"}).encode()


@pytest.mark.parametrize("bad", ["https://evil.example", "null", "http://127.0.0.1:8080",
                                 "http://localhost", GOOD + ".evil.example"])
@pytest.mark.parametrize("method,path", [("GET", "/env"), ("GET", "/ping"), ("POST", "/run"),
                                         ("OPTIONS", "/run")])
def test_foreign_origins_are_refused(rest, bad, method, path):
    port, ran = rest
    status, _ = raw(port, method, path, {"Origin": bad}, RUN if method == "POST" else b"")
    assert status == 403
    assert ran == []


@pytest.mark.parametrize("path", ["/ws", "/ws/pty"])
@pytest.mark.parametrize("bad", ["https://evil.example", "null"])
def test_foreign_origins_never_open_a_socket(rest, monkeypatch, path, bad):
    port, _ = rest
    opened = []
    monkeypatch.setattr(websocket.TerminalManager, "create",
                        lambda **kw: opened.append(1))
    status, _ = raw(port, "GET", path, upgrade({"Origin": bad}))
    assert status == 403
    assert opened == []


def test_requests_without_an_origin_still_work(rest):
    port, ran = rest
    assert raw(port, "GET", "/env")[0] == 200
    assert raw(port, "OPTIONS", "/run")[0] == 204
    assert raw(port, "POST", "/run", {}, RUN)[0] == 200
    assert len(ran) == 1
    assert raw(port, "GET", "/ws", upgrade())[0] == 101


def test_an_allowed_origin_works(rest):
    port, ran = rest
    assert raw(port, "POST", "/run", {"Origin": GOOD}, RUN)[0] == 200
    assert raw(port, "GET", "/ws", upgrade({"Origin": GOOD}))[0] == 101
    assert len(ran) == 1


def test_null_is_refused_even_when_listed(rest, monkeypatch):
    monkeypatch.setenv("TERMUX_NATIVE_MCP_ORIGIN", "null," + GOOD)
    port, _ = rest
    assert raw(port, "GET", "/env", {"Origin": "null"})[0] == 403


@pytest.mark.parametrize("size", [0, origin.DRAIN_LIMIT + 1])
def test_a_refused_body_is_never_read_as_the_next_request(rest, size):
    port, ran = rest
    hidden = b"POST /run HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: %d\r\n\r\n%s" % (len(RUN), RUN)
    body = hidden + b" " * size
    try:
        _, data = raw(port, "POST", "/run", {"Origin": "https://evil.example"}, body)
        assert data.count(b"HTTP/1.1 ") == 1
    except ConnectionError:
        pass
    assert ran == []


@pytest.mark.parametrize("host,status", [
    ("127.0.0.1:8080", 200), ("localhost:8080", 200), ("10.0.2.2:8080", 200),
    ("192.168.1.20:8080", 200), ("[::1]:8080", 200), ("panel.example", 200),
    ("evil.example:8080", 403), ("127.0.0.1.evil.example", 403), ("localhost.evil.example", 403),
    ("[broken", 403)])
def test_host_header_without_auth(rest, host, status):
    port, _ = rest
    assert raw(port, "GET", "/env", host=host)[0] == status


def test_host_names_are_free_when_a_token_is_required(rest, monkeypatch):
    monkeypatch.setenv("TERMUX_MCP_AUTH_TOKEN", "t" * 32)
    port, _ = rest
    auth = {"Authorization": "Bearer " + "t" * 32}
    assert raw(port, "GET", "/env", auth, host="phone.local")[0] == 200
    assert raw(port, "GET", "/env", dict(auth, Origin="https://evil.example"), host="phone.local")[0] == 403


def test_the_native_server_uses_the_same_rule():
    server = serve(MCPRequestHandler)
    port = server.server_address[1]
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()
    try:
        assert raw(port, "POST", "/mcp", {}, body)[0] == 200
        assert raw(port, "POST", "/mcp", {"Origin": "null"}, body)[0] == 403
        assert raw(port, "OPTIONS", "/mcp", {"Origin": "https://evil.example"})[0] == 403
        assert raw(port, "POST", "/mcp", {}, body, host="evil.example")[0] == 403
    finally:
        server.shutdown()
        server.server_close()
