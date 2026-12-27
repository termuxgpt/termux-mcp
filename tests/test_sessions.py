import http.client
import json
import os
import subprocess
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from termux_mcp import auth, kernel, mcp_core, tmux, websocket
from termux_mcp.handler import MCPHandler
from termux_mcp.server import ThreadingHTTPServer

RISKY = "rm -rf build"
BLOCKED = "rm -rf /"


class FakeSock:
    def sendall(self, data):
        pass


class Tmux:
    def __init__(self):
        self.calls = []
        self.sessions = set()

    def run(self, args, **kwargs):
        assert isinstance(args, list) and not kwargs.get("shell")
        self.calls.append(args)
        code, out = 0, b""
        if args[1] == "has-session":
            code = 0 if args[3] in self.sessions else 1
        elif args[1] == "new-session":
            self.sessions.add(args[4])
        elif args[1] == "capture-pane":
            out = b"hello\n"
        return subprocess.CompletedProcess(args, code, out)

    def sent(self):
        return [c[5] for c in self.calls if c[1] == "send-keys"]

    def made(self):
        return [c for c in self.calls if c[1] in ("new-session", "send-keys", "kill-session")]


@pytest.fixture
def fake(monkeypatch):
    t = Tmux()
    monkeypatch.setattr(tmux.subprocess, "run", t.run)
    monkeypatch.setattr(websocket, "SESSION_SETTLE_SECONDS", 0)
    monkeypatch.setattr(os, "system", lambda c: pytest.fail(f"shell used: {c}"))
    monkeypatch.setattr(os, "popen", lambda c: pytest.fail(f"shell used: {c}"))
    monkeypatch.setattr(websocket, "_session_trackers", {})
    monkeypatch.setattr(websocket, "_ws_session", {"name": None, "created": False})
    return t


def by_ws(tool, params, principal=None):
    conn = {"send_lock": threading.Lock(), "principal": principal, "cwd": "/"}
    websocket._ws_execute_tool(FakeSock(), tool, params, conn, 1)
    return conn["_last_reply"]


def by_mcp(tool, params, principal=None):
    session = mcp_core.MCPSession("s", "test")
    with kernel.acting_as(principal):
        return mcp_core.invoke_tool(session, tool, params)


def by_rest(tool, params, principal=None):
    server = ThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        conn.request("POST", "/" + tool, body=json.dumps(params))
        reply = conn.getresponse()
        body = json.loads(reply.read())
        conn.close()
        return body
    finally:
        server.shutdown()
        server.server_close()


ROUTES = pytest.mark.parametrize("call", [by_ws, by_rest, by_mcp])


@ROUTES
def test_a_safe_command_runs(fake, call):
    reply = call("session_run", {"cmd": "npm run build", "session": "work"})
    assert fake.sent() == ["npm run build"]
    assert "hello" in json.dumps(reply)


@ROUTES
def test_a_risky_command_waits_for_confirmation(fake, call):
    reply = call("session_run", {"cmd": RISKY, "session": "work"})
    assert "confirm" in json.dumps(reply)
    assert not reply.get("is_error")
    assert fake.made() == []
    call("session_run", {"cmd": RISKY, "session": "work", "confirmed": True})
    assert fake.sent() == [RISKY]


@ROUTES
def test_a_blocked_command_is_refused_even_when_confirmed(fake, call):
    reply = call("session_run", {"cmd": BLOCKED, "session": "work", "confirmed": True})
    assert reply["is_error"] and "Blocked" in json.dumps(reply)
    assert fake.made() == []


def test_the_websocket_asks_in_the_same_shape_as_run(fake):
    mine = json.loads(by_ws("session_run", {"cmd": RISKY})["output"])
    runs = json.loads(by_ws("run", {"cmd": RISKY})["output"])
    assert mine == runs


def test_a_device_approval_lets_the_command_through(fake, monkeypatch):
    from termux_mcp import approval
    monkeypatch.setattr(approval, "spend", lambda cmd: cmd == RISKY)
    by_ws("session_run", {"cmd": RISKY})
    assert fake.sent() == [RISKY]


@ROUTES
@pytest.mark.parametrize("tool", ["session_start", "session_run", "session_poll", "session_kill"])
@pytest.mark.parametrize("name", ["x; touch owned", "$(id)", "-t", "a b", "a:b", "a\n", "x" * 65])
def test_bad_names_never_reach_tmux(fake, call, tool, name):
    reply = call(tool, {"cmd": "ls", "session": name})
    assert "Invalid session name" in json.dumps(reply)
    assert fake.calls == []


@ROUTES
def test_polling_does_not_create_a_session(fake, call):
    call("session_poll", {"session": "nothere"})
    assert fake.made() == []


def test_a_trailing_semicolon_is_kept_as_text(fake):
    tmux.send("work", "ls;")
    assert fake.sent() == ["ls\\;"]


def test_missing_tmux_is_not_an_error(monkeypatch):
    def gone(*args, **kwargs):
        raise FileNotFoundError("tmux")
    monkeypatch.setattr(tmux.subprocess, "run", gone)
    assert "No sessions" in tmux.listing()
    assert tmux.alive("work") is False


@pytest.mark.parametrize("call", [by_ws, by_mcp])
@pytest.mark.parametrize("tool", ["session_start", "session_run", "session_kill", "terminal_open",
                                  "terminal_run", "terminal_send", "terminal_close"])
def test_read_only_principals_cannot_drive_a_shell(fake, call, tool):
    viewer = auth.Principal("c-1", read_only=True)
    reply = call(tool, {"cmd": "ls", "session": "work", "data": "ls\r"}, viewer)
    assert "read-only" in json.dumps(reply)
    assert fake.calls == []


@pytest.mark.parametrize("tool", ["session_poll", "session_list"])
def test_read_only_principals_can_still_look(fake, tool):
    viewer = auth.Principal("c-1", read_only=True)
    assert "read-only" not in json.dumps(by_ws(tool, {"session": "work"}, viewer))


def test_output_that_arrives_later_is_reported_once(monkeypatch):
    screen = {"text": "~ $ job\nstarted" + "\n" * 22}
    monkeypatch.setattr(tmux, "capture", lambda name: screen["text"])
    first, seen = websocket._session_capture("work", 0)
    assert "started" in first
    assert websocket._session_capture("work", seen) == ("", seen)
    screen["text"] = "~ $ job\nstarted\nfinished\n~ $" + "\n" * 20
    later, seen = websocket._session_capture("work", seen)
    assert later.split() == ["finished", "~", "$"]
    assert websocket._session_capture("work", seen) == ("", seen)
