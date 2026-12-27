import contextlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time

from .. import config
from . import base, intent_tools

try:
    import fcntl
except ImportError:
    fcntl = None

PROC = "/proc"
BOOT_APP = "com.termux.boot"
BOOT_TEXT = """#!/data/data/com.termux/files/usr/bin/sh
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH="$PREFIX/bin:$PATH"
cd "$HOME"
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock
if python3 -c 'from termux_mcp.smart.always_on import answering; raise SystemExit(0 if answering() else 1)' >/dev/null 2>&1; then
  exec python3 -c 'from termux_mcp.smart.always_on import check; check()' >/dev/null 2>&1
fi
exec termux-mcp >/dev/null 2>&1
"""
MOST = 4
FULL = 6
WAITS = (60, 120, 300)
RESTARTS = 20
STEADY = 600
EVERY = 30
ANSWER = 120
BEGIN = 'echo "TAP begin"'
GIVEN = re.compile(r'export PORT=(\d+); echo "TAP own_port=\1"; ')
SECRET = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|KEY", re.IGNORECASE)

_locks = {}
_locks_guard = threading.Lock()
_steady = {}
_thread = None


def _place(*parts) -> str:
    return os.path.join(base.home(), ".termuxgpt", *parts)


def _list_file() -> str:
    return _place("always_on.json")


def _boot_file() -> str:
    return os.path.join(base.home(), ".termux", "boot", "termuxgpt")


def _safe(name: str) -> str:
    return re.sub(r"[^\w.-]", "_", str(name))


@contextlib.contextmanager
def guard(key: str, seconds: float = 30):
    end = time.monotonic() + seconds
    with _locks_guard:
        lock = _locks.setdefault(key, threading.Lock())
    if not lock.acquire(timeout=max(seconds, 0.01)):
        yield False
        return
    handle = None
    try:
        held = True
        if fcntl is not None:
            try:
                base.ensure_dir(_place("locks"))
                handle = open(_place("locks", _safe(key)), "a")
            except OSError:
                handle = None
            while handle is not None:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        held = False
                        break
                    time.sleep(0.1)
                except OSError:
                    break
        yield held
    finally:
        if handle is not None:
            handle.close()
        lock.release()


def _whole(entry) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("cmd"), str) and bool(entry["cmd"].strip())
            and isinstance(entry.get("folder"), str) and bool(entry["folder"]))


def _number(value) -> float:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _tidy(entry: dict) -> dict:
    return {**entry, "port": int(_number(entry.get("port"))), "tries": int(_number(entry.get("tries"))),
            "next": _number(entry.get("next")), "started": _number(entry.get("started")),
            "gave_up": entry.get("gave_up") is True, "fresh": entry.get("fresh") is True, "note": str(entry.get("note") or "")}


def _read() -> dict:
    try:
        with open(_list_file(), encoding="utf-8") as handle:
            kept = json.load(handle)
    except (OSError, ValueError, RecursionError):
        kept = {}
    kept = kept if isinstance(kept, dict) else {}
    programs = kept.get("programs")
    off = kept.get("off")
    return {
        "programs": {str(n): _tidy(e) for n, e in programs.items() if _whole(e)} if isinstance(programs, dict) else {},
        "off": [n for n in off if isinstance(n, str)] if isinstance(off, list) else [],
        "boot": _number(kept.get("boot")),
    }


def _write(kept: dict) -> bool:
    path = _list_file()
    fresh = path + ".new"
    try:
        base.ensure_dir(os.path.dirname(path))
        with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
            json.dump(kept, handle, ensure_ascii=False, indent=1)
        os.replace(fresh, path)
        return True
    except OSError:
        return False


@contextlib.contextmanager
def _changing():
    with guard("list", 10) as held:
        if not held:
            raise OSError("the list is busy")
        kept = _read()
        before = json.dumps(kept, sort_keys=True)
        yield kept
        if json.dumps(kept, sort_keys=True) != before and not _write(kept):
            raise OSError("the list could not be saved")


def _service(name: str) -> dict:
    try:
        with open(intent_tools._svc_file(name), encoding="utf-8") as handle:
            spec = json.load(handle)
        return spec if isinstance(spec, dict) else {}
    except (OSError, ValueError):
        return {}


