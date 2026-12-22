"""Run the daily bots in order using the environment supplied by systemd."""

import argparse
from decimal import DecimalException
import os
from pathlib import Path
import subprocess
import sys

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from daily_common import AlpacaDailyClient, BotError, file_lock, number, require_paper_host


BOTS = (("rsi2_bot.py", "RSI2_ALLOCATION_PCT"),
        ("breakout20_bot.py", "BREAKOUT20_ALLOCATION_PCT"))


def allocation(key):
    try:
        value = number(os.environ.get(key, "0.50"))
        if 0 < value <= 1:
            return str(value)
    except (BotError, DecimalException):
        pass
    raise BotError(key + " must be a fraction greater than 0 and at most 1")


def stopped(switch):
    if os.path.lexists(switch):
        print("Kill switch active; skipping remaining bots.", flush=True)
        return True
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="force read-only Alpaca queries")
    parser.add_argument("--replay", type=Path, help="run both bots read-only against an offline fixture")
    args = parser.parse_args(argv)
    home = Path.home()
    switch = home / "STOP"
    try:
        if stopped(switch):
            return 0
        with file_lock(home / ".daily-bots.lock"):
            require_paper_host()
            mode = os.environ.get("DAILY_BOTS_MODE", "dry-run")
            if mode not in ("dry-run", "paper"):
                raise BotError("DAILY_BOTS_MODE must be dry-run or paper")
            allocations = [(bot, allocation(key)) for bot, key in BOTS]
            flags = ["--dry-run"]
            if args.replay is not None:
                flags += ["--replay", str(args.replay)]
            else:
                is_open = AlpacaDailyClient().clock()["is_open"]
                if type(is_open) is not bool:
                    raise BotError("invalid Alpaca market clock")
                if not is_open:
                    print("Alpaca market is closed; skipping both bots.", flush=True)
                    return 0
                if mode == "paper" and not args.dry_run:
                    flags = ["--paper"]

            for bot, fraction in allocations:
                if stopped(switch):
                    return 0
                print("Starting " + bot, flush=True)
                result = subprocess.run(
                    [sys.executable, "-B", "-u", str(APP_DIR / bot), "--allocation-pct", fraction, *flags],
                    check=False,
                )
                if result.returncode:
                    print("%s failed (status %s); stopping." % (bot, result.returncode), file=sys.stderr)
                    return 1
                print("Finished " + bot, flush=True)
        return 0
    except BotError as exc:
        print("Daily bots: " + str(exc), file=sys.stderr)
    except (KeyError, TypeError, OSError):
        print("Daily bots: invalid market clock or local I/O failure", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
