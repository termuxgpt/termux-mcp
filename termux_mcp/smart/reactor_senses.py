import errno
import json
import math
import os
import socket
import struct
import time

from . import base

EVERY = 60
SITE_EVERY = 300
PLACE_EVERY = 300
PLACE_MOST = 1800
NAME_EVERY = 600
FIX_MAX_AGE_MS = 600_000
SITE_RETRY = 60
OWN_APPS = ("com.codeninja.termuxgpt", "com.termux.api", "com.termux")
UNFINISHED = (".crdownload", ".part", ".partial", ".tmp", ".download", ".opdownload", ".!ut")
HOLD = {"api": 600, "noanswer": 600, "location": 3600, "location_off": 1800, "notifications": 21600,
        "wifi_name": 1800, "folder": 300, "internet": 60}
SYS_BATTERY = "/sys/class/power_supply/battery"

_readings = {}
_fails = {}


class Unknown(Exception):
    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


def forget(prefix: str = "") -> None:
    for store in (_readings, _fails):
        for key in [k for k in list(store) if k.startswith(prefix)]:
            store.pop(key, None)


def reading(key: str, every: float, look):
    hit = _readings.get(key)
    if hit and time.monotonic() < hit[0]:
        if isinstance(hit[1], Unknown):
            raise Unknown(hit[1].why)
        return hit[1]
    try:
        value = look()
        wait = every
    except Unknown as gap:
        value = gap
        wait = HOLD.get(gap.why, every)
    now = time.monotonic()
    _readings[key] = (now + wait - 5, value, now)
    if isinstance(value, Unknown):
        raise Unknown(value.why)
    return value


def recheck_in(key: str, seconds: float) -> None:
    hit = _readings.get(key)
    if hit and not isinstance(hit[1], Unknown):
        _readings[key] = (hit[2] + seconds - 5, hit[1], hit[2])


def _api(command: str, timeout: int = 20) -> str:
    if not base.which(command.split()[0]):
        raise Unknown("api")
    res = base.sh(command, timeout=timeout, check_risk=False)
    text = (res.out or "").strip()
    if not text:
        raise Unknown("noanswer")
    return text


