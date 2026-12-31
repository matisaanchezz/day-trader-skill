"""Unit and deterministic replay tests for the daily swing bots."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from decimal import Decimal
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from _load import ROOT


BROKER = Path(ROOT, "trader-broker")
FIXTURE = Path(ROOT, "tests", "fixtures", "trader-broker", "daily_replay.json")
with patch.object(sys, "path", [str(BROKER)] + sys.path):
    import daily_common as daily
    from breakout20_bot import Breakout20
    from rsi2_bot import RSI2


class Indicators(unittest.TestCase):
    def test_sma_and_previous_high(self):
        self.assertEqual(daily.sma([100, 1, 2, 3], 3), 2)
        self.assertEqual(daily.highest_close([100, 1, 3, 2, 99], 3), 3)
        self.assertIsNone(daily.sma([], 2))
        self.assertIsNone(daily.highest_close([1, 2], 2))

    def test_wilder_rsi(self):
        self.assertAlmostEqual(daily.rsi_wilder([9, 11, 10, 12]), 85.714285714)
        self.assertEqual(daily.rsi_wilder([1, 2, 3]), 100)
        self.assertEqual(daily.rsi_wilder([3, 2, 1]), 0)
        self.assertEqual(daily.rsi_wilder([2, 2, 2]), 50)
        self.assertIsNone(daily.rsi_wilder([1, 2]))

    def test_wilder_atr_includes_gaps(self):
        bars = [{"h": h, "l": l, "c": c} for h, l, c in
                [(10, 8, 9), (15, 12, 14), (14, 10, 12), (14, 11, 13)]]
        self.assertIsNone(daily.atr_wilder(bars[:2], 2))
        self.assertEqual(daily.atr_wilder(bars, 2), 4)


class Allocation(unittest.TestCase):
    def test_use_current_equity_not_cash_and_subtract_deployed(self):
        account = {"equity": "100000", "cash": "45000", "non_marginable_buying_power": "60000"}
        self.assertEqual(daily.compute_allocation(account, "0.5", Decimal("10000")), (100000, 50000, 40000))
        account["equity"] = "120000"
        self.assertEqual(daily.compute_allocation(account, "0.5", Decimal("0")), (120000, 60000, 45000))
        account["non_marginable_buying_power"] = "0"
        self.assertEqual(daily.compute_allocation(account, "0.5", Decimal(0))[-1], 0)

    def test_risk_and_cash_caps(self):
        self.assertEqual(daily.size_position(100, 97, 5000, 5000), 16)
        self.assertEqual(daily.size_position(100, 97, 5000, 399), 3)
        self.assertEqual(daily.size_position(100, 97, 5000, 99), 0)
        for stop, risk in [(100, ".01"), (0, ".01"), (98, ".01001"), (98, "0"), (98, "NaN")]:
            with self.subTest(stop=stop, risk=risk), self.assertRaises(daily.BotError):
                daily.size_position(100, stop, 5000, 5000, risk)


class Client(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"APCA_API_KEY_ID": "test", "APCA_API_SECRET_KEY": "test"}, clear=True)
        self.addCleanup(env.stop)
        env.start()

    def test_refuse_live_or_malformed_host(self):
        for host in ("", "https://api.alpaca.markets", daily.PAPER + ":443", daily.PAPER + "?@example.com"):
            with self.subTest(host=host), patch.dict(os.environ, {"APCA_API_BASE_URL": host}):
                with self.assertRaisesRegex(daily.BotError, "APCA_API_BASE_URL"):
                    daily.AlpacaDailyClient()
        with patch.dict(os.environ, {"APCA_API_BASE_URL": daily.PAPER + "/"}):
            broker = daily.AlpacaDailyClient(paper=True, dry_run=False)
            with self.assertRaisesRegex(daily.BotError, "unsupported Alpaca host"):
                broker.request("https://api.alpaca.markets", "/v2/orders", method="POST")
            with self.assertRaisesRegex(daily.BotError, "writes require"):
                broker.request(daily.DATA, "/v2/orders", method="POST")

    def test_dry_run_writes_never_reach_http(self):
        for paper, dry_run in [(True, True), (False, False), (False, True)]:
            broker = daily.AlpacaDailyClient(paper=paper, dry_run=dry_run)
            broker.opener = Mock()
            for fn, args in [(broker.submit_oto_buy, ("id", "SPY", 3, 40, 50)),
                             (broker.submit_market_sell, ("id", "SPY", 3)), (broker.cancel, ("id",))]:
                with self.assertRaisesRegex(daily.BotError, "writes require"):
                    fn(*args)
            broker.opener.open.assert_not_called()
        self.assertIsNone(daily.NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.example"))

    def test_oto_payload_has_gtc_stop_and_caps_fill_price(self):
        broker = daily.AlpacaDailyClient(paper=True, dry_run=False)
        broker.request = Mock()
        broker.submit_oto_buy("rsi2-test", "QQQ", 3, Decimal("90.21"), Decimal("92.30"))
        broker.request.assert_called_once_with(daily.PAPER, "/v2/orders", method="POST",
                                              payload={"client_order_id": "rsi2-test", "side": "buy",
                                                       "symbol": "QQQ", "qty": "3", "order_class": "oto",
                                                       "time_in_force": "gtc", "type": "limit",
                                                       "limit_price": "92.30", "stop_loss": {"stop_price": "90.21"}})

    def test_only_definitive_order_errors_are_rejections(self):
        broker = daily.AlpacaDailyClient(paper=True, dry_run=False)
        broker.opener = Mock()
        for status, message, expected in [(422, "invalid stop price", daily.OrderRejected),
                                          (422, "client_order_id must be unique", daily.BotError),
                                          (500, "internal error", daily.BotError)]:
            raw = json.dumps({"code": status * 100000, "message": message}).encode()
            broker.opener.open.side_effect = HTTPError(daily.PAPER, status, "", {}, BytesIO(raw))
            with self.assertRaises(expected) as caught:
                broker.submit_market_sell("test", "QQQ", 1)
            self.assertIs(type(caught.exception), expected)

    def test_daily_bars_pages_use_split_adjustment_and_configured_feed(self):
        broker = daily.AlpacaDailyClient(feed="sip")
        calls = []

        def respond(host, path, params):
            calls.append((host, path, dict(params)))
            return {"bars": [len(calls)], "next_page_token": "next" if len(calls) == 1 else None}

        broker.request = respond
        self.assertEqual(broker.daily_bars("BRK.B", "2024-01-01", "2024-12-31"), [1, 2])
        self.assertEqual(calls[0], (daily.DATA, "/v2/stocks/BRK.B/bars",
                                   {"timeframe": "1Day", "adjustment": "split", "feed": "sip",
                                    "start": "2024-01-01", "end": "2024-12-31"}))
        self.assertEqual(calls[1][2]["page_token"], "next")


class MutableBroker(daily.ReplayBroker):
    def __init__(self, doc):
        super().__init__(doc)
        self.writes = []
        self.stop_wins_race = False
        self.partial_fill_on_submit = False

    def submit_oto_buy(self, client_id, symbol, qty, stop_price, limit_price):
        order = {"id": client_id, "client_order_id": client_id, "symbol": symbol, "side": "buy",
                 "type": "limit", "limit_price": str(limit_price), "status": "new",
                 "qty": str(qty), "filled_qty": "0", "submitted_at": self.doc["clock"]["timestamp"]}
        self.doc["orders"].append(order)
        self.writes.append(("buy", symbol))
        if self.partial_fill_on_submit:
            order.update(status="partially_filled", filled_qty="2", filled_avg_price=str(limit_price))
            self.doc["positions"].append({"symbol": symbol, "qty": "2", "side": "long",
                                          "market_value": str(2 * limit_price)})
        return order

    def submit_market_sell(self, client_id, symbol, qty):
        self.writes.append(("sell", symbol))
        order = {"id": client_id, "client_order_id": client_id, "symbol": symbol, "side": "sell",
                 "status": "new", "qty": str(qty), "filled_qty": "0",
                 "submitted_at": self.doc["clock"]["timestamp"]}
        self.doc["orders"].append(order)
        return order

    def cancel(self, order_id):
        order = self.lookup(None, order_id)
        self.writes.append(("cancel", order_id))
        order["status"] = "canceled"
        if self.stop_wins_race and order["side"] == "sell":
            order.update(status="filled", filled_qty=order["qty"])
            self.doc["positions"] = [p for p in self.positions() if p["symbol"] != order["symbol"]]


class DailyBots(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def setUp(self):
        self.broker = MutableBroker(deepcopy(self.fixture))
        self.events = []
        self.now = 0
        for name, fake in (("sleep", self.advance), ("monotonic", lambda: self.now)):
            clock = patch.object(daily.time, name, side_effect=fake)
            clock.start()
            self.addCleanup(clock.stop)

    def advance(self, seconds):
        self.now += seconds

    def run_strategy(self, strategy, paper=False, symbols=None, reservations=None):
        ledger = self.ledger(strategy)
        options = SimpleNamespace(paper=paper, symbols=symbols or strategy.universe,
                                  allocation_pct=Decimal(".50"), risk_pct=Decimal(".01"))
        runner = daily.DailyRun(self.broker, ledger, reservations or daily.EntryReservations(),
                                strategy, options, lambda event, **fields: self.events.append((event, fields)))
        runner.run()
        return ledger

    def ledger(self, strategy):
        return daily.BotLedger(None, strategy.bot_id, strategy.prefix,
                               seed=deepcopy(self.fixture["ledgers"][strategy.bot_id]))

    def events_for(self, event):
        return [fields for name, fields in self.events if name == event]

    def test_rsi2_entry_exit_and_shared_account_collision(self):
        self.run_strategy(RSI2)
        self.assertEqual(self.broker.writes, [])
        self.assertEqual([x["symbol"] for x in self.events_for("plan_exit")], ["AAPL"])
        [entry] = self.events_for("plan_entry")
        self.assertEqual(entry["symbol"], "QQQ")
        self.assertEqual(entry["entry_price"], "146.90")
        self.assertLess(entry["score"], 10)
        self.assertLessEqual(Decimal(entry["planned_risk"]), 500)

    def test_breakout_exit_and_ignores_held_and_pending_symbols(self):
        self.run_strategy(Breakout20)
        self.assertEqual(self.broker.writes, [])
        self.assertEqual([x["symbol"] for x in self.events_for("plan_exit")], ["NVDA"])
        [entry] = self.events_for("plan_entry")
        self.assertEqual(entry["symbol"], "MSFT")
        self.assertGreater(entry["score"], 0)
        self.assertLessEqual(Decimal(entry["planned_risk"]), 500)

    def test_breakout_market_filter_blocks_entries_but_not_exits(self):
        self.broker.doc["bars"]["SPY"][-2].update(c=100, l=99, h=101)
        self.run_strategy(Breakout20)
        self.assertEqual(self.events_for("market_filter_blocked"), [{"symbol": "SPY"}])
        self.assertEqual(len(self.events_for("plan_exit")), 1)
        self.assertEqual(self.events_for("plan_entry"), [])

    def test_empty_or_stale_history_and_strict_thresholds(self):
        self.broker.doc["bars"]["QQQ"].pop(-2)
        self.run_strategy(RSI2)
        self.assertEqual(self.events_for("plan_entry"), [])
        self.assertIsNone(RSI2.entry_signal([100] * 200 + [99]))
        self.assertIsNone(RSI2.entry_signal([100] * 200 + [110]))
        self.assertIsNone(Breakout20.entry_signal([120] * 21))
        self.assertIsNone(RSI2.exit_signal([100] * 5))
        self.assertIsNone(Breakout20.exit_signal([100] * 20))

    def test_decimal_moving_average_ties_do_not_trigger_signals(self):
        self.assertEqual(daily.sma([10.09] * 200, 200), Decimal("10.09"))
        self.assertIsNone(RSI2.exit_signal([10.09] * 5))
        self.assertIsNone(Breakout20.exit_signal([10.03] * 20))
        for bar in self.broker.doc["bars"]["SPY"]:
            bar.update(c=10.09, l=10, h=11)
        self.run_strategy(Breakout20)
        self.assertEqual(self.events_for("market_filter_blocked"), [{"symbol": "SPY"}])

    def test_open_quote_required_for_open_sizing(self):
        self.broker.doc["quotes"]["QQQ"]["t"] = "2025-11-18T14:29:59Z"
        self.run_strategy(RSI2)
        self.assertEqual(self.events_for("missing_open_quote"), [{"symbol": "QQQ"}])
        self.assertEqual(self.events_for("plan_entry"), [])

    def test_entry_limit_is_buffered_above_ask_and_sized_on_the_limit(self):
        self.broker.doc["quotes"]["QQQ"]["ap"] = 146.75
        self.run_strategy(RSI2)
        [entry] = self.events_for("plan_entry")
        limit, stop = Decimal(entry["entry_price"]), Decimal(entry["stop_price"])
        self.assertEqual(limit, Decimal("146.90"))
        self.assertEqual(entry["qty"], daily.size_position(limit, stop, 50000, 50000))
        self.assertLessEqual(entry["qty"] * (limit - stop), 500)

    def test_ask_at_or_below_stop_is_rejected_despite_the_buffer(self):
        for ask in (142.03, 141.90):
            with self.subTest(ask=ask):
                self.broker, self.events = MutableBroker(deepcopy(self.fixture)), []
                self.broker.doc["quotes"]["QQQ"]["ap"] = ask
                self.run_strategy(RSI2, paper=True, symbols=("QQQ",))
                self.assertNotIn(("buy", "QQQ"), self.broker.writes)
                self.assertEqual(self.events_for("submitted_entry"), [])

    def fill_on_poll(self, polls, error_first=False):
        lookup = self.broker.lookup
        seen = []

        def delayed(client_id, order_id=None):
            order = lookup(client_id, order_id)
            if order and order["side"] == "buy" and order["symbol"] == "QQQ" and order["status"] == "new":
                seen.append(client_id)
                if error_first and len(seen) == 1:
                    raise daily.BotError("GET failed")
                if len(seen) == polls:
                    qty, price = order["qty"], order["limit_price"]
                    order.update(status="filled", filled_qty=qty, filled_avg_price=price,
                                 legs=[{"id": client_id + "-stop", "symbol": "QQQ", "side": "sell",
                                        "type": "stop", "status": "held", "qty": qty, "filled_qty": "0"}])
                    self.broker.doc["positions"].append({"symbol": "QQQ", "side": "long", "qty": qty,
                                                         "market_value": str(int(qty) * Decimal(price))})
            return order

        return patch.object(self.broker, "lookup", side_effect=delayed)

    def test_slow_fill_within_wait_window_is_kept(self):
        with self.fill_on_poll(daily.FILL_WAIT_SECONDS):
            ledger = self.run_strategy(RSI2, paper=True)
        parent = self.broker.doc["orders"][-1]
        self.assertEqual(parent["status"], "filled")
        self.assertNotIn(("cancel", parent["id"]), self.broker.writes)
        self.assertEqual(ledger.positions["QQQ"]["qty"], parent["qty"])
        self.assertEqual(daily.time.sleep.call_count, daily.FILL_WAIT_SECONDS)

    def test_failed_status_poll_does_not_abandon_the_entry(self):
        with self.fill_on_poll(3, error_first=True):
            ledger = self.run_strategy(RSI2, paper=True)
        self.assertEqual(ledger.positions["QQQ"]["qty"], self.broker.doc["orders"][-1]["qty"])
        self.assertEqual(daily.time.sleep.call_count, 3)

    def test_unfilled_entry_is_canceled_after_the_wait_window(self):
        ledger = self.run_strategy(RSI2, paper=True)
        parent = self.broker.doc["orders"][-1]
        self.assertEqual(daily.time.sleep.call_count, daily.FILL_WAIT_SECONDS)
        self.assertIn(("cancel", parent["id"]), self.broker.writes)
        self.assertNotIn("QQQ", ledger.positions)

    def test_slow_status_polls_count_against_the_wait_window(self):
        lookup = self.broker.lookup

        def slow(client_id, order_id=None):
            order = lookup(client_id, order_id)
            if order and order["side"] == "buy" and order["status"] == "new":
                self.advance(9)
            return order

        with patch.object(self.broker, "lookup", side_effect=slow):
            self.run_strategy(RSI2, paper=True, symbols=("QQQ",))
        self.assertEqual(daily.time.sleep.call_count, 3)
        self.assertIn(("cancel", self.broker.doc["orders"][-1]["id"]), self.broker.writes)

    def test_before_open_no_order_writes(self):
        self.broker.doc["clock"].update(is_open=False, timestamp="2025-11-18T08:59:00-05:00")
        self.run_strategy(RSI2, paper=True)
        self.assertEqual(self.broker.writes, [])
        self.assertEqual(self.events_for("entry_window_closed"), [{}])

    def test_entry_scan_crossing_cutoff_never_submits(self):
        reservations = daily.EntryReservations()
        opening = self.broker.clock()
        cutoff = dict(opening, timestamp="2025-11-18T10:00:00-05:00")
        with patch.object(self.broker, "clock", side_effect=[opening, cutoff]):
            ledger = self.run_strategy(RSI2, paper=True, reservations=reservations)
        self.assertNotIn(("buy", "QQQ"), self.broker.writes)
        self.assertEqual(self.events_for("entry_window_closed"), [{}])
        self.assertEqual(reservations.pending, {})
        self.assertNotIn("QQQ", ledger.positions)

    def test_exits_only_own_leg_and_symbol_in_write_path(self):
        self.run_strategy(RSI2, paper=True)
        qqq = self.broker.doc["orders"][-1]
        self.assertEqual(self.broker.writes,
                         [("cancel", "rsi2-leg"), ("sell", "AAPL"), ("buy", "QQQ"), ("cancel", qqq["id"])])
        self.run_strategy(Breakout20, paper=True, symbols=("META", "NVDA", "AAPL", "MSFT"))
        msft = self.broker.doc["orders"][-1]
        self.assertEqual(self.broker.writes[-4:],
                         [("cancel", "breakout20-leg"), ("sell", "NVDA"), ("buy", "MSFT"), ("cancel", msft["id"])])

    def test_new_partial_buy_cancels_remainder_and_sells_only_filled_shares(self):
        self.broker.partial_fill_on_submit = True
        self.run_strategy(RSI2, paper=True)
        parent, exit_order = self.broker.doc["orders"][-2:]
        self.assertEqual(self.broker.writes[-3:], [("buy", "QQQ"), ("cancel", parent["id"]), ("sell", "QQQ")])
        self.assertEqual(parent["status"], "canceled")
        self.assertEqual(exit_order["qty"], "2")

    def test_full_size_held_stop_on_filled_parent_needs_no_emergency_exit(self):
        self.broker.doc["orders"][0]["legs"][0]["status"] = "held"
        self.broker.doc["bars"]["AAPL"][-2].update(c=180, l=179)
        self.run_strategy(RSI2, paper=True)
        self.assertNotIn(("cancel", "rsi2-leg"), self.broker.writes)
        self.assertNotIn(("sell", "AAPL"), self.broker.writes)

    def test_fresh_meta_fill_keeps_activating_oto_stop(self):
        parent = {"id": "meta-entry", "client_order_id": "rsi2-entry-meta", "symbol": "META",
                  "order_class": "oto", "side": "buy", "type": "limit", "status": "filled",
                  "qty": "11", "filled_qty": "11", "filled_avg_price": "701.86", "limit_price": "703.83",
                  "submitted_at": "2026-12-31T14:35:46Z"}
        stop = {"id": "meta-stop", "client_order_id": "alpaca-leg", "symbol": "META",
                "order_class": "oto", "side": "sell", "type": "stop", "status": "pending_new",
                "qty": "11", "filled_qty": "0", "stop_price": "662.30"}
        parent["legs"] = [stop]
        self.broker.doc.update(
            orders=[parent],
            positions=[{"symbol": "META", "qty": "11", "side": "long", "market_value": "7720.46"}],
            clock={"timestamp": "2026-12-31T14:36:01Z", "is_open": True},
            calendar=[{"date": "2026-12-30", "open": "09:30"}, {"date": "2026-12-31", "open": "09:30"}],
            bars={"META": [
                {"t": "2026-12-%sT05:00:00Z" % day, "h": close, "l": close, "c": close}
                for day, close in zip((23, 24, 28, 29, 30), (730.28, 737.59, 728.8, 722.1, 705.54))
            ]})
        ledger = daily.BotLedger(None, RSI2.bot_id, RSI2.prefix, seed={
            "account_id": self.broker.account()["id"],
            "positions": {"META": {"entry_client_id": parent["client_order_id"], "entry_order_id": parent["id"],
                                   "entry_date": "2026-12-31", "entry_price": "703.83", "stop_price": "662.30",
                                   "stop_order_id": stop["id"], "qty": "11"}}})
        runner = daily.DailyRun(self.broker, ledger, daily.EntryReservations(), RSI2, SimpleNamespace(paper=True),
                                lambda event, **fields: self.events.append((event, fields)))
        runner.load_session()

        def cancel_stop(order_id):
            self.broker.writes.append(("cancel", order_id))
            stop["status"] = "pending_cancel"

        for status in ("held", "pending_new", "new"):
            with self.subTest(status=status), patch.object(self.broker, "cancel", side_effect=cancel_stop):
                stop["status"] = status
                self.events.clear()
                self.broker.writes.clear()
                runner.reconcile()
                runner.exits(("META",), cancel_remaining=True)
                self.assertEqual(self.events_for("stop_cancel_pending"), [])
                self.assertEqual(self.broker.writes, [])
                self.assertEqual(stop["status"], status)
                self.assertEqual(ledger.positions["META"]["qty"], "11")

    def replacement_stop(self):
        attached = self.broker.doc["orders"][0]["legs"][0]
        attached.update(status="canceled")
        stop = dict(attached, id="replacement-stop", client_order_id="rsi2-stop-recovery",
                    status="new", time_in_force="gtc",
                    submitted_at=self.broker.clock()["timestamp"])
        self.broker.doc["orders"].append(stop)
        ledger = self.ledger(RSI2)
        ledger.positions["AAPL"].update(stop_client_id=stop["client_order_id"], stop_order_id=stop["id"])
        return ledger, stop

    def test_owned_replacement_stop_is_reconciled_and_used_for_exit(self):
        ledger, stop = self.replacement_stop()
        stop["submitted_at"] = "2025-11-17T14:31:00Z"
        runner = daily.DailyRun(self.broker, ledger, daily.EntryReservations(), RSI2, SimpleNamespace(paper=True),
                                lambda event, **fields: self.events.append((event, fields)))
        runner.load_session()
        runner.reconcile()
        self.assertEqual(ledger.stop_orders["AAPL"], stop)
        self.assertEqual(ledger.positions["AAPL"]["qty"], "15")
        runner.exits()
        self.assertEqual(self.broker.writes, [("cancel", stop["id"]), ("sell", "AAPL")])
        exit_order = self.broker.doc["orders"][-1]
        exit_order.update(status="filled", filled_qty="15")
        self.broker.doc["positions"].pop(0)
        runner.reconcile()
        self.assertNotIn("AAPL", ledger.positions)
        self.assertEqual(ledger.state["closed"][0]["reason"], "exit_filled")

    def test_replacement_stop_covers_remaining_shares_after_partial_exit(self):
        ledger, stop = self.replacement_stop()
        exit_order = {"id": "partial-exit", "client_order_id": "rsi2-exit-partial", "symbol": "AAPL",
                      "side": "sell", "status": "expired", "qty": "15", "filled_qty": "5",
                      "submitted_at": "2025-11-17T14:31:00Z"}
        self.broker.doc["orders"].append(exit_order)
        self.broker.doc["positions"][0]["qty"] = "10"
        ledger.positions["AAPL"].update(exit_client_id=exit_order["client_order_id"], exit_order_id=exit_order["id"])
        stop["qty"] = "10"

        ledger.reconcile(self.broker)
        self.assertEqual(ledger.stop_orders["AAPL"], stop)
        self.assertEqual(ledger.positions["AAPL"]["qty"], "10")
        ledger.verify_exclusive(self.broker, "AAPL")
        self.assertEqual(self.broker.writes, [])

        stop["qty"] = "15"
        with self.assertRaisesRegex(daily.BotError, "replacement stop does not match"):
            ledger.reconcile(self.broker)

    def test_filled_replacement_stop_closes_position_without_selling_again(self):
        ledger, stop = self.replacement_stop()
        stop.update(status="filled", filled_qty=stop["qty"])
        self.broker.doc["positions"].pop(0)
        ledger.reconcile(self.broker)
        self.assertNotIn("AAPL", ledger.positions)
        self.assertEqual(ledger.state["closed"][0]["reason"], "stopped_out")

    def test_foreign_replacement_stop_is_refused(self):
        ledger, stop = self.replacement_stop()
        stop["client_order_id"] = ledger.positions["AAPL"]["stop_client_id"] = "brk20-stop-foreign"
        with self.assertRaisesRegex(daily.BotError, "foreign order"):
            ledger.reconcile(self.broker)
        self.assertEqual(self.broker.writes, [])

    def test_strategy_exit_requires_a_close_after_entry_date(self):
        for entry_date in ("2025-11-17", "2025-11-18"):
            with self.subTest(entry_date=entry_date):
                self.fixture = deepcopy(self.fixture)
                self.fixture["ledgers"]["rsi2"]["positions"]["AAPL"]["entry_date"] = entry_date
                self.run_strategy(RSI2)
                self.assertEqual(self.events_for("plan_exit"), [])

    def test_unfilled_canceled_entry_does_not_reduce_next_order_size(self):
        self.broker.doc["orders"].pop()
        self.broker.doc["quotes"]["META"] = dict(self.broker.doc["quotes"]["MSFT"], ap=485)
        self.broker.doc["account"]["cash"] = "13000"
        self.run_strategy(Breakout20, paper=True, symbols=("MSFT", "META"))
        entries = self.events_for("submitted_entry")
        self.assertEqual([(x["symbol"], x["qty"]) for x in entries], [("MSFT", 38), ("META", 26)])
        self.assertTrue(all(o["status"] == "canceled" for o in self.broker.doc["orders"][-2:]))

    def test_price_improvement_does_not_free_allocated_capital(self):
        self.broker.doc["orders"].pop()
        self.broker.doc["quotes"]["META"] = dict(self.broker.doc["quotes"]["MSFT"], ap=485)
        self.broker.doc["account"]["equity"] = "40000"
        self.broker.doc["positions"][1]["market_value"] = "5890"
        submit = self.broker.submit_oto_buy

        def fill_first(client_id, symbol, qty, stop_price, limit_price):
            order = submit(client_id, symbol, qty, stop_price, limit_price)
            if symbol == "MSFT":
                fill_price = Decimal("332")
                order.update(status="filled", filled_qty=str(qty), filled_avg_price=str(fill_price))
                order["legs"] = [{"id": client_id + "-stop", "symbol": symbol, "side": "sell",
                                  "type": "stop", "status": "held", "qty": str(qty), "filled_qty": "0"}]
                self.broker.doc["positions"].append({"symbol": symbol, "side": "long", "qty": str(qty),
                                                     "market_value": str(fill_price * qty)})
            return order

        with patch.object(self.broker, "submit_oto_buy", side_effect=fill_first):
            ledger = self.run_strategy(Breakout20, paper=True, symbols=("MSFT", "META"))
        self.assertEqual(ledger.deployed(), Decimal("19679.94"))
        self.assertEqual([(x["symbol"], x["qty"]) for x in self.events_for("submitted_entry")], [("MSFT", 41)])
        self.assertEqual(self.events_for("entry_not_sized"), [{"symbol": "META"}])

    def test_previous_same_day_partial_buy_cancels_before_new_entries(self):
        self.broker.partial_fill_on_submit = True
        parent = self.broker.submit_oto_buy("rsi2-partial", "QQQ", 10, Decimal("140"), Decimal("146"))
        self.fixture = deepcopy(self.fixture)
        self.fixture["ledgers"]["rsi2"]["positions"]["QQQ"] = {
            "entry_client_id": parent["client_order_id"], "entry_date": "2025-11-18",
            "entry_price": "146", "stop_price": "140", "qty": "2"}
        self.run_strategy(RSI2, paper=True)
        self.assertIn(("cancel", parent["id"]), self.broker.writes)
        self.assertIn(("sell", "QQQ"), self.broker.writes)

    def test_stop_fill_before_cancel_ack_prevents_oversell(self):
        self.broker.stop_wins_race = True
        ledger = self.run_strategy(RSI2, paper=True)
        self.assertNotIn(("sell", "AAPL"), self.broker.writes)
        self.assertEqual(ledger.state["closed"][0]["reason"], "stopped_out")

    def test_foreign_same_symbol_order_prevents_cancellation_or_sell(self):
        self.broker.doc["orders"][-1]["symbol"] = "AAPL"
        with self.assertRaisesRegex(daily.BotError, "foreign open orders"):
            self.run_strategy(RSI2, paper=True)
        self.assertEqual(self.broker.writes, [])

    def test_quantity_mismatch_aborts_without_writes(self):
        self.broker.doc["positions"][0]["qty"] = "16"
        with self.assertRaisesRegex(daily.BotError, "exclusive owned quantity"):
            self.run_strategy(RSI2, paper=True)
        self.assertEqual(self.broker.writes, [])

    def test_unknown_submission_blocks_the_other_bot(self):
        reservations = daily.EntryReservations()
        reservations.add("MSFT", "rsi2-lost-ack")
        self.run_strategy(Breakout20, paper=True, reservations=reservations)
        self.assertEqual(self.events_for("unresolved_account_entries"), [{"symbols": ["MSFT"]}])
        self.assertNotIn(("buy", "MSFT"), self.broker.writes)

    def test_completed_stop_releases_account_reservation(self):
        reservations = daily.EntryReservations()
        parent = self.broker.doc["orders"][0]
        reservations.add("AAPL", parent["client_order_id"])
        parent["legs"][0].update(status="filled", filled_qty="15")
        self.broker.doc["positions"].pop(0)
        self.run_strategy(Breakout20, reservations=reservations)
        self.assertEqual(reservations.pending, {})
        self.assertEqual([x["symbol"] for x in self.events_for("plan_entry")], ["MSFT"])

    def test_unexplained_fill_keeps_account_reservation(self):
        reservations = daily.EntryReservations()
        parent = self.broker.doc["orders"][0]
        reservations.add("AAPL", parent["client_order_id"])
        parent["legs"][0].update(status="canceled", filled_qty="0")
        self.broker.doc["positions"].pop(0)
        self.run_strategy(Breakout20, reservations=reservations)
        self.assertEqual(reservations.pending, {"AAPL": parent["client_order_id"]})
        self.assertEqual(self.events_for("plan_entry"), [])

    def test_rejected_buy_clears_ledger_and_account_reservation(self):
        reservations = daily.EntryReservations()
        with patch.object(self.broker, "submit_oto_buy", side_effect=daily.OrderRejected("invalid stop")):
            ledger = self.run_strategy(RSI2, paper=True, reservations=reservations)
        self.assertNotIn("QQQ", ledger.positions)
        self.assertEqual(reservations.pending, {})
        self.assertEqual(self.events_for("entry_rejected")[0]["symbol"], "QQQ")

    def test_rejected_sell_can_retry_without_the_canceled_stop(self):
        ledger = self.ledger(RSI2)
        options = SimpleNamespace(paper=True, symbols=("QQQ",), allocation_pct=Decimal(".5"), risk_pct=Decimal(".01"))
        runner = daily.DailyRun(self.broker, ledger, daily.EntryReservations(), RSI2, options,
                                lambda event, **fields: self.events.append((event, fields)))
        with patch.object(self.broker, "submit_market_sell", side_effect=daily.OrderRejected("rejected")):
            with self.assertRaises(daily.OrderRejected):
                runner.run()
        self.assertNotIn("exit_client_id", ledger.positions["AAPL"])
        self.assertEqual(self.events_for("exit_rejected_unprotected")[0]["symbol"], "AAPL")
        runner.run()
        self.assertIn(("sell", "AAPL"), self.broker.writes)

    def test_ledger_permissions_binding_and_lock(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "ledger.json"
            ledger = daily.BotLedger(path, RSI2.bot_id, RSI2.prefix)
            ledger.reconcile(self.broker)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaisesRegex(daily.BotError, "does not belong"):
                daily.BotLedger(path, Breakout20.bot_id, Breakout20.prefix)
            self.broker.doc["account"]["id"] = "different-paper-account"
            with self.assertRaisesRegex(daily.BotError, "different paper account"):
                ledger.reconcile(self.broker)
            other = daily.BotLedger(root / "other.json", RSI2.bot_id, RSI2.prefix)
            self.assertEqual(other.reconcile(self.broker)[0]["id"], "different-paper-account")
            lock = root / "shared.lock"
            with daily.file_lock(lock), self.assertRaisesRegex(daily.BotError, "another daily bot"):
                with daily.file_lock(lock):
                    self.fail("the same account lock was acquired twice")

    def test_cli_replays_are_read_only_even_with_paper_flag(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith("APCA_API_")}
        for name, entry, exit_ in [("rsi2", "QQQ", "AAPL"), ("breakout20", "MSFT", "NVDA")]:
            with self.subTest(bot=name):
                result = subprocess.run([sys.executable, str(BROKER / (name + "_bot.py")),
                                         "--replay", str(FIXTURE), "--paper", "--dry-run", "--json",
                                         "--allocation-pct", "0.25"], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                events = {doc["event"]: doc for doc in map(json.loads, result.stdout.splitlines())}
                self.assertEqual(events["allocation"]["allocated_capital"], "25000.0000")
                self.assertEqual(events["plan_entry"]["symbol"], entry)
                self.assertEqual(events["plan_exit"]["symbol"], exit_)
                self.assertFalse(any(key.startswith("submitted") for key in events))

    def test_invalid_cli_allocation_fails_before_network(self):
        with patch.dict(os.environ, {}, clear=True), redirect_stderr(StringIO()) as err:
            self.assertEqual(daily.main(RSI2, ["--allocation-pct", "1.01"]), 1)
        self.assertIn("allocation-pct", err.getvalue())

    def test_live_cli_dry_run_passes_read_only_mode(self):
        with TemporaryDirectory() as home, patch.dict(os.environ, {}, clear=True):
            with patch.object(daily, "AlpacaDailyClient", return_value=self.broker) as factory:
                with patch.object(Path, "home", return_value=Path(home)), redirect_stdout(StringIO()):
                    self.assertEqual(daily.main(RSI2, ["--paper", "--dry-run", "--symbols", "QQQ"]), 0)
                factory.assert_called_once_with("iex", paper=False, dry_run=True)
                self.assertEqual(self.broker.writes, [])
                self.assertEqual(list(Path(home).iterdir()), [])
