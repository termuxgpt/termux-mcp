import json
import os
import re
import shutil
import subprocess

APP = "com.codeninja.termuxgpt"
KEY = re.compile(r"--es key ([0-9a-f]{16,64})\b")


def _home(name: str) -> str:
    return os.path.join(os.path.expanduser("~"), ".termuxgpt", name)


def _fail(code: str, message: str) -> dict:
    return {"ok": False, "errors": [{"code": code, "msg": message}], "summary": message}


def _tiles() -> list:
    try:
        with open(_home("tiles.json"), encoding="utf-8") as f:
            found = json.load(f)["tiles"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [t for t in found if isinstance(t, dict) and t.get("id") and t.get("title")]


def _key() -> str:
    try:
        with open(_home("alert"), encoding="utf-8") as f:
            found = KEY.search(f.read())
    except OSError:
        return ""
    return found.group(1) if found else ""


def _send(words: list) -> bool:
    tool = shutil.which("am")
    if not tool:
        return False
    try:
        return subprocess.run([tool, *words], timeout=15, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _find(tiles: list, name: str) -> list:
    wanted = name.strip().lower()
    exact = [t for t in tiles if t["id"] == name.strip() or t["title"].lower() == wanted]
    return exact or [t for t in tiles if wanted and wanted in t["title"].lower()]


def app_tiles(action: str = "list", name: str = "", who: str = "") -> dict:
    tiles = _tiles()
    if not tiles:
        return _fail("E_OFF", "tiles are off for other AI apps. In TermuxGPT Pro: Settings, Outside the app, "
                              "Other AI apps can start tiles")
    if action == "list":
        return {"ok": True, "tiles": tiles, "summary": f"{len(tiles)} tile(s)"}
    if action != "start":
        return _fail("E_ARGS", "action: list|start")
    found = _find(tiles, name)
    if len(found) != 1:
        near = ", ".join(t["title"] for t in (found or tiles)[:8])
        return _fail("E_NAME", f"{'more than one tile fits' if found else 'no tile has that name'}: {near}")
    key = _key()
    if not key:
        return _fail("E_OFF", "open TermuxGPT once, then try again")
    asker = re.sub(r"[^\w .-]", "", who).strip()[:40]
    if not _send(["broadcast", "--include-stopped-packages", "-n", f"{APP}/.AlertReceiver", "--es", "key", key,
                  "--es", "tile", str(found[0]["id"]), "--es", "name", asker or "An AI app"]):
        return _fail("E_IO", "the phone did not take the request")
    return {"ok": True, "started": False, "tile": found[0]["title"],
            "summary": f"asked on the phone. {found[0]['title']} starts when the person taps the notification and agrees"}
