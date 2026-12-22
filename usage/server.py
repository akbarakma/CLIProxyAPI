import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

AUTH_DIR = os.environ.get("USAGE_AUTH_DIR", "/auths")
ANTIGRAVITY_TOOL_DIR = os.environ.get("USAGE_ANTIGRAVITY_TOOL_DIR", "/antigravity-tool")
ANTIGRAVITY_PROFILES_DIR = os.environ.get("USAGE_ANTIGRAVITY_PROFILES_DIR", "/antigravity-profiles")
ALLOWED_LOGIN = os.environ["USAGE_ALLOWED_LOGIN"]
T3_PROVIDERS = ("claude", "codex")
T3_HUB = "/v1/t3/v0/management/"
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
PORT = int(os.environ.get("USAGE_PORT", "8318"))
FRESH_FOR = 60
FORCE_FLOOR = 10
CODEX_UA = "codex_cli_rs/0.166.0"

with open(os.environ.get("USAGE_ACCOUNTS", "/config/accounts.json")) as accounts_file:
    ACCOUNTS = [{**account, "name": account["label"]} for account in json.load(accounts_file)
                if account["provider"] in ("claude", "codex", "antigravity")]
BY_ID = {account["id"]: account for account in ACCOUNTS}
CLAUDE_WINDOWS = [
    ("five_hour", "Session", 18000000), ("seven_day", "Weekly", 604800000),
    ("seven_day_opus", "Weekly Opus", 604800000), ("seven_day_sonnet", "Weekly Sonnet", 604800000),
]
ANTIGRAVITY_GROUPS = {"Gemini Models": "Gemini", "Claude and GPT models": "Claude & GPT"}
ANTIGRAVITY_WINDOWS = {"5h": ("Session", 18000000, 0), "weekly": ("Weekly", 604800000, 1)}
ANTIGRAVITY_AUTH_MARKERS = ("unauthenticated", "unauthorized", "401", "sign in", "not logged in", "login", "token")