def _json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _line(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read().strip()


def _battery_from_system():
    try:
        level = int(_line(os.path.join(SYS_BATTERY, "capacity")))
        status = _line(os.path.join(SYS_BATTERY, "status")).lower()
    except (OSError, ValueError):
        return None
    if not status or status == "unknown":
        return None
    return {"level": level, "charging": status in ("charging", "full"), "plugged": status != "discharging"}


def _battery_look():
    found = _battery_from_system()
    if found:
        return found
    data = _json(_api("termux-battery-status"))
    if not isinstance(data, dict) or "percentage" not in data:
        raise Unknown("noanswer")
    status = str(data.get("status", "")).upper()
    plug = str(data.get("plugged", "")).upper()
    charging = status in ("CHARGING", "FULL")
    return {"level": int(float(data["percentage"])), "charging": charging,
            "plugged": plug != "UNPLUGGED" if plug else charging}


def battery() -> dict:
    return reading("battery", EVERY, _battery_look)


def _wifi_address() -> str:
    try:
        import fcntl
    except ImportError:
        raise Unknown("api")
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(probe.fileno(), 0x8915, struct.pack("256s", b"wlan0"))
        return socket.inet_ntoa(packed[20:24])
    except OSError as error:
        if error.errno in (errno.EADDRNOTAVAIL, errno.ENODEV, errno.ENXIO):
            return ""
        raise Unknown("api")
    finally:
        probe.close()


def _wifi_info() -> dict:
    data = _json(_api("termux-wifi-connectioninfo"))
    if not isinstance(data, dict) or data.get("API_ERROR"):
        raise Unknown("noanswer")
    on = data.get("supplicant_state") == "COMPLETED"
    name = str(data.get("ssid") or "").strip('"')
    return {"on": on, "name": "" if name.lower() in ("", "<unknown ssid>") else name}


def _wifi_on_look() -> dict:
    try:
        address = _wifi_address()
        return {"on": bool(address), "address": address}
    except Unknown:
        info = _wifi_info()
        return {"on": info["on"], "address": info["name"]}


def wifi_on() -> bool:
    found = reading("wifi", EVERY, _wifi_on_look)
    if not found["on"]:
        forget("wifi_name")
    return found["on"]


def wifi_name() -> str:
    if not wifi_on():
        return ""
    address = reading("wifi", EVERY, _wifi_on_look)["address"]
    info = reading("wifi_name:" + address, NAME_EVERY, _wifi_info)
    if not info["on"]:
        return ""
    if not info["name"]:
        raise Unknown("wifi_name")
    return info["name"]


def _fix_from(text: str):
    data = _json(text)
    if not isinstance(data, dict) or "latitude" not in data:
        low = text.lower()
        if "permission" in low:
            raise Unknown("location")
        if "not enabled" in low or "disabled" in low:
            raise Unknown("location_off")
        return None
    return data


def _place_look() -> dict:
    fix = None
    try:
        fix = _fix_from(_api("termux-location -p network -r once", 25))
    except Unknown as gap:
        if gap.why not in ("noanswer", "location_off"):
            raise
    if fix is None:
        fix = _fix_from(_api("termux-location -p gps -r last", 15))
        if fix is not None and float(fix.get("elapsedMs") or 0) > FIX_MAX_AGE_MS:
            fix = None
    if fix is None:
        raise Unknown("noanswer")
    return {"lat": float(fix["latitude"]), "lon": float(fix["longitude"]), "accuracy": float(fix.get("accuracy") or 0)}


def place() -> dict:
    return reading("place", PLACE_EVERY, _place_look)


def pace_place(metres_to_edge: float) -> None:
    recheck_in("place", min(PLACE_MOST, max(PLACE_EVERY, metres_to_edge / 30)))


def metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    a, b = math.radians(lat1), math.radians(lat2)
    half = (math.sin((b - a) / 2) ** 2
            + math.cos(a) * math.cos(b) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 12_742_000 * math.asin(min(1.0, math.sqrt(half)))


def _has_internet() -> bool:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _site_answers(url: str) -> bool:
    import ssl
    import urllib.error
    import urllib.request
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
    try:
        with urllib.request.urlopen(request, timeout=12) as answer:
            answer.read(1)
            return True
    except urllib.error.HTTPError as error:
        return error.code < 500
    except urllib.error.URLError as error:
        return isinstance(error.reason, ssl.SSLCertVerificationError)
    except (OSError, ValueError):
        return False


def _site_look(url: str) -> bool:
    if _site_answers(url):
        _fails.pop("site:" + url, None)
        return True
    if not _has_internet():
        raise Unknown("internet")
    _fails["site:" + url] = _fails.get("site:" + url, 0) + 1
    return False


def site_up(url: str) -> bool:
    key = "site:" + url
    up = reading(key, SITE_EVERY, lambda: _site_look(url))
    if up or _fails.get(key, 0) >= 2:
        return up
    recheck_in(key, SITE_RETRY)
    raise Unknown("")


def _programs() -> list:
    mine = str(os.getpid())
    found = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        raise Unknown("noanswer")
    for pid in entries:
        if not pid.isdigit() or pid == mine:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                line = handle.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError:
            continue
        if line:
            found.append(line)
    return found


def program_on(name: str) -> bool:
    from .intent_tools import service_table
    for row in service_table():
        if row[0] == name:
            return bool(row[3])
    want = name.lower()
    return any(want in line.lower() for line in reading("programs", EVERY, _programs))


def files_in(folder: str) -> dict:
    found = {}
    try:
        with os.scandir(os.path.expanduser(folder)) as entries:
            for entry in entries:
                name = entry.name
                if name.startswith(".") or name.lower().endswith(UNFINISHED):
                    continue
                try:
                    if entry.is_file():
                        stat = entry.stat()
                        found[name] = (stat.st_mtime, stat.st_size)
                except OSError:
                    continue
    except OSError:
        raise Unknown("folder")
    return found


def _notes_look() -> list:
    rows = None
    try:
        rows = _json(_api("termux-notification-list", 15))
    except Unknown as gap:
        if gap.why == "api":
            raise
    if not isinstance(rows, list):
        _fails["notifications"] = _fails.get("notifications", 0) + 1
        raise Unknown("notifications" if _fails["notifications"] >= 2 else "noanswer")
    _fails.pop("notifications", None)
    return [r for r in rows if isinstance(r, dict) and r.get("packageName") not in OWN_APPS]


def notifications() -> list:
    return reading("notifications", EVERY, _notes_look)
