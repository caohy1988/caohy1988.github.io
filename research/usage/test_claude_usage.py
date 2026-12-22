#!/usr/bin/env python3
"""Tests for the Claude card's `claude -p /usage` parser: every weekly line becomes a bar.

    python3 -m unittest test_claude_usage

Fake `/usage` text behind a patched subprocess.run. Never starts the real CLI and writes nothing.
"""
import subprocess
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collect_and_build as cab  # noqa: E402

# test_error_redaction.py replaces collectors with stubs at import time; keep the real one.
collect_claude = cab.collect_claude

NOW = datetime(2026, 12, 22, 12, 45, tzinfo=cab.PT)
WEEK = 7 * 86400
RESET = "Dec 22 at 2pm (America/Los_Angeles)"
RESET_AT = "2026-12-22T22:00:00Z"  # 2pm PST


class ClaudeUsageTests(unittest.TestCase):
    maxDiff = None

    def parse(self, text):
        done = subprocess.CompletedProcess(["claude"], 0, stdout=text, stderr="")
        with mock.patch.object(cab.subprocess, "run", return_value=done), \
                mock.patch.object(cab, "now_pt", return_value=NOW):
            return collect_claude()

    def assert_both_weekly_bars(self, seat):
        got = [(b["label"], b["used_percent"], b["reset"], b["reset_at"], b["window_seconds"])
               for b in seat["bars"]]
        self.assertEqual(got, [
            ("Current week (all models)", 78.0, RESET, RESET_AT, WEEK),
            ("Current week (Fable)", 100.0, RESET, RESET_AT, WEEK),
        ])
        self.assertTrue(seat["ok"])
        self.assertTrue(seat["fable_blocked"])

    def test_all_models_line_with_day_n_of_m_is_kept_next_to_fable(self):
        self.assert_both_weekly_bars(self.parse(
            "Current week (all models): 78% used · day 7 of 7 · resets Dec 22 at 2pm (America/Los_Angeles)\n"
            "Current week (Fable): 100% used · resets Dec 22 at 2pm (America/Los_Angeles)\n"
        ))

    def test_older_lines_without_day_n_of_m_still_parse(self):
        self.assert_both_weekly_bars(self.parse(
            "Current week (all models): 78% used · resets Dec 22 at 2pm (America/Los_Angeles)\n"
            "Current week (Fable): 100% used · resets Dec 22 at 2pm (America/Los_Angeles)\n"
        ))


if __name__ == "__main__":
    unittest.main()
