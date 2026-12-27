import os
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager

from . import base, reactor_act as act, reactor_senses as senses

TICK = 60
LATE_MOST_MIN = 120
FILE_REST = 10
FILES_KEPT = 5000
NOTES_KEPT = 300
EVENTS = {"every_min", "at", "log_match", "new_file", "notification"}
STARTS_QUIET = {"charger", "battery_above", "wifi_join", "wifi_leave", "arrive", "leave", "site_down", "site_up",
                "program_stops"}
KNOWN = EVENTS | STARTS_QUIET | {"battery_below", "charging", "wifi", "days", "file_changed", "port_down",
                                 "storage_below_gb", "service_down"}
RESULT_KEYS = ("fires", "last", "last_at", "last_ok", "last_why", "last_tried", "_last_match")
_thread = None
_stop = threading.Event()
_lock = threading.Lock()
_running = set()
_leader = None


def _rules():
    return base.load_state("watch", {"rules": []})


def _save(state):
    base.save_state("watch", state)


@contextmanager
def _guard():
    with _lock:
        handle = None
        try:
            import fcntl
            handle = open(os.path.join(base.ensure_dir(base.root("state")), "watch.lock"), "a")
            fcntl.flock(handle, fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass
        try:
            yield
        finally:
            if handle:
                handle.close()


def _lead() -> bool:
    global _leader
    if _leader:
        return True
    try:
        import fcntl
    except ImportError:
        return True
    try:
        handle = open(os.path.join(base.ensure_dir(base.root("state")), "watch.leader"), "a")
    except OSError:
        return True
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _leader = handle
    return True


def _clock(text) -> tuple:
    hh, mm = (int(x) for x in str(text).split(":", 1))
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError("time")
    return hh, mm


def _near(want: dict, rule: dict, cache: dict) -> bool:
    spot = senses.place()
    away = senses.metres(float(want["lat"]), float(want["lon"]), spot["lat"], spot["lon"])
    radius = max(100.0, float(want.get("radius") or 200))
    if spot["accuracy"] > max(500.0, radius * 3) and away < radius + spot["accuracy"]:
        raise senses.Unknown("")
    edge = abs(away - radius)
    cache["edge"] = min(cache.get("edge", edge), edge)
    inside = away <= (radius + max(50.0, min(spot["accuracy"], radius)) if rule.get("_in") else radius)
    rule["_in"] = inside
    return inside


def _new_file(want: dict, rule: dict) -> bool:
    folder = str(want.get("folder", ""))
    seen = base.load_state("watch_files", {})
    known = seen.get(rule.get("id", ""))
    files = senses.files_in(folder)
    now = time.time()
    if known is None or not rule.get("_listed"):
        ready, fresh = list(files), []
    else:
        old = set(known)
        ready = [n for n, (at, _) in files.items() if n in old or not -60 < now - at < FILE_REST]
        fresh = [n for n in ready if n not in old]
    rule["_listed"] = True
    if known is None or set(known) != set(ready):
        seen[rule.get("id", "")] = ready[:FILES_KEPT] if len(files) <= FILES_KEPT else sorted(
            ready, key=lambda n: files[n][0])[-FILES_KEPT:]
        base.save_state("watch_files", seen)
    kind = str(want.get("kind") or "any")
    fresh = [n for n in fresh if kind == "any" or act.kind_of(n) == kind]
    if not fresh:
        return False
    fresh.sort(key=lambda n: files[n][0])
    rule["_event"] = {"file": fresh[-1] if len(fresh) == 1 else f"{len(fresh)} new files", "files": "\n".join(fresh),
                      "count": len(fresh), "folder": os.path.expanduser(folder)}
    return True


def _note_key(note: dict) -> str:
    import hashlib
    text = "|".join(str(note.get(k, "")) for k in ("key", "packageName", "title", "content", "when"))
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]


