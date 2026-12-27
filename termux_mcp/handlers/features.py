import os
import re
import time
from typing import TYPE_CHECKING

from .. import automations, guards
from ..safety import snapshot_before_write
from ..shell import execute_streaming, get_current_dir
from ..utils import (shell_quote, require_int, is_safe_path, is_sensitive_path,
                     json_response, tmp_dir)

if TYPE_CHECKING:
    from http.server import BaseHTTPRequestHandler

HOME = os.environ.get("HOME", "/data/data/com.termux/files/home")

CRON_FIELD = r"[0-9*/,\-]+"
CRON_SCHEDULE_RE = re.compile(rf"{CRON_FIELD}(?: {CRON_FIELD}){{4}}")



SYSTEM_INFO = r"""
cpu=$(top -bn1 2>/dev/null | awk '/%cpu/ {for (i = 1; i <= NF; i++) {if ($i ~ /%cpu$/) all = $i + 0; if ($i ~ /%idle$/) idle = $i + 0}} END {if (all > 0) printf "%d", (all - idle) * 100 / all}')
ram=$(free -m 2>/dev/null | awk '/Mem:/ {print $2, $3}')
disk=$(df -k "$HOME" 2>/dev/null | awk 'NR > 1 && $2 > 0 {print int($2 / 1024), int($3 / 1024); exit}')
temp=$(awk '{print int($1 / 1000)}' /sys/class/thermal/thermal_zone0/temp 2>/dev/null)
up=$(awk '{print int($1)}' /proc/uptime 2>/dev/null)
[ -n "$up" ] || up=$(uptime 2>/dev/null | awk '{sub(/^.* up +/, ""); if (match($0, /^[0-9]+ day/)) {t = $1 * 86400; sub(/^[0-9]+ days?, */, "")} if (match($0, /^[0-9]+:[0-9]+/)) {split($1, p, /[:,]/); t += p[1] * 3600 + p[2] * 60} else if (match($0, /^[0-9]+ min/)) t += $1 * 60; print t + 0}')
set -- ${ram:-0 0}; ram_all=$1; ram_used=$2
set -- ${disk:-0 0}; disk_all=$1; disk_used=$2
printf '{"cpu_percent":"%s","ram_mb_total":%d,"ram_mb_used":%d,"disk_mb_total":%d,"disk_mb_used":%d,"temp_celsius":%d,"uptime_seconds":%d}\n' "${cpu:-0}" "${ram_all:-0}" "${ram_used:-0}" "${disk_all:-0}" "${disk_used:-0}" "${temp:-0}" "${up:-0}"
""".strip()


def handle_system_info(handler: "BaseHTTPRequestHandler", _data: dict) -> None:
    execute_streaming(handler, SYSTEM_INFO)


