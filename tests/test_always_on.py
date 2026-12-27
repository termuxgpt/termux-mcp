import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from termux_mcp import safety
from termux_mcp.smart import always_on, cache, intent_tools

POSIX = os.name == "posix"
CMD = 'echo "TAP begin"; export PORT=8123; echo "TAP own_port=8123"; export TAP_NAME=Bot; n=0; while :; do { python bot.py\n}; done'


class Phone:
    def __init__(self, home):
        self.home = home
        self.alive = {}
        self.starts = []
        self.stops = []
        self.lasts = True
        self.next = 1000
        self.slow = 0
        self.busy = set()

    def ensure(self, name, cmd="", port=0, cwd="", restart=False, wait=15):
        path = intent_tools._svc_file(name)
        spec = always_on._service(name)
        spec = {"name": name, "cmd": cmd or spec.get("cmd"), "port": port or spec.get("port"), "cwd": cwd or spec.get("cwd")}
        time.sleep(self.slow)
        self.next += 1
        spec["pid"] = self.next
        self.starts.append((name, spec["cmd"], spec["port"]))
        if self.lasts:
            self.alive[self.next] = name
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(spec, handle)
        return {"ok": self.lasts, "up": self.lasts, "pid": self.next}

    def stop(self, name):
        self.stops.append(name)
        spec = always_on._service(name)
        self.alive.pop(spec.get("pid"), None)
        spec["pid"] = None
        with open(intent_tools._svc_file(name), "w", encoding="utf-8") as handle:
            json.dump(spec, handle)
        return {"ok": True, "stopped": True}

    def kill_all(self):
        self.alive.clear()


@pytest.fixture
def phone(monkeypatch):
    home = tempfile.mkdtemp(prefix="always-on-")
    monkeypatch.setattr(safety, "HOME", home)
    monkeypatch.setenv("HOME", home)
    cache.clear()
    it = Phone(home)
    monkeypatch.setattr(intent_tools, "_alive", lambda pid: pid in it.alive)
    monkeypatch.setattr(intent_tools, "service_ensure", it.ensure)
    monkeypatch.setattr(intent_tools, "service_stop", it.stop)
    monkeypatch.setattr(always_on, "PROC", os.path.join(home, "no-proc"))
    monkeypatch.setattr(always_on, "_free", lambda port: port not in it.busy)
    monkeypatch.setattr(always_on, "_booted", lambda: 5000.0)
    always_on._steady.clear()
    yield it
    shutil.rmtree(home, ignore_errors=True)


def bot(phone, name="tap-bot", cmd=CMD, port=8123):
    folder = os.path.join(phone.home, name)
    os.makedirs(folder, exist_ok=True)
    always_on.started(name, cmd, port, folder, True)
    return folder


def kept():
    return always_on._read()["programs"]


def later(monkeypatch, seconds):
    now = time.time() + seconds
    monkeypatch.setattr(always_on.time, "time", lambda: now)


