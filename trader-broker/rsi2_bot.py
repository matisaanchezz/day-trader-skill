#!/usr/bin/env python3
"""RSI(2) daily mean-reversion bot for Alpaca Paper."""

import sys

from daily_common import main, number, rsi_wilder, sma


BOT_ID = "rsi2"
PREFIX = "rsi2-"
UNIVERSE = (
    "SPY", "QQQ", "IWM", "DIA", "XLK", "XLF", "XLE", "XLV", "XLI", "XLY",
    "XLP", "XLU", "XLB", "XLC", "XLRE", "AAPL", "MSFT", "NVDA", "AMZN", "META",
    "GOOGL", "TSLA", "JPM", "V", "MA", "UNH", "JNJ", "PG", "HD", "XOM",
)


class RSI2:
    description = __doc__
    bot_id = BOT_ID
    prefix = PREFIX
    universe = UNIVERSE
    market_filter = False

    @staticmethod
    def exit_signal(closes):
        average = sma(closes, 5)
        return "close_above_sma5" if average is not None and number(closes[-1]) > average else None

    @staticmethod
    def entry_signal(closes):
        if len(closes) < 201 or number(closes[-1]) <= sma(closes, 200):
            return None
        rsi = rsi_wilder(closes)
        return rsi if rsi < 10 else None

    @staticmethod
    def report_score(score):
        return score


if __name__ == "__main__":
    sys.exit(main(RSI2))
