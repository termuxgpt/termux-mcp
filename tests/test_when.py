import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from termux_mcp import safety
from termux_mcp.smart import base, intent_tools, reactor, reactor_act, reactor_senses as senses, reactor_try


@pytest.fixture
def home(monkeypatch):
    h = tempfile.mkdtemp(prefix="when-home-")
    monkeypatch.setattr(safety, "HOME", h)
    monkeypatch.setenv("HOME", h)
    monkeypatch.setenv("USERPROFILE", h)
    monkeypatch.setattr(reactor, "ensure_running", lambda: None)
    senses.forget()
    yield h
    senses.forget()
    shutil.rmtree(h, ignore_errors=True)


@pytest.fixture
def told(monkeypatch):
    said = []
    monkeypatch.setattr(reactor_act, "tell", lambda text, name: said.append(text) or "")
    return said


@pytest.fixture
def ran(monkeypatch):
    calls = []

    def sh(cmd, timeout=None, cwd=None, confirmed=False, check_risk=True, stdin=None):
        calls.append((cmd, stdin))
        return base.ShellResult(cmd, 0, "", "", 0.0)

    monkeypatch.setattr(base, "sh", sh)
    return calls


def add(when, action=None, **more):
    done = reactor.add(when, action or {"tell": "hi"}, **more)
    assert done["ok"], done
    return done["id"]


def rule(rule_id):
    return next(r for r in reactor.list_rules()["rules"] if r["id"] == rule_id)


def sense(monkeypatch, name, value):
    def look(*_):
        if isinstance(value[0], Exception):
            raise value[0]
        return value[0]

    monkeypatch.setattr(senses, name, look)


