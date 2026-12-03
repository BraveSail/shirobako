"""Exercise the real refresh wrapper without credentials or external services."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/yt-cookie/refresh-and-push.sh"


class RefreshSchedulerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        helpers = self.root / "scripts/yt-cookie"
        helpers.mkdir(parents=True)
        self.state = self.root / "state"
        self.state.mkdir()
        self.calls = self.root / "calls"
        self.calls.touch()
        self.guard = self.state / "refresh-block-until"
        for name, command in (("refresh_cookie.py", "refresh"), ("push_cookie_to_bot.py", "push")):
            (helpers / name).write_text(f'echo {command} >> "$CALLS"\nexit "${{{command.upper()}_RC:-0}}"\n')
        notify = helpers / "notify-refresh-failure.sh"
        notify.write_text('#!/bin/bash\necho notify >> "$CALLS"\n')
        notify.chmod(0o700)
        self.env = {"PATH": os.defpath, "REPO": str(self.root), "PY": "/bin/bash", "CALLS": str(self.calls),
                    "STATE_DIRECTORY": str(self.state), "YT_COOKIE_REFRESH_LOG": str(self.root / "refresh.log")}

    def run_refresh(self, *argv, **overrides):
        return subprocess.run(["/bin/bash", str(SCRIPT), *argv], env=self.env | overrides,
                              capture_output=True, text=True, timeout=5, check=False)

    def test_success_does_not_consume_failure_budget(self):
        for _ in range(4):
            self.assertEqual(self.run_refresh("--check-cooldown").returncode, 0)
            self.assertEqual(self.run_refresh().returncode, 0)
            self.assertFalse(self.guard.exists())
        self.assertEqual(self.calls.read_text().splitlines(), ["refresh", "push"] * 4)

    def test_each_failure_prevents_follow_up_until_cooldown_expires(self):
        for injected, expected in (({"REFRESH_RC": "7"}, ["refresh", "notify"]),
                                   ({"PUSH_RC": "9"}, ["refresh", "push", "notify"])):
            with self.subTest(injected=injected):
                self.calls.write_text("")
                self.assertEqual(self.run_refresh(**injected).returncode, 1)
                self.assertEqual(self.calls.read_text().splitlines(), expected)
                self.assertEqual(self.run_refresh("--check-cooldown").returncode, 1)
                self.assertNotEqual(self.run_refresh().returncode, 0)
                self.assertEqual(self.calls.read_text().splitlines(), expected)
                self.guard.write_text("1\n")  # An expired cooldown, without sleeping.
                self.assertEqual(self.run_refresh("--check-cooldown").returncode, 0)
                self.assertEqual(self.run_refresh().returncode, 0)
                self.assertFalse(self.guard.exists())

    def test_invalid_guard_fails_closed_without_contacting_upstream(self):
        self.guard.write_text("corrupted\n")
        self.assertEqual(self.run_refresh("--check-cooldown").returncode, 255)
        self.assertNotEqual(self.run_refresh().returncode, 0)
        self.assertEqual(self.calls.read_text(), "")
