#!/usr/bin/env python3
"""20-day closing breakout with an SMA20 exit for Alpaca Paper."""

import sys

from daily_common import highest_close, main, number, sma


BOT_ID = "breakout20"
PREFIX = "brk20-"
UNIVERSE = (
    "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA", "BRK.B", "JPM", "V",
    "MA", "UNH", "JNJ", "PG", "HD", "XOM", "CVX", "AVGO", "COST", "PEP", "KO", "ABBV",
    "MRK", "LLY", "WMT", "BAC", "CRM", "AMD", "NFLX", "ORCL", "ADBE", "CSCO", "ACN",
    "TMO", "ABT", "MCD", "DIS", "NKE", "CAT", "GE",
)


class Breakout20:
    description = __doc__
    bot_id = BOT_ID
    prefix = PREFIX
    universe = UNIVERSE
    market_filter = True

    @staticmethod
    def exit_signal(closes):
        average = sma(closes, 20)
        return "close_below_sma20" if average is not None and number(closes[-1]) < average else None

    @staticmethod
    def entry_signal(closes):
        previous_high = highest_close(closes)
        if previous_high is None or closes[-1] <= previous_high:
            return None
        return -(closes[-1] - previous_high) / previous_high

    @staticmethod
    def report_score(score):
        return -score


if __name__ == "__main__":
    sys.exit(main(Breakout20))