def _log(name: str) -> str:
    try:
        with open(intent_tools._svc_file(name)[:-5] + ".log", "rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - 65536))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _proc_read(pid, what: str) -> bytes:
    try:
        with open(os.path.join(PROC, str(pid), what), "rb") as handle:
            return handle.read()
    except OSError:
        return b""


def _inside(pid, folder: str) -> bool:
    try:
        return os.path.realpath(os.readlink(os.path.join(PROC, str(pid), "cwd"))) == os.path.realpath(folder)
    except (OSError, ValueError):
        return False


def _same(pid, spec: dict) -> bool:
    if not os.path.isdir(os.path.join(PROC, str(pid))):
        return not os.path.isdir(os.path.join(PROC, "self"))
    words = _proc_read(pid, "cmdline").replace(b"\0", b" ").decode("utf-8", "replace").strip()
    return _inside(pid, str(spec.get("cwd") or "")) or not words or str(spec.get("cmd") or "\0").strip() in words


def running(name: str) -> bool:
    spec = _service(name)
    pid = spec.get("pid")
    return bool(pid) and intent_tools._alive(pid) and _same(pid, spec)


def _session(pid) -> int:
    stat = _proc_read(pid, "stat").decode("utf-8", "replace").rpartition(")")[2].split()
    try:
        return int(stat[3])
    except (IndexError, ValueError):
        return 0


def _leftovers(spec: dict) -> list:
    old = spec.get("pid")
    if not isinstance(old, int) or old <= 1 or intent_tools._alive(old):
        return []
    try:
        numbers = [int(n) for n in os.listdir(PROC) if n.isdigit()]
    except OSError:
        return []
    return [n for n in numbers if n != os.getpid() and _session(n) == old
            and (_inside(n, str(spec.get("cwd") or "")) or b"TAP_NAME=" in _proc_read(n, "environ"))]


def _end(pids: list) -> None:
    for sign in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        for pid in pids:
            try:
                os.kill(pid, sign)
            except OSError:
                pass
        for _ in range(10):
            pids = [p for p in pids if intent_tools._alive(p)]
            if not pids:
                return
            time.sleep(0.2)


def _clear(name: str) -> None:
    spec = _service(name)
    pid = spec.get("pid")
    if not pid or running(name):
        return
    _end(_leftovers(spec))
    spec["pid"] = None
    with open(intent_tools._svc_file(name), "w", encoding="utf-8") as handle:
        json.dump(spec, handle)


def _free(port: int) -> bool:
    if intent_tools.port_listening(port):
        return False
    with socket.socket() as probe:
        if os.name == "posix":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _with_port(cmd: str, port: int) -> tuple:
    if port <= 0 or not GIVEN.search(cmd) or _free(port):
        return cmd, port
    for other in range(port + 1, min(port + 200, 65536)):
        if other not in (8080, config.PORT) and _free(other):
            return GIVEN.sub(lambda _: f'export PORT={other}; echo "TAP own_port={other}"; ', cmd, count=1), other
    return cmd, port


def _reason(name: str) -> str:
    said = re.findall(r"TAP problem=(.*)", _log(name))
    return said[-1].strip()[:200] if said else ""


def _restarts(name: str) -> int:
    said = re.findall(r"^TAP restarts=(\d+)", _log(name), re.MULTILINE)
    return int(said[-1]) if said else 0


def _secret_inside(name: str, cmd: str) -> bool:
    folder = _place("built", name)
    try:
        keys = [k for k in os.listdir(folder) if SECRET.search(k)]
    except OSError:
        return False
    for key in keys:
        try:
            with open(os.path.join(folder, key), encoding="utf-8", errors="replace") as handle:
                value = handle.read().strip()
        except OSError:
            continue
        if len(value) >= 6 and value in cmd:
            return True
    return False


def _booted() -> float:
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    return time.time() - (time.clock_gettime(clock) if clock is not None else time.monotonic())


def _tell(title: str, text: str) -> None:
    alert = _place("alert")
    if not os.path.isfile(alert):
        return
    try:
        subprocess.run([alert, text], env={**os.environ, "TAP_NAME": title}, timeout=10, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


def boot_state() -> str:
    path = _boot_file()
    if not os.path.lexists(path):
        return "none"
    try:
        if os.path.islink(path):
            return "other"
        with open(path, encoding="utf-8", errors="replace", newline="") as handle:
            return "ours" if handle.read() == BOOT_TEXT else "other"
    except OSError:
        return "other"


def _sync_boot() -> str:
    state = boot_state()
    wanted = bool(_read()["programs"])
    path = _boot_file()
    try:
        if wanted and state == "none":
            base.ensure_dir(os.path.dirname(path))
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700), "w", encoding="utf-8", newline="\n") as handle:
                handle.write(BOOT_TEXT)
        elif not wanted and state == "ours":
            os.remove(path)
    except OSError:
        pass
    return boot_state()


def _fail(code: str, message: str, **extra) -> dict:
    return {"ok": False, "errors": [{"code": code, "msg": message}], **extra}


