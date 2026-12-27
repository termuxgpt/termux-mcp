from . import kernel, policy
from .utils import is_safe_path, is_sensitive_path, require_int, shell_quote

PR_STATES = ("open", "closed", "merged", "all")
PR_MERGE_METHODS = ("merge", "squash", "rebase")
PR_ACTIONS = ("list", "view", "diff", "merge", "approve", "status", "create")


def yes(value) -> bool:
    return value in (True, 1) or str(value).strip().lower() in ("true", "1", "yes")


def _ask(command: str, level: str, message: str, **extra) -> dict:
    return dict({"status": "confirmation_required", "command": command, "risk_level": level,
                 "message": message, "requires_confirmation": True}, **extra)


def file_change(tool: str, path: str, params: dict):
    if not path:
        return 400, {"error": "Missing 'path'"}
    if not is_safe_path(path):
        return 403, {"error": "Path not allowed"}
    reason = policy.check_path(path, write=True)
    if reason:
        return 403, {"error": reason, "denied": True, "code": "E_POLICY"}
    if yes(params.get("confirmed")):
        return None
    if tool == "delete":
        flag = "-rf" if yes(params.get("recursive")) else ""
        return 200, _ask(f"rm {flag} {path}", "warning", f"Delete: {path}")
    if tool == "write" and is_sensitive_path(path):
        return 200, _ask(f"write {path}", "sensitive",
                         f"Writing to {path} can grant persistent access to this "
                         "device. Re-send with confirmed: true to proceed.",
                         path=path, blocked=False)
    return None


def command(cmd: str, params: dict, tool: str, cwd: str = ""):
    decision = kernel.gate(cmd, confirmed=yes(params.get("confirmed")), tool=tool, cwd=cwd)
    if decision["status"] == "confirm":
        return 200, kernel.confirmation_payload(cmd, decision)
    if not decision["allow"]:
        return decision["http"], kernel.refusal_payload(decision)
    return None


def recipe_steps(recipe: dict) -> list:
    return [s.strip() for s in recipe.get("steps") or [] if isinstance(s, str) and s.strip()]


def recipe_command(steps: list) -> str:
    return " && ".join(f"echo {shell_quote('> ' + s)} && {s}" for s in steps)


def recipe(recipes: dict, params: dict, cwd: str = ""):
    wanted = str(params.get("recipe") or "").strip()
    found = recipes.get(wanted)
    steps = recipe_steps(found) if isinstance(found, dict) else []
    if not steps:
        return "", (404, {"error": f"Recipe '{wanted}' not found"})
    refused = command(" && ".join(steps), params, "recipe_run", cwd)
    return ("", refused) if refused else (recipe_command(steps), None)


def pull_request(params: dict) -> str:
    def text(key, default=""):
        return str(params.get(key) or default).strip()

    action = text("action", "list")
    if action not in PR_ACTIONS:
        raise ValueError(f"action must be one of: {', '.join(PR_ACTIONS)}")
    flags = f" --repo {shell_quote(text('repo'))}" if text("repo") else ""
    if action == "list":
        state = text("state", "open")
        if state not in PR_STATES:
            raise ValueError(f"state must be one of: {', '.join(PR_STATES)}")
        limit = require_int(params.get("limit") or 10, minimum=1, maximum=100)
        return (f"gh pr list --state {state} --limit {limit}{flags} 2>&1 || "
                'echo "Install: pkg install gh && gh auth login"')
    if action == "status":
        return f'gh pr status{flags} 2>&1 || echo "No PRs or gh not configured"'
    if action == "create":
        if not text("title"):
            raise ValueError("PR title required")
        draft = " --draft" if yes(params.get("draft")) else ""
        return (f"gh pr create --title {shell_quote(text('title'))} --body {shell_quote(text('body'))} "
                f"--base {shell_quote(text('base', 'main'))}{draft}{flags} 2>&1 || echo \"Create failed\"")
    if not text("number"):
        raise ValueError("PR number required")
    try:
        number = require_int(text("number"), minimum=1)
    except ValueError:
        raise ValueError("Valid PR number required")
    if action == "view":
        return f'gh pr view {number}{flags} 2>&1 || echo "PR #{number} not found"'
    if action == "diff":
        return f'gh pr diff {number}{flags} 2>&1 | head -300 || echo "Cannot show diff"'
    if action == "approve":
        return f'gh pr review {number} --approve{flags} 2>&1 || echo "Approve failed"'
    method = text("method", "merge")
    if method not in PR_MERGE_METHODS:
        raise ValueError(f"method must be one of: {', '.join(PR_MERGE_METHODS)}")
    return f'gh pr merge {number} --{method}{flags} 2>&1 || echo "Merge failed"'
