import datetime
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT, FIX

ticket = load("trader-broker", "ticket")
check = load("trader-risk", "check")

CFG_PATH = os.path.join(ROOT, "trader-budget", "config.example.json")
ORDERS_PATH = os.path.join(FIX, "trader-risk", "orders-tsla.json")
PLAN_PATH = os.path.join(FIX, "trader-budget", "plan-tsla.json")
NOW = "2026-10-19 10:15"
TODAY = "2026-10-19"
AAPL = {"symbol": "AAPL", "side": "buy", "notional": "1250", "type": "market", "time_in_force": "day"}
BATCH = ["AAPL", "AXP", "GOOGL", "KO", "BAC"]
TSLA_CALL = {"symbol": "TSLA", "side": "buy", "qty": "8", "type": "market", "time_in_force": "day",
             "order_class": "bracket", "take_profit_limit_price": "370.04", "stop_loss_stop_price": "358.32"}
TSLA_PLAIN = ("BUY 8 TSLA, market, good for today / stop-loss 358.32 / take-profit 370.04 / max loss about "
              "$46.88 if the stop fills at 358.32 (it can fill worse in a fast market)")


def tsla(**over):
    with open(ORDERS_PATH) as fh:
        o = json.load(fh)["orders"][0]
    o.update(over)
    return o


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = ticket.main(argv)
    return code, out.getvalue(), err.getvalue()


class ExplicitYes(unittest.TestCase):
    def yes(self, reply, order=AAPL, batch=BATCH):
        return ticket.parse_yes(reply, order, batch)[0]

    def test_plain_yes_counts(self):
        for r in ("yes", "Yes.", "YES", "y", "yes place it", "Yes, buy it", "yes AAPL", "yes $1,250 of AAPL",
                  "yes 1250"):
            self.assertTrue(self.yes(r), r)

    def test_anything_else_does_not(self):
        for r in ("", "sure", "ok", "okay", "go", "do it", "yeah", "yep", "absolutely", "send it",
                  "yes to all", "yes, all of them", "yes to the rest", "yes both",
                  "yes AXP", "yes 1000", "yes but make it 1000", "yes?", "no", "not yes",
                  "yes, wait", "yes if it is under 340"):
            self.assertFalse(self.yes(r), r)

    def test_amount_must_match_this_order(self):
        sell = {"symbol": "KO", "side": "sell", "qty": "3", "type": "market", "time_in_force": "day"}
        self.assertTrue(self.yes("yes sell 3 KO", sell))
        self.assertFalse(self.yes("yes sell 4", sell))

    def test_a_bracket_yes(self):
        o = tsla()
        for r in ("yes", "yes 8 TSLA", "yes 358.32", "yes max loss 46.88", "yes target 370.04"):
            self.assertTrue(self.yes(r, o, ["TSLA"]), r)
        for r in ("yes 9", "yes 10 TSLA", "yes but stop at 357", "yes, stop 358.32", "yes AAPL", "sure"):
            self.assertFalse(self.yes(r, o, ["TSLA", "AAPL"]), r)

    def test_a_yes_that_takes_it_back_does_not(self):
        o = tsla()
        for r in ("Yes \u2014 don\u2019t place it", "Yes \u2014 don\u2019t place it, the price moved",
                  "yes, never mind", "yes nope", "yes nah", "yes abort", "yes skip it", "yes, scratch that",
                  "yes, actually no thanks", "yes 8 shares at 500", "yes 8 TSLA at 500", "yes 8 at 359",
                  "yes don\u02bct", "yes \U0001f44e", "yes sell 8 TSLA"):
            self.assertFalse(self.yes(r, o, ["TSLA"]), r)
        for r in ("Yes \u2014 place it", "yes, place the order", "yes buy 8 shares of TSLA", "Yes!"):
            self.assertTrue(self.yes(r, o, ["TSLA"]), r)