def _entry(name: str, spec: dict, title: str, old: dict) -> dict:
    return {"title": (title or old.get("title") or name)[:80], "folder": spec.get("cwd") or base.home(),
            "cmd": spec["cmd"], "port": int(spec.get("port") or 0), "keys": _place("built", name),
            "started": time.time(), "tries": 0, "next": 0, "gave_up": False, "fresh": False, "note": ""}


def keep(name: str, title: str = "", auto: bool = False) -> dict:
    with guard("name-" + name) as held:
        if not held:
            return _fail("E_BUSY", "it is still starting, try again")
        if auto and name in _read()["off"]:
            return {"ok": True, "kept": False, "summary": f"{name} is not kept on"}
        listed = _read()["programs"]
        if auto and name not in listed and len(listed) >= FULL:
            return {"ok": True, "kept": False, "summary": f"{FULL} programs are kept on already, so {name} is not"}
        spec = _service(name)
        if not spec.get("cmd") or not running(name):
            return _fail("E_NO_SERVICE", f"{name} is not running; start it first")
        if _secret_inside(name, spec["cmd"]):
            return _fail("E_SECRET", "its start command has a private key written in it, so it cannot be kept on")
        with _changing() as kept:
            kept["programs"][name] = _entry(name, spec, title, kept["programs"].get(name, {}))
            kept["off"] = [n for n in kept["off"] if n != name]
    return {"ok": True, "kept": True, "boot": _sync_boot(), "summary": f"{name} is kept on"}


def forget(name: str, off: bool = False) -> dict:
    with _changing() as kept:
        kept["programs"].pop(name, None)
        kept["off"] = [n for n in kept["off"] if n != name] + ([name] if off else [])
    _steady.pop(name, None)
    return {"ok": True, "kept": False, "boot": _sync_boot(), "summary": f"{name} is not kept on"}


def started(name: str, cmd: str = "", port: int = 0, cwd: str = "", restart: bool = False, wait: int = 15) -> dict:
    with guard("name-" + name) as held:
        if not held:
            return _fail("E_BUSY", f"{name} is still starting, try again", up=False)
        if str(_service(name).get("cmd") or "").startswith(BEGIN):
            _clear(name)
        answer = intent_tools.service_ensure(name, cmd=cmd, port=port, cwd=cwd, restart=restart, wait=wait)
        old = _read()["programs"].get(name)
        if answer.get("up") and old:
            spec = _service(name)
            with contextlib.suppress(OSError), _changing() as kept:
                if name in kept["programs"]:
                    if _secret_inside(name, spec["cmd"]):
                        del kept["programs"][name]
                    else:
                        kept["programs"][name] = _entry(name, spec, "", old)
        return answer


def stopped(name: str, keep: bool = False) -> dict:
    if not keep and name in _read()["programs"]:
        try:
            forget(name)
        except OSError as error:
            return _fail("E_IO", str(error))
    with guard("name-" + name, 25) as held:
        if not held:
            return _fail("E_BUSY", f"{name} is still starting, try again")
        if str(_service(name).get("cmd") or "").startswith(BEGIN):
            _clear(name)
        return intent_tools.service_stop(name)


def _update(name: str, **values) -> bool:
    with _changing() as kept:
        if name not in kept["programs"]:
            return False
        kept["programs"][name].update(values)
        return True


def _settle(name: str, entry: dict, now: float) -> None:
    if not entry["tries"]:
        return
    count = _restarts(name)
    last = _steady.get(name)
    if last is None or last[0] != count:
        _steady[name] = (count, now)
    elif now - last[1] >= STEADY:
        _update(name, tries=0, next=0, note="")


def _give_up(name: str, entry: dict, why: str) -> None:
    if _update(name, gave_up=True, note=why):
        _tell(entry.get("title") or name, why)


def _revive(name: str, now: float) -> str:
    with guard("name-" + name, 0) as held:
        if not held:
            return "busy"
        entry = _read()["programs"].get(name)
        if entry is None:
            return "gone"
        if running(name):
            _settle(name, entry, now)
            return "on"
        _steady.pop(name, None)
        if entry["gave_up"]:
            return "gave_up"
        if not os.path.isdir(entry["folder"]):
            _give_up(name, entry, "Its folder is gone, so it could not start.")
            return "gave_up"
        if entry["tries"] >= MOST or not entry["fresh"] and _restarts(name) >= RESTARTS:
            why = _reason(name)
            _give_up(name, entry, f"It kept stopping, so I left it off. It said: {why}" if why
                     else "It kept stopping, so I left it off.")
            return "gave_up"
        if entry["tries"] and now < entry["next"] <= now + max(WAITS):
            return "waiting"
        _clear(name)
        cmd, port = _with_port(entry["cmd"], entry["port"])
        tries = entry["tries"] + 1
        if not _update(name, cmd=cmd, port=port, tries=tries, started=now, fresh=False, next=now + WAITS[min(tries, len(WAITS)) - 1]):
            return "gone"
        with open(intent_tools._svc_file(name)[:-5] + ".log", "wb"):
            pass
        answer = intent_tools.service_ensure(name, cmd=cmd, port=port, cwd=entry["folder"], wait=12)
        if any(e.get("code") == "E_BLOCKED" for e in answer.get("errors") or [] if isinstance(e, dict)):
            _give_up(name, entry, "It was not allowed to start.")
            return "gave_up"
        if name not in _read()["programs"]:
            intent_tools.service_stop(name)
            return "gone"
        return "on" if running(name) else "waiting"


