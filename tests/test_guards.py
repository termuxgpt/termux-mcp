import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from termux_mcp import auth, guards, kernel, policy, terminal, utils, websocket
from termux_mcp import handler as rest
from termux_mcp.handlers import features
from tests.test_sessions import by_mcp, by_rest, by_ws

ROUTES = pytest.mark.parametrize("call", [by_ws, by_rest, by_mcp])
RECIPES = {
    "first": {"name": "First", "desc": "", "steps": ["echo first"]},
    "fine": {"name": "Fine", "desc": "", "steps": ["echo one", "echo two"]},
    "risky": {"name": "Risky", "desc": "", "steps": ["echo one", "rm -rf build"]},
    "deadly": {"name": "Deadly", "desc": "", "steps": ["echo one", "rm -rf /"]},
}


def dashed(call, tool):
    return tool.replace("_", "-") if call is by_rest else tool


@pytest.fixture
def ran(monkeypatch):
    seen = []

    def stream(h, cmd, stdin_data=None):
        seen.append(cmd)
        utils.json_response(h, 200, {"output": "done"})

    monkeypatch.setattr(features, "execute_streaming", stream)
    monkeypatch.setattr(rest, "execute_streaming", stream)
    monkeypatch.setattr(websocket, "_ws_run_process", lambda sock, cmd, conn: seen.append(cmd) or "done")
    monkeypatch.setattr(features, "_load_recipes", lambda: RECIPES)
    return seen


@pytest.fixture
def files(monkeypatch, tmp_path):
    trashed = []
    for module in (rest, websocket):
        monkeypatch.setattr(module, "user_path", lambda p: p)
        monkeypatch.setattr(module, "snapshot_before_write", lambda *a, **k: "")
        monkeypatch.setattr(module, "trash_path", lambda path, **k: trashed.append(path) or "trash")
    monkeypatch.setattr(guards, "is_safe_path", lambda p: "outside" not in p)
    monkeypatch.setattr(guards, "is_sensitive_path", lambda p: p.endswith(".bashrc"))
    return trashed


@ROUTES
def test_a_recipe_runs_its_own_steps(ran, call):
    call(dashed(call, "recipe_run"), {"recipe": "fine"})
    assert len(ran) == 1 and "echo two" in ran[0] and "first" not in ran[0]


@ROUTES
def test_a_risky_recipe_asks_first(ran, call):
    reply = call(dashed(call, "recipe_run"), {"recipe": "risky"})
    assert "confirm" in json.dumps(reply) and ran == []
    call(dashed(call, "recipe_run"), {"recipe": "risky", "confirmed": True})
    assert len(ran) == 1


@ROUTES
def test_a_blocked_recipe_never_runs(ran, call):
    call(dashed(call, "recipe_run"), {"recipe": "deadly", "confirmed": True})
    assert ran == []


@ROUTES
@pytest.mark.parametrize("wanted", ["nope", ""])
def test_an_unknown_recipe_runs_nothing(ran, call, wanted):
    reply = call(dashed(call, "recipe_run"), {"recipe": wanted})
    assert "not found" in json.dumps(reply) and ran == []


@ROUTES
def test_delete_asks_first(ran, files, call):
    reply = call("delete", {"path": "/tmp/a"})
    assert "confirm" in json.dumps(reply) and files == []
    call("delete", {"path": "/tmp/a", "confirmed": True})
    assert files == ["/tmp/a"]


@ROUTES
def test_only_startup_files_ask_before_a_write(ran, files, call):
    assert "confirm" in json.dumps(call("write", {"path": "/tmp/.bashrc", "content": "x"}))
    assert ran == []
    call("write", {"path": "/tmp/.bashrc", "content": "x", "confirmed": True})
    call("write", {"path": "/tmp/note", "content": "x"})
    assert len(ran) == 2


@ROUTES
@pytest.mark.parametrize("tool", ["write", "delete", "mkdir"])
def test_protected_folders_stay_untouched(ran, files, monkeypatch, call, tool):
    monkeypatch.setattr(policy, "check_path", lambda p, write=False, cwd="": "policy: protected" if write else "")
    reply = call(tool, {"path": "/tmp/a", "content": "x", "confirmed": True})
    assert "policy" in json.dumps(reply) and ran == [] and files == []