def handle_process_list(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    limit = require_int(data.get("limit", 20))
    cmd = (
        f'echo "PID USER CPU% MEM% COMMAND";'
        f'ps aux --sort=-%cpu 2>/dev/null | head -n {limit} | '
        f'while read u p c m r; do printf "%-6s %-8s %-5s %-5s %s\\n" "$p" "$u" "$c" "$m" "$r"; done'
    )
    execute_streaming(handler, cmd)


def handle_process_kill(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    try:
        pid = require_int(data.get("pid", ""), minimum=1)
        signal_num = require_int(data.get("signal", 15))
    except ValueError:
        json_response(handler, 400, {"error": "Valid PID required"})
        return

    cmd = (
        f'echo "Killing PID {pid} ...";'
        f'kill -{signal_num} {pid} 2>&1 && echo "Process {pid} terminated" '
        f'|| echo "Failed to kill process {pid}"'
    )
    execute_streaming(handler, cmd)


def handle_cron_add(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    result = automations.add(data.get("schedule", ""), data.get("command", ""),
                             data.get("label", ""), confirmed=bool(data.get("confirmed")))
    json_response(handler, 400 if result.get("error") and not result.get("requires_confirmation") else 200, result)


def handle_cron_list(handler: "BaseHTTPRequestHandler", _data: dict) -> None:
    json_response(handler, 200, automations.status())


def handle_cron_status(handler: "BaseHTTPRequestHandler", _data: dict) -> None:
    json_response(handler, 200, automations.status())


def handle_cron_remove(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    job_id = str(data.get("id", "")).strip()
    label = str(data.get("label", "")).strip()
    if not job_id and not label:
        json_response(handler, 400, {"error": "id or label required"})
        return
    result = automations.remove(job_id=job_id, label=label)
    json_response(handler, 400 if result.get("error") else 200, result)


def handle_cron_toggle(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    result = automations.toggle(str(data.get("id", "")), bool(data.get("paused")))
    json_response(handler, 400 if result.get("error") else 200, result)


def handle_cron_update(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    result = automations.update(str(data.get("id", "")), data.get("schedule", ""), data.get("command", ""),
                                data.get("label", ""), confirmed=bool(data.get("confirmed")))
    json_response(handler, 400 if result.get("error") and not result.get("requires_confirmation") else 200, result)


def handle_cron_setup(handler: "BaseHTTPRequestHandler", _data: dict) -> None:
    execute_streaming(handler, automations.SETUP_CMD if not automations.crontab_available() else automations.START_CMD)


def handle_diff(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    file1 = data.get("file", "").strip()
    file2 = data.get("file2", "").strip()

    if not file1 or not is_safe_path(file1):
        json_response(handler, 400, {"error": "Valid file path required"})
        return

    safe1 = shell_quote(file1)

    if file2:
        if not is_safe_path(file2):
            json_response(handler, 400, {"error": "Invalid file2 path"})
            return
        safe2 = shell_quote(file2)
        cmd = f'diff -u {safe1} {safe2} 2>&1 || echo "(files differ or one missing)"'
    else:
        cmd = (
            f'echo {shell_quote("File: " + file1)};'
            f'wc -l {safe1} 2>/dev/null;'
            f'echo "Last modified: $(stat -c %y {safe1} 2>/dev/null)";'
            f'echo "Size: $(stat -c %s {safe1} 2>/dev/null) bytes"'
        )
    execute_streaming(handler, cmd)


def handle_patch(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    target = data.get("file", "").strip()
    patch_content = data.get("patch", "")

    if not target or not is_safe_path(target):
        json_response(handler, 400, {"error": "Valid file path required"})
        return
    if not patch_content.strip():
        json_response(handler, 400, {"error": "patch content required"})
        return

    if not patch_content.endswith("\n"):
        patch_content += "\n"

    if is_sensitive_path(target) and not data.get("confirmed"):
        json_response(handler, 200, {
            "status": "confirmation_required",
            "path": target,
            "risk_level": "sensitive",
            "blocked": False,
            "requires_confirmation": True,
            "message": (
                f"Patching {target} can grant persistent access to this "
                "device. Re-send with confirmed: true to proceed."
            ),
        })
        return

    import base64
    safe_file = shell_quote(target)
    encoded = base64.b64encode(patch_content.encode()).decode()
    diff_file = shell_quote(os.path.join(tmp_dir(), "_mcp_patch.diff"))

    snap = snapshot_before_write(target, tool="patch")
    prefix = f"echo {shell_quote(f'[snapshot: {snap}]')}; " if snap else ""

    cmd = prefix + (
        f'base64 -d > {diff_file} && '
        f'patch {safe_file} {diff_file} 2>&1 && '
        f'echo {shell_quote("Patch applied to " + target)} || '
        f'echo "Patch failed - check the diff format"'
    )
    execute_streaming(handler, cmd, stdin_data=encoded)


def handle_health(handler: "BaseHTTPRequestHandler", _data: dict) -> None:
    cmd = (
        'echo "═══════════════════════════════════";'
        'echo "   🔍 Termux Health Check";'
        'echo "═══════════════════════════════════";'
        'echo "";'
        'echo "📦 Core packages:";'
        'for pkg in python git curl wget tar gzip openssh; do'
        '  dpkg -s "$pkg" 2>/dev/null | grep -q "Status: install ok" && echo "  ✅ $pkg" || echo "  ❌ $pkg (pkg install $pkg)";'
        'done;'
        'echo "";'
        'echo "📱 Termux:API:";'
        'pm list packages 2>/dev/null | grep -q com.termux.api && echo "  ✅ Termux:API app installed" || echo "  ❌ Termux:API app NOT installed (get from F-Droid)";'
        'pkg list-installed 2>/dev/null | grep -q termux-api && echo "  ✅ termux-api package" || echo "  ❌ termux-api package (pkg install termux-api)";'
        'echo "";'
        'echo "💾 Storage:";'
        'df -h /data 2>/dev/null | awk "NR==2{printf \\"  %s used / %s total (%.0f%%)\\n\\", \\$3, \\$2, \\$5}" || echo "  ❌ Cannot read storage";'
        'echo "";'
        'echo "🌐 Network:";'
        'ping -c 1 -W 2 google.com >/dev/null 2>&1 && echo "  ✅ Internet: connected" || echo "  ⚠️ Internet: unreachable";'
        'echo "";'
        'echo "🔐 Permissions:";'
        'for perm in storage camera location microphone sms; do'
        '  case "$perm" in'
        '    storage) test -r /sdcard/ 2>/dev/null && echo "  ✅ Storage" || echo "  ❌ Storage (termux-setup-storage)";;'
        '    camera) pm list packages 2>/dev/null | grep -q com.termux.api && echo "  ✅ Camera (via API)" || echo "  ❌ Camera (needs Termux:API)";;'
        '    location) pm list packages 2>/dev/null | grep -q com.termux.api && echo "  ✅ Location (via API)" || echo "  ❌ Location (needs Termux:API)";;'
        '    *) echo "  — $perm: check Android Settings";;'
        '  esac;'
        'done;'
        'echo "";'
        'echo "🖥️ MCP Server:";'
        'echo "  ✅ Running on port ${TERMUX_MCP_PORT:-8080}";'
        'echo "";'
        'echo "═══════════════════════════════════";'
        'echo "Health check complete."'
    )
    execute_streaming(handler, cmd)


def handle_cloud_sync(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    action = data.get("action", "backup").strip()

    if action == "backup":
        output = data.get("output", f"termux_backup_{time.strftime('%Y%m%d_%H%M%S')}.tar.gz").strip()
        safe_out = shell_quote(output)
        target = data.get("target", "home").strip()
        cmd = (f'echo {shell_quote("Creating cloud backup: " + output)}; '
               f'echo "---"; cd {shell_quote(HOME)} && ')
        if target == "home":
            cmd += (
                f'tar -czf {safe_out} . --exclude=".cache" --exclude="__pycache__" '
                f'--exclude="node_modules" --exclude="*.pyc" 2>&1 | tail -5 && '
            )
        elif target == "packages":
            cmd += f'pkg list-installed > {safe_out} 2>&1 && '
        elif target == "configs":
            cmd += f'tar -czf {safe_out} .bashrc .zshrc .termux/ .config/ 2>/dev/null && '
        cmd += (
            f'echo "---"; echo {shell_quote("Backup created: " + output)}; ls -lh {safe_out};'
            f'echo ""; echo {shell_quote("To upload: pkg install rclone && rclone copy " + output + " remote:termux-backups/")}'
        )
    elif action == "restore":
        backup_file = data.get("file", "").strip()
        if not backup_file:
            execute_streaming(handler, 'echo "Specify backup file to restore"')
            return
        safe_file = shell_quote(backup_file)
        cmd = (
            f'echo {shell_quote("Restoring from: " + backup_file)};'
            f'tar -xzf {safe_file} -C {shell_quote(HOME)} 2>&1 && '
            f'echo "Restore complete" || echo "Restore failed"'
        )
    else:
        cmd = (
            'echo "Available backups:";'
            f'ls -lh {shell_quote(HOME)}/*.tar.gz 2>/dev/null || echo "No local backups found"'
        )
    execute_streaming(handler, cmd)


def handle_git_pr(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    try:
        cmd = guards.pull_request(data)
    except ValueError as e:
        json_response(handler, 400, {"error": str(e)})
        return
    execute_streaming(handler, cmd)


RECIPES_FILE = os.path.join(HOME, ".termux_recipes.json")

DEFAULT_RECIPES = {
    "deploy-python-api": {
        "name": "Deploy Python API",
        "desc": "Install Python, create venv, setup Flask, start server",
        "steps": [
            "pkg install python python-pip -y",
            "cd ~ && mkdir -p api-project && cd api-project",
            "python3 -m venv .venv && source .venv/bin/activate",
            "pip install flask gunicorn",
            "echo 'from flask import Flask; app = Flask(__name__); @app.route(\"/\") def hello(): return {\"status\":\"ok\"}; app.run(host=\"0.0.0.0\",port=8080)' > app.py",
            "echo 'Ready! Run: cd ~/api-project && source .venv/bin/activate && python app.py'"
        ]
    },
    "setup-dev-env": {
        "name": "Setup Dev Environment",
        "desc": "Install git, python, node, vim, tmux, create project structure",
        "steps": [
            "pkg install git python nodejs vim tmux openssh -y",
            "mkdir -p ~/projects ~/scripts ~/backups",
            "git config --global init.defaultBranch main",
            "echo 'alias g=git' >> ~/.bashrc",
            "echo 'alias py=python3' >> ~/.bashrc",
            "echo 'Dev environment ready. Projects folder: ~/projects'"
        ]
    },
    "backup-everything": {
        "name": "Backup Everything",
        "desc": "Backup home, packages list, and configs with timestamp",
        "steps": [
            "cd ~ && mkdir -p ~/storage/shared/backups",
            "tar -czf ~/storage/shared/backups/home_$(date +%Y%m%d_%H%M%S).tar.gz . --exclude='.cache' --exclude='__pycache__' --exclude='node_modules'",
            "pkg list-installed > ~/storage/shared/backups/packages_$(date +%Y%m%d_%H%M%S).txt",
            "echo 'Backup complete. Files in ~/storage/shared/backups/'"
        ]
    },
    "system-audit": {
        "name": "System Audit",
        "desc": "Full system check: packages, storage, network, security",
        "steps": [
            "echo '=== Packages ===' && pkg list-installed | wc -l && echo 'packages installed'",
            "echo '=== Storage ===' && df -h /data",
            "echo '=== Memory ===' && free -h",
            "echo '=== Network ===' && ping -c 2 google.com",
            "echo '=== Listening Ports ===' && netstat -tlnp 2>/dev/null || ss -tlnp",
            "echo '=== Large Files ===' && find ~ -type f -size +10M 2>/dev/null | head -10",
            "echo 'Audit complete.'"
        ]
    },
}


def _load_recipes() -> dict:
    import json
    try:
        with open(RECIPES_FILE) as f:
            return json.load(f)
    except Exception:
        _save_recipes(DEFAULT_RECIPES)
        return dict(DEFAULT_RECIPES)


def _save_recipes(data: dict) -> None:
    import json
    os.makedirs(os.path.dirname(RECIPES_FILE) or ".", exist_ok=True)
    with open(RECIPES_FILE, "w") as f:
        json.dump(data, f, indent=2)


def handle_recipe_list(handler: "BaseHTTPRequestHandler", _data: dict) -> None:
    recipes = _load_recipes()
    lines = ["Available Recipes:", "---"]
    for key, r in recipes.items():
        lines.append(f"  {key} - {r['name']}: {r['desc']}")
    output = "\n".join(lines) + "\n"
    body = output.encode()
    handler.send_response(200)
    handler.send_header("Content-Type", "text/plain")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def handle_recipe_run(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    cmd, refused = guards.recipe(_load_recipes(), data, get_current_dir())
    if refused:
        json_response(handler, *refused)
        return
    execute_streaming(handler, cmd)


def handle_recipe_save(handler: "BaseHTTPRequestHandler", data: dict) -> None:
    recipe_id = data.get("recipe", "").strip()
    name = data.get("name", "").strip()
    desc = data.get("desc", "").strip()
    steps = data.get("steps", [])
    if not recipe_id or not name or not steps:
        json_response(handler, 400, {"error": "recipe, name, and steps required"})
        return
    recipes = _load_recipes()
    recipes[recipe_id] = {"name": name, "desc": desc, "steps": steps}
    _save_recipes(recipes)
    json_response(handler, 200, {"saved": recipe_id, "total": len(recipes)})


CONTEXT_FILE = os.path.join(HOME, ".termux_context.json")


def handle_context(handler: "BaseHTTPRequestHandler", _data: dict) -> None:
    import json
    try:
        with open(CONTEXT_FILE) as f:
            data = json.load(f)
    except Exception:
        data = {"note": "No context saved yet. Run context-save first."}
    json_response(handler, 200, data)


def handle_context_save(handler: "BaseHTTPRequestHandler", _data: dict) -> None:
    import json, time
    context = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "hostname": os.popen("hostname 2>/dev/null || echo termux").read().strip(),
        "packages_count": os.popen("pkg list-installed 2>/dev/null | wc -l").read().strip(),
        "python_version": os.popen("python3 --version 2>/dev/null || echo none").read().strip(),
        "disk_used": os.popen("df -h /data 2>/dev/null | awk 'NR==2{print $3,$4,$5}' || echo unknown").read().strip(),
        "ram": os.popen("free -h 2>/dev/null | awk '/Mem:/{print $3,$2}' || echo unknown").read().strip(),
        "current_dir": get_current_dir(),
    }
    try:
        with open(CONTEXT_FILE, "w") as f:
            json.dump(context, f, indent=2)
        json_response(handler, 200, {"saved": context})
    except Exception as e:
        json_response(handler, 500, {"error": str(e)})