class TestList:
    def test_keep_stores_the_same_start(self, phone):
        folder = bot(phone)
        assert always_on.keep("tap-bot", "My bot")["kept"]
        entry = kept()["tap-bot"]
        assert (entry["cmd"], entry["port"], entry["folder"], entry["title"]) == (CMD, 8123, folder, "My bot")
        assert entry["keys"].replace("\\", "/").endswith(".termuxgpt/built/tap-bot")

    def test_only_a_running_program_can_be_kept(self, phone):
        assert always_on.keep("tap-bot")["errors"][0]["code"] == "E_NO_SERVICE"
        assert not kept()

    def test_a_secret_never_reaches_the_list(self, phone):
        keys = os.path.join(phone.home, ".termuxgpt", "built", "tap-bot")
        os.makedirs(keys)
        with open(os.path.join(keys, "BOT_TOKEN"), "w") as handle:
            handle.write("123456:secret\n")
        bot(phone, cmd='echo "TAP begin"; T=123456:secret python bot.py')
        assert always_on.keep("tap-bot")["errors"][0]["code"] == "E_SECRET"
        assert not os.path.exists(always_on._list_file())

    def test_stop_by_the_user_takes_it_off(self, phone):
        bot(phone)
        always_on.keep("tap-bot")
        assert always_on.stopped("tap-bot")["ok"]
        always_on.check()
        assert not kept() and len(phone.starts) == 1

    def test_an_inner_stop_keeps_it(self, phone):
        bot(phone)
        always_on.keep("tap-bot")
        always_on.stopped("tap-bot", keep=True)
        assert "tap-bot" in kept()

    def test_only_a_few_are_kept_by_themselves(self, phone):
        for i in range(always_on.FULL + 1):
            bot(phone, name=f"tap-{i}")
            got = always_on.keep(f"tap-{i}", auto=True)
            assert got["ok"] and got["kept"] == (i < always_on.FULL)
        assert always_on.keep(f"tap-{always_on.FULL}")["kept"]

    def test_switched_off_stays_off_until_switched_on(self, phone):
        bot(phone)
        always_on.keep("tap-bot", auto=True)
        always_on.always_on("off", "tap-bot")
        assert not always_on.keep("tap-bot", auto=True)["kept"]
        assert always_on.listing()["off"] == ["tap-bot"]
        assert always_on.keep("tap-bot")["kept"]
        assert always_on.listing()["off"] == []

    def test_a_new_start_updates_the_list(self, phone):
        folder = bot(phone)
        always_on.keep("tap-bot", "My bot")
        always_on.started("tap-bot", CMD + " new", 8123, folder, True)
        assert kept()["tap-bot"]["cmd"].endswith("new") and kept()["tap-bot"]["title"] == "My bot"

    @pytest.mark.parametrize("text", ["", "{", "[]", "null", '{"programs": []}', '{"programs": {"a": 4, "b": {"cmd": 1}}, "off": 3}',
                                      '{"programs": {"a": {"cmd": "x", "folder": "/none", "tries": "many", "next": null}}}', "\x00\x01"])
    def test_a_bad_list_breaks_nothing(self, phone, text):
        os.makedirs(os.path.dirname(always_on._list_file()))
        with open(always_on._list_file(), "w") as handle:
            handle.write(text)
        always_on.check()
        assert always_on.listing()["ok"]
        assert phone.starts == []

    def test_one_bad_program_does_not_hold_the_others(self, phone, monkeypatch):
        for name in ("tap-a", "tap-b"):
            bot(phone, name)
            always_on.keep(name)
        phone.kill_all()
        real = phone.ensure
        monkeypatch.setattr(intent_tools, "service_ensure", lambda name, **k: 1 / 0 if name == "tap-a" else real(name, **k))
        assert always_on.check() == {"tap-a": "failed", "tap-b": "on"}

    def test_bad_calls(self, phone):
        assert not always_on.always_on("dance", "x")["ok"]
        assert not always_on.always_on("keep")["ok"]


