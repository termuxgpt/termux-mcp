import re
import subprocess

NAME = re.compile(r"\w[\w-]{0,63}\Z")
BAD_NAME = ("Invalid session name. Use letters, digits, '-' and '_', "
            "starting with a letter or digit, up to 64 characters.")
HISTORY_LINES = "20000"
CALL_TIMEOUT = 15


def valid_name(name) -> bool:
    return isinstance(name, str) and bool(NAME.match(name))


def _run(args, capture: bool = False):
    try:
        done = subprocess.run(
            ["tmux", *args], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            timeout=CALL_TIMEOUT)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False, ""
    text = done.stdout.decode("utf-8", errors="replace") if capture else ""
    return done.returncode == 0, text


def _checked(name) -> str:
    if not valid_name(name):
        raise ValueError(BAD_NAME)
    return name


def alive(name: str) -> bool:
    return _run(["has-session", "-t", _checked(name)])[0]


def ensure(name: str) -> bool:
    if alive(name):
        return False
    _run(["new-session", "-d", "-s", name])
    _run(["set-option", "-t", name, "history-limit", HISTORY_LINES])
    return True


def send(name: str, cmd: str) -> bool:
    text = str(cmd)
    if text.endswith(";"):
        text = text[:-1] + "\\;"
    return _run(["send-keys", "-t", _checked(name), "--", text, "Enter"])[0]


def capture(name: str) -> str:
    return _run(["capture-pane", "-p", "-S", "-", "-t", _checked(name)], capture=True)[1]


def folder(name: str) -> str:
    return _run(["display-message", "-p", "-t", _checked(name), "#{pane_current_path}"],
                capture=True)[1].strip()


def kill(name: str) -> bool:
    return _run(["kill-session", "-t", _checked(name)])[0]


def listing() -> str:
    ok, text = _run(["list-sessions"], capture=True)
    return text.strip() if ok else "No sessions (tmux not installed?)"
