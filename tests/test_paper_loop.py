import datetime as dt
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from http.client import IncompleteRead
from unittest.mock import MagicMock, call, patch
from urllib.error import HTTPError

from _load import FIX, load

loop = load("trader-broker", "paper_loop")
FIXTURE = Path(FIX) / "trader-entry" / "TSLA-2026-10-19-5m.json"
START = dt.datetime(2026, 10, 19, 13, 30)
BREAKOUT = dt.datetime(2026, 10, 19, 14, 15)
CLOSE = START + dt.timedelta(hours=6, minutes=30)
NEXT_OPEN = START + dt.timedelta(days=1)


class Broker:
    def __init__(self, now):
        self.now = now
        self.feed = loop.Replay(FIXTURE, now)
        self.submissions = []
        self.cancellations = []
        self.orders = {}
        self.holdings = []
        self.extra_orders = []
        self.closures = []
        self.close = CLOSE
        self.lost_ack = self.drop_submission = False
        self.truncated = False

    def clock(self):
        return {"timestamp": loop.wire_time(self.now()), "is_open": self.now() < self.close,
                "next_close": loop.wire_time(self.close), "next_open": loop.wire_time(NEXT_OPEN)}

    def session_start(self, day):
        return START

    def chart(self, symbol, start, now, interval):
        bars = self.feed.chart_data["bars"]
        return {"symbol": symbol, "bars": bars[1:] if self.truncated else bars}

    def account(self):
        return {"id": "account", "status": "ACTIVE", "trading_blocked": False, "account_blocked": False,
                "cash": "100000", "buying_power": "200000"}

    def list_orders(self, status, after=None):
        return [row for row in [*self.orders.values(), *self.extra_orders]
                if status == "all" or row["status"] in loop.ACTIVE]

    def positions(self):
        return self.holdings

    def lookup(self, client_id, order_id=None):
        return self.orders.get(client_id)

    def submit(self, client_id, order):
        row = {key: order[key] for key in ("symbol", "qty", "side", "order_class", "type", "time_in_force",
                                            "limit_price", "client_order_id")}
        row.update(id="id-" + client_id, status="new", filled_qty="0")
        self.submissions.append((client_id, order))
        if not self.drop_submission:
            self.orders[client_id] = row
        if self.lost_ack or self.drop_submission:
            raise loop.LoopError("POST request failed")
        return row

    def cancel(self, order_id):
        self.cancellations.append(order_id)
        next(row for row in self.orders.values() if row["id"] == order_id)["status"] = "canceled"

    def close_position(self, client_id, symbol, qty):
        self.closures.append((symbol, qty))
        row = {"id": "id-" + client_id, "client_order_id": client_id, "type": "market", "status": "new",
               "symbol": symbol, "qty": str(abs(qty)), "filled_qty": "0", "side": "sell" if qty > 0 else "buy"}
        self.orders[client_id] = row
        return row


