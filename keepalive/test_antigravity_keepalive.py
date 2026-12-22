import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

SCRIPT = Path(__file__).with_name("antigravity-keepalive.sh")
DATE = """#!/bin/bash
[ "$*" = +%s ] && exec echo $(( $(/usr/bin/date +%s) - SHIFT ))
exec /usr/bin/date "$@"
"""
CLI = """#!/bin/bash
cd "$FAKE"
grep -q good-login "$HOME/.gemini/antigravity-cli/antigravity-oauth-token" || { echo "not logged in" >&2; exit 1; }
echo refreshed > "$HOME/.gemini/antigravity-cli/antigravity-oauth-token.new"
now=$(date +%s); end=$(cat window)
if [ "$1" = usage ]; then
  reset=; [ "$end" -gt "$now" ] && reset=", \\"reset_time\\": \\"$(/usr/bin/date -u -d "@$end" +%FT%TZ)\\""
  echo "{\\"command\\": {\\"data\\": {\\"groups\\": [{\\"buckets\\": [{\\"id\\": \\"gemini-5h\\"$reset}]}]}}}"
else
  echo "$*" >> pings
  [ "$end" -gt "$now" ] || echo $((now + 18000)) > window
  echo '{"status": "SUCCESS", "response": "pong\\n"}'
fi
"""


class AntigravityKeepaliveTests(unittest.TestCase):
    def run_script(self, login="good-login", window_left=0, seconds_into_hour=1):
        folder = tempfile.TemporaryDirectory(prefix="antigravity-keepalive-test-")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        shift = (int(time.time()) - seconds_into_hour) % 3600
        now = int(time.time()) - shift
        for path, text in [("bin/date", DATE), ("tool/versions/r1/antigravity", CLI)]:
            (root / path).parent.mkdir(parents=True)
            (root / path).write_text(text)
            (root / path).chmod(0o755)
        (root / "tool/active.json").write_text('{"releaseId": "r1"}')
        (root / "window").write_text(str(now + window_left if window_left else 0))
        self.login = root / "login"
        if login:
            self.login.write_text(login)
        result = subprocess.run(["/bin/bash", str(SCRIPT)], timeout=60, env={
            "PATH": f"{root}/bin:{os.environ['PATH']}", "HOME": str(root), "FAKE": str(root), "SHIFT": str(shift),
            "ANTIGRAVITY_KEEPALIVE_LOGIN": str(self.login), "ANTIGRAVITY_KEEPALIVE_TOOL_DIR": str(root / "tool"),
            "ANTIGRAVITY_KEEPALIVE_STATE_DIR": str(root / "state"), "ANTIGRAVITY_KEEPALIVE_LOG": str(root / "log")})
        self.assertFalse((root / "state/home").exists(), "the login copy must not outlive the run")
        state = root / "state/state.json"
        pings = root / "pings"
        return (result.returncode, json.loads(state.read_text())["status"] if state.exists() else None,
                pings.read_text().splitlines() if pings.exists() else [])

    def test_a_ping_opens_a_window_with_the_cheapest_model_and_leaves_the_login_alone(self):
        code, status, pings = self.run_script()
        self.assertEqual((code, status, len(pings)), (0, "ok", 1))
        self.assertIn("--model gemini-4-hydrogen --effort low", pings[0])
        self.assertEqual(self.login.read_text(), "good-login")

    def test_a_window_that_ends_within_the_first_minute_is_renewed(self):
        self.assertEqual(self.run_script(window_left=4)[:2], (0, "ok"))

    def test_an_open_window_still_gets_its_hourly_ping(self):
        code, status, pings = self.run_script(window_left=7200)
        self.assertEqual((code, status, len(pings)), (0, "ok", 1))

    def test_a_missing_or_rejected_login_is_reported_as_an_error(self):
        for login in [None, "signed-out"]:
            self.assertEqual(self.run_script(login=login), (1, "error", []))

    def test_a_late_run_sends_nothing(self):
        self.assertEqual(self.run_script(seconds_into_hour=300), (0, None, []))


if __name__ == "__main__":
    unittest.main()
