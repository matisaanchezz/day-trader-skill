import datetime as dt
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from http.client import IncompleteRead
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from _load import FIX, load

loop = load("trader-broker", "paper_loop")
FIXTURE = Path(FIX) / "trader-entry" / "TSLA-2026-10-19-5m.json"
START = dt.datetime(2026, 10, 19, 13, 30)
BREAKOUT = dt.datetime(2026, 10, 19, 14, 15)


class Broker:
    def __init__(self, now):
        self.now = now
        self.feed = loop.Replay(FIXTURE, now)
        self.submissions = []
        self.cancellations = []
        self.orders = {}
        self.holdings = []
        self.extra_orders = []
        self.lost_ack = self.drop_submission = False
        self.truncated = False

    def clock(self):
        return {"timestamp": loop.wire_time(self.now()), "is_open": True,
                "next_close": loop.wire_time(START + dt.timedelta(hours=6, minutes=30))}

    def session_start(self, day):
        return START

    def chart(self, symbol, start, now, interval):
        bars = self.feed.chart_data["bars"]
        return {"symbol": symbol, "bars": bars[1:] if self.truncated else bars}

    def account(self):
        return {"id": "account", "status": "ACTIVE", "trading_blocked": False, "account_blocked": False,
                "cash": "100000", "buying_power": "200000"}

    def list_orders(self, status, after=None):
        return [row for row in self.orders.values() if status == "all" or row["status"] in loop.ACTIVE
                ] + (self.extra_orders if status == "all" else [])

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
        return loop.Runner(self.broker, loop.Journal(self.state if paper else None), cfg or {},
                           lambda: self.now, self.events.append, self.kill.exists, paper=paper)

    def tick(self, *symbols, at=BREAKOUT):
        self.now = at
        self.runner.tick(symbols or ["TSLA"])

    def test_dry_run_checks_and_reserves_but_never_submits(self):
        self.runner = self.make_runner(paper=False)
        with patch.object(loop.risk, "check", wraps=loop.risk.check) as check:
            self.tick()
            self.tick()
        self.assertEqual(check.call_count, 1)
        self.assertEqual(len(self.runner.orders), 1)
        self.assertEqual(self.events[-1]["event"], "dry_run")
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
        row = next(iter(self.broker.orders.values()))
        row.update(status="partially_filled", filled_qty="2")
        self.broker.holdings = [{"symbol": "TSLA", "qty": "2", "current_price": "365"}]
        self.kill.touch()
        self.tick("AAPL")
        self.assertEqual(self.broker.cancellations, [])
        self.assertEqual(len(self.broker.submissions), 1)
        self.assertEqual(next(iter(self.runner.orders.values()))["remaining"], "2")
        self.assertIn("position lacks an active matching stop", self.events[-1]["reason"])

    def test_filled_entry_keeps_protective_bracket_on_kill(self):
        self.tick()
        client_id, order = self.broker.submissions[0]
        row = self.broker.orders[client_id]
        row.update(status="filled", filled_qty=order["qty"])
        leg = {"side": "sell", "symbol": "TSLA", "status": "new", "qty": row["qty"], "filled_qty": "0"}
        row["legs"] = [dict(leg, type="stop", id="stop", stop_price=order["stop_loss_stop_price"]),
                       dict(leg, type="limit", id="target", limit_price=order["take_profit_limit_price"])]
        self.broker.holdings = [{"symbol": "TSLA", "qty": row["qty"], "current_price": "365"}]
        self.kill.touch()
        self.tick("AAPL")
        self.assertEqual(self.broker.cancellations, [])
        self.assertEqual(self.events[-1]["reason"], "kill switch is active")

    def test_position_mismatch_and_untracked_closed_orders_block_entries(self):
        self.broker.holdings = [{"symbol": "TSLA", "qty": "1", "current_price": "365"}]
        self.broker.extra_orders = [{"id": "external-filled-order", "status": "filled"}]
        self.tick()
        self.assertIn("positions do not match", self.events[-1]["reason"])
        self.assertIn("untracked orders", self.events[-1]["reason"])
        self.assertEqual(self.broker.submissions, [])

    def test_default_trade_count_and_per_trade_limit(self):
        for symbol in ("TSLA", "AAPL", "MSFT", "NVDA"):
            self.tick(symbol)
        self.assertEqual(len(self.broker.submissions), 3)
        self.assertTrue(all(o["plan"]["max_loss"] <= 50 for _, o in self.broker.submissions))
        self.assertIn("your limit is 3 a day", " ".join(self.events[-1]["reasons"]))

    def test_configured_limits_allow_higher_trade_risk_but_reserve_daily_risk(self):
        self.runner = self.make_runner({"max_loss_per_trade_usd": 65, "max_daily_loss_usd": 110,
                                        "max_trades_per_day": 5, "max_order_usd": 6000})
        self.tick()
        self.tick("AAPL")
        self.assertEqual(len(self.broker.submissions), 1)
        self.assertGreater(self.broker.submissions[0][1]["plan"]["max_loss"], 50)
        self.assertIn("daily loss:", " ".join(self.events[-1]["reasons"]))

    def test_configured_budget_covers_pending_and_filled_buys_together(self):
        self.runner = self.make_runner({"budget": 5000, "cash_buffer_pct": 0})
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
        self.runner = self.make_runner({"max_position_pct": 100})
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

    def test_sizes_down_to_the_broker_cash_buffer_without_a_configured_budget(self):
        self.runner = self.make_runner({"max_position_pct": 100})
        account = dict(self.broker.account(), cash="6400", buying_power="6400")
        with patch.object(self.broker, "account", return_value=account):
            self.tick()
            self.tick("AAPL")
        self.assertEqual([order["qty"] for _, order in self.broker.submissions], ["8", "7"])

    def test_stale_data_and_incomplete_range_are_rejected(self):
        self.tick(at=BREAKOUT + dt.timedelta(minutes=5))
        self.assertEqual(self.events[-1]["reason"], "stale breakout")
        self.broker.truncated = True
        self.tick()
        self.assertEqual(self.events[-1]["reason"], "incomplete opening range")
        self.assertEqual(self.broker.submissions, [])

    def test_replay_requires_no_credentials(self):
        out = io.StringIO()
        with patch.dict(os.environ, {}, clear=True), redirect_stdout(out), patch.object(loop, "build_opener") as opener:
            self.assertEqual(loop.main(["--replay", str(FIXTURE)]), 0)
        opener.assert_not_called()
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(events[-1]["event"], "replay_complete")
        self.assertEqual(events[-1]["proposals"], 1)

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


class AlpacaAdapter(unittest.TestCase):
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