class PaperLoop(unittest.TestCase):
    def setUp(self):
        self.now = START
        self.events = []
        self.broker = Broker(lambda: self.now)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "state.json"
        self.kill = Path(folder.name) / "kill"
        self.runner = self.make_runner()

    def make_runner(self, cfg=None, paper=True):
        return loop.Runner(self.broker, loop.Journal(self.state if paper else None),
                           {"max_loss_per_trade_usd": 50, "timemachine_enabled": False, **(cfg or {})},
                           lambda: self.now, self.events.append, self.kill.exists, paper=paper)

    def tick(self, *symbols, at=BREAKOUT):
        self.now = at
        return self.runner.tick(symbols or ["TSLA"])

    def use_full_risk_fixture(self, timemachine=False):
        self.runner = loop.Runner(self.broker, loop.Journal(self.state), {"timemachine_enabled": timemachine},
                                  lambda: self.now, self.events.append, paper=True)
        for bar in self.broker.feed.chart_data["bars"]:
            for key in ("o", "h", "l", "c"):
                bar[key] -= 280
        self.broker.feed.chart_data["bars"][8]["c"] = 83.32

    def close_bracket(self, at_target=False, include_price=True):
        client_id, order = self.broker.submissions[-1]
        parent = self.broker.orders[client_id]
        price_key = "limit_price" if at_target else "stop_price"
        price = order["take_profit_limit_price" if at_target else "stop_loss_stop_price"]
        leg = {"id": "exit-" + client_id, "symbol": order["symbol"], "side": "sell",
               "type": "limit" if at_target else "stop", "status": "filled",
               "qty": order["qty"], "filled_qty": order["qty"], price_key: price}
        if include_price:
            leg["filled_avg_price"] = price
        parent.update(status="filled", filled_qty=order["qty"], filled_avg_price=order["limit_price"], legs=[leg])
        return client_id

    def test_dry_run_checks_and_reserves_but_never_submits(self):
        self.runner = self.make_runner(paper=False)
        with patch.object(loop.risk, "check", wraps=loop.risk.check) as check:
            self.tick()
            self.tick()
        self.assertEqual(check.call_count, 1)
        self.assertEqual(len(self.runner.orders), 1)
        self.assertEqual(self.events[-1]["event"], "dry_run")
        order = self.events[-1]
        self.assertEqual(loop.number(order["target"]) - loop.number(order["limit_price"]),
                         loop.number(order["limit_price"]) - loop.number(order["stop"]))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.broker.submissions, [])

    def test_deduplicates_orders_after_reconciliation_and_restart(self):
        self.tick()
        self.tick()
        self.runner = self.make_runner()
        self.tick()
        self.assertEqual(len(self.broker.submissions), 1)
        self.assertEqual(next(iter(self.runner.orders.values()))["status"], "new")
        self.assertFalse(any(e["event"] == "halt" for e in self.events))

    def test_lost_ack_is_reconciled_by_client_id_after_restart(self):
        self.broker.lost_ack = True
        self.tick("TSLA", "AAPL")
        self.assertIn("submission_uncertain", [e["event"] for e in self.events])
        client_id = self.broker.submissions[0][0]
        self.assertNotIn("broker_id", self.runner.orders[client_id])
        self.runner = self.make_runner()
        with patch.object(self.broker, "lookup", wraps=self.broker.lookup) as lookup:
            self.tick()
        lookup.assert_called_once_with(client_id, None)
        self.assertEqual(self.runner.orders[client_id]["status"], "new")
        self.assertEqual(len(self.broker.submissions), 1)

    def test_unresolved_submission_blocks_new_entries_instead_of_retrying(self):
        self.broker.drop_submission = True
        self.tick()
        self.broker.drop_submission = False
        self.tick("AAPL")
        self.assertEqual(len(self.broker.submissions), 1)
        self.assertIn("order not found", self.events[-1]["reason"])

    def test_definitive_rejection_survives_restart_without_blocking_other_symbols(self):
        with patch.object(self.broker, "submit", side_effect=loop.OrderRejected("POST returned HTTP 422")):
            self.tick()
        self.assertEqual(self.events[-1]["event"], "rejected")
        self.runner = self.make_runner()
        self.broker.feed.chart_data["bars"][8]["c"] = self.broker.feed.chart_data["bars"][7]["c"]
        self.tick("TSLA", "AAPL", at=BREAKOUT + dt.timedelta(minutes=5))
        self.assertEqual([order["symbol"] for _, order in self.broker.submissions], ["AAPL"])
        self.assertEqual(self.runner.risk_state()["orders"][0]["symbol"], "TSLA")

    def test_kill_cancels_unfilled_entry_and_blocks_new_entries(self):
        self.tick()
        self.kill.touch()
        self.tick("AAPL")
        self.assertEqual(len(self.broker.cancellations), 1)
        self.assertEqual(len(self.broker.submissions), 1)
        self.assertEqual(self.events[-1]["reason"], "kill switch is active")

    def test_partial_fill_is_reconciled_but_never_canceled_by_kill(self):
        self.tick()
        _, order = self.broker.submissions[0]
        row = next(iter(self.broker.orders.values()))
        row.update(status="partially_filled", filled_qty="2")
        row["legs"] = [{"id": "stop", "symbol": "TSLA", "side": "sell", "type": "stop", "status": "held",
                        "stop_price": order["stop_loss_stop_price"], "qty": "2", "filled_qty": "0"}]
        self.broker.holdings = [{"symbol": "TSLA", "qty": "2", "current_price": "365"}]
        self.kill.touch()
        self.tick("AAPL")
        self.assertEqual(self.broker.cancellations, [])
        self.assertEqual(len(self.broker.submissions), 1)
        self.assertEqual(next(iter(self.runner.orders.values()))["remaining"], "2")
        self.assertIn("position lacks an active matching stop", self.events[-1]["reason"])

    def test_reconciles_held_stop_after_full_fill_and_restart(self):
        self.tick()
        client_id, order = self.broker.submissions[0]
        row = self.broker.orders[client_id]
        leg = {"side": "sell", "symbol": "TSLA", "qty": order["qty"], "filled_qty": "0"}
        row.update(status="filled", filled_qty=order["qty"],
                   legs=[dict(leg, type="stop", id="stop", status="held", stop_price=order["stop_loss_stop_price"]),
                         dict(leg, type="limit", id="target", status="new", limit_price=order["take_profit_limit_price"])])
        self.broker.holdings = [{"symbol": "TSLA", "qty": order["qty"], "current_price": "365",
                                 "cost_basis": "2913.44"}]
        self.broker.extra_orders = [row["legs"][1]]
        self.runner = self.make_runner()
        self.tick()
        self.assertEqual([e["reason"] for e in self.events if e["event"] == "halt"], [])
        self.assertEqual(self.runner.orders[client_id]["remaining"], order["qty"])
        self.assertEqual(len(self.broker.submissions), 1)

    def test_filled_entry_keeps_protective_bracket_on_kill(self):
        self.tick()
        client_id, order = self.broker.submissions[0]
        row = self.broker.orders[client_id]
        row.update(status="filled", filled_qty=order["qty"])
        leg = {"side": "sell", "symbol": "TSLA", "status": "new", "qty": row["qty"], "filled_qty": "0"}
        row["legs"] = [dict(leg, type="stop", id="stop", stop_price=order["stop_loss_stop_price"]),
                       dict(leg, type="limit", id="target", limit_price=order["take_profit_limit_price"])]
        self.broker.holdings = [{"symbol": "TSLA", "qty": row["qty"], "current_price": "365",
                                 "cost_basis": "2913.44"}]
        self.kill.touch()
        self.tick("AAPL")
        self.assertEqual(self.broker.cancellations, [])
        self.assertEqual(self.events[-1]["reason"], "kill switch is active")

    def test_position_mismatch_and_untracked_open_orders_block_entries(self):
        self.broker.holdings = [{"symbol": "TSLA", "qty": "1", "current_price": "365"}]
        self.broker.extra_orders = [{"id": "external-open-order", "status": "new"}]
        self.tick()
        self.assertIn("positions do not match", self.events[-1]["reason"])
        self.assertIn("untracked orders", self.events[-1]["reason"])
        self.assertEqual(self.broker.submissions, [])

    def test_untracked_terminal_orders_do_not_block_entries_when_flat(self):
        self.broker.extra_orders = [{"id": "external-" + status, "status": status}
                                    for status in ("canceled", "expired", "rejected", "filled")]
        self.tick()
        self.assertEqual(len(self.broker.submissions), 1)
        self.assertFalse(any(e["event"] == "halt" for e in self.events))

    def test_default_trade_count_and_explicit_per_trade_dollar_limit(self):
        self.runner = self.make_runner({"budget": 20000, "max_loss_per_trade_usd": 12})
        for symbol in ("TSLA", "AAPL", "MSFT", "NVDA", "AMD", "GOOG", "AMZN", "META", "INTC", "ORCL", "IBM"):
            self.tick(symbol)
        self.assertEqual(len(self.broker.submissions), 11)
        self.assertTrue(all(o["plan"]["max_loss"] <= 50 for _, o in self.broker.submissions))
        self.assertTrue(all(o["plan"]["max_loss"] <= 12 for _, o in self.broker.submissions))

    def test_explicit_trade_limit_caps_submissions(self):
        self.runner = self.make_runner({"max_trades_per_day": 1})
        self.tick()
        self.tick("AAPL")
        self.assertEqual(len(self.broker.submissions), 1)
        self.assertIn("trades: 1 entries placed today plus 0 passed earlier in this batch, your limit is 1 a day",
                      self.events[-1]["reasons"])

    def test_explicit_order_limit_caps_submissions(self):
        self.runner = self.make_runner({"max_orders_per_day": 1})
        self.tick()
        self.tick("AAPL")
        self.assertEqual(len(self.broker.submissions), 1)
        self.assertIn("daily limit: 1 placed today plus 0 passed earlier in this batch, your limit is 1 a day",
                      self.events[-1]["reasons"])

    def test_default_per_trade_and_daily_risk(self):
        self.runner = loop.Runner(self.broker, loop.Journal(self.state), {"timemachine_enabled": False},
                                  lambda: self.now, self.events.append, paper=True)
        self.assertEqual(self.runner.cfg["max_daily_loss_usd"], 300)
        self.assertEqual(self.runner.cfg["max_loss_per_trade_usd"], 100)
        # Keep the breakout and risk per share, but lower prices so cash does not bind first.
        for bar in self.broker.feed.chart_data["bars"]:
            for key in ("o", "h", "l", "c"):
                bar[key] -= 280
        for symbol in ("TSLA", "AAPL", "MSFT", "NVDA"):
            self.tick(symbol)
        self.assertEqual(len(self.broker.submissions), 3)
        self.assertEqual([o["plan"]["max_loss"] for _, o in self.broker.submissions], [99.62] * 3)
        self.assertLessEqual(sum(o["plan"]["max_loss"] for _, o in self.broker.submissions), 300)
        self.assertIn("daily loss:", " ".join(self.events[-1]["reasons"]))

    def test_timemachine_ranks_scanner_candidates_before_paper_submission_and_keeps_risk_caps(self):
        self.use_full_risk_fixture(timemachine=True)
        scores = {"TSLA": (10, 0.1), "AAPL": (10, 0.3), "MSFT": (10, 0.4),
                  "NVDA": (10, -0.1), "META": (9, 0.8), "AMD": (10, 0.2)}

        def stats(chart, *_):
            samples, expectancy = scores[chart["symbol"]]
            return {"samples": samples, "expectancy_r": expectancy, "win_rate": 0.5}

        self.now = BREAKOUT
        with (patch.object(loop, "historical_expectancy", side_effect=stats) as history,
              patch.object(loop, "scan_symbols", return_value=list(scores)) as scan):
            for _ in range(4):
                self.runner.tick(None)
        scan.assert_called_once()
        self.assertEqual(history.call_count, len(scores))
        self.assertEqual([o["symbol"] for _, o in self.broker.submissions], ["MSFT", "AAPL", "AMD"])
        losses = [o["plan"]["max_loss"] for _, o in self.broker.submissions]
        self.assertTrue(all(loss <= 100 for loss in losses))
        self.assertLessEqual(sum(losses), 300)
        self.assertEqual([(e["symbol"], e["reason"]) for e in self.events if e["event"] == "timemachine_skip"],
                         [("NVDA", "expectancy below minimum"), ("META", "insufficient samples")])
        self.assertIn("daily loss:", " ".join(self.events[-1]["reasons"]))

    def test_timemachine_history_excludes_incomplete_current_and_future_sessions(self):
        bars = self.broker.feed.chart_data["bars"][:15]
        bars += [dict(t=t, o=371, h=371, l=371, c=371, v=100)
                 for t in range(bars[-1]["t"] + 300, loop.entry.ts_of(CLOSE), 300)]
        prior = [{**bar, "t": bar["t"] - 3 * 86400} for bar in bars]
        incomplete = [{**bar, "t": bar["t"] - 4 * 86400} for bar in bars[1:]]
        future = [{**bar, "t": bar["t"] + 86400} for bar in bars]
        stats = loop.historical_expectancy({"symbol": "TSLA", "bars": prior + incomplete + bars + future},
                                           "2026-10-19", "5m", loop.config({}))
        self.assertEqual(stats, {"samples": 1, "expectancy_r": 1.0, "win_rate": 1.0})

    def test_timemachine_looks_back_to_new_york_open_across_fall_dst(self):
        start = dt.datetime(2026, 11, 30, 14, 30)
        with patch.object(self.broker, "chart", return_value={"symbol": "TSLA", "bars": []}) as chart:
            self.runner.score_signal("TSLA", "2026-11-30", start)
        chart.assert_called_once_with("TSLA", dt.datetime(2026, 10, 1, 13, 30), start, "5m")

    def test_configured_limits_allow_higher_trade_risk_but_reserve_daily_risk(self):
        self.runner = self.make_runner({"max_loss_per_trade_usd": 65, "max_daily_loss_usd": 110,
                                        "max_trades_per_day": 1, "max_order_usd": 6000})
        self.tick()
        self.now = BREAKOUT - dt.timedelta(minutes=1)
        self.runner = self.make_runner({"max_loss_per_trade_usd": 65, "max_daily_loss_usd": 70,
                                        "max_trades_per_day": 5, "max_order_usd": 6000})
        self.assertEqual(self.runner.cfg["max_loss_per_trade_usd"], 65)
        self.tick("AAPL")
        self.assertEqual(len(self.broker.submissions), 1)
        self.assertGreater(self.broker.submissions[0][1]["plan"]["max_loss"], 50)
        self.assertIn("daily loss:", " ".join(self.events[-1]["reasons"]))

    def test_sizes_to_remaining_daily_risk(self):
        self.runner = self.make_runner({"max_loss_per_trade_usd": 65, "max_daily_loss_usd": 75})
        self.tick()
        self.tick("AAPL")
        self.assertEqual([order["qty"] for _, order in self.broker.submissions], ["10", "2"], self.events[-1])
        self.assertEqual([order["plan"]["max_loss"] for _, order in self.broker.submissions], [58.60, 11.72])
        self.tick("MSFT")
        self.assertEqual(len(self.broker.submissions), 2)
        self.assertIn("daily loss: not enough planned risk for one share", self.events[-1]["reasons"])

    def test_target_frees_daily_risk_without_raising_the_cap(self):
        self.use_full_risk_fixture()
        self.tick("TSLA")
        client_id = self.close_bracket(at_target=True)
        self.tick("AAPL")
        self.tick("MSFT")
        self.tick("NVDA")
        self.tick("AMD")
        self.assertEqual([order["plan"]["max_loss"] for _, order in self.broker.submissions], [100] * 4)
        record = loop.Journal(self.state).state["orders"][client_id]
        self.assertEqual(record["realized_pnl"], "100.00")
        self.assertIn("daily loss: no planned risk remaining", self.events[-1]["reasons"])

    def test_realized_stop_losses_exhaust_daily_risk_after_restart(self):
        self.use_full_risk_fixture()
        for symbol in ("TSLA", "AAPL", "MSFT"):
            self.tick(symbol)
            self.close_bracket()
        self.tick("NVDA")
        self.assertEqual([order["plan"]["max_loss"] for _, order in self.broker.submissions], [100] * 3)
        self.now = BREAKOUT - dt.timedelta(minutes=1)
        self.runner = self.make_runner()
        self.tick("AMD")
        self.assertEqual(len(self.broker.submissions), 3)
        self.assertEqual(self.runner.daily_risk_used(BREAKOUT.date().isoformat()), 300)
        self.assertIn("daily loss: no planned risk remaining", self.events[-1]["reasons"])

    def test_unknown_exit_price_keeps_planned_risk(self):
        self.use_full_risk_fixture()
        self.tick("TSLA")
        client_id = self.close_bracket(at_target=True, include_price=False)
        for symbol in ("AAPL", "MSFT", "NVDA"):
            self.tick(symbol)
        self.assertEqual([order["plan"]["max_loss"] for _, order in self.broker.submissions], [100] * 3)
        self.assertTrue(self.runner.orders[client_id]["settled"])
        self.assertNotIn("realized_pnl", self.runner.orders[client_id])
        self.assertIn("daily loss: no planned risk remaining", self.events[-1]["reasons"])

    def test_partial_stop_slippage_increases_daily_risk(self):
        self.use_full_risk_fixture()
        self.tick("TSLA")
        client_id, order = self.broker.submissions[0]
        parent = self.broker.orders[client_id]
        parent.update(status="filled", filled_qty="20", filled_avg_price=order["limit_price"],
                      legs=[{"id": "stop", "symbol": "TSLA", "side": "sell", "type": "stop",
                             "status": "partially_filled", "stop_price": order["stop_loss_stop_price"],
                             "qty": "20", "filled_qty": "10", "filled_avg_price": "68.32"}])
        self.broker.holdings = [{"symbol": "TSLA", "qty": "10", "current_price": "78.32", "cost_basis": "833.20"}]
        self.tick("AAPL")
        self.assertEqual([order["plan"]["max_loss"] for _, order in self.broker.submissions], [100, 100])
        self.assertEqual(self.runner.daily_risk_used(BREAKOUT.date().isoformat()), 300)
        self.tick("MSFT")
        self.assertEqual(len(self.broker.submissions), 2)

    def test_definitive_rejection_releases_daily_risk(self):
        self.use_full_risk_fixture()
        self.tick("TSLA")
        self.tick("AAPL")
        with patch.object(self.broker, "submit", side_effect=loop.OrderRejected("POST returned HTTP 422")):
            self.tick("MSFT")
        self.assertEqual(self.events[-1]["event"], "rejected")
        self.now = BREAKOUT - dt.timedelta(minutes=1)
        self.runner = self.make_runner({"max_loss_per_trade_usd": 100})
        self.tick("NVDA")
        self.assertEqual([order["plan"]["max_loss"] for _, order in self.broker.submissions], [100] * 3)

    def test_canceled_unfilled_entry_releases_daily_risk(self):
        self.use_full_risk_fixture()
        self.tick("TSLA")
        self.tick("AAPL")
        self.tick("MSFT")
        client_id = self.broker.submissions[-1][0]
        self.broker.orders[client_id]["status"] = "canceled"
        self.tick("NVDA")
        self.assertEqual([order["plan"]["max_loss"] for _, order in self.broker.submissions], [100] * 4)
        self.assertEqual(self.runner.daily_risk_used(BREAKOUT.date().isoformat()), 300)

    def test_configured_budget_covers_pending_and_filled_buys_together(self):
        self.runner = self.make_runner({"budget": 5000, "cash_buffer_pct": "off", "max_trades_per_day": 3})
        self.tick()
        self.tick("AAPL")
        first_id, first = self.broker.submissions[0]
        second = self.broker.submissions[1][1]
        self.assertEqual([first["qty"], second["qty"]], ["8", "5"])
        row = self.broker.orders[first_id]
        row.update(status="filled", filled_qty=first["qty"],
                   legs=[{"id": "stop", "symbol": "TSLA", "side": "sell", "type": "stop", "status": "new",
                          "stop_price": first["stop_loss_stop_price"], "qty": first["qty"], "filled_qty": "0"}])
        self.broker.holdings = [{"symbol": "TSLA", "qty": first["qty"], "current_price": "365",
                                 "cost_basis": "2913.44"}]
        self.tick("MSFT")
        self.assertEqual(len(self.broker.submissions), 2)
        self.assertEqual(self.events[-1]["event"], "blocked")

    def test_pending_reservations_do_not_reduce_required_cash_buffer(self):
        self.runner = self.make_runner({"max_position_pct": 100, "max_trades_per_day": 3})
        account = dict(self.broker.account(), cash="6400", buying_power="6400")
        with patch.object(self.broker, "account", return_value=account):
            self.tick()
            portfolio = self.runner.reconcile(BREAKOUT.date().isoformat(), cancel_entries=False)
        self.assertEqual(len(self.broker.submissions), 1)
        order = dict(self.broker.submissions[0][1], symbol="AAPL")
        self.assertEqual(order["qty"], "8")
        verdict = loop.risk.check([order], self.runner.cfg, portfolio=portfolio,
                                  now=BREAKOUT, cash_buffer_base=portfolio["gross_cash"])["results"][0]
        self.assertEqual(verdict["verdict"], "BLOCK")
        self.assertIn("cash: leaves $573.12 cash, under your 10% buffer of $640", verdict["reasons"])

    def test_sizes_down_to_the_broker_cash_buffer_with_the_default_budget(self):
        self.runner = self.make_runner({"max_position_pct": 100, "max_trades_per_day": 3})
        account = dict(self.broker.account(), cash="6400", buying_power="6400")
        with patch.object(self.broker, "account", return_value=account):
            self.tick()
            self.tick("AAPL")
        self.assertEqual([order["qty"] for _, order in self.broker.submissions], ["8", "7"])

    def test_percent_cap_sizes_whole_shares_at_default_budget_and_configurable_rate(self):
        self.runner = loop.Runner(self.broker, loop.Journal(self.state),
                                  {"max_order_usd": 10000, "max_trades_per_day": 3, "timemachine_enabled": False},
                                  lambda: self.now, self.events.append, paper=True)
        self.tick()
        order = self.broker.submissions[0][1]
        self.assertEqual(self.runner.cfg["budget"], 10000)
        self.assertEqual(order["qty"], "17")
        self.assertEqual(order["plan"]["max_loss"], 99.62)
        self.assertEqual(loop.config({"budget": 5000, "risk_per_trade_pct": 0.25})["max_loss_per_trade_usd"], 12.50)
        self.assertEqual(loop.config({"budget": 1000.75})["max_loss_per_trade_usd"], 10)
        self.assertEqual(loop.config({"max_daily_loss_usd": 1200, "max_loss_per_trade_usd": 125})[
            "max_loss_per_trade_usd"], 100)
        self.assertEqual(loop.config({"max_daily_loss_usd": 1200})["max_daily_loss_usd"], 300)
        with self.assertRaisesRegex(loop.LoopError, "risk_per_trade_pct cannot exceed 1"):
            loop.config({"risk_per_trade_pct": 1.01})
        for key in ("max_order_usd", "max_position_pct", "cash_buffer_pct", "min_reward_risk",
                    "max_trades_per_day", "max_orders_per_day"):
            for bad in (0, None, float("nan")):
                with self.assertRaises(loop.LoopError, msg="%s=%r" % (key, bad)):
                    loop.config({key: bad})

    def test_eod_uses_early_close_cancels_then_flattens_and_waits_until_next_open(self):
        self.broker.close = CLOSE - dt.timedelta(hours=3)
        self.tick()
        parent = next(iter(self.broker.orders.values()))
        parent.update(status="partially_filled", filled_qty="2", filled_avg_price="364.18")
        self.broker.holdings = [{"symbol": "TSLA", "qty": "2"}]
        threshold = self.broker.close - dt.timedelta(minutes=10)
        self.tick("AAPL", at=threshold - dt.timedelta(seconds=1))
        self.assertEqual(self.broker.cancellations, [])
        self.assertEqual(self.broker.closures, [])
        self.assertIsNone(self.tick("AAPL", at=threshold))
        self.assertEqual(self.broker.cancellations, [parent["id"]])
        self.assertEqual(self.broker.closures, [])
        self.assertIsNone(self.tick("AAPL", at=threshold + dt.timedelta(seconds=15)))
        self.assertEqual(self.broker.closures, [("TSLA", 2)])
        self.assertEqual(self.events[-1]["event"], "eod_close_submitted")
        close_order = list(self.broker.orders.values())[-1]
        self.tick("AAPL", at=threshold + dt.timedelta(seconds=30))
        self.assertEqual(self.broker.closures, [("TSLA", 2)])
        self.assertEqual(self.broker.cancellations, [parent["id"]])
        close_order.update(status="filled", filled_qty="2", filled_avg_price="360.00")
        self.tick("AAPL", at=threshold + dt.timedelta(seconds=45))
        self.assertEqual(self.broker.closures, [("TSLA", 2)])
        self.assertIn("position does not match", self.events[-1]["reason"])
        self.broker.holdings = []
        self.assertEqual(self.tick("AAPL", at=threshold + dt.timedelta(seconds=60)), NEXT_OPEN)
        self.assertEqual(self.events[-1]["event"], "eod_flat")
        record = loop.Journal(self.state).state["orders"][parent["client_order_id"]]
        self.assertTrue(record["settled"])
        self.assertEqual((record["status"], record["filled_qty"], record["remaining"]), ("canceled", "2", "0"))
        self.assertEqual(record["realized_pnl"], "-8.36")
        self.assertEqual(len(self.broker.submissions), 1)

    def test_eod_saves_final_status_of_canceled_unfilled_entry(self):
        self.tick()
        client_id, _ = self.broker.submissions[0]
        self.assertEqual(self.runner.orders[client_id]["status"], "reserved")
        threshold = CLOSE - dt.timedelta(minutes=10)
        self.tick(at=threshold)
        self.assertEqual(self.tick(at=threshold + dt.timedelta(seconds=15)), NEXT_OPEN)
        record = loop.Journal(self.state).state["orders"][client_id]
        self.assertEqual((record["status"], record["filled_qty"], record["remaining"]), ("canceled", "0", "0"))
        self.assertTrue(record["settled"])

    def test_eod_releases_missing_unacknowledged_reservation_when_flat(self):
        self.broker.drop_submission = True
        self.tick()
        client_id, _ = self.broker.submissions[0]
        self.assertIn("submission_uncertain", [event["event"] for event in self.events])
        self.tick(at=BREAKOUT + dt.timedelta(minutes=1))
        self.assertIn("order not found", self.events[-1]["reason"])

        self.assertEqual(self.tick(at=CLOSE - dt.timedelta(minutes=10)), NEXT_OPEN)
        self.assertEqual(self.events[-2]["event"], "eod_reservation_released")
        self.assertEqual(self.events[-1]["event"], "eod_flat")
        self.runner = self.make_runner()
        record = self.runner.orders[client_id]
        self.assertEqual(record["status"], "not_found_at_eod")
        self.assertTrue(record["settled"])
        portfolio = self.runner.reconcile(NEXT_OPEN.date().isoformat(), cancel_entries=False)
        self.assertEqual(portfolio["allocated"], 0)

    def test_configured_close_window_blocks_dry_run_entries_without_writes(self):
        self.runner = self.make_runner({"eod_close_minutes": 30, "wait_for_open": False}, paper=False)
        self.broker.close = BREAKOUT + dt.timedelta(minutes=30)
        with patch.object(self.broker, "chart", wraps=self.broker.chart) as chart:
            self.assertIsNone(self.tick())
        chart.assert_not_called()
        self.assertEqual(self.broker.cancellations, [])
        self.assertEqual(self.broker.closures, [])
        self.assertEqual(self.broker.submissions, [])

    def test_slow_chart_stops_sweep_and_flattens_in_the_same_tick(self):
        self.runner = self.make_runner({"no_entries_after": "15:59"})
        threshold = CLOSE - dt.timedelta(minutes=10)
        for symbols, chart_error in ((("TSLA", "AAPL"), None),
                                     (("TSLA",), loop.LoopError("chart unavailable"))):
            with self.subTest(symbols=symbols, chart_error=chart_error):
                self.broker.holdings = [{"symbol": "MSFT", "qty": "2"}]

                def slow_chart(*args):
                    self.now = threshold
                    if chart_error:
                        raise chart_error
                    return Broker.chart(self.broker, *args)

                with (patch.object(self.runner, "reconcile", return_value={"positions": self.broker.holdings}),
                      patch.object(self.broker, "chart", side_effect=slow_chart) as chart):
                    self.tick(*symbols, at=threshold - dt.timedelta(seconds=1))
                self.assertEqual([c.args[0] for c in chart.call_args_list], ["TSLA"])
                self.assertEqual(self.broker.closures, [("MSFT", 2)])
                self.assertEqual(self.broker.submissions, [])
                self.assertEqual(self.runner.poll_by, threshold + dt.timedelta(seconds=15))
                self.broker.closures.clear()
                self.broker.orders.clear()

    def test_interrupt_during_chart_at_close_leaves_protective_stop_working(self):
        self.runner = self.make_runner({"no_entries_after": "15:59"})
        self.tick()
        client_id, order = self.broker.submissions[0]
        row = self.broker.orders[client_id]
        row.update(status="filled", filled_qty=row["qty"])
        stop = {"id": "stop", "client_order_id": "stop-id", "type": "stop", "side": "sell", "symbol": "TSLA",
                "qty": row["qty"], "filled_qty": "0", "status": "new", "stop_price": order["stop_loss_stop_price"]}
        row["legs"] = [stop]
        self.broker.orders[stop["client_order_id"]] = stop
        self.broker.holdings = [{"symbol": "TSLA", "qty": row["qty"],
                                 "cost_basis": str(loop.number(row["qty"]) * loop.number(row["limit_price"]))}]
        threshold = CLOSE - dt.timedelta(minutes=10)

        def interrupt(*args):
            self.now = threshold
            raise KeyboardInterrupt

        with patch.object(self.broker, "chart", side_effect=interrupt) as chart:
            with self.assertRaises(KeyboardInterrupt):
                self.tick("AAPL", at=threshold - dt.timedelta(seconds=1))
        chart.assert_called_once()
        self.assertEqual(self.broker.cancellations, [])
        self.assertEqual(stop["status"], "new")
        self.assertEqual(self.broker.closures, [])

    def test_eod_attempts_other_positions_after_a_close_rejection(self):
        self.broker.holdings = [{"symbol": symbol, "qty": "2"} for symbol in ("AAPL", "TSLA")]
        close = self.broker.close_position

        def close_position(client_id, symbol, qty):
            if symbol == "AAPL":
                raise loop.OrderRejected("POST /v2/orders returned HTTP 422")
            return close(client_id, symbol, qty)

        with patch.object(self.broker, "close_position", side_effect=close_position):
            self.tick(at=CLOSE - dt.timedelta(minutes=10))
        self.assertEqual(self.broker.closures, [("TSLA", 2)])
        self.assertEqual(self.events[-2]["event"], "eod_close_submitted")
        self.assertEqual(self.events[-1]["event"], "halt")
        self.assertIn("AAPL: POST /v2/orders returned HTTP 422", self.events[-1]["reason"])

    def test_loop_sleeps_to_broker_open_then_runs_open_session(self):
        self.now = START - dt.timedelta(minutes=5)
        market = {"timestamp": loop.wire_time(self.now), "is_open": False, "next_open": loop.wire_time(START)}

        def sleep(seconds):
            if self.now < START:
                self.now += dt.timedelta(seconds=seconds)
            else:
                raise KeyboardInterrupt

        with (patch.object(loop, "Alpaca", return_value=self.broker),
              patch.object(loop.entry, "utc_now", side_effect=lambda: self.now),
              patch.object(loop, "emit", side_effect=self.events.append),
              patch.object(loop.time, "sleep", side_effect=sleep) as wait,
              patch.object(self.broker, "clock", side_effect=lambda: market if self.now < START else Broker.clock(self.broker)),
              patch.object(loop.risk, "window_check", return_value=([], [])),
              patch.object(self.broker, "session_start", wraps=self.broker.session_start) as session):
            self.assertEqual(loop.main(["--symbols", "TSLA", "--kill-file", str(self.kill)]), 130)
        self.assertEqual(wait.call_args_list, [call(300), call(15)])
        self.assertEqual(self.events[-1]["event"], "waiting_for_open")
        session.assert_called_once_with("2026-10-19")
        with patch.object(self.broker, "clock", return_value=market):
            self.runner = self.make_runner({"wait_for_open": False}, paper=False)
            self.assertIsNone(self.tick(at=START - dt.timedelta(minutes=5)))

    def test_long_poll_wakes_at_close_window_then_retries_until_flat(self):
        threshold = CLOSE - dt.timedelta(minutes=10)
        self.now = threshold - dt.timedelta(minutes=5)
        self.broker.holdings = [{"symbol": "TSLA", "qty": "2"}]

        def sleep(seconds):
            if self.now >= threshold + dt.timedelta(seconds=15):
                raise KeyboardInterrupt
            self.now += dt.timedelta(seconds=seconds)
            if self.now > threshold:
                exit_order = next(iter(self.broker.orders.values()))
                exit_order.update(status="filled", filled_qty="2")
                self.broker.holdings = []

        with (patch.object(loop, "Alpaca", return_value=self.broker),
              patch.object(loop.entry, "utc_now", side_effect=lambda: self.now),
              patch.object(loop, "emit", side_effect=self.events.append),
              patch.object(loop.time, "sleep", side_effect=sleep) as wait):
            self.assertEqual(loop.main(["--paper", "--symbols", "TSLA", "--every", "3600",
                                        "--state", str(self.state), "--kill-file", str(self.kill)]), 130)
        self.assertEqual(self.broker.closures, [("TSLA", 2)])
        self.assertEqual(wait.call_args_list, [call(300), call(15),
                         call((NEXT_OPEN - threshold).total_seconds() - 15)])
        self.assertEqual(self.events[-1]["event"], "waiting_for_open")

    def test_stale_data_and_incomplete_range_are_rejected(self):
        self.tick(at=BREAKOUT + dt.timedelta(minutes=5))
        self.assertEqual(self.events[-1]["reason"], "stale breakout")
        self.broker.truncated = True
        self.tick()
        self.assertEqual(self.events[-1]["reason"], "incomplete opening range")
        self.assertEqual(self.broker.submissions, [])

    def test_main_scans_before_entry_window_and_refreshes_on_next_session(self):
        second_breakout = BREAKOUT + dt.timedelta(days=1)
        times = iter((START, BREAKOUT, second_breakout))
        self.now = next(times)

        def sleep(seconds):
            self.now = next(times, None)
            if self.now is None:
                raise KeyboardInterrupt

        def market():
            return {"timestamp": loop.wire_time(self.now), "is_open": True,
                    "next_close": loop.wire_time(dt.datetime.combine(self.now.date(), CLOSE.time()))}

        with (patch.object(loop, "Alpaca", return_value=self.broker),
              patch.object(loop.entry, "utc_now", side_effect=lambda: self.now),
              patch.object(loop, "emit", side_effect=self.events.append),
              patch.object(loop.time, "sleep", side_effect=sleep),
              patch.object(self.broker, "clock", side_effect=market),
              patch.object(self.broker, "session_start", side_effect=lambda day: dt.datetime.combine(
                  dt.date.fromisoformat(day), START.time())),
              patch.object(self.broker, "chart", wraps=self.broker.chart) as chart,
              patch.object(loop, "scan_symbols", side_effect=[["NVDA"], ["AAPL"]]) as scan):
            self.assertEqual(loop.main(["--kill-file", str(self.kill), "--no-timemachine"]), 130)
        self.assertEqual([c.args[0] for c in scan.call_args_list], [START, second_breakout])
        self.assertEqual([c.args[0] for c in chart.call_args_list], ["NVDA", "AAPL"])
        self.assertEqual([e["symbols"] for e in self.events if e["event"] == "scanner_watchlist"],
                         [["NVDA"], ["AAPL"]])

    def test_scanner_failure_leaves_no_entries_until_next_session(self):
        self.runner = self.make_runner(paper=False)
        self.now = BREAKOUT
        with (patch.object(loop, "scan_symbols", side_effect=loop.LoopError("daily scan timed out")) as scan,
              patch.object(self.broker, "chart") as chart):
            self.runner.tick(None)
            self.runner.tick(None)
        scan.assert_called_once()
        chart.assert_not_called()
        self.assertEqual(self.events[-1]["event"], "scanner_unavailable")

    def test_caps_ranked_scanner_watchlist_but_not_explicit_symbols(self):
        hits = ["A" + chr(ord("A") + i) for i in range(26)]
        for cfg, override, expected in (({}, None, hits[:25]),
                                        ({"scanner_watchlist_limit": 2}, None, hits[:2]),
                                        ({"scanner_watchlist_limit": 2}, hits, hits)):
            with self.subTest(cfg=cfg, override=override):
                self.now = START
                self.runner = self.make_runner(cfg, paper=False)
                self.now = BREAKOUT
                with (patch.object(loop, "scan_symbols", return_value=hits) as scan,
                      patch.object(self.runner, "consider") as consider):
                    consider.return_value = None
                    self.runner.tick(override)
                self.assertEqual(scan.call_count, int(override is None))
                self.assertEqual([c.args[0] for c in consider.call_args_list], expected)

    def test_replay_requires_no_credentials(self):
        out = io.StringIO()
        with (patch.dict(os.environ, {}, clear=True), redirect_stdout(out),
              patch.object(loop, "build_opener") as opener, patch.object(loop, "scan_symbols") as scan):
            self.assertEqual(loop.main(["--replay", str(FIXTURE)]), 0)
        opener.assert_not_called()
        scan.assert_not_called()
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(events[-1]["event"], "replay_complete")
        self.assertEqual(events[-1]["proposals"], 1)
        self.assertFalse(events[-1]["timemachine_enabled"])
        self.assertEqual(events[-1]["modeled_trades"], 0)
        self.assertIsNone(events[-1]["expectancy_r"])

    def test_replay_filter_is_opt_in_and_requires_historical_samples(self):
        out = io.StringIO()
        with redirect_stdout(out), patch.object(loop, "build_opener") as opener:
            self.assertEqual(loop.main(["--replay", str(FIXTURE), "--timemachine"]), 0)
        opener.assert_not_called()
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertTrue(events[-1]["timemachine_enabled"])
        self.assertEqual(events[-1]["proposals"], 0)
        self.assertEqual(events[-2]["reason"], "insufficient samples")

    def test_no_timemachine_overrides_config(self):
        config_path = self.state.parent / "config.json"
        config_path.write_text('{"timemachine_enabled": true}', encoding="utf-8")
        for flags, enabled, proposals in (([], True, 0), (["--no-timemachine"], False, 1)):
            with self.subTest(flags=flags):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(loop.main(["--replay", str(FIXTURE), "--config", str(config_path), *flags]), 0)
                final = json.loads(out.getvalue().splitlines()[-1])
                self.assertIs(final["timemachine_enabled"], enabled)
                self.assertEqual(final["proposals"], proposals)

    def test_incomplete_http_body_halts_tick_without_stopping_runner(self):
        keys = {"APCA_API_KEY_ID": "test-key", "APCA_API_SECRET_KEY": "test-secret"}
        with patch.dict(os.environ, keys):
            client = loop.Alpaca("iex", paper=True)
        response = MagicMock()
        response.__enter__.return_value.read.side_effect = IncompleteRead(b'{"is_open":')
        with patch.object(client.opener, "open", return_value=response):
            with patch.object(self.broker, "clock", client.clock):
                self.tick()
        self.assertEqual(self.events[-1]["event"], "halt")
        self.assertIn("GET request failed", self.events[-1]["reason"])
        self.assertEqual(self.broker.submissions, [])
        self.tick()
        self.assertEqual(len(self.broker.submissions), 1)


