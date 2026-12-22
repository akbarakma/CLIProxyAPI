import json
import os
from pathlib import Path
import tempfile
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

directory = tempfile.TemporaryDirectory(prefix="cliproxyapi-usage-test-")
root = Path(directory.name)
(root / "accounts.json").write_text(json.dumps([{"id": "codex-alt", "provider": "codex", "label": "Codex (Alt)", "file": "codex.json"},
                                                  {"id": "antigravity-main", "provider": "antigravity", "label": "Antigravity (Main)", "plan": "pro", "profile": "prof-1"},
                                                  {"id": "unsupported-1", "provider": "other", "label": "Other"}]))
os.environ.update(USAGE_ALLOWED_LOGIN="owner@example.com", USAGE_ACCOUNTS=str(root / "accounts.json"))

import server  # noqa: E402


class AccountTests(unittest.TestCase):
    def test_accounts_without_a_usage_reader_are_left_out(self):
        self.assertEqual(list(server.BY_ID), ["codex-alt", "antigravity-main"])


class AntigravityTests(unittest.TestCase):
    payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini Neon",
                        "buckets": [
                            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 0.625, "reset_time": "2026-12-27T14:46:48Z"},
                            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 0.97, "reset_time": "2026-12-22T20:11:43Z"},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5",
                        "buckets": [
                            {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 1},
                            {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 1},
                        ],
                    },
                ]
            },
        },
    }

    def test_antigravity_orders_session_before_weekly_and_normalizes_groups(self):
        reading = server.antigravity_parse(self.payload, {"plan": "pro"})
        self.assertEqual(reading["plan"], "pro")
        self.assertEqual([w["id"] for w in reading["windows"]], ["gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly"])
        self.assertEqual([(w["group"], w["label"], w["durationMs"]) for w in reading["windows"]], [
            ("Gemini", "Session", 18000000),
            ("Gemini", "Weekly", 604800000),
            ("Claude & GPT", "Session", 18000000),
            ("Claude & GPT", "Weekly", 604800000),
        ])
        self.assertAlmostEqual(reading["windows"][0]["usedPercent"], 3.0)
        self.assertAlmostEqual(reading["windows"][1]["usedPercent"], 37.5)
        self.assertEqual(reading["windows"][0]["resetAt"], server.ms("2026-12-22T20:11:43Z"))
        self.assertIsNone(reading["windows"][2]["resetAt"])
        self.assertEqual([g["name"] for g in reading["groups"]], ["Gemini", "Claude & GPT"])

    def test_antigravity_runs_against_throwaway_token_copy_and_excludes_t3_hub(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tool_dir = base / "tool"
            binary = tool_dir / "versions" / "rel1" / "antigravity"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            (tool_dir / "active.json").write_text(json.dumps({"releaseId": "rel1"}))
            profiles = base / "profiles"
            token = profiles / "prof-1" / "antigravity-acp" / "antigravity-oauth-token"
            token.parent.mkdir(parents=True)
            token.write_text("original-token")
            seen = {}

            def fake_run(cmd, cwd, env, stdin, capture_output, text, timeout):
                copied = Path(env["HOME"]) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
                seen["home"] = env["HOME"]
                seen["copied_text"] = copied.read_text()
                copied.write_text("mutated-by-cli")
                return server.subprocess.CompletedProcess(cmd, 0, json.dumps(self.payload), "")

            with patch.object(server, "ANTIGRAVITY_TOOL_DIR", str(tool_dir)),                  patch.object(server, "ANTIGRAVITY_PROFILES_DIR", str(profiles)),                  patch.object(server.subprocess, "run", side_effect=fake_run):
                reading = server.antigravity_usage(server.BY_ID["antigravity-main"])
            self.assertEqual(seen["copied_text"], "original-token")
            self.assertEqual(token.read_text(), "original-token")
            self.assertFalse(Path(seen["home"]).exists())
            self.assertEqual(len(reading["windows"]), 4)
        self.assertEqual(server.hub_call({"auth_index": "antigravity-main", "method": "GET", "url": server.CLAUDE_USAGE_URL})["status_code"], 404)


class ClaudeTests(unittest.TestCase):
    account = {"plan": "pro", "fable_included_until": "2026-11-17T07:59:00Z"}
    login = {"access_token": "fixture-token"}
    now = 1794000000

    def usage(self, raw, account=None):
        with patch.object(server, "request", return_value=({}, raw)), patch.object(server.time, "time", return_value=self.now):
            return server.claude_usage(account or self.account, self.login)

    def test_scoped_fable_has_its_own_percentage_reset_and_optional_expiry(self):
        raw = {"five_hour": {"utilization": 20}, "seven_day": {"utilization": 35},
               "limits": [{"kind": "weekly_scoped", "percent": 64, "resets_at": "2026-11-14T15:00:00Z",
                           "scope": {"model": {"display_name": "Fable"}}}]}
        reading = self.usage(raw)
        self.assertEqual([w["label"] for w in reading["windows"]], ["Session", "Weekly", "Fable"])
        fable = reading["windows"][-1]
        self.assertEqual(fable["usedPercent"], 64)
        self.assertEqual(fable["resetAt"], server.ms("2026-11-14T15:00:00Z"))
        self.assertEqual(fable["expiresAt"], server.ms(self.account["fable_included_until"]))
        self.assertNotIn("expiresAt", self.usage(raw, {"plan": "max"})["windows"][-1])
        self.assertNotIn("resetGrants", reading)
        with_opus = self.usage({**raw, "seven_day_opus": {"utilization": 10}})
        self.assertEqual([w["label"] for w in with_opus["windows"][:3]], ["Session", "Weekly", "Fable"])

    def test_missing_or_expired_fable_preserves_the_shared_windows(self):
        raw = {"five_hour": {"utilization": 20}, "seven_day": {"utilization": 35},
               "limits": [{"kind": "weekly_scoped", "percent": 64, "scope": {"model": {"display_name": "Fable"}}}]}
        for limits in [None, [], [None], [{"kind": "weekly_scoped", "percent": None}]]:
            self.assertEqual(len(self.usage({**raw, "limits": limits})["windows"]), 2)
        with patch.object(server.time, "time", return_value=server.ms(self.account["fable_included_until"]) / 1000):
            self.assertIsNone(server.fable_window(self.account, 64, None))
            self.assertIsNotNone(server.fable_window({"plan": "max"}, 64, None))

    def test_reset_effects_distinguish_fable_from_full_even_when_both_types_are_full(self):
        shared = {"type": "full", "resets_left": 1, "ends_at": "2026-11-17T07:59:00Z", "usable_now": True}
        raw = {"cedar_ember": {"eligible": True, "grants": [
            {**shared, "id": "fable", "gives_back_weekly": True, "clears": ["five_hour", "seven_day_overage_included"]},
            {**shared, "id": "full", "clears": ["five_hour", "seven_day", "seven_day_overage_included"]},
            {**shared, "id": "spent", "resets_left": 0, "clears": ["seven_day"]},
            {**shared, "id": "paused", "paused": True, "clears": ["five_hour"]},
            {"id": "malformed", "resets_left": -1},
        ]}}
        grants = self.usage(raw)["resetGrants"]["grants"]
        self.assertEqual([g["label"] for g in grants], ["Fable reset", "Full reset", "Weekly reset", "Session reset"])
        self.assertEqual(grants[2]["remainingCount"], 0)
        self.assertTrue(grants[3]["paused"])
        self.assertNotIn("resetGrants", self.usage({"cedar_ember": {"eligible": False, "grants": []}}))
        self.assertEqual(self.usage({"cedar_ember": {"eligible": True, "grants": []}})["resetGrants"]["grants"], [])

    def test_setup_probe_reads_all_three_windows_including_zero_fable_usage(self):
        headers = {"anthropic-ratelimit-unified-5h-utilization": "0.03", "anthropic-ratelimit-unified-7d-utilization": "0.68",
                   "anthropic-ratelimit-unified-7d_oi-utilization": "0", "anthropic-ratelimit-unified-7d_oi-reset": "1794520800"}
        with patch.object(server, "request", return_value=(headers, {})) as request:
            reading = server.claude_probe({"plan": "max"}, self.login)
        self.assertEqual(request.call_args.args[2]["model"], "claude-fable-5-2")
        self.assertEqual(request.call_args.args[2]["max_tokens"], 1)
        self.assertEqual([w["usedPercent"] for w in reading["windows"]], [3, 68, 0])
        self.assertEqual(reading["windows"][-1]["resetAt"], 1794520800000)
        self.assertNotIn("resetGrants", reading)

    def test_haiku_probe_reads_session_and_weekly_without_a_fable_row(self):
        headers = {"anthropic-ratelimit-unified-5h-utilization": "0.06", "anthropic-ratelimit-unified-7d-utilization": "0.01"}
        with patch.object(server, "request", return_value=(headers, {})) as request:
            reading = server.claude_probe({"plan": "max"}, self.login, "haiku")
        self.assertEqual(request.call_args.args[2]["model"], "claude-haiku-5-5")
        self.assertEqual([w["label"] for w in reading["windows"]], ["Session", "Weekly"])

    def test_a_fable_refresh_inside_the_floor_is_not_served_a_haiku_reading(self):
        store = server.Store()
        server.BY_ID["andrew"] = {"id": "andrew", "provider": "claude", "name": "Andrew", "manual": True}
        store.states["andrew"] = {"reading": None, "fetchedAt": None, "checkedAt": None, "refreshAfter": 0, "error": None}
        store.locks["andrew"] = server.threading.Lock()
        reading = {"kind": "quota", "windows": [{"id": "five_hour"}]}
        try:
            with patch.object(server, "fetch", return_value=reading) as fetch:
                store.get("andrew", True, "haiku")
                store.get("andrew", True, "haiku")
                store.get("andrew", True, "fable")
                store.get("andrew", True, "fable")
                store.get("andrew")
            self.assertEqual([c.args[1] for c in fetch.call_args_list], ["haiku", "fable"])
        finally:
            del server.BY_ID["andrew"]

    def test_t3_probes_a_setup_account_only_when_its_fable_reading_is_stale(self):
        store = server.Store()
        server.BY_ID["claude-fallback"] = {"id": "claude-fallback", "provider": "claude", "name": "Claude (Fallback)", "manual": True}
        store.states["claude-fallback"] = {"reading": None, "fetchedAt": None, "checkedAt": None, "refreshAfter": 0, "error": None}
        store.locks["claude-fallback"] = server.threading.Lock()
        reading = {"kind": "quota", "windows": [{"id": "five_hour"}]}
        try:
            with patch.object(server, "fetch", return_value=reading) as fetch, patch.object(server.time, "time", return_value=self.now) as clock:
                store.get("claude-fallback", probe_when_stale=True)
                store.get("claude-fallback", probe_when_stale=True)
                self.assertEqual(fetch.call_count, 1)
                store.get("claude-fallback", True, "haiku")
                store.get("claude-fallback", probe_when_stale=True)
                self.assertEqual([c.args[1] for c in fetch.call_args_list], ["fable", "haiku", "fable"])
                clock.return_value += 61
                store.get("claude-fallback")
                self.assertEqual(fetch.call_count, 3)
                store.get("claude-fallback", probe_when_stale=True)
                self.assertEqual(fetch.call_count, 4)
        finally:
            del server.BY_ID["claude-fallback"]

    def test_the_t3_hub_answers_in_each_providers_own_format(self):
        session = {"id": "five_hour", "label": "Session", "usedPercent": 6.0, "durationMs": 18000000, "resetAt": 1797941400000}
        fable = {"id": "fable", "label": "Fable", "usedPercent": 48.0, "durationMs": 604800000, "resetAt": None}
        claude = {"provider": "claude", "reading": {"windows": [session, fable, {**fable, "expiresAt": 1}]}}
        self.assertEqual(server.provider_body(claude), {
            "five_hour": {"utilization": 6.0, "resets_at": "2026-12-22T12:10:00+00:00"},
            "limits": [{"kind": "weekly_scoped", "percent": 48.0, "resets_at": None, "scope": {"model": {"display_name": "Fable"}}}]})
        codex = {"provider": "codex", "reading": {"plan": "free", "windows": [{**session, "durationMs": 2592000000}]}}
        self.assertEqual(server.provider_body(codex), {"plan_type": "free", "rate_limit": {
            "primary_window": {"used_percent": 6.0, "reset_at": 1797941400, "limit_window_seconds": 2592000}}})

    def test_the_t3_hub_reads_usage_only_and_never_a_disabled_login(self):
        call = {"auth_index": "codex-alt", "method": "GET", "url": server.CODEX_USAGE_URL}
        view = {"provider": "codex", "reading": {"plan": "free", "windows": []}}
        with patch.object(server.store, "get", return_value=view) as get, patch.object(server, "turned_off", return_value=False) as off:
            self.assertEqual(server.hub_call(call)["status_code"], 200)
            for refused in [{"method": "POST"}, {"url": "https://chatgpt.com/other"}, {"url": server.CLAUDE_USAGE_URL}, {"auth_index": "nobody"}]:
                self.assertEqual(server.hub_call({**call, **refused})["status_code"], 404)
            off.return_value = True
            self.assertEqual(server.hub_call(call)["status_code"], 404)
            self.assertEqual(get.call_count, 1)

    def test_only_a_login_with_disabled_true_is_turned_off(self):
        login = root / "codex.json"
        with patch.object(server, "AUTH_DIR", str(root)):
            for text, expected in [('{"disabled": true}', True), ('{"disabled": false}', False), ("{}", False), ("{", False)]:
                login.write_text(text)
                self.assertIs(server.turned_off(server.BY_ID["codex-alt"]), expected)
            login.unlink()
            self.assertFalse(server.turned_off(server.BY_ID["codex-alt"]))

    def test_fable_429_still_returns_usage_but_an_unrelated_429_remains_an_error(self):
        headers = Message()
        for name, value in {"anthropic-ratelimit-unified-5h-utilization": "0.1",
                            "anthropic-ratelimit-unified-7d-utilization": "0.5",
                            "anthropic-ratelimit-unified-7d_oi-utilization": "1", "retry-after": "60"}.items():
            headers[name] = value
        error = urllib.error.HTTPError("https://api.anthropic.com/v1/messages", 429, "limited", headers, None)
        with patch.object(server.urllib.request, "urlopen", side_effect=error):
            reading = server.claude_probe({"plan": "max"}, self.login)
        self.assertEqual([w["usedPercent"] for w in reading["windows"]], [10, 50, 100])
        with patch.object(server, "request", side_effect=server.UsageError("limited", headers={"retry-after": "60"})):
            with self.assertRaises(server.UsageError):
                server.claude_probe({"plan": "max"}, self.login)


if __name__ == "__main__":
    unittest.main()
