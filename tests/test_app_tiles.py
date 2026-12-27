import json

import pytest

from termux_mcp import smart
from termux_mcp.kernel import is_write_call
from termux_mcp.smart import tiles

KEY = "ab" * 16


@pytest.fixture
def phone(tmp_path, monkeypatch):
    monkeypatch.setattr(tiles, "_home", lambda name: str(tmp_path / name))
    sent = []
    monkeypatch.setattr(tiles, "_send", lambda words: sent.append(words) or True)
    (tmp_path / "alert").write_text(f"exec am broadcast --es key {KEY} --es name x", encoding="utf-8")
    (tmp_path / "tiles.json").write_text(json.dumps({"tiles": [
        {"id": "tidy", "title": "Tidy Downloads", "about": ""},
        {"id": "own-1", "title": "Tidy photos", "about": ""}]}), encoding="utf-8")
    return tmp_path, sent


def test_off_without_a_list(phone):
    (phone[0] / "tiles.json").unlink()
    assert tiles.app_tiles("list")["errors"][0]["code"] == "E_OFF"
    assert tiles.app_tiles("start", "tidy")["errors"][0]["code"] == "E_OFF"


def test_start_only_asks(phone):
    said = tiles.app_tiles("start", "tidy downloads", "Helper; rm")
    assert said["ok"] and said["started"] is False
    words = phone[1][0]
    assert words[words.index("tile") + 1] == "tidy"
    assert words[-1] == "Helper rm"


def test_unclear_name_starts_nothing(phone):
    assert tiles.app_tiles("start", "tidy")["ok"]
    phone[1].clear()
    assert tiles.app_tiles("start", "Tidy p")["ok"]
    phone[1].clear()
    assert tiles.app_tiles("start", "ti")["errors"][0]["code"] == "E_NAME"
    assert tiles.app_tiles("start", "")["errors"][0]["code"] == "E_NAME"
    assert phone[1] == []


def test_listed_and_guarded():
    assert "app_tiles" in smart.SMART_TOOLS
    assert is_write_call("app_tiles", {"action": "start", "name": "x"})
    assert not is_write_call("app_tiles", {"action": "list"})