def check() -> dict:
    kept = _read()
    if not kept["programs"]:
        return {}
    booted = _booted()
    if abs(booted - kept["boot"]) > 120:
        with _changing() as fresh:
            known, fresh["boot"] = fresh["boot"], booted
            for entry in fresh["programs"].values() if known else ():
                entry.update(tries=0, next=0, gave_up=False, fresh=True, note="")
    states = {}
    for name in kept["programs"]:
        try:
            states[name] = _revive(name, time.time())
        except Exception:
            states[name] = "failed"
    return states


def again(name: str) -> dict:
    if not _update(name, tries=0, next=0, gave_up=False, fresh=True, note=""):
        return _fail("E_NO_SERVICE", f"{name} is not on the list")
    state = _revive(name, time.time())
    return {"ok": state == "on", "state": state, "summary": f"{name} is {state}"}


def answering(port: int = 0) -> bool:
    return intent_tools.port_listening(port or config.PORT)


def _watch(port: int) -> None:
    for _ in range(ANSWER):
        if answering(port):
            break
        time.sleep(1)
    else:
        return
    while True:
        try:
            check()
        except Exception:
            pass
        time.sleep(EVERY)


def begin(port: int = 0) -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _thread = threading.Thread(target=_watch, args=(port or config.PORT,), daemon=True, name="termux-mcp-always-on")
    _thread.start()


def listing() -> dict:
    kept = _read()
    programs = []
    for name, entry in kept["programs"].items():
        on = running(name)
        state = "on" if on else ("gave_up" if entry["gave_up"] else "waiting")
        programs.append({"name": name, "title": entry.get("title") or name, "folder": entry["folder"], "state": state,
                         "port": entry["port"], "note": "" if on else entry["note"]})
    return {"ok": True, "programs": programs, "off": kept["off"], "boot": boot_state(),
            "summary": f"{len(programs)} program(s) kept on"}


def _ask(*words) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("LD_PRELOAD", "LD_LIBRARY_PATH")}
    tool = shutil.which(words[0]) or "/system/bin/" + words[0]
    try:
        said = subprocess.run([tool, *words[1:]], env=env, timeout=6, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return said.stdout.decode("utf-8", "replace").strip()


def _has_app(package: str):
    if "package:" in _ask("pm", "path", package):
        return True
    return False if "package:" in _ask("pm", "path", "com.termux") else None


def phone() -> dict:
    version = _ask("getprop", "ro.build.version.sdk")
    sdk = int(version) if version.isdigit() else 0
    limit = "none" if 0 < sdk < 31 else "unknown"
    if sdk >= 31:
        said = _ask("settings", "get", "--user", "0", "global", "settings_enable_monitor_phantom_procs")
        limit = {"false": "off", "true": "on", "null": "on"}.get(said, "unknown")
    return {"ok": True, "boot_app": _has_app(BOOT_APP), "boot": boot_state(), "sdk": sdk, "limit": limit,
            "brand": _ask("getprop", "ro.product.manufacturer").lower()[:40],
            "from": os.environ.get("TERMUX_APP__APK_RELEASE") or os.environ.get("TERMUX_APK_RELEASE") or "",
            "summary": "phone checked"}


def always_on(action: str = "list", name: str = "", title: str = "", auto: bool = False) -> dict:
    if action == "list":
        return listing()
    if action == "phone":
        return phone()
    actions = {"keep": lambda: keep(name, title, auto), "off": lambda: forget(name, True), "forget": lambda: forget(name),
               "stop": lambda: stopped(name), "again": lambda: again(name)}
    if action not in actions:
        return _fail("E_ARGS", "action: list|phone|keep|off|forget|stop|again")
    if not name:
        return _fail("E_ARGS", "name required")
    try:
        return actions[action]()
    except OSError as error:
        return _fail("E_IO", str(error))
