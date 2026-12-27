import pytest

from termux_mcp.smart import intent_tools


@pytest.fixture
def page(tmp_path, monkeypatch):
    monkeypatch.setattr(intent_tools.safety, "snapshot_before_write", lambda *a, **k: None)
    file = tmp_path / "a.txt"
    file.write_text("one two three", encoding="utf-8")
    return file


@pytest.mark.parametrize("names", [("find", "replace"), ("old", "new"), ("old_string", "new_string")])
def test_several_edits_at_once(page, names):
    edits = [{names[0]: "one", names[1]: "1"}, {names[0]: "three", names[1]: ""}]
    assert intent_tools.file_edit(str(page), edits=edits)["ok"]
    assert page.read_text(encoding="utf-8") == "1 two "


def test_one_bad_edit_changes_nothing(page):
    edits = [{"find": "one", "replace": "1"}, {"find": "nine", "replace": "9"}]
    assert not intent_tools.file_edit(str(page), edits=edits)["ok"]
    assert page.read_text(encoding="utf-8") == "one two three"
