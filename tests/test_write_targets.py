import os

import pytest

from termux_mcp import safety


@pytest.fixture()
def site(tmp_path, monkeypatch):
    for name in ("index.html", "styles.css", "app.js"):
        (tmp_path / name).write_text("x")
    monkeypatch.setattr(safety, "get_current_dir", lambda: str(tmp_path))
    return tmp_path


def names(cmd):
    return sorted(os.path.basename(p) for p in safety.write_targets(cmd))


@pytest.mark.parametrize("cmd,expected", [
    ("sed -i -e 's/#a/#b/gI' -e 's/#c/#d/' styles.css && sed -i 's|<p class=\"a\">14 Mill<br>01</p>|<p>x</p>|' index.html",
     ["index.html", "styles.css"]),
    ("sed -i \\\n -e 's/a/b/' \\\n styles.css", ["styles.css"]),
    ("sed -i 's/a/b/' index.html styles.css app.js", ["app.js", "index.html", "styles.css"]),
    ("sed -i.bak 's/a/b/' index.html", ["index.html"]),
    ("sed -n 1,5p index.html", []),
    ("sed s/a/b/ index.html > out.txt", ["out.txt"]),
    ("echo '<b>bold</b>'", []),
    ("echo 'a > b' > out.txt", ["out.txt"]),
    ("sh -c \"echo x > out.txt \"", ["out.txt"]),
    ("sh -c \"sed -i s/a/b/ index.html\"", ["index.html"]),
])
def test_finds_every_changed_file(site, cmd, expected):
    assert names(cmd) == expected


def test_private_keys_are_never_copied(tmp_path, monkeypatch):
    monkeypatch.setattr(safety, "HOME", str(tmp_path))
    key = tmp_path / ".termuxgpt" / "built" / "a" / "TOKEN"
    key.parent.mkdir(parents=True)
    key.write_text("secret")
    assert safety.snapshot_before_write(str(key)) is None
    assert not [p for p in tmp_path.rglob("TOKEN") if p != key]