class TicketShape(unittest.TestCase):
    def test_tool_input_is_the_alpaca_call(self):
        o = dict(AAPL, why="from a list")
        self.assertEqual(ticket.tool_input(o), AAPL)
        self.assertEqual(ticket.tool_input({"symbol": "KO", "side": "buy", "qty": 3, "type": "limit",
                                            "limit_price": 89.5, "time_in_force": "day"}),
                         {"symbol": "KO", "side": "buy", "qty": "3", "type": "limit", "limit_price": "89.5",
                          "time_in_force": "day"})

    def test_the_bracket_call_leaves_out_why_and_plan(self):
        self.assertEqual(ticket.tool_input(tsla()), TSLA_CALL)
        self.assertEqual(ticket.fingerprint(tsla()), ticket.fingerprint(TSLA_CALL))

    def test_plain_english(self):
        self.assertEqual(ticket.plain(AAPL), "BUY $1,250 of AAPL, market order, good for today")
        self.assertEqual(ticket.plain({"symbol": "KO", "side": "sell", "qty": "1", "type": "limit",
                                       "limit_price": "95", "time_in_force": "gtc"}),
                         "SELL 1 share of KO, limit order at $95, good until canceled")
        self.assertEqual(ticket.plain(tsla()), TSLA_PLAIN)
        lim = tsla(type="limit", limit_price="364.00")
        self.assertEqual(ticket.plain(lim).split(" / ")[0], "BUY 8 TSLA, limit 364.00, good for today")
        self.assertEqual(ticket.max_loss(lim), (45.44, 358.32))
        no_plan = dict(TSLA_CALL)
        self.assertEqual(ticket.max_loss(no_plan), (None, 358.32))


class DesktopConfig(unittest.TestCase):
    def test_example_is_paper_with_placeholder_keys(self):
        with open(os.path.join(ROOT, "trader-broker", "claude_desktop_config.example.json")) as fh:
            server = json.load(fh)["mcpServers"]["alpaca"]
        self.assertEqual((server["command"], server["args"]), ("uvx", ["alpaca-mcp-server"]))
        self.assertEqual(server["env"]["ALPACA_PAPER_TRADE"], "true")
        for k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY"):
            self.assertIn("NEVER_IN_CHAT", server["env"][k])