class UsageError(Exception):
    def __init__(self, message, retry_after=60, headers=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.headers = headers


def ms(value):
    if value in (None, ""):
        return None
    if isinstance(value, str):
        try:
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    return int(value * 1000 if value < 10_000_000_000 else value)


def clamp(value):
    return max(0.0, min(100.0, float(value)))


def window_label(minutes):
    return {300: "Session", 1440: "Daily", 10080: "Weekly"}.get(minutes) or ("Monthly" if 40320 <= minutes <= 44640 else f"{round(minutes / 60)}h")


def load_login(account):
    with open(os.path.join(AUTH_DIR, account["file"])) as f:
        login = json.load(f)
    expired = login.get("expired")
    if expired and ms(expired) <= time.time() * 1000:
        raise UsageError("The proxy has not renewed this login. Check the cli-proxy-api container.", 300)
    return login


def turned_off(account):
    try:
        with open(os.path.join(AUTH_DIR, account["file"])) as f:
            return json.load(f).get("disabled") is True
    except (OSError, ValueError):
        return False


def request(url, headers, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        response = urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 401:
            raise UsageError("The provider rejected this login. Renew it on the proxy host.", 300)
        if error.code == 403:
            raise UsageError("The provider denied usage access (403).", 300)
        if error.code == 429:
            retry = error.headers.get("retry-after")
            raise UsageError("The provider rate limit was reached. Try again later.", max(60, int(retry) if retry and retry.isdigit() else 300), error.headers)
        raise UsageError(f"The usage request failed ({error.code}).")
    except (urllib.error.URLError, TimeoutError):
        raise UsageError("The provider took too long. Try again later.")
    with response:
        return response.headers, json.load(response)


def fable_window(account, used, reset):
    window = {"id": "seven_day_overage_included", "label": "Fable", "usedPercent": clamp(used), "durationMs": 604800000, "resetAt": ms(reset)}
    expiry = ms(account.get("fable_included_until"))
    if expiry is not None:
        if expiry <= time.time() * 1000:
            return None
        window["expiresAt"] = expiry
    return window


def claude_reset_grants(raw):
    inventory = raw.get("cedar_ember")
    if not isinstance(inventory, dict) or inventory.get("eligible") is not True or not isinstance(inventory.get("grants"), list):
        return None
    grants = []
    for grant in inventory["grants"]:
        if not isinstance(grant, dict) or not isinstance(grant.get("id"), str):
            continue
        remaining = grant.get("resets_left")
        if isinstance(remaining, bool) or not isinstance(remaining, int) or remaining < 0:
            continue
        clears = grant.get("clears") or []
        if grant.get("gives_back_weekly") or "seven_day_overage_included" in clears and "seven_day" not in clears:
            label = "Fable reset"
        elif "five_hour" in clears and "seven_day" in clears:
            label = "Full reset"
        elif "seven_day" in clears:
            label = "Weekly reset"
        elif "five_hour" in clears:
            label = "Session reset"
        else:
            label = "Limit reset"
        grants.append({"id": grant["id"], "label": label, "remainingCount": remaining,
                       "startsAt": ms(grant.get("starts_at")), "expiresAt": ms(grant.get("ends_at")),
                       "paused": bool(grant.get("paused")), "usableNow": grant.get("usable_now") is True})
    return {"grants": grants, "fetchedAt": int(time.time() * 1000)}


def claude_usage(account, login):
    _, raw = request(CLAUDE_USAGE_URL + "?cedar_ember=1&skip_spend=1", {
        "Authorization": "Bearer " + login["access_token"], "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "claude-cli/2.1.322 (external, cli)", "x-app": "cli", "Accept": "application/json"})
    windows = [{"id": key, "label": label, "usedPercent": clamp(raw[key]["utilization"]), "durationMs": duration, "resetAt": ms(raw[key].get("resets_at"))}
               for key, label, duration in CLAUDE_WINDOWS if isinstance(raw.get(key), dict) and raw[key].get("utilization") is not None]
    for limit in raw.get("limits") or []:
        if not isinstance(limit, dict) or limit.get("kind") != "weekly_scoped":
            continue
        model = ((limit.get("scope") or {}).get("model") or {}).get("display_name")
        if isinstance(model, str) and model.casefold() == "fable" and limit.get("percent") is not None:
            window = fable_window(account, limit["percent"], limit.get("resets_at"))
            if window:
                windows.insert(min(2, len(windows)), window)
            break
    reading = {"kind": "quota", "plan": account.get("plan"), "windows": windows}
    grants = claude_reset_grants(raw)
    if grants is not None:
        reading["resetGrants"] = grants
    return reading


# A probe can open a session, so refresh stays manual. Only the Fable probe returns the Fable (7d_oi) header.
PROBES = {"fable": "claude-fable-5-2", "haiku": "claude-haiku-5-5"}
def claude_probe(account, login, probe="fable"):
    try:
        headers, _ = request("https://api.anthropic.com/v1/messages", {
            "Authorization": "Bearer " + login["access_token"], "anthropic-version": "2023-06-01", "anthropic-beta": "oauth-2025-04-20",
            "content-type": "application/json", "User-Agent": "claude-cli/2.1.316 (external, cli)"},
            {"model": PROBES[probe], "max_tokens": 1, "messages": [{"role": "user", "content": "k"}],
             "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}]})
    except UsageError as error:
        if error.headers is None:
            raise
        headers = error.headers
        if not any(headers.get(f"anthropic-ratelimit-unified-{prefix}-utilization") is not None for prefix in ("5h", "7d", "7d_oi")):
            raise
    windows = []
    for key, label, duration, prefix in (("five_hour", "Session", 18000000, "5h"), ("seven_day", "Weekly", 604800000, "7d")):
        used = headers.get(f"anthropic-ratelimit-unified-{prefix}-utilization")
        if used is not None:
            reset = headers.get(f"anthropic-ratelimit-unified-{prefix}-reset")
            windows.append({"id": key, "label": label, "usedPercent": clamp(float(used) * 100), "durationMs": duration, "resetAt": ms(int(reset)) if reset else None})
    used = headers.get("anthropic-ratelimit-unified-7d_oi-utilization")
    if used is not None:
        reset = headers.get("anthropic-ratelimit-unified-7d_oi-reset")
        window = fable_window(account, float(used) * 100, int(reset) if reset else None)
        if window:
            windows.append(window)
    return {"kind": "quota", "plan": account.get("plan"), "windows": windows}


def codex_usage(account, login):
    headers = {"Authorization": "Bearer " + login["access_token"], "ChatGPT-Account-Id": login["account_id"],
               "User-Agent": CODEX_UA, "originator": "codex_cli_rs", "Accept": "application/json"}
    _, raw = request(CODEX_USAGE_URL, headers)
    limits = raw.get("rate_limit") or {}
    windows = []
    for index, key in enumerate(("primary_window", "secondary_window")):
        window = limits.get(key)
        if window:
            seconds = window["limit_window_seconds"]
            windows.append({"id": f"window-{index}", "label": window_label(seconds / 60), "usedPercent": clamp(window["used_percent"]), "durationMs": seconds * 1000, "resetAt": ms(window.get("reset_at"))})
    reading = {"kind": "quota", "plan": raw.get("plan_type"), "windows": windows}
    try:
        _, credits = request("https://chatgpt.com/backend-api/wham/rate-limit-reset-credits", {**headers, "OpenAI-Beta": "codex-1", "originator": "Codex Desktop"})
        reading["resetCredits"] = {
            "availableCount": credits["available_count"],
            "expirations": sorted((ms(c.get("expires_at")) for c in credits["credits"] if c.get("status") == "available" and c.get("reset_type") == "codex_rate_limits"), key=lambda v: v if v is not None else float("inf")),
            "fetchedAt": int(time.time() * 1000),
        }
    except (UsageError, KeyError, TypeError):
        pass
    return reading


def antigravity_binary():
    try:
        with open(os.path.join(ANTIGRAVITY_TOOL_DIR, "active.json")) as f:
            release = json.load(f)["releaseId"]
    except (OSError, ValueError, KeyError, TypeError):
        raise UsageError("The Antigravity CLI is unavailable on the proxy host.", 300)
    binary = os.path.join(ANTIGRAVITY_TOOL_DIR, "versions", str(release), "antigravity")
    if not os.access(binary, os.X_OK):
        raise UsageError("The Antigravity CLI is unavailable on the proxy host.", 300)
    return binary


def antigravity_parse(raw, account):
    if not isinstance(raw, dict) or raw.get("status") != "SUCCESS":
        raise UsageError("Antigravity usage is unavailable. Try again later.")
    groups = ((raw.get("command") or {}).get("data") or {}).get("groups")
    if not isinstance(groups, list):
        raise UsageError("The provider did not report usage windows.")
    windows, group_meta = [], []
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = ANTIGRAVITY_GROUPS.get(group.get("name"), group.get("name") or "Other")
        description = group.get("description")
        group_meta.append({"name": group_name, **({"description": description} if isinstance(description, str) and description else {})})
        buckets = [b for b in (group.get("buckets") or []) if isinstance(b, dict)]
        buckets.sort(key=lambda b: ANTIGRAVITY_WINDOWS.get(b.get("window"), ("", None, 99))[2])
        for bucket in buckets:
            remaining = bucket.get("remaining_fraction")
            if remaining is None:
                continue
            label, duration_ms, _ = ANTIGRAVITY_WINDOWS.get(bucket.get("window"), (bucket.get("name") or bucket.get("id") or "Window", None, 99))
            windows.append({
                "id": str(bucket["id"]),
                "label": label,
                "group": group_name,
                "usedPercent": clamp((1.0 - float(remaining)) * 100.0),
                "durationMs": duration_ms,
                "resetAt": ms(bucket.get("reset_time")),
            })
    reading = {"kind": "quota", "plan": account.get("plan"), "windows": windows}
    if group_meta:
        reading["groups"] = group_meta
    return reading


def antigravity_usage(account):
    profile = account.get("profile")
    token_path = profile and os.path.join(ANTIGRAVITY_PROFILES_DIR, profile, "antigravity-acp", "antigravity-oauth-token")
    if not token_path or not os.path.isfile(token_path):
        raise UsageError("The Antigravity login is missing. Sign in again in T3 Code.", 300)
    binary = antigravity_binary()
    # The CLI writes refreshed tokens back to its login file, so it only ever gets a throwaway copy.
    with tempfile.TemporaryDirectory(prefix="agy-usage-") as tmp:
        os.chmod(tmp, 0o700)
        cwd = os.path.join(tmp, "cwd")
        token_dir = os.path.join(tmp, ".gemini", "antigravity-cli")
        os.makedirs(cwd, mode=0o700)
        os.makedirs(token_dir, mode=0o700)
        token_copy = os.path.join(token_dir, "antigravity-oauth-token")
        shutil.copyfile(token_path, token_copy)
        os.chmod(token_copy, 0o600)
        env = {**os.environ, "HOME": tmp, "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1", "AGY_CLI_DISABLE_AUTO_UPDATE": "1"}
        try:
            proc = subprocess.run([binary, "usage", "--json"], cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired:
            raise UsageError("The provider took too long. Try again later.")
        except OSError:
            raise UsageError("The Antigravity CLI failed to start on the proxy host.", 300)
    combined = f"{proc.stderr}\n{proc.stdout}".lower()
    if proc.returncode != 0:
        if any(marker in combined for marker in ANTIGRAVITY_AUTH_MARKERS):
            raise UsageError("The Antigravity login expired. Sign in again in T3 Code.", 300)
        raise UsageError("Antigravity usage is unavailable. Try again later.")
    try:
        raw = json.loads(proc.stdout)
    except ValueError:
        if any(marker in combined for marker in ANTIGRAVITY_AUTH_MARKERS):
            raise UsageError("The Antigravity login expired. Sign in again in T3 Code.", 300)
        raise UsageError("Antigravity usage is unavailable. Try again later.")
    return antigravity_parse(raw, account)


def fetch(account, probe="fable"):
    if account["provider"] == "antigravity":
        reading = antigravity_usage(account)
    else:
        login = load_login(account)
        if account["provider"] == "codex":
            reading = codex_usage(account, login)
        elif account.get("manual"):
            reading = claude_probe(account, login, probe)
        else:
            reading = claude_usage(account, login)
    if not reading["windows"]:
        raise UsageError("The provider did not report usage windows.")
    return reading


def provider_body(view):
    now = time.time() * 1000
    windows = [w for w in view["reading"]["windows"] if w.get("expiresAt", now + 1) > now]
    if view["provider"] == "codex":
        slots = [{"used_percent": w["usedPercent"], "reset_at": w["resetAt"] and w["resetAt"] // 1000, "limit_window_seconds": w["durationMs"] // 1000} for w in windows]
        return {"plan_type": view["reading"].get("plan") or "unknown", "rate_limit": dict(zip(("primary_window", "secondary_window"), slots))}
    body = {"limits": []}
    for window in windows:
        reset = window["resetAt"] and datetime.fromtimestamp(window["resetAt"] / 1000, timezone.utc).isoformat()
        if window["id"] in ("five_hour", "seven_day"):
            body[window["id"]] = {"utilization": window["usedPercent"], "resets_at": reset}
        else:
            body["limits"].append({"kind": "weekly_scoped", "percent": window["usedPercent"], "resets_at": reset,
                                   "scope": {"model": {"display_name": window["label"].removeprefix("Weekly ")}}})
    return body


def hub_call(call):
    account = BY_ID.get(call.get("auth_index"))
    if not account or account["provider"] not in T3_PROVIDERS:
        return {"status_code": 404, "body": ""}
    usage_url = CODEX_USAGE_URL if account["provider"] == "codex" else CLAUDE_USAGE_URL
    if turned_off(account) or call.get("method") != "GET" or call.get("url") != usage_url:
        return {"status_code": 404, "body": ""}
    view = store.get(account["id"], probe_when_stale=True)
    if not view["reading"]:
        return {"status_code": 503, "body": ""}
    return {"status_code": 200, "body": json.dumps(provider_body(view))}


class Store:
    def __init__(self):
        self.states = {a["id"]: {"reading": None, "fetchedAt": None, "checkedAt": None, "refreshAfter": 0, "error": None} for a in ACCOUNTS}
        self.locks = {a["id"]: threading.Lock() for a in ACCOUNTS}
        self.probes = {}

    def view(self, account_id):
        account = BY_ID[account_id]
        return {"id": account_id, "provider": account["provider"], "name": account["name"], "manualRefresh": bool(account.get("manual")), **self.states[account_id]}

    def get(self, account_id, force=False, probe="fable", probe_when_stale=False):
        account = BY_ID[account_id]
        with self.locks[account_id]:
            state = self.states[account_id]
            now = time.time()
            fresh = now * 1000 < state["refreshAfter"]
            same_probe = self.probes.get(account_id, "fable") == probe
            if force:
                if state["checkedAt"] and now - state["checkedAt"] / 1000 < FORCE_FLOOR and same_probe:
                    return self.view(account_id)
            elif account.get("manual"):
                if not probe_when_stale or fresh and same_probe:
                    return self.view(account_id)
            elif fresh:
                return self.view(account_id)
            self.probes[account_id] = probe
            try:
                reading = fetch(account, probe)
                stamp = int(time.time() * 1000)
                state.update(reading=reading, fetchedAt=stamp, checkedAt=stamp, refreshAfter=int((time.time() + FRESH_FOR) * 1000), error=None)
            except UsageError as error:
                state.update(checkedAt=int(time.time() * 1000), refreshAfter=int((time.time() + error.retry_after) * 1000), error=str(error))
            except Exception as error:
                state.update(checkedAt=int(time.time() * 1000), refreshAfter=int((time.time() + 60) * 1000), error="Usage is unavailable. Check the login on the proxy host.")
                print(f"{account_id}: {type(error).__name__}: {error}", flush=True)
            return self.view(account_id)


store = Store()
pool = ThreadPoolExecutor(max_workers=len(ACCOUNTS))


class Handler(BaseHTTPRequestHandler):
    def send(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def route(self, force):
        if self.headers.get("Tailscale-User-Login") != ALLOWED_LOGIN:
            return self.send(403, {"error": "forbidden"})
        path, _, query = self.path.partition("?")
        path = path.rstrip("/")
        probe = parse_qs(query).get("probe", ["fable"])[-1]
        if probe not in PROBES:
            return self.send(400, {"error": "unknown probe"})
        if path == "/v1/usage" and not force:
            return self.send(200, {"accounts": list(pool.map(store.get, BY_ID)), "generatedAt": int(time.time() * 1000)})
        if path == T3_HUB + "auth-files" and not force:
            return self.send(200, {"files": [{"id": a["name"], "auth_index": a["id"], "provider": a["provider"]} for a in ACCOUNTS if a["provider"] in T3_PROVIDERS and not turned_off(a)]})
        if path == T3_HUB + "api-call" and force:
            try:
                call = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 65536)))
            except ValueError:
                call = None
            if not isinstance(call, dict):
                return self.send(400, {"error": "invalid call"})
            return self.send(200, hub_call(call))
        if path.startswith("/v1/usage/") and path[len("/v1/usage/"):] in BY_ID:
            return self.send(200, store.get(path[len("/v1/usage/"):], force, probe))
        self.send(404, {"error": "not found"})

    def do_GET(self):
        self.route(False)

    def do_POST(self):
        self.route(True)

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