class TestRevive:
    def test_starts_again_the_same_way(self, phone):
        bot(phone)
        always_on.keep("tap-bot")
        phone.kill_all()
        assert always_on.check() == {"tap-bot": "on"}
        assert phone.starts[1] == phone.starts[0]

    def test_a_running_one_is_left_alone(self, phone):
        bot(phone)
        always_on.keep("tap-bot")
        always_on.check()
        always_on.check()
        assert len(phone.starts) == 1

    def test_never_twice_at_the_same_time(self, phone):
        bot(phone)
        always_on.keep("tap-bot")
        phone.kill_all()
        phone.slow = 0.2
        threads = [threading.Thread(target=always_on.check) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(phone.starts) == 2 and len(phone.alive) == 1

    def test_stopped_while_starting_does_not_stay(self, phone):
        bot(phone)
        always_on.keep("tap-bot")
        phone.kill_all()
        phone.slow = 0.4
        thread = threading.Thread(target=always_on.check)
        thread.start()
        time.sleep(0.15)
        always_on.stopped("tap-bot")
        thread.join()
        assert not phone.alive and not kept()

    def test_a_taken_port_moves(self, phone):
        bot(phone)
        always_on.keep("tap-bot")
        phone.kill_all()
        phone.busy = {8123, 8124}
        always_on.check()
        name, cmd, port = phone.starts[-1]
        assert port == 8125 and 'export PORT=8125; echo "TAP own_port=8125"; ' in cmd and "8123" not in cmd
        assert kept()["tap-bot"]["port"] == 8125

    def test_a_crash_loop_stops_and_says_so(self, phone, monkeypatch):
        bot(phone)
        always_on.keep("tap-bot", "My bot")
        phone.kill_all()
        phone.lasts = False
        told = []
        monkeypatch.setattr(always_on, "_tell", lambda title, text: told.append((title, text)))
        for turn in range(12):
            later(monkeypatch, turn * 400)
            always_on.check()
        assert len(phone.starts) == 1 + always_on.MOST
        assert len(told) == 1 and told[0][0] == "My bot" and "kept stopping" in told[0][1]
        assert always_on.listing()["programs"][0]["state"] == "gave_up"

    def test_waits_between_tries(self, phone):
        bot(phone)
        always_on.keep("tap-bot")
        phone.kill_all()
        phone.lasts = False
        always_on.check()
        assert always_on.check() == {"tap-bot": "waiting"}
        assert len(phone.starts) == 2

    def test_a_program_that_used_up_its_own_restarts_is_left_off(self, phone):
        bot(phone)
        always_on.keep("tap-bot")
        with open(intent_tools._svc_file("tap-bot")[:-5] + ".log", "w") as handle:
            handle.write("TAP restarts=20\nTAP problem=No internet\n")
        phone.kill_all()
        assert always_on.check() == {"tap-bot": "gave_up"}
        assert "No internet" in kept()["tap-bot"]["note"]
        assert always_on.again("tap-bot")["ok"]

    def test_steady_running_clears_the_tries(self, phone, monkeypatch):
        bot(phone)
        always_on.keep("tap-bot")
        phone.kill_all()
        always_on.check()
        assert kept()["tap-bot"]["tries"] == 1
        always_on.check()
        later(monkeypatch, 700)
        always_on.check()
        assert kept()["tap-bot"]["tries"] == 0

    def test_a_phone_restart_gives_a_new_chance(self, phone, monkeypatch):
        bot(phone)
        always_on.keep("tap-bot")
        always_on.check()
        phone.kill_all()
        always_on._update("tap-bot", gave_up=True, tries=4)
        assert always_on.check() == {"tap-bot": "gave_up"}
        monkeypatch.setattr(always_on, "_booted", lambda: 9000.0)
        assert always_on.check() == {"tap-bot": "on"}

    def test_a_missing_folder_is_told(self, phone):
        folder = bot(phone)
        always_on.keep("tap-bot")
        phone.kill_all()
        shutil.rmtree(folder)
        assert always_on.check() == {"tap-bot": "gave_up"}
        assert "folder is gone" in kept()["tap-bot"]["note"]


class TestServer:
    def test_programs_wait_for_the_server(self, phone, monkeypatch):
        seen = []
        answers = iter([False, False, True])

        class Enough(BaseException):
            pass

        def nap(seconds):
            seen.append(seconds)
            if seconds == always_on.EVERY:
                raise Enough

        monkeypatch.setattr(always_on, "answering", lambda port: next(answers))
        monkeypatch.setattr(always_on, "check", lambda: seen.append("check"))
        monkeypatch.setattr(always_on.time, "sleep", nap)
        with pytest.raises(Enough):
            always_on._watch(8080)
        assert seen == [1, 1, "check", always_on.EVERY]

    def test_begin_returns_at_once(self, phone, monkeypatch):
        monkeypatch.setattr(always_on, "_thread", None)
        monkeypatch.setattr(always_on, "_watch", lambda port: time.sleep(0.5))
        start = time.time()
        always_on.begin(8080)
        always_on.begin(8080)
        assert time.time() - start < 0.3


class TestBoot:
    def test_comes_and_goes_with_the_list(self, phone):
        bot(phone)
        assert always_on.keep("tap-bot")["boot"] == "ours"
        with open(always_on._boot_file(), "rb") as handle:
            assert handle.read() == always_on.BOOT_TEXT.encode()
        always_on.stopped("tap-bot")
        assert always_on.boot_state() == "none"

    def test_never_touches_someone_elses_script(self, phone):
        os.makedirs(os.path.dirname(always_on._boot_file()))
        with open(always_on._boot_file(), "w") as handle:
            handle.write("sshd\n")
        bot(phone)
        assert always_on.keep("tap-bot")["boot"] == "other"
        always_on.stopped("tap-bot")
        with open(always_on._boot_file()) as handle:
            assert handle.read() == "sshd\n"

    @pytest.mark.parametrize("answers", [True, False])
    def test_script_order(self, phone, answers):
        shell = shutil.which("sh")
        if not shell:
            pytest.skip("no sh")
        tools = os.path.join(phone.home, "tools")
        os.makedirs(tools)
        log = os.path.join(phone.home, "log").replace("\\", "/")
        python = f'case "$2" in *answering*) echo ask >> "{log}"; exit {0 if answers else 1};; *) echo list >> "{log}";; esac'
        for name, body in {"termux-wake-lock": f'echo lock >> "{log}"', "termux-mcp": f'echo server >> "{log}"', "python3": python}.items():
            with open(os.path.join(tools, name), "w", newline="\n") as handle:
                handle.write("#!/bin/sh\n" + body + "\n")
            os.chmod(os.path.join(tools, name), 0o755)
        text = always_on.BOOT_TEXT.replace("export HOME=/data/data/com.termux/files/home", "").replace(
            'export PATH="$PREFIX/bin:$PATH"', 'PATH="$PWD/tools:$PATH"')
        subprocess.run([shell, "-c", text], cwd=phone.home, check=True, timeout=30)
        with open(log) as handle:
            assert handle.read().split() == ["lock", "ask", "list" if answers else "server"]


class TestPhoneCheck:
    def test_reads_what_it_can(self, phone, monkeypatch):
        said = {"ro.build.version.sdk": "34", "ro.product.manufacturer": "Xiaomi", "settings_enable_monitor_phantom_procs": "false",
                "com.termux": "package:/a", "com.termux.boot": ""}
        monkeypatch.setattr(always_on, "_ask", lambda *words: said[words[-1]])
        found = always_on.phone()
        assert (found["boot_app"], found["limit"], found["brand"], found["sdk"]) == (False, "off", "xiaomi", 34)

    def test_says_unknown_when_nothing_answers(self, phone, monkeypatch):
        monkeypatch.setattr(always_on, "_ask", lambda *words: "")
        found = always_on.phone()
        assert found["boot_app"] is None and found["limit"] == "unknown"


@pytest.mark.skipif(not POSIX or not os.path.isdir("/proc/self"), reason="needs a real /proc")
class TestReal:
    @pytest.fixture
    def home(self, monkeypatch):
        home = tempfile.mkdtemp(prefix="always-on-real-")
        monkeypatch.setattr(safety, "HOME", home)
        monkeypatch.setenv("HOME", home)
        cache.clear()
        yield home
        always_on.stopped("tap-real")
        shutil.rmtree(home, ignore_errors=True)

    def test_killed_program_leaves_no_double(self, home):
        folder = os.path.join(home, "real")
        os.makedirs(folder)
        cmd = f'echo "TAP begin"; cd {folder}; export TAP_NAME=real; while :; do {{ sleep 300\n}}; done'
        assert always_on.started("tap-real", cmd, 0, folder, True)["up"]
        assert always_on.keep("tap-real")["kept"]
        first = always_on._service("tap-real")["pid"]
        os.kill(first, 9)
        time.sleep(0.5)
        orphans = always_on._leftovers(always_on._service("tap-real"))
        assert orphans and not always_on.running("tap-real")
        assert always_on.check() == {"tap-real": "on"}
        assert always_on._service("tap-real")["pid"] != first
        assert not any(os.path.exists(f"/proc/{p}") and always_on._session(p) == first for p in orphans)

    def test_a_reused_number_is_not_ours(self, home):
        folder = os.path.join(home, "real")
        os.makedirs(folder)
        other = subprocess.Popen(["sleep", "300"], cwd="/", start_new_session=True)
        try:
            with open(intent_tools._svc_file("tap-real"), "w") as handle:
                json.dump({"name": "tap-real", "cmd": 'echo "TAP begin"; sleep 300; :', "cwd": folder, "pid": other.pid}, handle)
            assert not always_on.running("tap-real")
            always_on.started("tap-real")
            assert other.poll() is None
        finally:
            other.kill()
            other.wait()