def _notified(want: dict, rule: dict) -> bool:
    notes = senses.notifications()
    keys = [_note_key(n) for n in notes]
    seen = rule.get("_seen")
    rule["_seen"] = (list(seen or []) + [k for k in keys if k not in (seen or [])])[-NOTES_KEPT:]
    if seen is None:
        return False
    app = str(want.get("app") or "").lower()
    words = [w.strip().lower() for w in str(want.get("words") or "").split(",") if w.strip()]
    hits = []
    for key, note in zip(keys, notes):
        text = f"{note.get('title', '')} {note.get('content', '')}"
        if key in seen or (app and app not in str(note.get("packageName", "")).lower()):
            continue
        if words and not any(w in text.lower() for w in words):
            continue
        hits.append(note)
    if not hits:
        return False
    last = hits[-1]
    rule["_event"] = {"title": str(last.get("title", "")), "text": str(last.get("content", "")),
                      "app": str(want.get("name") or last.get("packageName", "")), "count": len(hits)}
    return True


def _wifi_away(want: str, rule: dict) -> bool:
    here = senses.wifi_on() and (not want or senses.wifi_name() == want)
    rule["_away"] = 0 if here else min(2, rule.get("_away", 0) + 1)
    return rule["_away"] >= (1 if rule.get("_active") is None else 2)


def _stopped(want: str, rule: dict) -> bool:
    on = senses.program_on(want)
    rule["_off"] = 0 if on else min(2, rule.get("_off", 0) + 1)
    return rule["_off"] >= (1 if rule.get("_active") is None else 2)


def _wifi_matches(want) -> bool:
    if isinstance(want, bool) or str(want).lower() in ("true", "false"):
        return senses.wifi_on() == base.boolish(want)
    return senses.wifi_on() and (not str(want) or senses.wifi_name() == str(want))


def evaluate(cond: dict, rule: dict, cache: dict) -> bool:
    now = time.localtime()
    for key, want in cond.items():
        if key == "battery_below":
            level = senses.battery()["level"]
            rule["_event"] = {"battery": f"{level}%"}
            if not level < float(want) + (3 if rule.get("_active") else 0):
                return False
        elif key == "battery_above":
            level = senses.battery()["level"]
            rule["_event"] = {"battery": f"{level}%"}
            if not level > float(want) - (3 if rule.get("_active") else 0):
                return False
        elif key == "charging":
            if senses.battery()["charging"] != base.boolish(want):
                return False
        elif key == "charger":
            if senses.battery()["plugged"] != (str(want) == "on"):
                return False
        elif key in ("wifi", "wifi_join"):
            if not _wifi_matches(want):
                return False
            if key == "wifi_join" and want:
                rule["_event"] = {"wifi": str(want)}
        elif key == "wifi_leave":
            if not _wifi_away(str(want or ""), rule):
                return False
            rule["_event"] = {"wifi": str(want or "Wi-Fi")}
        elif key in ("arrive", "leave"):
            if _near(want, rule, cache) != (key == "arrive"):
                return False
            rule["_event"] = {"place": str(want.get("name", ""))}
        elif key == "at":
            hh, mm = _clock(want)
            late = now.tm_hour * 60 + now.tm_min - hh * 60 - mm
            today = time.strftime("%Y-%m-%d")
            if rule.get("_last_at") == today or late < 0 or ("days" in cond and late > LATE_MOST_MIN):
                return False
        elif key == "days":
            if now.tm_wday not in want:
                return False
        elif key == "every_min":
            if time.time() - rule.get("_last_fire", 0) < float(want) * 60:
                return False
        elif key == "new_file":
            if not _new_file(want, rule):
                return False
        elif key == "notification":
            if not _notified(want, rule):
                return False
        elif key in ("site_down", "site_up"):
            if senses.site_up(str(want)) != (key == "site_up"):
                return False
            rule["_event"] = {"site": re.sub(r"^https?://", "", str(want)).rstrip("/")}
        elif key == "program_stops":
            if not _stopped(str(want), rule):
                return False
            rule["_event"] = {"program": str(want)}
        elif key == "file_changed":
            path = os.path.expanduser(str(want))
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                return False
            prev = rule.get("_mtime")
            rule["_mtime"] = mtime
            if prev is None or mtime == prev:
                return False
        elif key == "port_down":
            from .intent_tools import port_listening
            if port_listening(int(want)):
                return False
        elif key == "service_down":
            from .intent_tools import service_table
            rows = {r[0]: r[3] for r in service_table()}
            if str(want) not in rows or rows[str(want)]:
                return False
        elif key == "storage_below_gb":
            if shutil.disk_usage(base.home()).free / 1e9 >= float(want):
                return False
        elif key == "log_match":
            if not _log_match(want, rule):
                return False
        else:
            return False
    return True


