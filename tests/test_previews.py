import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from termux_mcp import playbook
from termux_mcp.handlers import doctor, features
from termux_mcp.smart import base, intent_tools, sandbox


def test_a_preview_says_nothing_was_run(monkeypatch):
    monkeypatch.setattr(playbook, "repair", lambda *a, **k: pytest.fail("ran"))
    text = doctor.render_do(playbook.do_text("free up space", dry_run=True), "free up space")
    assert "nothing was run" in text and "would run: pkg clean" in text
    assert "done" not in text and "are gone" not in text


@pytest.fixture
def home(monkeypatch, tmp_path):
    box = tmp_path / "termuxGPT" / "sandbox"
    monkeypatch.setattr(base, "root", lambda *parts: str(tmp_path / "termuxGPT" / os.path.join(*parts)))
    monkeypatch.setattr(sandbox.digest, "from_shell", lambda res: {"ok": True, "exit": 0, "summary": ""})
    (tmp_path / "a.txt").write_text("one")
    (box / "sb-old" / "work").mkdir(parents=True)
    (box / "sb-old" / "work" / "junk").write_text("x")
    return tmp_path


def test_trying_a_job_on_home_does_not_copy_the_copies(monkeypatch, home):
    def job(cmd, timeout=0, cwd="", **k):
        assert not os.path.exists(os.path.join(cwd, "termuxGPT", "sandbox"))
        open(os.path.join(cwd, "b.txt"), "w").close()

    monkeypatch.setattr(base, "sh", job)
    out = sandbox.run("touch b.txt", str(home))
    assert out["added"] == ["b.txt"] and out["deleted"] == [] and not (home / "b.txt").exists()


def test_a_failed_copy_leaves_nothing_behind(monkeypatch, home):
    def broken(*a, **k):
        raise OSError("no room")

    monkeypatch.setattr(sandbox.shutil, "copytree", broken)
    assert sandbox.run("true", str(home))["errors"][0]["code"] == "E_COPY"
    assert os.listdir(home / "termuxGPT" / "sandbox") == ["sb-old"]


def test_a_sandbox_cannot_be_sandboxed(home):
    assert not sandbox.run("true", str(home / "termuxGPT" / "sandbox" / "sb-old"))["ok"]


def test_storage_clean_knows_where_termux_keeps_downloads(monkeypatch):
    monkeypatch.setenv("PREFIX", "/data/data/com.termux/files/usr")
    found = [p.replace("\\", "/") for p in intent_tools._categories()["apt_cache"]]
    assert "/data/data/com.termux/cache/apt/archives" in found


def test_system_info_is_always_valid_json(tmp_path):
    out = subprocess.run(["sh", "-c", features.SYSTEM_INFO], capture_output=True, text=True, timeout=20).stdout
    assert {"cpu_percent", "ram_mb_total", "disk_mb_used", "uptime_seconds"} <= set(json.loads(out))