class Flow(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.orders = os.path.join(self.d, "orders.json")
        shutil.copy(ORDERS_PATH, self.orders)
        self.cfg = os.path.join(self.d, "config.json")
        shutil.copy(CFG_PATH, self.cfg)
        self.risk = os.path.join(self.d, "state", "risk.json")
        self.state = os.path.join(self.d, "state", "broker.json")
        self.pf = os.path.join(self.d, "portfolio.json")
        self.none = os.path.join(self.d, "none")

    def tearDown(self):
        shutil.rmtree(self.d)

    def args(self, *extra, **kw):
        return list(extra) + ["--orders", self.orders, "--config", self.cfg, "--risk", self.risk,
                              "--state", self.state, "--now", kw.get("now", NOW)]

    def run_risk(self, now=NOW):
        with redirect_stdout(io.StringIO()):
            return check.main(["--orders", self.orders, "--config", self.cfg, "--portfolio", self.pf,
                               "--prices", self.none, "--state", self.state, "--positions", self.none, "--now", now,
                               "--out", self.risk])

    def state_doc(self):
        with open(self.state) as fh:
            return json.load(fh)

    def test_nothing_is_ready_before_the_risk_check(self):
        code, text, _ = run(self.args("show"))
        self.assertEqual(code, 1)
        self.assertIn("NOT READY", text)
        self.assertNotIn("Reply \"yes\"", text)
        code, _, err = run(self.args("approve", "--index", "1", "--reply", "yes"))
        self.assertEqual(code, 1)
        self.assertIn("not ready", err)

    def test_the_full_two_yes_flow(self):
        self.assertEqual(self.run_risk(), 0)
        code, text, _ = run(self.args("show", "--index", "1", "--account-number", "PA3ABCDEFG"))
        self.assertEqual(code, 0)
        self.assertIn("ORDER 1 of 1, PAPER account (verified with the broker), Alpaca", text)
        self.assertNotIn("NOT VERIFIED", text)
        for part in TSLA_PLAIN.split(" / "):
            self.assertIn("  " + part + "\n", text)
        self.assertIn("READY: trader-risk PASS", text)
        self.assertIn('"order_class": "bracket"', text)
        self.assertIn('"stop_loss_stop_price": "358.32"', text)
        self.assertNotIn('"plan"', text)
        self.assertNotIn('"why"', text)
        self.assertIn("Allow once", text)

        code, text, _ = run(self.args("approve", "--index", "1", "--reply", "sure"))
        self.assertEqual(code, 1)
        self.assertIn("Not recorded", text)
        self.assertFalse(os.path.exists(self.state))

        code, text, _ = run(self.args("approve", "--index", "1", "--reply", "yes", "--account-mode", "paper"))
        self.assertEqual(code, 0)
        self.assertIn("place_stock_order", text)
        self.assertNotIn("WARNING", text)
        self.assertEqual(json.loads(text[text.index("{"):text.rindex("}") + 1]), TSLA_CALL)
        code, _, err = run(self.args("approve", "--index", "1", "--reply", "yes"))
        self.assertEqual(code, 1)
        self.assertIn("APPROVED", err)

        code, text, _ = run(self.args("result", "--index", "1", "--status", "placed", "--broker-id", "abc123",
                                      "--filled-qty", "8", "--filled-price", "364.20", "--portfolio", self.pf,
                                      now="2026-10-19 10:16"))
        self.assertEqual(code, 0)
        st = self.state_doc()
        self.assertEqual([r["status"] for r in st["orders"]], ["approved", "placed", "filled"])
        appr, plc = st["orders"][0], st["orders"][1]
        self.assertEqual((appr["paper"], appr["account_verified"]), (True, True))
        self.assertEqual((appr["reply"], appr["kind"], appr["max_loss"], appr["date"]), ("yes", "entry", 46.88, TODAY))
        self.assertEqual(appr["at"], "2026-10-19T10:15:00-04:00")
        self.assertEqual((plc["broker_order_id"], plc["max_loss"], plc["kind"]), ("abc123", 46.88, "entry"))
        with open(self.pf) as fh:
            pf = json.load(fh)
        self.assertEqual(pf["cash"], 2086.4)
        self.assertEqual(pf["positions"][0]["shares"], 8)

        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertIn("DONE: placed", text)
        code, text, _ = run(["log", "--state", self.state, "--now", NOW])
        self.assertIn("1 placed today", text)
        self.assertIn("max loss $46.88", text)

        # trader-risk now counts it: a second TSLA buy today is a duplicate, and $46.88 is used
        res = check.check([tsla()], {"budget": 5000}, state=st, now=check.parse_now("2026-10-19 10:30"))
        self.assertIn("already placed today", " ".join(res["results"][0]["reasons"]))
        self.assertEqual((res["today"]["entries_placed"], res["today"]["loss_at_risk"]), (1, 46.88))

    def test_a_live_account_with_paper_in_the_config_is_refused(self):
        self.run_risk()
        for acct in (["--account-mode", "live"], ["--account-number", "3ABCDEFGH"]):
            code, text, _ = run(self.args("show", "--index", "1", *acct))
            self.assertEqual(code, 1)
            self.assertIn("LIVE ACCOUNT, REAL MONEY (MISMATCH)", text)
            self.assertIn("NOT READY: the broker is on a LIVE account", text)
            self.assertNotIn("PAPER account", text)
            self.assertNotIn("Reply \"yes\"", text)
            code, text, _ = run(self.args("show", "--index", "1", "--json", *acct))
            t = json.loads(text)
            self.assertEqual((code, t["ready"], t["paper"], t["account_verified"]), (1, False, False, True))
            code, _, err = run(self.args("approve", "--index", "1", "--reply", "yes", *acct))
            self.assertEqual(code, 1)
            self.assertIn("not ready", err)
            self.assertIn("LIVE account", err)
        self.assertFalse(os.path.exists(self.state))

    def test_a_paper_account_with_live_in_the_config_is_refused(self):
        with open(self.cfg) as fh:
            c = json.load(fh)
        c["paper"] = False
        with open(self.cfg, "w") as fh:
            json.dump(c, fh)
        self.run_risk()
        code, _, err = run(self.args("approve", "--index", "1", "--reply", "yes", "--account-mode", "paper"))
        self.assertEqual(code, 1)
        self.assertIn("PAPER account", err)
        self.assertFalse(os.path.exists(self.state))

    def test_conflicting_account_flags_are_an_error(self):
        self.run_risk()
        code, _, err = run(self.args("show", "--account-mode", "paper", "--account-number", "3ABCDEFGH"))
        self.assertEqual(code, 1)
        self.assertIn("live account", err)

    def test_an_unchecked_account_is_labeled_not_verified(self):
        self.run_risk()
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertEqual(code, 0)
        self.assertIn("ORDER 1 of 1, PAPER account (per trader/config.json, NOT VERIFIED with the broker), "
                      "Alpaca", text)
        self.assertIn("WARNING: nobody checked which account", text)
        code, text, _ = run(self.args("show", "--index", "1", "--json"))
        t = json.loads(text)
        self.assertEqual((t["account_verified"], t["paper"]), (False, True))
        self.assertIn("get_account_info", t["account_warning"])
        code, text, _ = run(self.args("approve", "--index", "1", "--reply", "yes"))
        self.assertEqual(code, 0)
        self.assertIn("WARNING", text)
        self.assertEqual(self.state_doc()["orders"][0]["account_verified"], False)

    def test_flatten_by_the_close(self):
        self.run_risk()
        run(self.args("approve", "--index", "1", "--reply", "yes"))
        run(self.args("result", "--index", "1", "--status", "placed", "--broker-id", "abc",
                      "--filled-qty", "8", "--filled-price", "364.20", "--portfolio", self.pf))
        late = "2026-10-19 15:55"
        code, text, _ = run(["flatten", "--symbol", "TSLA", "--qty", "8", "--orders", self.orders,
                             "--plan", PLAN_PATH, "--config", self.cfg, "--now", late])
        self.assertEqual(code, 0)
        self.assertIn("SELL 8 shares of TSLA, market order, good for today (flat by 15:55 New York)", text)
        self.assertIn("replaced 1 earlier proposal", text)
        self.assertIn("cancel_order_by_id", text)
        with open(self.orders) as fh:
            doc = json.load(fh)
        self.assertEqual(ticket.tool_input(doc["orders"][0]),
                         {"symbol": "TSLA", "side": "sell", "qty": "8", "type": "market", "time_in_force": "day"})
        self.assertEqual(self.run_risk(now=late), 0)       # after the 15:30 entry cutoff: an exit still passes
        with open(self.risk) as fh:
            self.assertEqual(json.load(fh)["results"][0]["kind"], "exit")
        code, text, _ = run(self.args("show", now=late))
        self.assertEqual(code, 0)
        self.assertIn("READY", text)
        self.assertEqual(run(self.args("approve", "--index", "1", "--reply", "yes sell 8 TSLA", now=late))[0], 0)
        code, _, _ = run(self.args("result", "--index", "1", "--status", "placed", "--filled-qty", "8",
                                   "--filled-price", "366.10", "--portfolio", self.pf, now="2026-10-19 15:56"))
        self.assertEqual(code, 0)
        with open(self.pf) as fh:
            pf = json.load(fh)
        self.assertEqual((pf["cash"], pf["positions"]), (5015.2, []))
        self.assertEqual(check.day_trades(self.state_doc(), TODAY), (1, ["2026-10-19 TSLA"]))
        code, _, err = run(["flatten", "--symbol", "TSLA", "--orders", self.orders, "--now", late])
        self.assertEqual(code, 1)
        self.assertIn("flatten needs --qty", err)
        self.assertIn("get_open_position TSLA", err)

    def test_flatten_with_the_broker_qty(self):
        code, text, _ = run(["flatten", "--symbol", "tsla", "--qty", "8", "--orders", self.orders,
                             "--plan", self.none, "--config", self.cfg, "--now", NOW])
        self.assertEqual(code, 0)
        with open(self.orders) as fh:
            order = json.load(fh)["orders"][0]
        self.assertEqual((order["qty"], order["broker_qty"]), ("8", "8"))
        self.assertNotIn("broker_qty", ticket.tool_input(order))
        code, _, err = run(["flatten", "--symbol", "TSLA", "--qty", "0", "--orders", self.orders])
        self.assertEqual(code, 1)
        self.assertIn("nothing to flatten", err)

    def test_flatten_after_an_unrecorded_stop_does_not_short(self):
        # portfolio.json still shows the 8 shares the bracket's stop sold at the broker
        self.run_risk()
        run(self.args("approve", "--index", "1", "--reply", "yes"))
        run(self.args("result", "--index", "1", "--status", "placed", "--broker-id", "abc",
                      "--filled-qty", "8", "--filled-price", "364.20", "--portfolio", self.pf))
        late = "2026-10-19 15:50"
        positions = os.path.join(self.d, "positions.json")
        with open(positions, "w") as fh:
            json.dump({"as_of": "2026-10-19T19:49:00Z", "positions": []}, fh)
        self.assertEqual(run(["flatten", "--symbol", "TSLA", "--qty", "8", "--orders", self.orders,
                              "--plan", PLAN_PATH, "--config", self.cfg, "--now", late])[0], 0)
        with redirect_stdout(io.StringIO()):
            code = check.main(["--orders", self.orders, "--config", self.cfg, "--portfolio", self.pf,
                               "--prices", self.none, "--state", self.state, "--positions", positions,
                               "--now", late, "--out", self.risk])
        self.assertEqual(code, 1)
        with open(self.risk) as fh:
            r = json.load(fh)["results"][0]
        self.assertEqual((r["verdict"], r["kind"]), ("BLOCK", "entry"))
        self.assertIn("short: the broker holds 0 TSLA shares, portfolio.json says 8", " ".join(r["reasons"]))
        code, text, _ = run(self.args("show", now=late))
        self.assertEqual(code, 1)
        self.assertIn("BLOCKED by trader-risk: short: the broker holds 0 TSLA shares", text)
        self.assertEqual(run(self.args("approve", "--index", "1", "--reply", "yes", now=late))[0], 1)

    def test_a_market_order_logs_the_risk_checks_max_loss(self):
        prices = os.path.join(self.d, "prices.json")
        with open(prices, "w") as fh:
            json.dump({"as_of": "2026-10-19T14:15:00Z", "prices": {"TSLA": 364.50}}, fh)
        with open(self.cfg) as fh:
            cfg = json.load(fh)
        cfg["min_reward_risk"] = 0.5
        with open(self.cfg, "w") as fh:
            json.dump(cfg, fh)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(check.main(["--orders", self.orders, "--config", self.cfg, "--portfolio", self.pf,
                                         "--prices", prices, "--state", self.state, "--now", NOW,
                                         "--out", self.risk]), 0)
        with open(self.risk) as fh:
            rv = json.load(fh)["results"][0]
        self.assertEqual((rv["verdict"], rv["max_loss"]), ("PASS", 49.44))
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertEqual(code, 0)
        self.assertIn("max loss about $49.44 if the stop fills at 358.32", text)
        self.assertNotIn("max loss about $46.88", text)
        code, text, _ = run(self.args("approve", "--index", "1", "--reply", "yes buy 8 TSLA, max loss 46.88"))
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(self.state))
        code, _, _ = run(self.args("approve", "--index", "1", "--reply", "yes"))
        self.assertEqual(code, 0)
        run(self.args("result", "--index", "1", "--status", "placed", now="2026-10-19 10:16"))
        appr, plc = self.state_doc()["orders"]
        self.assertEqual((appr["max_loss"], plc["max_loss"]), (49.44, 49.44))
        res = check.check([], {"budget": 5000}, state=self.state_doc(), now=check.parse_now("2026-10-19 10:30"))
        self.assertEqual(res["today"]["loss_at_risk"], 49.44)

    def test_a_bad_max_loss_in_the_risk_check_is_not_ready(self):
        self.run_risk()
        with open(self.risk) as fh:
            doc = json.load(fh)
        for bad in (-1, float("nan"), float("inf"), "lots", True):
            doc["results"][0]["max_loss"] = bad
            with open(self.risk, "w") as fh:
                json.dump(doc, fh)
            code, text, _ = run(self.args("show", "--index", "1"))
            self.assertEqual(code, 1, bad)
            self.assertIn("not a valid amount", text)
            code, _, err = run(self.args("approve", "--index", "1", "--reply", "yes"))
            self.assertEqual(code, 1, bad)
            self.assertIn("not a valid amount", err)
        self.assertFalse(os.path.exists(self.state))

    def test_an_edited_order_is_not_ready(self):
        self.run_risk()
        with open(self.orders) as fh:
            doc = json.load(fh)
        doc["orders"][0]["qty"] = "9"
        with open(self.orders, "w") as fh:
            json.dump(doc, fh)
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertEqual(code, 1)
        self.assertIn("was not in the last risk check", text)

    def test_yesterdays_check_does_not_count(self):
        self.run_risk(now="2026-10-16 10:15")
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertIn("not today", text)

    def real_args(self, *extra):
        return list(extra) + ["--orders", self.orders, "--config", self.cfg, "--risk", self.risk,
                              "--state", self.state]

    def real_ny(self):
        return ticket.to_eastern(ticket.parse_now(None))

    def edit_risk(self, **over):
        with open(self.risk) as fh:
            doc = json.load(fh)
        doc.update(over)
        for k, v in over.items():
            if v is None:
                del doc[k]
        with open(self.risk, "w") as fh:
            json.dump(doc, fh)

    def test_a_pinned_clock_check_is_not_ready_on_the_real_clock(self):
        ny = self.real_ny()
        self.assertEqual(self.run_risk(now=ny.strftime("%Y-%m-%d") + " 10:15"), 0)
        with open(self.risk) as fh:
            self.assertTrue(json.load(fh)["simulated"])
        code, text, _ = run(self.real_args("show"))
        self.assertEqual(code, 1)
        self.assertIn("NOT READY: the risk check ran on a pinned clock", text)
        code, text, _ = run(self.real_args("show", "--index", "1", "--json"))
        self.assertFalse(json.loads(text)["ready"])
        code, _, err = run(self.real_args("approve", "--index", "1", "--reply", "yes"))
        self.assertEqual(code, 1)
        self.assertIn("not ready", err)
        self.assertFalse(os.path.exists(self.state))

    def test_a_check_whose_clock_is_not_when_it_ran_is_not_ready(self):
        ny = self.real_ny()
        self.run_risk(now=ny.strftime("%Y-%m-%d") + " 10:15")
        real = ny.strftime("%Y-%m-%d %H:%M")
        self.edit_risk(simulated=None, now_new_york=(ny - datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M"))
        code, text, _ = run(self.real_args("show", "--index", "1"))
        self.assertEqual(code, 1)
        self.assertIn("on a clock set to", text)
        self.edit_risk(now_new_york=real, checked_at=None)
        self.assertIn("does not say when it ran", run(self.real_args("show", "--index", "1"))[1])
        self.edit_risk(checked_at=ticket.parse_now(None).strftime("%Y-%m-%dT%H:%M:%SZ"), simulated=False)
        code, text, _ = run(self.real_args("show", "--index", "1"))
        self.assertEqual(code, 0)
        self.assertIn("READY: trader-risk PASS", text)

    def test_a_yes_on_a_pinned_clock_is_a_rehearsal(self):
        self.run_risk()
        code, text, _ = run(self.args("approve", "--index", "1", "--reply", "yes"))
        self.assertEqual(code, 0)
        self.assertIn("REHEARSAL", text)
        self.assertNotIn("Now call place_stock_order", text)
        self.assertTrue(self.state_doc()["orders"][-1]["simulated"])

    def test_a_fill_cannot_be_dated_after_today(self):
        code, _, err = run(["fill", "--symbol", "KO", "--side", "buy", "--qty", "1", "--price", "90",
                            "--date", "2026-10-20", "--now", NOW, "--portfolio", self.pf, "--config", self.cfg,
                            "--state", self.state])
        self.assertEqual(code, 1)
        self.assertIn("after today", err)
        self.assertFalse(os.path.exists(self.state))

    def test_blocked_orders_are_never_ready(self):
        self.assertEqual(self.run_risk(now="2026-10-19 09:40"), 1)
        code, text, _ = run(self.args("show", "--index", "1", now="2026-10-19 09:40"))
        self.assertIn("BLOCKED by trader-risk: window: no new entries before 09:45", text)
        code, _, _ = run(self.args("approve", "--index", "1", "--reply", "yes", now="2026-10-19 09:40"))
        self.assertEqual(code, 1)

    def test_result_needs_an_approval_and_decline_is_logged(self):
        self.run_risk()
        code, _, err = run(self.args("result", "--index", "1", "--status", "placed"))
        self.assertEqual(code, 1)
        self.assertIn("no yes recorded", err)
        code, text, _ = run(self.args("decline", "--index", "1", "--reply", "no thanks"))
        self.assertEqual(code, 0)
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertIn("DONE: declined", text)

    def test_ibkr_tickets_send_the_final_yes_to_ibkr(self):
        with open(self.cfg) as fh:
            c = json.load(fh)
        c["broker"] = "ibkr"
        with open(self.cfg, "w") as fh:
            json.dump(c, fh)
        self.run_risk()
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertIn("Interactive Brokers", text)
        self.assertIn("after you approve it there", text)
        self.assertNotIn("place_stock_order", text)

    def test_fill_sell_relieves_the_oldest_lot(self):
        pf = {"cash": 0, "positions": [{"ticker": "KO", "shares": 3, "lots": [
            {"id": "KO-1", "date": "2025-01-02", "shares": 2, "cost": 120.0},
            {"id": "KO-2", "date": "2026-01-02", "shares": 1, "cost": 70.0}]}]}
        with open(self.pf, "w") as fh:
            json.dump(pf, fh)
        code, text, _ = run(["fill", "--symbol", "KO", "--side", "sell", "--qty", "2.5", "--price", "90",
                             "--date", TODAY, "--portfolio", self.pf, "--config", self.cfg, "--state", self.state])
        self.assertEqual(code, 0)
        with open(self.pf) as fh:
            pf = json.load(fh)
        self.assertEqual(pf["cash"], 225.0)
        lots = pf["positions"][0]["lots"]
        self.assertEqual([l["id"] for l in lots], ["KO-2"])
        self.assertEqual(lots[0]["shares"], 0.5)
        self.assertEqual(lots[0]["cost"], 35.0)
        self.assertEqual(self.state_doc()["orders"][-1]["status"], "filled")
        code, _, err = run(["fill", "--symbol", "KO", "--side", "sell", "--qty", "5", "--price", "90",
                            "--portfolio", self.pf, "--config", self.cfg, "--state", self.state])
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)


if __name__ == "__main__":
    unittest.main()