LOG_READ_MAX = 1_000_000


def _log_match(want: dict, rule: dict) -> bool:
    path = os.path.expanduser(str((want or {}).get("path", "")))
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    offset = rule.get("_offset")
    if offset is None or size < offset:
        rule["_offset"] = size if offset is None else 0
        if offset is None:
            return False
        offset = 0
    if size == offset:
        return False
    try:
        with open(path, "rb") as handle:
            handle.seek(offset)
            chunk = handle.read(LOG_READ_MAX)
    except OSError:
        return False
    rule["_offset"] = offset + len(chunk)
    try:
        rx = re.compile(str(want.get("pattern", "")), re.IGNORECASE)
    except re.error:
        return False
    hit = None
    for line in chunk.decode("utf-8", errors="replace").splitlines():
        if rx.search(line):
            hit = line.strip()
    if hit is None:
        return False
    rule["_last_match"] = hit[:200]
    return True


def _fire(rule: dict) -> str:
    action = rule.get("action", {})
    event = rule.get("_event") or {}
    out = []
    if action.get("restart_service"):
        from .always_on import started
        r = started(str(action["restart_service"]), restart=True)
        rule["_last_match"] = "restarted" if r.get("up") else "restart failed"
        out.append(f"restart {'ok' if r.get('up') else 'failed'}")
        rule["_why"] = "" if r.get("up") else "failed"
    done, why = act.perform(rule, event)
    out += done
    rule["_why"] = why or rule.get("_why", "")
    if action.get("notify"):
        import shlex
        text = str(action["notify"]).replace("{match}", str(rule.get("_last_match", "")))
        base.sh("termux-notification --title TermuxGPT --content " +
                shlex.quote(text[:200]), timeout=10, check_risk=False)
        out.append("notified")
    return ", ".join(out)


def _active_now(rule: dict, cache: dict) -> bool:
    prev = rule.get("_active")
    rule.pop("_event", None)
    try:
        active = bool(evaluate(rule.get("when", {}), rule, cache))
    except senses.Unknown as gap:
        rule["problem"] = gap.why
        return False
    except Exception:
        active = False
    rule["problem"] = ""
    rule["_active"] = active
    keys = set(rule.get("when", {}))
    if keys & EVENTS:
        return active
    if prev is None and keys & STARTS_QUIET:
        return False
    return active and not prev


def _finish(rule: dict, tried: bool = False) -> None:
    rule["_why"] = ""
    try:
        result = _fire(rule)
    except Exception:
        result, rule["_why"] = "failed", "failed"
    rule["last"] = f"{base.now_iso()} {result}"
    rule["last_at"] = int(time.time())
    rule["last_why"] = rule.pop("_why", "")
    rule["last_ok"] = rule["last_why"] in ("", "not_aloud")
    rule["last_tried"] = tried
    with _guard():
        state = _rules()
        for kept in state["rules"]:
            if kept["id"] == rule["id"]:
                kept.update({k: rule[k] for k in RESULT_KEYS if k in rule and k != "fires"})
                if not tried:
                    kept["fires"] = kept.get("fires", 0) + 1
        _save(state)


def _finish_apart(rule: dict) -> None:
    if rule["id"] in _running:
        return
    _running.add(rule["id"])

    def work():
        try:
            _finish(rule)
        finally:
            _running.discard(rule["id"])

    threading.Thread(target=work, daemon=True, name="termux-mcp-rule").start()


def _keep(looked: list) -> None:
    with _guard():
        state = _rules()
        before = {r["id"]: dict(r) for r in state["rules"]}
        changed = False
        for rule in looked:
            kept = next((r for r in state["rules"] if r["id"] == rule["id"]), None)
            if kept is None or kept.get("_turn", 0) != rule.get("_turn", 0):
                continue
            kept.update({k: v for k, v in rule.items()
                         if (k.startswith("_") and k not in ("_event", "_why", "_last_match"))
                         or k == "problem"})
            changed = changed or kept != before[kept["id"]]
        if changed:
            _save(state)