class TestStates:
    def test_charger_waits_for_a_change(self, home, told, monkeypatch):
        now = [{"level": 40, "charging": True, "plugged": True}]
        sense(monkeypatch, "battery", now)
        rid = add({"charger": "on"}, {"tell": "Battery is {battery}"})
        assert reactor.tick() == []
        now[0] = {"level": 60, "charging": False, "plugged": False}
        assert reactor.tick() == []
        now[0] = {"level": 61, "charging": True, "plugged": True}
        assert reactor.tick() == [rid] and told == ["Battery is 61%"]
        assert reactor.tick() == []
        kept = rule(rid)
        assert kept["last_ok"] and kept["last_at"] and kept["fires"] == 1 and not kept["last_tried"]

    def test_battery_below_does_not_flap(self, home, told, monkeypatch):
        now = [{"level": 19, "charging": False, "plugged": False}]
        sense(monkeypatch, "battery", now)
        rid = add({"battery_below": 20}, {"tell": "{battery} left"})
        assert reactor.tick() == [rid] and told == ["19% left"]
        for level in (20, 19, 22, 18):
            now[0] = {**now[0], "level": level}
            assert reactor.tick() == []
        now[0] = {**now[0], "level": 30}
        assert reactor.tick() == []
        now[0] = {**now[0], "level": 15}
        assert reactor.tick() == [rid]

    def test_battery_above_only_when_crossed(self, home, told, monkeypatch):
        now = [{"level": 90, "charging": True, "plugged": True}]
        sense(monkeypatch, "battery", now)
        rid = add({"battery_above": 80})
        assert reactor.tick() == []
        now[0] = {**now[0], "level": 60}
        reactor.tick()
        now[0] = {**now[0], "level": 81}
        assert reactor.tick() == [rid]

    def test_missing_reading_changes_nothing_and_says_why(self, home, told, monkeypatch):
        now = [{"level": 10, "charging": False, "plugged": False}]
        sense(monkeypatch, "battery", now)
        rid = add({"battery_below": 20})
        assert reactor.tick() == [rid]
        now[0] = senses.Unknown("api")
        assert reactor.tick() == [] and rule(rid)["problem"] == "api"
        now[0] = {"level": 9, "charging": False, "plugged": False}
        assert reactor.tick() == [] and rule(rid)["problem"] == ""

    def test_wifi_by_name(self, home, told, monkeypatch):
        on, name = [True], ["Home"]
        sense(monkeypatch, "wifi_on", on)
        sense(monkeypatch, "wifi_name", name)
        join = add({"wifi_join": "Home"}, {"tell": "On {wifi}"})
        leave = add({"wifi_leave": "Home"}, {"tell": "Left {wifi}"})
        assert reactor.tick() == []
        on[0] = False
        assert reactor.tick() == []
        assert reactor.tick() == [leave]
        on[0], name[0] = True, "Cafe"
        assert reactor.tick() == []
        name[0] = "Home"
        assert reactor.tick() == [join]
        assert told == ["Left Home", "On Home"]

    def test_any_wifi_never_needs_the_name(self, home, told, monkeypatch):
        on = [False]
        sense(monkeypatch, "wifi_on", on)
        sense(monkeypatch, "wifi_name", [senses.Unknown("api")])
        rid = add({"wifi_join": ""})
        reactor.tick()
        on[0] = True
        assert reactor.tick() == [rid]

    def test_arrive_and_leave(self, home, told, monkeypatch):
        spot = [{"lat": 0.0, "lon": 0.05, "accuracy": 20.0}]
        sense(monkeypatch, "place", spot)
        want = {"lat": 0.0, "lon": 0.0, "radius": 200, "name": "Home"}
        arrive = add({"arrive": want}, {"tell": "At {place}"})
        leave = add({"leave": want}, {"tell": "Left {place}"})
        assert reactor.tick() == []
        spot[0] = {**spot[0], "lon": 0.001}
        assert reactor.tick() == [arrive]
        spot[0] = {**spot[0], "lon": 0.0021}
        assert reactor.tick() == []
        spot[0] = {**spot[0], "lon": 0.01}
        assert reactor.tick() == [leave]
        assert told == ["At Home", "Left Home"]

    def test_rough_place_is_ignored(self, home, told, monkeypatch):
        spot = [{"lat": 0.0, "lon": 0.05, "accuracy": 20.0}]
        sense(monkeypatch, "place", spot)
        add({"arrive": {"lat": 0.0, "lon": 0.0, "radius": 200}})
        reactor.tick()
        spot[0] = {"lat": 0.0, "lon": 0.001, "accuracy": 3000.0}
        assert reactor.tick() == []

    def test_site_needs_two_failures(self, home, told, monkeypatch):
        clock = [1000.0]
        up = [True]
        monkeypatch.setattr(senses.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(senses, "_site_answers", lambda url: up[0])
        monkeypatch.setattr(senses, "_has_internet", lambda: True)
        down = add({"site_down": "https://example.com/"}, {"tell": "{site} is down"})
        back = add({"site_up": "https://example.com/"}, {"tell": "{site} is back"})

        def later(seconds):
            clock[0] += seconds
            return reactor.tick()

        assert later(0) == []
        up[0] = False
        assert later(60) == []
        assert later(300) == []
        assert later(60) == [down]
        up[0] = True
        assert later(60) == []
        assert later(300) == [back]
        assert told == ["example.com is down", "example.com is back"]

    def test_no_internet_is_not_a_down_site(self, home, told, monkeypatch):
        monkeypatch.setattr(senses, "_site_answers", lambda url: False)
        monkeypatch.setattr(senses, "_has_internet", lambda: False)
        rid = add({"site_down": "https://example.com"})
        reactor.tick()
        assert rule(rid)["problem"] == "internet"

    def test_program_and_build_stop(self, home, told, monkeypatch):
        table = [[("tap-bot", "x", None, 5, "")]]
        monkeypatch.setattr(intent_tools, "service_table", lambda: table[0])
        lines = [["python bot.py"]]
        monkeypatch.setattr(senses, "_programs", lambda: lines[0])
        built = add({"program_stops": "tap-bot"})
        named = add({"program_stops": "bot.py"})
        assert reactor.tick() == []
        table[0] = [("tap-bot", "x", None, None, "")]
        lines[0] = []
        senses.forget("programs")
        assert reactor.tick() == []
        assert reactor.tick() == [built, named]


class TestEvents:
    def test_new_file_sorted_once(self, home, told):
        folder = os.path.join(home, "dl")
        os.makedirs(folder)
        old = time.time() - 60

        def drop(name, at=old):
            path = os.path.join(folder, name)
            with open(path, "w") as handle:
                handle.write("x")
            os.utime(path, (at, at))

        drop("before.pdf")
        rid = add({"new_file": {"folder": folder}}, {"sort": folder, "tell": "Sorted {count}"})
        assert reactor.tick() == []
        drop("cat.JPG")
        drop("movie.mp4.crdownload")
        drop("writing.zip", time.time())
        assert reactor.tick() == [rid]
        assert os.path.exists(os.path.join(folder, "Photos", "cat.JPG"))
        assert os.path.exists(os.path.join(folder, "before.pdf"))
        assert os.path.exists(os.path.join(folder, "writing.zip"))
        os.utime(os.path.join(folder, "writing.zip"), (old, old))
        assert reactor.tick() == [rid]
        assert os.path.exists(os.path.join(folder, "Archives", "writing.zip"))
        assert reactor.tick() == [] and told == ["Sorted 1", "Sorted 1"]

    def test_sort_never_replaces_a_file(self, home):
        folder = os.path.join(home, "dl")
        os.makedirs(os.path.join(folder, "Photos"))
        for path, text in (("a.png", "new"), ("Photos/a.png", "old")):
            with open(os.path.join(folder, path), "w") as handle:
                handle.write(text)
        assert reactor_act.sort_files(folder, ["a.png", "../a.png"]) == 0
        assert open(os.path.join(folder, "Photos", "a.png")).read() == "old"

    def test_new_file_kind_and_missing_folder(self, home, told):
        folder = os.path.join(home, "dl")
        rid = add({"new_file": {"folder": folder, "kind": "photos"}}, {"tell": "{file}"})
        reactor.tick()
        assert rule(rid)["problem"] == "folder"
        os.makedirs(folder)
        senses.forget()
        reactor.tick()
        for name in ("a.txt", "b.png"):
            path = os.path.join(folder, name)
            open(path, "w").close()
            os.utime(path, (1, 1))
        assert reactor.tick() == [rid] and told == ["b.png"]

    def test_notification_words(self, home, told, monkeypatch):
        rows = [[{"key": "1", "packageName": "com.whatsapp", "title": "Mum", "content": "old dinner"}]]
        sense(monkeypatch, "notifications", rows)
        rid = add({"notification": {"app": "whatsapp", "name": "WhatsApp", "words": "Dinner, lunch"}},
                  {"tell": "{app}: {title}: {text}"})
        assert reactor.tick() == []
        rows[0] = rows[0] + [{"key": "2", "packageName": "com.mail", "title": "", "content": "dinner"},
                             {"key": "3", "packageName": "com.whatsapp", "title": "Dad", "content": "hello"},
                             {"key": "4", "packageName": "com.whatsapp", "title": "Dad", "content": "LUNCH?"}]
        assert reactor.tick() == [rid] and told == ["WhatsApp: Dad: LUNCH?"]
        assert reactor.tick() == []
        with open(os.path.join(base.root("state"), "watch.json"), encoding="utf-8") as handle:
            assert "LUNCH" not in handle.read()

    def test_notification_access_is_not_asked_every_minute(self, home, monkeypatch):
        clock, calls = [1000.0], []
        monkeypatch.setattr(senses.time, "monotonic", lambda: clock[0])

        def api(command, timeout=20):
            calls.append(command)
            raise senses.Unknown("noanswer")

        monkeypatch.setattr(senses, "_api", api)
        for _ in range(180):
            with pytest.raises(senses.Unknown):
                senses.notifications()
            clock[0] += 60
        assert len(calls) == 2

    def test_own_alerts_do_not_loop(self, home, monkeypatch):
        monkeypatch.setattr(senses, "_api", lambda *a: '[{"packageName": "com.codeninja.termuxgpt", "title": "x"}]')
        assert senses.notifications() == []


class TestTime:
    def at(self, monkeypatch, text):
        moment = time.strptime(text, "%Y-%m-%d %H:%M")
        monkeypatch.setattr(reactor.time, "localtime", lambda *a: moment)
        monkeypatch.setattr(reactor.time, "strftime",
                            lambda f, *a: text.split()[0] if f == "%Y-%m-%d" else "x")

    def test_time_and_days(self, home, told, monkeypatch):
        self.at(monkeypatch, "2026-12-25 09:00")
        rid = add({"at": "08:00", "days": [4, 5]})
        assert reactor.tick() == []
        self.at(monkeypatch, "2026-12-26 07:59")
        assert reactor.tick() == []
        self.at(monkeypatch, "2026-12-26 08:01")
        assert reactor.tick() == [rid]
        assert reactor.tick() == []
        self.at(monkeypatch, "2026-12-27 08:01")
        assert reactor.tick() == []

    def test_very_late_is_skipped(self, home, told, monkeypatch):
        self.at(monkeypatch, "2026-12-25 07:00")
        add({"at": "08:00", "days": [0, 1, 2, 3, 4, 5, 6]})
        self.at(monkeypatch, "2026-12-25 14:00")
        assert reactor.tick() == []


class TestActions:
    def test_risky_command_still_asks(self, home):
        risky = {"cmd": "rm -r ~/old"}
        done = reactor.add({"charger": "on"}, risky)
        assert done["needs_confirmation"] and reactor.list_rules()["count"] == 0
        assert reactor.add({"charger": "on"}, risky, confirmed=True)["ok"]
        assert reactor.add({"charger": "on"}, {"cmd": "rm -rf /"}, confirmed=True)["errors"][0]["code"] == "E_BLOCKED"

    def test_unconfirmed_risky_rule_does_not_run(self, home, ran):
        out, why = reactor_act.perform({"action": {"cmd": "rm -r ~/old"}}, {"file": "a"})
        assert why == "confirm" and ran == []

    def test_event_words_cannot_become_commands(self, home, ran):
        reactor_act.perform({"action": {"cmd": "echo ok"}}, {"text": "'; touch pwned; '"})
        assert ran[0][0] == "export TAP_TEXT=''\"'\"'; touch pwned; '\"'\"''; echo ok"

    def test_tell_uses_the_alert_script(self, home, ran):
        os.makedirs(os.path.join(home, ".termuxgpt"))
        open(os.path.join(home, ".termuxgpt", "alert"), "w").close()
        assert reactor_act.tell("it's done", "My rule") == ""
        assert ran[0][0].startswith("TAP_NAME='My rule' sh ") and ran[0][0].endswith("'it'\"'\"'s done'")

    def test_say_without_voice_tells_instead(self, home, told, monkeypatch):
        monkeypatch.setattr(base, "which", lambda name: False)
        rid = add({"charger": "on"}, {"say": "Hello"})
        reactor.try_now(rid)
        assert told == ["Hello"] and rule(rid)["last_why"] == "not_aloud" and rule(rid)["last_ok"]

    def test_say_speaks(self, home, ran, monkeypatch):
        monkeypatch.setattr(base, "which", lambda name: True)
        assert reactor_act.say("-x hello", "") == "" and ran == [("termux-tts-speak", "-x hello")]

    def test_builds(self, home, monkeypatch):
        calls = []
        monkeypatch.setattr(intent_tools, "service_table", lambda: [("tap-bot", "x", None, 5, "")])
        monkeypatch.setattr(intent_tools, "service_ensure",
                            lambda name, restart=False: calls.append(("on", name)) or {"ok": True})
        monkeypatch.setattr(intent_tools, "service_stop", lambda name: calls.append(("off", name)) or {"ok": True})
        start = add({"charger": "on"}, {"build_start": "tap-bot"})
        stop = add({"charger": "off"}, {"build_stop": "tap-bot"})
        gone = add({"charger": "off"}, {"build_start": "tap-none"})
        assert reactor.try_now(start)["ok"] and reactor.try_now(stop)["ok"]
        assert calls == [("on", "tap-bot"), ("off", "tap-bot")]
        assert reactor.try_now(gone) == {"ok": False, "why": "never_started"}

    def test_try_from_the_command_line(self, home, told, capsys):
        rid = add({"new_file": {"folder": home}}, {"tell": "{file} is here"})
        assert reactor_try.main([rid]) == 0
        assert 'TAP_TRY:{"ok": true' in capsys.readouterr().out
        kept = rule(rid)
        assert told == ["a new file is here"] and kept["last_tried"] and kept["fires"] == 0
        reactor_try.main(["w-none"])
        assert '"gone"' in capsys.readouterr().out


class TestRules:
    @pytest.mark.parametrize("when", [
        {"battery_above": 100}, {"battery_below": "x"}, {"charger": "maybe"}, {"at": "25:00"}, {"at": "8"},
        {"days": [1]}, {"at": "08:00", "days": []}, {"arrive": {"lat": 99, "lon": 0}}, {"leave": {}},
        {"new_file": {}}, {"notification": {}}, {"site_down": "example.com"}, {"program_stops": ""}])
    def test_wrong_values(self, home, when):
        assert reactor.add(when, {"tell": "x"})["errors"][0]["code"] == "E_ARGS"

    def test_sort_only_the_watched_folder(self, home):
        assert not reactor.add({"charger": "on"}, {"sort": home})["ok"]
        assert not reactor.add({"new_file": {"folder": home}}, {"sort": "/other"})["ok"]

    def test_switching_on_starts_fresh(self, home, told, monkeypatch):
        now = [{"level": 40, "charging": False, "plugged": False}]
        sense(monkeypatch, "battery", now)
        rid = add({"charger": "on"})
        reactor.tick()
        reactor.set_enabled(rid, False)
        now[0] = {"level": 50, "charging": True, "plugged": True}
        assert reactor.tick() == []
        reactor.set_enabled(rid, True)
        assert reactor.tick() == []

    def test_slow_rule_does_not_hold_the_list(self, home, monkeypatch):
        seen = []
        rid = add({"every_min": 1}, {"cmd": "echo hi"})
        monkeypatch.setattr(reactor, "_fire", lambda r: seen.append(reactor.remove(rid)["removed"]) or "ok")
        assert reactor.tick() == [rid] and seen == [1] and reactor.list_rules()["count"] == 0

    def test_nothing_new_is_not_written(self, home, told, monkeypatch):
        sense(monkeypatch, "battery", [{"level": 40, "charging": False, "plugged": False}])
        add({"charger": "on"})
        reactor.tick()
        saves = []
        monkeypatch.setattr(reactor, "_save", lambda state: saves.append(1))
        reactor.tick()
        assert saves == []


class TestSenses:
    def test_readings_are_shared(self, home, monkeypatch):
        clock, looks = [1000.0], []
        monkeypatch.setattr(senses.time, "monotonic", lambda: clock[0])
        look = lambda: looks.append(1) or 7
        for _ in range(5):
            assert senses.reading("x", 60, look) == 7
        clock[0] += 60
        senses.reading("x", 60, look)
        assert len(looks) == 2

    def test_far_away_looks_less_often(self, home, monkeypatch):
        clock, looks = [1000.0], []
        monkeypatch.setattr(senses.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(senses, "_place_look",
                            lambda: looks.append(1) or {"lat": 0.0, "lon": 5.0, "accuracy": 10.0})
        add({"arrive": {"lat": 0.0, "lon": 0.0, "radius": 200}})
        for _ in range(120):
            reactor.tick()
            clock[0] += 60
        assert len(looks) == 4

    def test_battery_without_termux_api(self, home, monkeypatch):
        folder = os.path.join(home, "battery")
        os.makedirs(folder)
        for name, text in (("capacity", "55\n"), ("status", "Not charging\n")):
            with open(os.path.join(folder, name), "w") as handle:
                handle.write(text)
        monkeypatch.setattr(senses, "SYS_BATTERY", folder)
        monkeypatch.setattr(base, "which", lambda name: False)
        assert senses.battery() == {"level": 55, "charging": False, "plugged": True}

    def test_battery_from_termux_api(self, home, monkeypatch):
        monkeypatch.setattr(senses, "SYS_BATTERY", os.path.join(home, "none"))
        monkeypatch.setattr(senses, "_api", lambda *a: '{"percentage": 80, "plugged": "PLUGGED_AC", "status": "FULL"}')
        assert senses.battery() == {"level": 80, "charging": True, "plugged": True}

    def test_wifi_name_hidden(self, home, monkeypatch):
        monkeypatch.setattr(senses, "_wifi_address", lambda: "192.168.1.5")
        monkeypatch.setattr(senses, "_api", lambda *a: '{"ssid": "<unknown ssid>", "supplicant_state": "COMPLETED"}')
        assert senses.wifi_on()
        with pytest.raises(senses.Unknown) as gap:
            senses.wifi_name()
        assert gap.value.why == "wifi_name"

    def test_place_falls_back_and_explains(self, home, monkeypatch):
        said = {"network": '{"API_ERROR": "Provider network is not enabled"}',
                "gps": '{"latitude": 1.5, "longitude": 2.5, "accuracy": 9, "elapsedMs": 1000}'}
        monkeypatch.setattr(senses, "_api", lambda command, timeout=20: said["network" if "network" in command else "gps"])
        assert senses.place() == {"lat": 1.5, "lon": 2.5, "accuracy": 9.0}
        senses.forget()
        said["network"] = "Please grant the following permission to use this command: ACCESS_FINE_LOCATION"
        with pytest.raises(senses.Unknown) as gap:
            senses.place()
        assert gap.value.why == "location"
