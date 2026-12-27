from termux_mcp.smart import base, intent_tools


def fake(monkeypatch, have, builds=()):
    ran = []

    def sh(cmd, **kwargs):
        ran.append(cmd)
        if cmd.startswith("pkg install -y "):
            name = cmd.split()[-1].removeprefix("python-")
            if cmd.split()[-1] in intent_tools.READY.values():
                have[name] = "1.0"
                return base.ShellResult(cmd, 0, "", "", 0.1)
            return base.ShellResult(cmd, 100, "", "E: Unable to locate package", 0.1)
        if cmd.startswith("pip install"):
            for name in builds:
                if name in cmd:
                    have[name] = "2.0"
        return base.ShellResult(cmd, 0, "", "", 0.1)

    monkeypatch.setattr(base, "sh", sh)
    monkeypatch.setattr(intent_tools, "_pip_version", lambda n: have.get(n, ""))
    monkeypatch.setattr(intent_tools, "_pkg_version", lambda n: "")
    return ran


def test_library_that_needs_pillow_gets_the_ready_made_one(monkeypatch):
    ran = fake(monkeypatch, {}, builds=("reportlab",))
    body = intent_tools.pkg_ensure(["reportlab"], "pip")
    assert body["ok"] and body["ready"] == ["python-pillow"]
    assert ran[0] == "pkg install -y python-pillow"
    assert "--prefer-binary reportlab" in ran[1]


def test_ready_made_library_skips_pip(monkeypatch):
    ran = fake(monkeypatch, {})
    assert intent_tools.pkg_ensure(["numpy"], "pip")["versions"] == {"numpy": "1.0"}
    assert not any(c.startswith("pip") for c in ran)


def test_python_name_that_pkg_does_not_have_falls_back_to_pip(monkeypatch):
    fake(monkeypatch, {}, builds=("openpyxl",))
    body = intent_tools.pkg_ensure(["python-openpyxl"], "pkg")
    assert body["ok"] and body["versions"] == {"python-openpyxl": "2.0"}


def test_unknown_library_still_fails(monkeypatch):
    fake(monkeypatch, {})
    assert intent_tools.pkg_ensure(["nothing-like-this"], "pip")["failed"] == ["nothing-like-this"]


def test_names_written_as_text_are_understood(monkeypatch):
    for names in ("flask requests", "flask, requests", '["flask", "requests"]', "['flask','requests']"):
        fake(monkeypatch, {"flask": "1", "requests": "2"})
        body = intent_tools.pkg_ensure(names, "pip")
        assert body["ok"] and body["already"] == ["flask", "requests"]


def test_text_without_a_package_is_refused(monkeypatch):
    fake(monkeypatch, {})
    assert not intent_tools.pkg_ensure("[]", "pip")["ok"]
