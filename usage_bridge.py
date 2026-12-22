#!/usr/bin/env python3
"""Local, read-only Codex and Claude usage bridge for the Plasma widget."""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote


FIVE_HOURS = 300
WEEK = 10080
CODEX_DEFAULT_PATHS = (
    "~/.local/bin/codex",
    "~/.npm-global/bin/codex",
    "/usr/local/bin/codex",
    "/usr/bin/codex",
    "/usr/lib/chatgpt/resources/codex",
)
CLAUDE_DEFAULT_PATHS = (
    "~/.local/bin/claude",
    "~/.claude/local/claude",
    "~/.npm-global/bin/claude",
    "/usr/local/bin/claude",
    "/usr/bin/claude",
)
CLIENT_INFO = {"name": "kde_ai_usage_widget", "title": "AI usage widget", "version": "0.2.0"}
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_HEADERS = {"anthropic-beta": "oauth-2025-04-20", "User-Agent": "ai-usage-widget/0.2"}
CLAUDE_MIN_INTERVAL = 60
TOKEN_EXPIRY_MARGIN = 60
CLAUDE_REFRESH_ARGS = (
    "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
    # Leave no transcript, and skip the user's hooks and MCP servers.
    "--no-session-persistence", "--setting-sources", "", "--strict-mcp-config",
)
CLAUDE_AUTH_OVERRIDES = {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"}
# Together with stopping the process and the usage request, these stay within the client's 30 seconds.
CLAUDE_REFRESH_TIMEOUT = 12
CLAUDE_REFRESH_SAVE_WAIT = 5
CLAUDE_REFRESH_RETRY = 300


def runtime_socket() -> Path:
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/ai-usage-{os.getuid()}")
    directory = base / "ai-usage-widget"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        directory = Path(f"/tmp/ai-usage-{os.getuid()}")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise RuntimeError("Unsafe runtime directory permissions")
    return directory / "bridge.sock"


def _version_matches(path: str, pattern: str) -> bool:
    candidate = Path(path).expanduser()
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        return False
    try:
        result = subprocess.run(
            [str(candidate), "--version"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and re.search(pattern, result.stdout) is not None


def validate_binary(path: str) -> bool:
    return _version_matches(path, r"(?m)^codex-cli\s+\S+")


def validate_claude_binary(path: str) -> bool:
    return _version_matches(path, r"\(Claude Code\)")


PROVIDERS = {
    "codex": {"name": "codex", "default_paths": CODEX_DEFAULT_PATHS, "validator": validate_binary},
    "claude": {"name": "claude", "default_paths": CLAUDE_DEFAULT_PATHS, "validator": validate_claude_binary},
}


def resolve_binary(custom_path: str, validator=validate_binary, name: str = "codex",
                   default_paths=CODEX_DEFAULT_PATHS) -> str | None:
    if custom_path:
        return str(Path(custom_path).expanduser()) if validator(custom_path) else None
    candidates = [shutil.which(name), *(str(Path(p).expanduser()) for p in default_paths)]
    for candidate in candidates:
        if candidate and validator(candidate):
            return candidate
    return None


def classify_windows(result: dict) -> dict:
    limits = (result.get("rateLimitsByLimitId") or {}).get("codex") or result.get("rateLimits") or {}
    windows = {"five_hour": None, "weekly": None}
    for item in (limits.get("primary"), limits.get("secondary")):
        if not isinstance(item, dict):
            continue
        duration = item.get("windowDurationMins")
        key = "five_hour" if duration == FIVE_HOURS else "weekly" if duration == WEEK else None
        if key:
            used = max(0, min(100, int(item.get("usedPercent", 0))))
            windows[key] = {"remaining": 100 - used, "used": used, "resets_at": item.get("resetsAt")}
    return windows


def credentials_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home() / ".claude") / ".credentials.json"


def read_claude_token() -> tuple[str, float] | None:
    """Return (access token, expiry in epoch seconds), reading the file without modifying it."""
    try:
        data = json.loads(credentials_path().read_text())
    except (OSError, ValueError):
        return None
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    if not isinstance(oauth, dict) or not oauth.get("accessToken"):
        return None
    try:
        expires_at = int(oauth.get("expiresAt") or 0) / 1000
    except (TypeError, ValueError):
        expires_at = 0
    return str(oauth["accessToken"]), expires_at


def parse_timestamp(value) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def classify_claude(result: dict) -> dict:
    windows = {"five_hour": None, "weekly": None}
    for source, key in (("five_hour", "five_hour"), ("seven_day", "weekly")):
        item = result.get(source)
        if not isinstance(item, dict) or item.get("utilization") is None:
            continue
        used = max(0, min(100, round(float(item["utilization"]))))
        windows[key] = {"remaining": 100 - used, "used": used, "resets_at": parse_timestamp(item.get("resets_at"))}
    return windows


def fetch_claude_usage(token: str) -> dict:
    request = urllib.request.Request(
        CLAUDE_USAGE_URL, headers={**CLAUDE_HEADERS, "Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode())


def claude_token_is_fresh() -> bool:
    credentials = read_claude_token()
    return credentials is not None and credentials[1] - time.time() >= TOKEN_EXPIRY_MARGIN


def refresh_claude_login(binary: str) -> None:
    """Let Claude Code refresh its own OAuth token; the widget never writes credentials.

    `claude auth status` reports an expired token as signed in without refreshing it. Starting a
    session does refresh it, so start one, send only the initialize request (no prompt, so no plan
    usage), and wait for the new token to be saved.
    """
    # These would make Claude Code bypass the stored sign-in that needs refreshing.
    env = {key: value for key, value in os.environ.items() if key not in CLAUDE_AUTH_OVERRIDES}
    try:
        process = subprocess.Popen(
            [binary, *CLAUDE_REFRESH_ARGS], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0, env=env, cwd=runtime_socket().parent,
        )
    except (OSError, RuntimeError):
        return
    try:
        assert process.stdin is not None and process.stdout is not None
        request = {"type": "control_request", "request_id": "1", "request": {"subtype": "initialize"}}
        process.stdin.write((json.dumps(request) + "\n").encode())
        deadline = time.monotonic() + CLAUDE_REFRESH_TIMEOUT
        initialized = False
        buffer = b""
        while time.monotonic() < deadline and not (initialized and claude_token_is_fresh()):
            if not select.select([process.stdout], [], [], 0.2)[0]:
                continue
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                break
            *lines, buffer = (buffer + chunk).split(b"\n")
            if not initialized and any(b'"control_response"' in line for line in lines):
                initialized = True
                deadline = min(deadline, time.monotonic() + CLAUDE_REFRESH_SAVE_WAIT)
    except OSError:
        pass
    finally:
        stop_claude(process)


def stop_claude(process: subprocess.Popen) -> None:
    """Close stdin and let Claude Code exit by itself, so a token being saved is not lost."""
    for stop, timeout in ((None, 3), (process.terminate, 2), (process.kill, None)):
        if stop is not None:
            stop()
        try:
            process.communicate(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            continue


class CodexSession:
    def __init__(self, binary: str):
        self.binary = binary
        self.process = subprocess.Popen(
            [binary, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, start_new_session=True,
        )
        self.buffer = b""
        self.next_id = 1
        response = self.request("initialize", {"clientInfo": CLIENT_INFO}, timeout=10)
        if "error" in response:
            self.close()
            raise RuntimeError(str(response["error"].get("message", "Codex initialization failed")))
        self.send({"method": "initialized", "params": {}})

    def send(self, message: dict) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        self.process.stdin.flush()

    def request(self, method: str, params: dict | None = None, timeout: float = 10) -> dict:
        request_id = self.next_id
        self.next_id += 1
        message = {"id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        deadline = time.monotonic() + timeout
        assert self.process.stdout is not None
        fd = self.process.stdout.fileno()
        while time.monotonic() < deadline:
            if b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                try:
                    response = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if response.get("id") == request_id:
                    return response
                continue
            remaining = deadline - time.monotonic()
            if not select.select([fd], [], [], max(0, remaining))[0]:
                break
            chunk = os.read(fd, 65536)
            if not chunk:
                raise RuntimeError("Codex app server exited")
            self.buffer += chunk
        raise TimeoutError("Codex usage request timed out")

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()


class Bridge:
    def __init__(self):
        self.lock = threading.Lock()
        self.session: CodexSession | None = None
        self.cache: dict[tuple[str, str], tuple[float, dict]] = {}
        self.validation_cache: dict[tuple[str, str], tuple[tuple[int, int, int, int], bool]] = {}
        self.claude_refresh_after = 0.0
        self.last_access = time.monotonic()

    def cached_validation(self, path: str, validator=validate_binary) -> bool:
        candidate = Path(path).expanduser()
        try:
            stat = candidate.stat()
            signature = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except OSError:
            return False
        key = (validator.__name__, str(candidate))
        cached = self.validation_cache.get(key)
        if cached and cached[0] == signature:
            return cached[1]
        valid = validator(str(candidate))
        self.validation_cache[key] = (signature, valid)
        return valid

    def handle(self, request: dict) -> dict:
        with self.lock:
            self.last_access = time.monotonic()
            provider = request.get("provider") or "codex"
            spec = PROVIDERS.get(provider)
            if spec is None:
                return {"status": "error", "message": f"Unknown provider: {provider}", "five_hour": None, "weekly": None}
            path = request.get("path", "")
            if request.get("command") == "validate":
                return {"valid": not path or spec["validator"](path)}
            binary = resolve_binary(
                path, lambda p: self.cached_validation(p, spec["validator"]), spec["name"], spec["default_paths"]
            )
            if not binary:
                return {"status": "missing", "five_hour": None, "weekly": None}
            interval = max(1, int(request.get("interval_ms", 60000))) / 1000
            if provider == "claude":
                interval = max(interval, CLAUDE_MIN_INTERVAL)
            cached = self.cache.get((provider, binary))
            if cached and time.monotonic() - cached[0] < interval:
                return cached[1]
            fetch = self.fetch_claude if provider == "claude" else self.fetch_codex
            value = fetch(binary)
            if value.get("status") == "ok":
                self.cache[(provider, binary)] = (time.monotonic(), value)
            return value

    def fetch_codex(self, binary: str) -> dict:
        try:
            if self.session is None or self.session.binary != binary or self.session.process.poll() is not None:
                if self.session is not None:
                    self.session.close()
                self.session = CodexSession(binary)
            response = self.session.request("account/rateLimits/read", {"excludeResetCreditDetails": True})
            if "error" in response:
                message = str(response["error"].get("message", ""))
                if "authentication required" in message.lower():
                    return {"status": "auth", "five_hour": None, "weekly": None}
                raise RuntimeError(message or "Codex usage query failed")
            windows = classify_windows(response.get("result") or {})
            return {"status": "ok", "updated_at": int(time.time()), **windows}
        except (OSError, RuntimeError, TimeoutError, ValueError, BrokenPipeError) as exc:
            if self.session is not None:
                self.session.close()
                self.session = None
            return {"status": "error", "message": str(exc), "five_hour": None, "weekly": None}

    def fetch_claude(self, binary: str) -> dict:
        auth = {"status": "auth", "five_hour": None, "weekly": None}
        credentials = read_claude_token()
        if credentials and not claude_token_is_fresh() and time.monotonic() >= self.claude_refresh_after:
            refresh_claude_login(binary)
            credentials = read_claude_token()
            # A failed refresh is not repeated on every poll; a new sign-in is still picked up at once.
            self.claude_refresh_after = 0.0 if claude_token_is_fresh() else time.monotonic() + CLAUDE_REFRESH_RETRY
        if not credentials or credentials[1] - time.time() < 0:
            return auth
        try:
            result = fetch_claude_usage(credentials[0])
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return auth
            return {"status": "error", "message": f"Claude usage request failed: HTTP {exc.code}",
                    "five_hour": None, "weekly": None}
        except (OSError, ValueError, TimeoutError) as exc:
            return {"status": "error", "message": str(exc), "five_hour": None, "weekly": None}
        if not isinstance(result, dict):
            return {"status": "error", "message": "Unexpected Claude usage response", "five_hour": None, "weekly": None}
        return {"status": "ok", "updated_at": int(time.time()), **classify_claude(result)}


def serve() -> None:
    address = runtime_socket()
    owns_socket = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            try:
                server.bind(str(address))
            except OSError:
                return  # Another bridge won the startup race.
            owns_socket = True
            os.chmod(address, 0o600)
            server.listen(8)
            server.settimeout(10)
            bridge = Bridge()
            while time.monotonic() - bridge.last_access < 600:
                try:
                    connection, _ = server.accept()
                except socket.timeout:
                    continue
                with connection:
                    connection.settimeout(30)
                    try:
                        request = json.loads(connection.recv(65536).decode())
                        answer = bridge.handle(request)
                    except (OSError, ValueError, TypeError) as exc:
                        answer = {"status": "error", "message": str(exc)}
                    try:
                        connection.sendall((json.dumps(answer) + "\n").encode())
                    except OSError:
                        pass
            if bridge.session is not None:
                bridge.session.close()
    finally:
        if owns_socket:
            try:
                address.unlink()
            except FileNotFoundError:
                pass


def client_request(request: dict) -> dict:
    address = runtime_socket()
    for attempt in range(30):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(30)
                connection.connect(str(address))
                connection.sendall(json.dumps(request).encode())
                return json.loads(connection.recv(65536).decode())
        except (ConnectionRefusedError, FileNotFoundError):
            if attempt == 0:
                if address.exists():
                    address.unlink()
                subprocess.Popen(
                    [sys.executable, str(Path(__file__).resolve()), "serve"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            time.sleep(0.1)
        except OSError as exc:
            return {"status": "error", "message": str(exc)}
    return {"status": "error", "message": "Could not start the usage helper"}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("fetch", "validate", "serve"))
    parser.add_argument("--path-uri", default="")
    parser.add_argument("--interval-ms", type=int, default=60000)
    parser.add_argument("--provider", choices=tuple(PROVIDERS), default="codex")
    args = parser.parse_args()
    if args.command == "serve":
        serve()
    elif args.command == "validate":
        path = unquote(args.path_uri)
        print(json.dumps({"valid": not path or PROVIDERS[args.provider]["validator"](path)}))
    else:
        try:
            answer = client_request({
                "command": args.command,
                "provider": args.provider,
                "path": unquote(args.path_uri),
                "interval_ms": args.interval_ms,
            })
        except (OSError, RuntimeError) as exc:
            answer = {"status": "error", "message": str(exc)}
        print(json.dumps(answer))


if __name__ == "__main__":
    main()
