import base64
import os
import re
import shlex
import tempfile


LOCATION_PROVIDERS = ("gps", "network")


def location_command(provider: str = "gps") -> str:
    first = provider if provider in LOCATION_PROVIDERS else "gps"
    second = "network" if first == "gps" else "gps"
    tries = [(first, "once", 12), (second, "once", 12), (first, "last", 4), (second, "last", 4)]
    asks = " || ".join(f"ask {p} {r} {t}" for p, r, t in tries)
    return ("if ! command -v termux-location >/dev/null; then "
            "echo '{\"error\": \"termux-api is not installed. Run: pkg install termux-api, and install the Termux:API app\"}'; else "
            "ask() { o=$(timeout $3 termux-location -p $1 -r $2 2>&1); "
            "case \"$o\" in *latitude*|*ermission*) printf '%s\\n' \"$o\";; *) return 1;; esac; }; "
            f"{asks} || printf '%s\\n' \"${{o:-{{\\\"error\\\": \\\"no location yet: turn location on\\\"}}}}\"; fi")


def shell_quote(s: str) -> str:
    if not s:
        return "''"
    try:
        return shlex.quote(s)
    except Exception:
        quoted = s.replace("'", "'\\''")
        return f"'{quoted}'"


def require_number(value, *, minimum=None, maximum=None) -> str:
    if isinstance(value, bool):
        raise ValueError(f"Expected a number, got {value!r}")

    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected a number, got {value!r}") from exc

    if num != num or num in (float("inf"), float("-inf")):
        raise ValueError(f"Expected a finite number, got {value!r}")

    if minimum is not None and num < minimum:
        raise ValueError(f"Value {num} is below the minimum of {minimum}")
    if maximum is not None and num > maximum:
        raise ValueError(f"Value {num} is above the maximum of {maximum}")

    if num == int(num):
        return str(int(num))
    return repr(num)


def require_int(value, *, minimum=None, maximum=None) -> str:
    out = require_number(value, minimum=minimum, maximum=maximum)
    if "." in out or "e" in out.lower():
        raise ValueError(f"Expected a whole number, got {value!r}")
    return out


shell_quote_num = require_number


def json_response(handler, status: int, data: dict) -> None:
    import json
    body = json.dumps(data).encode("utf-8")
    try:
        handler._last_status = status
        handler._last_payload = data
    except AttributeError:
        pass
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def is_safe_path(path: str) -> bool:
    if not path or not isinstance(path, str):
        return False
    try:
        expanded = os.path.expanduser(path)
        real = os.path.realpath(expanded)
        real_unix = real.replace('\\', '/')
    except (ValueError, OSError):
        return False
    import posixpath
    norm = posixpath.normpath(expanded.replace('\\', '/'))
    blocked = ('/dev/', '/proc/', '/sys/')
    for prefix in blocked:
        if real_unix.startswith(prefix) or norm.startswith(prefix):
            return False
    return True


def tmp_dir() -> str:
    candidates = [
        os.environ.get("TMPDIR", ""),
        os.path.join(
            os.environ.get("PREFIX", "/data/data/com.termux/files/usr"), "tmp"
        ),
    ]
    for candidate in candidates:
        if candidate and os.path.isdir(candidate) and os.access(candidate, os.W_OK):
            return candidate
    return tempfile.gettempdir()


def split_cd_chain(rest: str) -> tuple:
    quote = ""
    for at, char in enumerate(rest):
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == ";" or rest.startswith("&&", at):
            width = 1 if char == ";" else 2
            return _plain_path(rest[:at]), rest[at + width:].strip()
    return _plain_path(rest), None


def _plain_path(text: str) -> str:
    text = text.strip()
    if "\"" not in text and "'" not in text:
        return text
    try:
        words = shlex.split(text)
    except ValueError:
        return text
    return words[0] if len(words) == 1 else text


def expand_home(path: str, home: str) -> str:
    if path == "~":
        return home
    if path.startswith("~/"):
        return os.path.join(home, path[2:])
    for name in ("HOME", "PREFIX", "TMPDIR"):
        for form in (f"${name}", f"${{{name}}}"):
            if path == form or path.startswith(form + "/"):
                base = home if name == "HOME" else os.environ.get(name, "")
                return base + path[len(form):] if base else path
    return path


def kill_process_group(process) -> None:
    if process is None:
        return
    try:
        if process.poll() is not None:
            return
    except Exception:
        return

    import signal

    try:
        if hasattr(os, "killpg") and hasattr(os, "getpgid"):
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            return
    except Exception:
        pass

    try:
        process.kill()
    except Exception:
        pass


_SENSITIVE_HOME_PREFIXES = (
    ".ssh/",
    ".termux/",
    ".bashrc",
    ".bash_profile",
    ".profile",
    ".zshrc",
    ".config/fish/",
)


_SENSITIVE_PREFIX_PARTS = ("bin", "etc", "libexec")


def is_sensitive_path(path: str) -> bool:
    if not path or not isinstance(path, str):
        return False

    try:
        real = os.path.realpath(os.path.expanduser(path)).replace("\\", "/")
    except (ValueError, OSError):
        return True

    home = os.path.expanduser("~").replace("\\", "/").rstrip("/")
    if real == home or real.startswith(home + "/"):
        rel = real[len(home):].lstrip("/")
        if rel.startswith(_SENSITIVE_HOME_PREFIXES):
            return True

    prefix = os.environ.get(
        "PREFIX", "/data/data/com.termux/files/usr"
    ).replace("\\", "/").rstrip("/")
    for sub in _SENSITIVE_PREFIX_PARTS:
        if real == f"{prefix}/{sub}" or real.startswith(f"{prefix}/{sub}/"):
            return True

    return False


def is_install_command(cmd: str) -> bool:
    return bool(re.search(
        r'\b(pkg|apt|apt-get)\s+(install|upgrade|dist-upgrade)\b', cmd
    ))


def encode_base64(content: str) -> str:
    return base64.b64encode(content.encode("utf-8")).decode("ascii")


def user_path(path) -> str:
    p = str(path or "").strip()
    home = os.environ.get("HOME", "/data/data/com.termux/files/home")
    for prefix in ("~", "$HOME", "${HOME}"):
        if p == prefix or p.startswith(prefix + "/"):
            return home.rstrip("/") + p[len(prefix):]
    return p