@ROUTES
@pytest.mark.parametrize("params", [
    {"action": "list", "state": "open; id"}, {"action": "list", "limit": "1; id"},
    {"action": "view", "number": "1; id"}, {"action": "merge", "number": "1", "method": "merge; id"},
    {"action": "list; id"}, {"action": "view"}, {"action": "create"},
])
def test_pull_request_values_are_checked(ran, call, params):
    reply = call(dashed(call, "git_pr"), params)
    assert ran == [] and reply.get("error") or reply.get("is_error")


def test_pull_request_text_is_quoted():
    cmd = guards.pull_request({"action": "create", "title": "a; id", "body": "$(id)", "base": "x y", "repo": "o/r;id"})
    for text in ("'a; id'", "'$(id)'", "'x y'", "'o/r;id'"):
        assert text in cmd


@pytest.mark.parametrize("tool,params", [
    ("sms_send", {}), ("sms-send", {}), ("process_kill", {}), ("restore", {}), ("recipe_run", {}),
    ("recipe-save", {}), ("smart_install", {}), ("git_pr", {"action": "merge"}), ("doctor", {"fix": True}),
    ("delete", {"dry_run": True}), ("write", {"dry_run": True}), ("playbooks", {"run": True}), ("cron-add", {}),
])
def test_read_only_access_cannot_change_things(tool, params):
    assert "read-only" in kernel.authorize_tool(tool, params, auth.Principal("c-1", read_only=True))


@pytest.mark.parametrize("tool,params", [
    ("ls", {}), ("read", {}), ("git_pr", {}), ("git-pr", {"action": "view"}), ("doctor", {}), ("playbooks", {}),
    ("system-info", {}), ("recipe_list", {}), ("pkg_ensure", {"dry_run": True}), ("changes_list", {}),
])
def test_read_only_access_can_still_look(tool, params):
    assert kernel.authorize_tool(tool, params, auth.Principal("c-1", read_only=True)) == ""


@pytest.mark.parametrize("rule", ["recipe_run", "recipe-run"])
@pytest.mark.parametrize("tool", ["recipe_run", "recipe-run"])
def test_a_disabled_tool_is_off_under_both_spellings(monkeypatch, rule, tool):
    monkeypatch.setattr(policy, "get", lambda: {"deny_tools": [rule]})
    assert "disabled" in policy.check_tool(tool)


class FakeTerm:
    id, pid, cwd, closed, exit_code = "t1", 0, "/", False, None

    def __init__(self):
        self.sent = []

    def write(self, data):
        self.sent.append(data.decode())
        return True

    def snapshot(self, limit):
        return ""


@pytest.fixture
def term(monkeypatch):
    t = FakeTerm()
    monkeypatch.setattr(terminal.TerminalManager, "get", classmethod(lambda cls, i: t))
    monkeypatch.setattr(terminal.time, "sleep", lambda s: None)
    return t


def send(data, **more):
    return terminal.run_terminal_tool("terminal_send", dict({"session": "t1", "data": data}, **more))


def test_the_terminal_follows_the_user_rules(term, monkeypatch):
    monkeypatch.setattr(policy, "check_command", lambda *a: "policy: network access is off")
    reply = terminal.run_terminal_tool("terminal_run", {"session": "t1", "cmd": "curl x", "confirmed": True})
    assert reply["is_error"] and "policy" in reply["text"] and term.sent == []


def test_typed_commands_are_checked(term):
    assert "confirmed" in send("rm -rf build\r")["text"]
    assert term.sent == []
    send("rm -rf build\r", confirmed=True)
    assert term.sent == ["rm -rf build\r"]
    assert send("rm -rf /\r", confirmed=True)["is_error"]
    assert len(term.sent) == 1


def test_a_command_typed_in_pieces_is_checked(term):
    send("rm -rf ")
    send("build")
    assert "confirmed" in send("\r")["text"]
    assert term.sent == ["rm -rf ", "build"]


def test_cleared_lines_and_keys_are_not_commands(term):
    for keys in ("rm -rf build", "\x03", "\r", "y\r", "\x1b[A", "\r", "rm -rf buildx", "\x15", "ls\r"):
        assert not send(keys)["is_error"]
    assert len(term.sent) == 9