def tick(wait: bool = True) -> list:
    due = []
    cache = {}
    looked = [dict(r) for r in _rules()["rules"] if r.get("enabled", True)]
    for rule in looked:
        if _active_now(rule, cache):
            rule["_last_fire"] = time.time()
            if "at" in rule.get("when", {}):
                rule["_last_at"] = time.strftime("%Y-%m-%d")
            due.append(rule)
    if "edge" in cache:
        senses.pace_place(cache["edge"])
    if looked:
        _keep(looked)
    for rule in due:
        _finish(rule) if wait else _finish_apart(rule)
    return [r["id"] for r in due]


def try_now(rule_id: str) -> dict:
    rule = next((dict(r) for r in _rules()["rules"] if r["id"] == rule_id), None)
    if rule is None:
        return {"ok": False, "why": "gone"}
    when = rule.get("when", {})
    samples = {"new_file": {"file": "a new file"}, "notification": {"title": "Someone", "text": "a message"}}
    event = next((v for k, v in samples.items() if k in when), {})
    note = when.get("notification")
    if isinstance(note, dict):
        event = {**event, "app": str(note.get("name") or note.get("app") or "An app")}
    for key in ("arrive", "leave"):
        if key in when:
            event = {"place": str(when[key].get("name", ""))}
    for key, name in (("site_down", "site"), ("site_up", "site"), ("program_stops", "program"),
                      ("wifi_join", "wifi"), ("wifi_leave", "wifi")):
        if when.get(key):
            event = {name: re.sub(r"^https?://", "", str(when[key])).rstrip("/")}
    rule["_event"] = event
    _finish(rule, tried=True)
    return {"ok": rule["last_ok"], "why": rule["last_why"]}


def _loop():
    while not _stop.wait(TICK):
        try:
            if _lead():
                tick(wait=False)
        except Exception:
            pass


def ensure_running() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    if not _rules()["rules"]:
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, daemon=True, name="termux-mcp-reactor")
    _thread.start()


def _refuse(message: str, **extra) -> dict:
    return {"ok": False, "errors": [{"code": "E_ARGS", "msg": message}], **extra}


def _wrong(when: dict) -> str:
    try:
        for key, want in when.items():
            if key == "at":
                _clock(want)
            elif key == "days" and ("at" not in when or not isinstance(want, list) or not want
                                    or not all(d in range(7) for d in want)):
                return "days: list of 0 (Monday) to 6, together with at"
            elif key in ("battery_below", "battery_above") and not 0 < float(want) < 100:
                return f"{key}: 1 to 99"
            elif key == "charger" and want not in ("on", "off"):
                return "charger: on or off"
            elif key in ("arrive", "leave"):
                if not (-90 <= float(want["lat"]) <= 90 and -180 <= float(want["lon"]) <= 180):
                    return f"{key}: {{lat, lon, radius, name}}"
            elif key == "new_file" and not (isinstance(want, dict) and want.get("folder")):
                return "new_file: {folder, kind}"
            elif key == "notification" and not (isinstance(want, dict) and (want.get("app") or want.get("words"))):
                return "notification: {app and/or words}"
            elif key in ("site_down", "site_up") and not re.match(r"^https?://[^\s/]+", str(want)):
                return f"{key}: full address starting with https://"
            elif key == "program_stops" and len(str(want).strip()) < 2:
                return "program_stops: program name"
            elif key == "log_match":
                if not isinstance(want, dict) or not want.get("path") or not want.get("pattern"):
                    return "log_match: {path, pattern}"
                try:
                    re.compile(str(want["pattern"]))
                except re.error as error:
                    return f"log_match pattern: {error}"
    except (KeyError, TypeError, ValueError):
        return f"{key}: wrong value"
    return ""


def _fresh_start(rule: dict) -> None:
    quiet = set(rule.get("when", {})) & (STARTS_QUIET | EVENTS)
    keep = ("_last_fire", "_last_match", "_last_at")
    for key in [k for k in rule if k.startswith("_") and k not in keep]:
        if quiet or key != "_active":
            rule.pop(key)
    rule["_turn"] = uuid.uuid4().hex[:6]
    rule["problem"] = ""
    at = rule.get("when", {}).get("at")
    if at:
        now = time.localtime()
        if (now.tm_hour, now.tm_min) >= _clock(at):
            rule["_last_at"] = time.strftime("%Y-%m-%d")