class DailyScanner(unittest.TestCase):
    def test_uses_ranked_scanner_hits_without_forwarding_broker_credentials(self):
        stdout = json.dumps({"counts": {"fetched": 2},
                             "hits": [{"symbol": s} for s in ("NVDA", "AAPL", "NVDA")]})
        keys = {"APCA_API_KEY_ID": "test-key", "APCA_API_SECRET_KEY": "test-secret"}
        with (patch.dict(os.environ, keys),
              patch.object(loop.subprocess, "run", return_value=loop.subprocess.CompletedProcess(
                  [], 0, stdout, "")) as run):
            self.assertEqual(loop.scan_symbols(START, 300), ["NVDA", "AAPL"])
        self.assertEqual(run.call_args.args[0][2:], ["daily", "--now", "2026-10-19T13:30:00Z", "--no-write", "--json"])
        self.assertEqual(run.call_args.kwargs["timeout"], 300)
        self.assertFalse(keys.keys() & run.call_args.kwargs["env"].keys())

    def test_distinguishes_no_matches_from_unavailable_data(self):
        for fetched in (1, 0):
            stdout = json.dumps({"counts": {"fetched": fetched}, "hits": []})
            with patch.object(loop.subprocess, "run", return_value=loop.subprocess.CompletedProcess(
                    [], 1, stdout, "")):
                if fetched:
                    self.assertEqual(loop.scan_symbols(START, 300), [])
                else:
                    with self.assertRaisesRegex(loop.LoopError, "fetched no charts"):
                        loop.scan_symbols(START, 300)


