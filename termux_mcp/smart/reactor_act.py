import os
import re
import shlex
import time

from . import base, reactor_senses as senses

KINDS = {
    "photos": ("Photos", ("jpg", "jpeg", "png", "gif", "webp", "bmp", "heic", "heif", "svg", "avif", "dng")),
    "documents": ("Documents", ("pdf", "doc", "docx", "txt", "md", "odt", "rtf", "xls", "xlsx", "csv", "ods", "ppt",
                                "pptx", "epub", "json", "xml", "html", "log")),
    "videos": ("Videos", ("mp4", "mkv", "webm", "mov", "avi", "3gp", "m4v", "ts")),
    "music": ("Music", ("mp3", "wav", "ogg", "m4a", "flac", "opus", "aac", "amr")),
    "archives": ("Archives", ("zip", "rar", "7z", "tar", "gz", "tgz", "xz", "bz2", "zst")),
    "apps": ("Apps", ("apk", "apks", "xapk", "apkm")),
}
HOLE = re.compile(r"\{(\w+)\}")
CMD_TIMEOUT = 600
NEW_ACTIONS = ("tell", "say", "sort", "build_start", "build_stop")


def kind_of(name: str) -> str:
    ending = name.rsplit(".", 1)[-1].lower() if "." in name[1:] else ""
    return next((kind for kind, (_, endings) in KINDS.items() if ending in endings), "other")


def _live(key: str, event: dict) -> str:
    if event.get(key) not in (None, ""):
        return str(event[key])
    try:
        if key == "battery":
            return f"{senses.battery()['level']}%"
        if key == "wifi":
            return senses.wifi_name() or "no Wi-Fi"
    except senses.Unknown:
        return "not known"
    if key == "time":
        return time.strftime("%H:%M")
    return ""


def fill(text: str, event: dict) -> str:
    said = HOLE.sub(lambda m: _live(m[1], event), str(text))
    return re.sub(r"[ \t]{2,}", " ", said).strip()[:400]


def exports(event: dict) -> str:
    rows = [f"export TAP_{key.upper()}={shlex.quote(str(value))}" for key, value in sorted(event.items())
            if key.isidentifier() and isinstance(value, (str, int, float))]
    return "; ".join(rows) + "; " if rows else ""


def run_command(cmd: str, confirmed: bool, event: dict) -> tuple:
    if not event:
        res = base.sh(cmd, timeout=CMD_TIMEOUT, confirmed=confirmed)
    else:
        from .. import kernel
        decision = kernel.gate(cmd, confirmed=confirmed, tool="run_digest")
        if decision["status"] != "ok":
            blocked = "blocked" if decision["status"] == "blocked" else decision["status"]
            res = base.ShellResult(cmd, 126, "", decision["message"], 0.0, blocked=blocked)
        else:
            res = base.sh(exports(event) + cmd, timeout=CMD_TIMEOUT, check_risk=False)
    if res.blocked:
        return res.exit, "confirm" if res.blocked == "confirm" else "blocked"
    if res.timed_out:
        return res.exit, "time"
    return res.exit, "" if res.exit == 0 else "failed"


def tell(text: str, name: str) -> str:
    script = os.path.join(base.home(), ".termuxgpt", "alert")
    if os.path.isfile(script):
        res = base.sh(f"TAP_NAME={shlex.quote(name or 'TermuxGPT')} sh {shlex.quote(script)} {shlex.quote(text)}",
                      timeout=20, check_risk=False)
        if res.exit == 0:
            return ""
    if base.which("termux-notification"):
        res = base.sh(f"termux-notification --title {shlex.quote(name or 'TermuxGPT')} --content {shlex.quote(text)}",
                      timeout=15, check_risk=False)
        if res.exit == 0:
            return ""
    return "no_alert"


def say(text: str, name: str) -> str:
    if base.which("termux-tts-speak"):
        res = base.sh("termux-tts-speak", timeout=60, check_risk=False, stdin=text)
        if res.exit == 0:
            return ""
    return tell(text, name) or "not_aloud"


def folder_refused(folder: str, moves: bool) -> str:
    from .. import kernel
    place = shlex.quote(os.path.expanduser(folder))
    decision = kernel.gate(f"mv {place}/a {place}/b" if moves else f"ls {place}", confirmed=True, tool="watch_add",
                           spend_approval=False)
    return "" if decision["allow"] else decision["message"]


def sort_files(folder: str, names: list) -> int:
    root = os.path.expanduser(folder)
    moved = 0
    for name in names:
        source = os.path.join(root, os.path.basename(name))
        title = KINDS.get(kind_of(name), ("Other", ()))[0]
        target = os.path.join(root, title, os.path.basename(name))
        if not os.path.isfile(source) or os.path.exists(target):
            continue
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.rename(source, target)
            moved += 1
        except OSError:
            continue
    return moved


def build(name: str, on: bool) -> str:
    from .intent_tools import service_ensure, service_stop, service_table
    if name not in {row[0] for row in service_table()}:
        return "never_started"
    done = service_ensure(name, restart=True) if on else service_stop(name)
    return "" if done.get("ok") else "failed"


def perform(rule: dict, event: dict) -> tuple:
    action = rule.get("action", {})
    name = rule.get("name", "")
    out = []
    whys = []
    event = dict(event)

    def note(label: str, why: str) -> None:
        whys.append(why)
        out.append(f"{label} {'ok' if why in ('', 'not_aloud') else 'failed'}")

    if action.get("sort"):
        names = [n for n in str(event.get("files", "")).split("\n") if n]
        refused = bool(names) and folder_refused(str(action["sort"]), True)
        moved = 0 if refused else sort_files(str(action["sort"]), names)
        event["count"] = moved
        note("sort", "blocked" if refused else "" if moved else "nothing" if not names else "failed")
    if action.get("build_start"):
        note("start", build(str(action["build_start"]), True))
    if action.get("build_stop"):
        note("stop", build(str(action["build_stop"]), False))
    if action.get("cmd"):
        code, why = run_command(action["cmd"], bool(rule.get("confirmed")), event)
        whys.append(why)
        out.append(f"cmd exit {code}")
    event["result"] = "It did not finish" if any(whys) else "Done"
    if action.get("tell"):
        note("tell", tell(fill(action["tell"], event), name))
    if action.get("say"):
        note("say", say(fill(action["say"], event), name))
    why = next((w for w in whys if w), "")
    return out, why
