import pytest

from termux_mcp.utils import expand_home, split_cd_chain


@pytest.mark.parametrize("rest,expected", [
    ("/a/b && ls", ("/a/b", "ls")),
    ("'/a/b' && ls", ("/a/b", "ls")),
    ('"/a/my b"; ls', ("/a/my b", "ls")),
    ("'/a;b' && ls", ("/a;b", "ls")),
    ("/a/b", ("/a/b", None)),
    ("My Folder", ("My Folder", None)),
    ("x && a; b", ("x", "a; b")),
    ("'broken && ls", ("'broken && ls", None)),
])
def test_split(rest, expected):
    assert split_cd_chain(rest) == expected


def test_variables(monkeypatch):
    monkeypatch.setenv("PREFIX", "/usr-x")
    assert expand_home("$HOME/a", "/h") == "/h/a"
    assert expand_home("${PREFIX}/tmp", "/h") == "/usr-x/tmp"
    assert expand_home("$HOMEX/a", "/h") == "$HOMEX/a"
    assert expand_home("~/a", "/h").replace("\\", "/") == "/h/a"


def test_a_deleted_folder_falls_back_to_home(tmp_path):
    from termux_mcp import shell

    before = shell.get_current_dir()
    gone = tmp_path / "gone"
    gone.mkdir()
    try:
        shell.set_current_dir(str(gone))
        gone.rmdir()
        assert shell.get_current_dir() == shell.HOME
    finally:
        shell.set_current_dir(before)