class AlpacaAdapter(unittest.TestCase):
    def test_eod_closure_uses_fixed_paper_host(self):
        keys = {"APCA_API_KEY_ID": "test-key", "APCA_API_SECRET_KEY": "test-secret"}
        with patch.dict(os.environ, keys):
            client = loop.Alpaca("iex", paper=True)
        with patch.object(client, "request") as request:
            client.close_position("exit-id", "TSLA", loop.number("2.5"))
        request.assert_called_once_with("https://paper-api.alpaca.markets", "/v2/orders", method="POST",
                                        payload={"client_order_id": "exit-id", "symbol": "TSLA", "qty": "2.5",
                                                 "side": "sell", "type": "market", "time_in_force": "day"})
        client.paper = False
        with self.assertRaisesRegex(loop.LoopError, "require --paper"):
            client.close_position("exit-id", "TSLA", 1)

    def test_validation_rejection_is_definitive_but_duplicate_id_is_ambiguous(self):
        keys = {"APCA_API_KEY_ID": "test-key", "APCA_API_SECRET_KEY": "test-secret"}
        with patch.dict(os.environ, keys):
            client = loop.Alpaca("iex", paper=True)
        for detail, expected in [("invalid stop price", loop.OrderRejected),
                                 ("client_order_id must be unique", loop.LoopError)]:
            with self.subTest(detail=detail):
                body = io.BytesIO(json.dumps({"code": 42210000, "message": detail}).encode())
                err = HTTPError(loop.PAPER + "/v2/orders", 422, "invalid", {}, body)
                with patch.object(client.opener, "open", side_effect=err):
                    with self.assertRaises(loop.LoopError) as failure:
                        client.request(loop.PAPER, "/v2/orders", method="POST", payload={})
                self.assertIs(type(failure.exception), expected)
                self.assertNotIn(detail, str(failure.exception))

    def test_timestamp_accepts_alpaca_nanoseconds(self):
        self.assertEqual(loop.utc("2026-10-19T10:15:00.123456789-04:00"), BREAKOUT.replace(microsecond=123456))

    def test_paper_bracket_uses_fixed_host_and_nested_rest_payload(self):
        keys = {"APCA_API_KEY_ID": "test-key", "APCA_API_SECRET_KEY": "test-secret"}
        with patch.dict(os.environ, keys):
            client = loop.Alpaca("iex", paper=True)
        data = {"symbol": "TSLA", "side": "buy", "qty": "8", "type": "limit", "time_in_force": "gtc",
                "limit_price": "364.18", "order_class": "bracket", "take_profit_limit_price": "375.90",
                "stop_loss_stop_price": "358.32"}
        with patch.object(client, "request") as request:
            client.submit("example", data)
        args, kwargs = request.call_args
        self.assertEqual(args, ("https://paper-api.alpaca.markets", "/v2/orders"))
        self.assertEqual(kwargs["method"], "POST")
        payload = kwargs["payload"]
        self.assertEqual(payload["take_profit"], {"limit_price": "375.90"})
        self.assertEqual(payload["stop_loss"], {"stop_price": "358.32"})
        self.assertEqual(payload["client_order_id"], "example")
        self.assertNotIn("take_profit_limit_price", payload)
        client.paper = False
        with self.assertRaisesRegex(loop.LoopError, "require --paper"):
            client.submit("example", data)


if __name__ == "__main__":
    unittest.main()
