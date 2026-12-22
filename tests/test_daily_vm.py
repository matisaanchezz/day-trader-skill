"""Offline checks for the daily bots' standalone VM deployment."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from _load import ROOT, load


VM = Path(ROOT, "trader-broker", "vm")
FIXTURE = Path(ROOT, "tests", "fixtures", "trader-broker", "daily_replay.json")
with patch.object(sys, "path", sys.path.copy()):
    runner = load("trader-broker/vm", "run_daily")


class Runner(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        environment = patch.dict(os.environ, {"HOME": home.name}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        for stream in (redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            stream.__enter__()
            self.addCleanup(stream.__exit__, None, None, None)

    @patch.object(runner.AlpacaDailyClient, "clock", return_value={"is_open": True})
    @patch.object(runner.subprocess, "run")
    def test_paper_sequential_allocations_and_dry_run_override(self, run, clock):
        run.return_value.returncode = 0
        os.environ.update(DAILY_BOTS_MODE="paper", RSI2_ALLOCATION_PCT="0.25",
                          APCA_API_KEY_ID="fake-key", APCA_API_SECRET_KEY="fake-secret")
        self.assertEqual(runner.main([]), 0)
        calls = [call.args[0][3:] for call in run.call_args_list]
        self.assertEqual([(Path(cmd[0]).name, *cmd[1:]) for cmd in calls], [
            ("rsi2_bot.py", "--allocation-pct", "0.25", "--paper"),
            ("breakout20_bot.py", "--allocation-pct", "0.50", "--paper"),
        ])
        run.reset_mock()
        self.assertEqual(runner.main(["--dry-run"]), 0)
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["--dry-run"] * 2)
        self.assertEqual(clock.call_count, 2)

    @patch.object(runner.AlpacaDailyClient, "clock", return_value={"is_open": False})
    @patch.object(runner.subprocess, "run")
    def test_closed_market_skips_bots(self, run, clock):
        os.environ.update(DAILY_BOTS_MODE="paper", APCA_API_KEY_ID="fake-key", APCA_API_SECRET_KEY="fake-secret")
        self.assertEqual(runner.main([]), 0)
        clock.assert_called_once()
        run.assert_not_called()

    @patch.object(runner.subprocess, "run")
    def test_kill_switch_and_overlapping_run(self, run):
        switch = self.home / "STOP"
        switch.touch()
        self.assertEqual(runner.main([]), 0)
        switch.unlink()
        with runner.file_lock(self.home / ".daily-bots.lock"):
            self.assertNotEqual(runner.main([]), 0)
        run.assert_not_called()

    @patch.object(runner.subprocess, "run")
    def test_stops_before_second_bot_if_switch_appears(self, run):
        def start_first(*args, **kwargs):
            (self.home / "STOP").touch()
            return subprocess.CompletedProcess(args, 0)

        run.side_effect = start_first
        self.assertEqual(runner.main(["--replay", str(FIXTURE)]), 0)
        run.assert_called_once()

    @patch.object(runner.subprocess, "run")
    def test_failure_does_not_start_second_bot(self, run):
        run.return_value.returncode = 1
        self.assertNotEqual(runner.main(["--replay", str(FIXTURE)]), 0)
        run.assert_called_once()

    @patch.object(runner.AlpacaDailyClient, "clock")
    @patch.object(runner.subprocess, "run")
    def test_rejects_live_and_invalid_configuration_before_network(self, run, clock):
        for key, value in (("APCA_API_BASE_URL", "https://api.alpaca.markets"),
                           ("DAILY_BOTS_MODE", "live"), ("BREAKOUT20_ALLOCATION_PCT", "NaN")):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                self.assertNotEqual(runner.main([]), 0)
        clock.assert_not_called()
        run.assert_not_called()


class Installer(unittest.TestCase):
    def test_staged_install_can_replay_and_preserves_configuration_on_reinstall(self):
        with TemporaryDirectory(prefix="daily bots ") as stage:
            root = Path(stage)
            install = ["bash", str(VM / "install.sh"), "--root", stage]
            result = subprocess.run(install, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            config = root / "etc/day-trader-daily/alpaca.env"
            example = config.read_text()
            self.assertIn("APCA_API_BASE_URL=https://paper-api.alpaca.markets", example)
            self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
            customized = example + "# local setting\n"
            config.write_text(customized)
            result = subprocess.run(install, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(config.read_text(), customized)
            self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)

            units = root / "etc/systemd/system"
            self.assertTrue((units / "day-trader-daily.service").is_file())
            self.assertIn("OnCalendar=Mon..Fri 09:32 America/New_York",
                          (units / "day-trader-daily.timer").read_text())
            result = subprocess.run(
                [sys.executable, "-B", str(root / "opt/day-trader-daily/vm/run_daily.py"),
                 "--replay", str(FIXTURE)],
                env={"HOME": stage, "DAILY_BOTS_MODE": "paper"}, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Finished rsi2_bot.py\nStarting breakout20_bot.py", result.stdout)
            self.assertIn("Finished breakout20_bot.py", result.stdout)
