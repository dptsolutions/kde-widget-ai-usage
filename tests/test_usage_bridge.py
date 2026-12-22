import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import usage_bridge


class UsageReaderTests(unittest.TestCase):
    def test_windows_are_matched_by_duration_not_slot(self):
        result = {"rateLimitsByLimitId": {"codex": {
            "primary": {"usedPercent": 27, "windowDurationMins": 10080, "resetsAt": 200},
            "secondary": {"usedPercent": 76, "windowDurationMins": 300, "resetsAt": 100},
        }}}
        windows = usage_bridge.classify_windows(result)
        self.assertEqual(windows["five_hour"], {"remaining": 24, "used": 76, "resets_at": 100})
        self.assertEqual(windows["weekly"], {"remaining": 73, "used": 27, "resets_at": 200})

    def test_weekly_only_is_supported(self):
        windows = usage_bridge.classify_windows({"rateLimits": {
            "primary": {"usedPercent": 10, "windowDurationMins": 10080, "resetsAt": None},
            "secondary": None,
        }})
        self.assertIsNone(windows["five_hour"])
        self.assertEqual(windows["weekly"]["remaining"], 90)

    def test_binary_validation_rejects_other_programs(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "codex"
            script.write_text("#!/bin/sh\necho codex-cli 0.1.0\n")
            script.chmod(0o755)
            self.assertTrue(usage_bridge.validate_binary(str(script)))
            self.assertFalse(usage_bridge.validate_binary("/bin/ls"))
            self.assertFalse(usage_bridge.validate_binary(str(script) + "-missing"))

    def test_custom_path_never_falls_back(self):
        with patch.object(usage_bridge.shutil, "which", return_value="/valid/codex"):
            self.assertIsNone(usage_bridge.resolve_binary("/invalid/codex", lambda path: path == "/valid/codex"))

    def test_missing_binary_has_distinct_status(self):
        with patch.object(usage_bridge, "resolve_binary", return_value=None):
            result = usage_bridge.Bridge().handle({"command": "fetch", "path": ""})
        self.assertEqual(result["status"], "missing")

    def test_auth_failure_has_distinct_status(self):
        class FakeSession:
            binary = "/valid/codex"

            class process:
                @staticmethod
                def poll(): return None

            def request(self, *_args, **_kwargs):
                return {"error": {"message": "chatgpt authentication required to read rate limits"}}

        bridge = usage_bridge.Bridge()
        bridge.session = FakeSession()
        with patch.object(usage_bridge, "resolve_binary", return_value="/valid/codex"):
            result = bridge.handle({"command": "fetch", "path": ""})
        self.assertEqual(result["status"], "auth")


class FakeResponse(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *_args): self.close()


def http_error(code):
    return urllib.error.HTTPError(usage_bridge.CLAUDE_USAGE_URL, code, "error", {}, None)


CLAUDE_PAYLOAD = {
    "five_hour": {"utilization": 2.6, "resets_at": "2026-12-06T02:10:00.238658+00:00"},
    "seven_day": {"utilization": 41.0, "resets_at": "2026-12-11T00:00:00Z"},
    "seven_day_opus": None,
}


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        env = patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.directory.name})
        env.start()
        self.addCleanup(env.stop)
        self.real_resolve_binary = usage_bridge.resolve_binary
        resolver = patch.object(usage_bridge, "resolve_binary", return_value="/valid/claude")
        resolver.start()
        self.addCleanup(resolver.stop)

    def write_credentials(self, token="token-a", expires_in=3600):
        path = Path(self.directory.name) / ".credentials.json"
        path.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": token, "expiresAt": int((time.time() + expires_in) * 1000)}}))

    def fetch(self):
        return usage_bridge.Bridge().handle({"command": "fetch", "provider": "claude", "path": ""})

    def test_classify_rounds_and_parses_timestamps(self):
        windows = usage_bridge.classify_claude(CLAUDE_PAYLOAD)
        self.assertEqual(windows["five_hour"], {"remaining": 97, "used": 3, "resets_at": 1796523000})
        self.assertEqual(windows["weekly"], {"remaining": 59, "used": 41, "resets_at": 1796947200})

    def test_classify_handles_missing_windows_and_clamps(self):
        windows = usage_bridge.classify_claude({"five_hour": None, "seven_day": {"utilization": 120, "resets_at": None}})
        self.assertIsNone(windows["five_hour"])
        self.assertEqual(windows["weekly"], {"remaining": 0, "used": 100, "resets_at": None})

    def test_ok_response_sends_token(self):
        self.write_credentials()
        seen = {}

        def fake_urlopen(request, timeout):
            seen["auth"] = request.get_header("Authorization")
            seen["beta"] = request.get_header("Anthropic-beta")
            return FakeResponse(json.dumps(CLAUDE_PAYLOAD).encode())

        with patch.object(usage_bridge.urllib.request, "urlopen", fake_urlopen):
            result = self.fetch()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["weekly"]["remaining"], 59)
        self.assertEqual(seen, {"auth": "Bearer token-a", "beta": "oauth-2025-04-20"})

    def test_unauthorized_is_auth(self):
        self.write_credentials()
        with patch.object(usage_bridge.urllib.request, "urlopen", side_effect=http_error(401)):
            self.assertEqual(self.fetch()["status"], "auth")

    def test_rate_limited_is_error(self):
        self.write_credentials()
        with patch.object(usage_bridge.urllib.request, "urlopen", side_effect=http_error(429)):
            self.assertEqual(self.fetch()["status"], "error")

    def test_missing_credentials_is_auth(self):
        with patch.object(usage_bridge.urllib.request, "urlopen") as urlopen:
            self.assertEqual(self.fetch()["status"], "auth")
        urlopen.assert_not_called()

    def test_expired_token_asks_claude_code_to_refresh(self):
        self.write_credentials(expires_in=-10)
        with patch.object(usage_bridge, "refresh_claude_login",
                          side_effect=lambda _binary: self.write_credentials("token-b")) as refresh, \
                patch.object(usage_bridge, "fetch_claude_usage", return_value=CLAUDE_PAYLOAD) as fetch:
            result = self.fetch()
        refresh.assert_called_once_with("/valid/claude")
        fetch.assert_called_once_with("token-b")
        self.assertEqual(result["status"], "ok")

    def test_still_expired_after_refresh_is_auth(self):
        self.write_credentials(expires_in=-10)
        with patch.object(usage_bridge, "refresh_claude_login"), \
                patch.object(usage_bridge, "fetch_claude_usage") as fetch:
            self.assertEqual(self.fetch()["status"], "auth")
        fetch.assert_not_called()

    def test_failed_refresh_is_not_retried_on_every_poll(self):
        self.write_credentials(expires_in=-10)
        bridge = usage_bridge.Bridge()
        request = {"command": "fetch", "provider": "claude", "path": ""}
        with patch.object(usage_bridge, "refresh_claude_login") as refresh, \
                patch.object(usage_bridge, "fetch_claude_usage", return_value=CLAUDE_PAYLOAD):
            self.assertEqual(bridge.handle(request)["status"], "auth")
            self.assertEqual(bridge.handle(request)["status"], "auth")
            refresh.assert_called_once()
            bridge.claude_refresh_after = time.monotonic() - 1
            bridge.handle(request)
            self.assertEqual(refresh.call_count, 2)
            self.write_credentials("token-b")
            self.assertEqual(bridge.handle(request)["status"], "ok")

    def write_fake_claude(self, body):
        script = Path(self.directory.name) / "claude"
        script.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n"
                          "path = os.path.join(os.environ['CLAUDE_CONFIG_DIR'], '.credentials.json')\n" + body)
        script.chmod(0o755)
        return str(script)

    def test_refresh_sends_only_initialize_and_waits_for_saved_token(self):
        self.write_credentials(expires_in=-10)
        binary = self.write_fake_claude("""
request = json.loads(sys.stdin.readline())
print(json.dumps({"type": "control_response", "response": {"subtype": "success"}}), flush=True)
time.sleep(0.5)
with open(path, "w") as output:
    json.dump({"claudeAiOauth": {"accessToken": "token-b", "expiresAt": (time.time() + 3600) * 1000}}, output)
with open(path + ".log", "w") as output:
    json.dump({"request": request, "rest": sys.stdin.read(), "args": sys.argv[1:],
               "key": os.environ.get("ANTHROPIC_API_KEY")}, output)
""")
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}):
            usage_bridge.refresh_claude_login(binary)
        self.assertEqual(usage_bridge.read_claude_token()[0], "token-b")
        log = json.loads((Path(self.directory.name) / ".credentials.json.log").read_text())
        self.assertEqual(log["request"]["request"], {"subtype": "initialize"})
        self.assertEqual(log["rest"], "")
        self.assertEqual(log["args"], list(usage_bridge.CLAUDE_REFRESH_ARGS))
        self.assertIsNone(log["key"])

    def test_refresh_survives_broken_claude(self):
        self.write_credentials(expires_in=-10)
        usage_bridge.refresh_claude_login(str(Path(self.directory.name) / "missing"))
        usage_bridge.refresh_claude_login(self.write_fake_claude("sys.exit(1)\n"))
        with patch.object(usage_bridge, "CLAUDE_REFRESH_TIMEOUT", 0.5):
            usage_bridge.refresh_claude_login(self.write_fake_claude("sys.stdin.read()\n"))
        self.assertEqual(usage_bridge.read_claude_token()[0], "token-a")

    def test_short_interval_is_clamped_for_claude(self):
        self.write_credentials()
        bridge = usage_bridge.Bridge()
        request = {"command": "fetch", "provider": "claude", "path": "", "interval_ms": 1000}
        with patch.object(usage_bridge, "fetch_claude_usage", return_value=CLAUDE_PAYLOAD) as fetch:
            bridge.handle(request)
            bridge.handle(request)
        fetch.assert_called_once()

    def test_claude_binary_validation(self):
        script = Path(self.directory.name) / "claude"
        script.write_text("#!/bin/sh\necho '2.1.0 (Claude Code)'\n")
        script.chmod(0o755)
        self.assertTrue(usage_bridge.validate_claude_binary(str(script)))
        self.assertFalse(usage_bridge.validate_binary(str(script)))
        self.assertFalse(usage_bridge.validate_claude_binary("/bin/ls"))

    def test_custom_claude_path_never_falls_back(self):
        with patch.object(usage_bridge.shutil, "which", return_value="/valid/claude"):
            self.assertIsNone(self.real_resolve_binary(
                "/invalid/claude", lambda path: path == "/valid/claude", "claude", usage_bridge.CLAUDE_DEFAULT_PATHS))


if __name__ == "__main__":
    unittest.main()
