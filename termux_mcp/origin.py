import ipaddress
import json
from urllib.parse import urlsplit

from . import mcp_config as cfg

DRAIN_LIMIT = 64 * 1024
DRAIN_SECONDS = 1.0


def origin_allowed(value: str) -> bool:
    origin = (value or "").strip()
    return bool(origin) and origin.lower() != "null" and origin in cfg.origin_allowlist()


def _host_name(value: str) -> str:
    try:
        return (urlsplit("//" + value.strip()).hostname or "").rstrip(".")
    except ValueError:
        return ""


def host_allowed(value: str, bound: str = "") -> bool:
    name = _host_name(value)
    if not name:
        return False
    if name == "localhost" or name == (bound or "").lower():
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return any(name == (urlsplit(o).hostname or "") for o in cfg.origin_allowlist())


def refusal(headers, token_required: bool, bound: str = "") -> str:
    for value in headers.get_all("Origin") or []:
        if not origin_allowed(value):
            return "Origin not allowed"
    if token_required:
        return ""
    for value in headers.get_all("Host") or []:
        if not host_allowed(value, bound):
            return "Host not allowed"
    return ""


def _drain(handler) -> None:
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        return
    if not 0 < length <= DRAIN_LIMIT:
        return
    try:
        handler.connection.settimeout(DRAIN_SECONDS)
        handler.rfile.read(length)
    except (OSError, ValueError):
        pass


def reject(handler, reason: str) -> None:
    handler.close_connection = True
    _drain(handler)
    body = json.dumps({"error": reason, "code": "E_ORIGIN"}).encode("utf-8")
    handler.send_response(403)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.wfile.write(body)