def _forget_senses(when: dict) -> None:
    for key, prefix in (("notification", "notifications"), ("arrive", "place"), ("leave", "place"),
                        ("wifi_join", "wifi"), ("wifi_leave", "wifi"), ("site_down", "site:"), ("site_up", "site:"),
                        ("charger", "battery"), ("battery_below", "battery"), ("battery_above", "battery")):
        if key in when:
            senses.forget(prefix)


def add(when: dict, action: dict, name: str = "", confirmed: bool = False) -> dict:
    if not isinstance(when, dict) or not when:
        return _refuse("when: {condition: value, ...}")
    if not isinstance(action, dict) or not any(
            action.get(k) for k in ("cmd", "notify", "restart_service") + act.NEW_ACTIONS):
        return _refuse("action: {cmd}, {notify}, {tell}, {say}, {sort}, {build_start}, {build_stop} "
                       "and/or {restart_service}")
    bad = sorted(set(when) - KNOWN)
    if bad:
        return _refuse(f"unknown condition(s): {bad}", known=sorted(KNOWN))
    wrong = _wrong(when)
    if wrong:
        return _refuse(wrong)
    if action.get("sort") and str(action["sort"]) != str((when.get("new_file") or {}).get("folder", "")):
        return _refuse("sort: only the folder of new_file")
    if "new_file" in when:
        refused = act.folder_refused(str(when["new_file"]["folder"]), bool(action.get("sort")))
        if refused:
            return {"ok": False, "errors": [{"code": "E_POLICY", "msg": refused}]}
    if action.get("cmd"):
        from .. import kernel
        decision = kernel.gate(action["cmd"], confirmed=confirmed, tool="watch_add", spend_approval=False)
        if decision["status"] in ("blocked", "denied"):
            return {"ok": False, "errors": [{"code": decision["code"], "msg": decision["message"]}]}
        if decision["status"] == "confirm":
            return {"ok": False, "needs_confirmation": True,
                    "errors": [{"code": "E_CONFIRM", "msg": "the action is risky; resend with confirmed: true"}]}
    rule = {"id": "w-" + uuid.uuid4().hex[:6], "name": name[:60], "when": when, "action": action,
            "enabled": True, "confirmed": bool(confirmed), "created": base.now_iso(), "fires": 0}
    _fresh_start(rule)
    _forget_senses(when)
    with _guard():
        state = _rules()
        state["rules"].append(rule)
        _save(state)
    ensure_running()
    return {"ok": True, "id": rule["id"], "summary": f"watching: {describe(rule)}"}


def describe(rule: dict) -> str:
    w = ", ".join(f"{k}={v}" for k, v in rule.get("when", {}).items())
    a = rule.get("action", {})
    return f"when {w} → " + (a.get("cmd") or ", ".join(f"{k} '{v}'" for k, v in a.items() if k != "about"))


def list_rules() -> dict:
    rules = _rules()["rules"]
    return {"ok": True, "count": len(rules),
            "rules": [{"id": r["id"], "name": r.get("name", ""), "rule": describe(r),
                       "enabled": r.get("enabled", True), "fires": r.get("fires", 0), "last": r.get("last", ""),
                       "when": r.get("when", {}), "action": r.get("action", {}), "problem": r.get("problem", ""),
                       "last_at": r.get("last_at", 0), "last_ok": r.get("last_ok", True),
                       "last_why": r.get("last_why", ""), "last_tried": r.get("last_tried", False)}
                      for r in rules],
            "running": bool(_thread and _thread.is_alive()),
            "summary": f"{len(rules)} watch rule(s)"}


def remove(rule_id: str) -> dict:
    with _guard():
        state = _rules()
        before = len(state["rules"])
        state["rules"] = [r for r in state["rules"] if r["id"] != rule_id]
        _save(state)
        seen = base.load_state("watch_files", {})
        if seen.pop(rule_id, None) is not None:
            base.save_state("watch_files", seen)
    return {"ok": True, "removed": before - len(state["rules"]),
            "summary": f"removed {before - len(state['rules'])} rule(s)"}


def set_enabled(rule_id: str, enabled: bool) -> dict:
    with _guard():
        state = _rules()
        for r in state["rules"]:
            if r["id"] == rule_id:
                if enabled:
                    _fresh_start(r)
                    _forget_senses(r.get("when", {}))
                r["enabled"] = bool(enabled)
        _save(state)
    return {"ok": True, "summary": f"{rule_id} {'enabled' if enabled else 'paused'}"}
