"""Standalone Alpaca paper ORB runner. It does not use the Claude connector."""

import argparse
import datetime as dt
from decimal import Decimal, DecimalException, ROUND_DOWN
import fcntl
import gzip
from http.client import HTTPException
import importlib.util
import json
import math
import os
from pathlib import Path
import re
from statistics import mean
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


def load(folder, name):
    path = Path(__file__).resolve().parent.parent / folder / (name + ".py")
    spec = importlib.util.spec_from_file_location("paper_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


entry = load("trader-entry", "entry")
exits = load("trader-exit", "exit")
size = load("trader-budget", "size")
risk = load("trader-risk", "check")
timemachine = load("trader-timemachine", "timemachine")
PAPER = "https://paper-api.alpaca.markets"
DATA = "https://data.alpaca.markets"
UTC = dt.timezone.utc
ACTIVE = {"accepted", "pending_new", "new", "partially_filled", "pending_cancel",
          "held", "accepted_for_bidding", "done_for_day", "stopped", "suspended", "calculated"}
TERMINAL = {"filled", "canceled", "expired", "rejected"}
WORKING_STOP = {"new", "partially_filled"}
SCANNER = Path(__file__).resolve().parent.parent / "trader-scanner" / "scan.py"
HISTORY_DAYS = 60


class LoopError(Exception):
    pass


class OrderRejected(LoopError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def utc(value):
    value = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), value)
    stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise LoopError("server timestamp has no timezone")
    return stamp.astimezone(UTC).replace(tzinfo=None)


def wire_time(stamp):
    return stamp.isoformat(timespec="seconds") + "Z"


def number(value):
    n = Decimal(str(value))
    if not n.is_finite():
        raise LoopError("non-finite numeric value")
    return n


def fill_notional(order, qty):
    if not qty:
        return Decimal(0)
    try:
        price = number(order.get("filled_avg_price"))
    except (DecimalException, LoopError):
        return None
    return qty * price if price > 0 else None


def scan_symbols(now, timeout):
    env = {k: v for k, v in os.environ.items() if k not in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY")}
    try:
        result = subprocess.run([sys.executable, str(SCANNER), "daily", "--now", wire_time(now),
                                 "--no-write", "--json"], capture_output=True, text=True, env=env,
                                timeout=timeout)
    except subprocess.TimeoutExpired:
        raise LoopError("daily scan timed out") from None
    except OSError:
        raise LoopError("could not start the daily scanner") from None
    if result.returncode not in (0, 1) or not result.stdout:
        detail = result.stderr.strip()
        raise LoopError(detail if detail.startswith("scan.py: ") else "daily scanner failed")
    try:
        doc = json.loads(result.stdout)
        symbols = list(dict.fromkeys(h["symbol"] for h in doc["hits"]))
        if not all(risk.TICKER.fullmatch(s) for s in symbols):
            raise ValueError
        if not doc["counts"]["fetched"]:
            raise LoopError("daily scanner fetched no charts")
    except (KeyError, TypeError, ValueError):
        raise LoopError("invalid daily scanner output") from None
    return symbols


def config(raw):
    cfg = dict(risk.DEFAULTS, **raw)
    if cfg["paper"] is not True:
        raise LoopError("set paper to true; this runner cannot use a live account")
    cfg.update(budget=10000 if cfg["budget"] is None else cfg["budget"],
               risk_per_trade_pct=raw.get("risk_per_trade_pct", 1),
               max_trades_per_day=raw.get("max_trades_per_day", risk.OFF),
               max_orders_per_day=raw.get("max_orders_per_day", risk.OFF),
               scanner_watchlist_limit=raw.get("scanner_watchlist_limit", 25),
               eod_close_minutes=raw.get("eod_close_minutes", 10),
               wait_for_open=raw.get("wait_for_open", True),
               timemachine_enabled=raw.get("timemachine_enabled", False),
               timemachine_min_trades=raw.get("timemachine_min_trades", 10),
               timemachine_min_expectancy_r=raw.get("timemachine_min_expectancy_r", 0.10))
    integers = ("eod_close_minutes", "scanner_watchlist_limit", "timemachine_min_trades")
    keys = ("budget", "risk_per_trade_pct", *integers)
    if "max_daily_loss_usd" in raw:
        keys += ("max_daily_loss_usd",)
    for key in keys:
        integer = key in integers
        value = cfg[key]
        if (type(value) not in (int, float) or not math.isfinite(value) or value <= 0
                or (integer and value != int(value))):
            raise LoopError(key + " must be a positive " + ("integer" if integer else "number"))
    if cfg["risk_per_trade_pct"] > 1 or cfg["eod_close_minutes"] > 390:
        raise LoopError("risk_per_trade_pct cannot exceed 1; eod_close_minutes cannot exceed 390")
    if type(cfg["wait_for_open"]) is not bool:
        raise LoopError("wait_for_open must be a boolean")
    if type(cfg["timemachine_enabled"]) is not bool:
        raise LoopError("timemachine_enabled must be a boolean")
    expectancy = cfg["timemachine_min_expectancy_r"]
    if type(expectancy) not in (int, float) or not math.isfinite(expectancy) or not 0 <= expectancy <= 1:
        raise LoopError("timemachine_min_expectancy_r must be between 0 and 1")
    budget = number(cfg["budget"])
    daily_limit = budget * 3 / 100
    if "max_daily_loss_usd" in raw:
        daily_limit = min(daily_limit, number(raw["max_daily_loss_usd"]))
    cfg["max_daily_loss_usd"] = float(daily_limit)
    cap = budget * number(cfg["risk_per_trade_pct"]) / 100
    if "max_loss_per_trade_usd" in raw:
        value = raw["max_loss_per_trade_usd"]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise LoopError("max_loss_per_trade_usd must be a positive number")
        cap = min(cap, number(value))
    cfg["max_loss_per_trade_usd"] = float(cap.quantize(Decimal("0.01"), rounding=ROUND_DOWN))
    if not cfg["max_loss_per_trade_usd"]:
        raise LoopError("planned risk cap must be at least one cent")
    cfg.update(allow_margin=False, allow_short=False, allow_options=False, require_stop=True)
    try:
        risk.validate_config(cfg)
    except risk.RiskError as exc:
        raise LoopError(str(exc)) from None
    return cfg


def orb_plan(symbol, day, trigger, opening):
    plan = exits.compute(trigger["price"], "or_mid", None, "r", Decimal(1),
                         opening["high"], opening["low"])
    return dict(plan, symbol=symbol, date=day, setup="orb", entry_time=trigger["time"])


def group_bars(bars):
    days = {}
    for bar in bars:
        day = entry.to_eastern(entry.utc_of(bar["t"])).date().isoformat()
        days.setdefault(day, []).append(bar)
    return days


def historical_expectancy(chart, before, interval, cfg):
    """Score the paper loop's ORB on complete regular sessions before today."""
    results = []
    step = entry.INTERVALS[interval]
    for day, bars in group_bars(chart["bars"]).items():
        if day >= before:
            continue
        date = dt.date.fromisoformat(day)
        opening, closing = entry.session(date)
        if closing != entry.CLOSE:
            continue
        cutoff = dt.datetime.combine(date, closing) - dt.timedelta(minutes=cfg["eod_close_minutes"])
        at = entry.eastern_to_utc(cutoff)
        res = entry.evaluate({"symbol": chart["symbol"], "bars": bars}, at, interval=interval, cfg=cfg)
        trigger = res["trigger"]
        closed = res["_bars"]
        expected = (cutoff - dt.datetime.combine(date, opening)).total_seconds() // step
        if (not trigger or len(closed) != expected
                or closed[trigger["bar_index"]]["end"] >= cutoff):
            continue
        try:
            plan = orb_plan(chart["symbol"], day, trigger, res["opening_range"])
        except exits.PlanError:
            continue
        _, result = timemachine.replay_outcome(closed[trigger["bar_index"]:],
                                               *(float(plan[k]) for k in ("entry", "stop", "target")))
        results.append(result)
    return {"samples": len(results), "expectancy_r": mean(results) if results else None,
            "win_rate": sum(r > 0 for r in results) / len(results) if results else None}


class Alpaca:
    def __init__(self, feed, paper=False):
        key, secret = os.getenv("APCA_API_KEY_ID"), os.getenv("APCA_API_SECRET_KEY")
        if not key or not secret:
            raise LoopError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY (or use --replay without credentials)")
        self.headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
                        "Content-Type": "application/json", "Accept": "application/json"}
        self.opener = build_opener(NoRedirect())
        self.feed = feed
        self.paper = paper

    def request(self, host, path, method="GET", params=None, payload=None, missing=False):
        if method != "GET" and (not self.paper or host != PAPER):
            raise LoopError("broker writes require --paper")
        url = host + path + ("?" + urlencode(params) if params else "")
        data = json.dumps(payload).encode() if payload is not None else None
        try:
            with self.opener.open(Request(url, data=data, headers=self.headers, method=method), timeout=10) as resp:
                body = resp.read()
                return json.loads(body) if body else None
        except HTTPError as e:
            if missing and e.code == 404:
                return None
            message = "%s %s returned HTTP %s" % (method, path.split(":")[0], e.code)
            if method == "POST" and path == "/v2/orders" and e.code in {400, 401, 403, 422}:
                try:
                    body = json.loads(e.read())
                    detail = body["message"].lower()
                    if type(body["code"]) is int and detail and not any(
                            word in detail for word in ("client_order_id", "client order id", "duplicate", "unique")):
                        raise OrderRejected(message) from None
                except (AttributeError, HTTPException, KeyError, OSError, TypeError, ValueError):
                    pass
            raise LoopError(message) from None
        except (HTTPException, URLError, OSError, ValueError):
            raise LoopError("%s request failed or returned invalid JSON" % method) from None

    def clock(self):
        return self.request(PAPER, "/v2/clock")

    def session_start(self, day):
        rows = self.request(PAPER, "/v2/calendar", params={"start": day, "end": day})
        if len(rows) != 1 or rows[0]["date"] != day:
            raise LoopError("broker calendar disagrees with clock")
        local_open = dt.datetime.fromisoformat(day + "T" + rows[0]["open"])
        return entry.eastern_to_utc(local_open)

    def account(self):
        return self.request(PAPER, "/v2/account")

    def positions(self):
        return self.request(PAPER, "/v2/positions")

    def list_orders(self, status, after=None):
        params = {"status": status, "limit": 500, "nested": "false"}
        if after is not None:
            params["after"] = wire_time(after)
        rows = self.request(PAPER, "/v2/orders", params=params)
        if len(rows) >= 500:
            raise LoopError("too many orders to reconcile")
        return rows

    def lookup(self, client_id, order_id=None):
        if order_id is None:
            parent = self.request(PAPER, "/v2/orders:by_client_order_id",
                                  params={"client_order_id": client_id}, missing=True)
            if parent is None:
                return None
            order_id = parent["id"]
        return self.request(PAPER, "/v2/orders/" + quote(order_id, safe=""),
                            params={"nested": "true"}, missing=True)

    def chart(self, symbol, start, now, interval):
        bars, token = [], None
        params = {"timeframe": "1Min" if interval == "1m" else "5Min", "feed": self.feed,
                  "adjustment": "raw", "start": wire_time(start), "end": wire_time(now), "limit": 10000}
        for _ in range(10):
            if token:
                params["page_token"] = token
            page = self.request(DATA, "/v2/stocks/%s/bars" % quote(symbol, safe=""), params=params)
            for bar in page["bars"] or []:
                stamp = entry.ts_of(utc(bar["t"]))
                prices = {key: float(number(bar[key])) for key in ("o", "h", "l", "c")}
                if min(prices.values()) <= 0 or not all(map(math.isfinite, prices.values())):
                    raise LoopError("invalid bar price")
                bars.append(dict(prices, t=stamp, v=int(bar["v"])))
            token = page.get("next_page_token")
            if not token:
                return {"symbol": symbol, "bars": bars}
        raise LoopError("market data exceeded the page limit")

    def submit(self, client_id, order):
        payload = {key: order[key] for key in ("symbol", "side", "qty", "type", "time_in_force",
                                               "limit_price", "order_class")}
        payload.update(client_order_id=client_id,
                       take_profit={"limit_price": order["take_profit_limit_price"]},
                       stop_loss={"stop_price": order["stop_loss_stop_price"]})
        return self.request(PAPER, "/v2/orders", method="POST", payload=payload)

    def cancel(self, order_id):
        self.request(PAPER, "/v2/orders/" + quote(order_id, safe=""), method="DELETE")

    def close_position(self, client_id, symbol, qty):
        payload = {"client_order_id": client_id, "symbol": symbol, "qty": str(abs(qty)),
                   "side": "sell" if qty > 0 else "buy", "type": "market", "time_in_force": "day"}
        return self.request(PAPER, "/v2/orders", method="POST", payload=payload)


class Journal:
    def __init__(self, path=None):
        self.path = path
        self.state = {"account": None, "orders": {}}
        if path and path.exists():
            self.state = json.loads(path.read_text(encoding="utf-8"))
        if set(self.state) != {"account", "orders"} or not isinstance(self.state["orders"], dict):
            raise LoopError("invalid journal")

    def save(self):
        if self.path:
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.state, stream, sort_keys=True, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
            fd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


class Runner:
    def __init__(self, broker, journal, cfg, clock, emit, killed=lambda: False, paper=False, interval="5m"):
        self.broker, self.journal, self.cfg = broker, journal, config(cfg)
        self.clock, self.emit, self.killed = clock, emit, killed
        self.paper, self.interval, self.started = paper, interval, clock()
        self.orders = journal.state["orders"]
        self.seen = set()
        self.flat_day = None
        self.poll_by = None
        self.scan_day = None
        self.scan_watchlist = []
        self.score_day = None
        self.scores = {}

    def log(self, event, **fields):
        self.emit(dict(fields, event=event, at=wire_time(self.clock())))

    def checked_account(self):
        account = self.broker.account()
        if (account["status"] != "ACTIVE" or account["trading_blocked"] is not False
                or account["account_blocked"] is not False or not account["id"]):
            raise LoopError("paper account is not active and available for trading")
        if self.journal.state["account"] is None and not self.orders:
            self.journal.state["account"] = account["id"]
            self.journal.save()
        if self.journal.state["account"] != account["id"]:
            raise LoopError("journal belongs to a different paper account")
        return account

    def reconcile(self, day, cancel_entries, eod_flat=False):
        account = self.checked_account()
        orders = self.broker.list_orders("open")
        positions = self.broker.positions()
        if eod_flat and (orders or positions):
            raise LoopError("account is no longer flat during end-of-day reconciliation")
        known, held, reserved, unsafe = set(), {}, Decimal(0), []
        eod_orders = None
        for client_id, rec in self.orders.items():
            if rec.get("settled"):
                known.update(rec["broker_ids"])
                continue
            parent = self.broker.lookup(client_id, rec.get("broker_id"))
            if parent is None:
                if eod_flat and rec["status"] == "reserved" and not rec.get("broker_id"):
                    rec.update(status="not_found_at_eod", settled=True, remaining="0", closed_on=day)
                    self.journal.save()
                    self.log("eod_reservation_released", client_order_id=client_id)
                else:
                    unsafe.append("order not found: " + client_id)
                continue
            qty, status, filled = number(parent["qty"]), parent["status"], number(parent["filled_qty"])
            if (parent["client_order_id"] != client_id or parent["symbol"] != rec["symbol"]
                    or parent["side"] != "buy" or parent["order_class"] != "bracket"
                    or parent["type"] != "limit" or parent["time_in_force"] != "gtc"
                    or qty != number(rec["qty"]) or number(parent["limit_price"]) != number(rec["limit_price"])
                    or not 0 <= filled <= qty or status not in ACTIVE | TERMINAL
                    or (status == "filled" and filled != qty)):
                unsafe.append("entry order mismatch: " + client_id)
                continue
            known.add(parent["id"])
            legs = parent.get("legs") or []
            sold, stop_ok, exit_fills = Decimal(0), False, []
            for leg in legs:
                leg_filled = number(leg["filled_qty"])
                if (leg["symbol"] != rec["symbol"] or leg["side"] != "sell"
                        or leg["type"] not in {"limit", "stop"}
                        or (leg["type"] == "limit" and number(leg["limit_price"]) != number(rec["target"]))
                        or (leg["type"] == "stop" and number(leg["stop_price"]) != number(rec["stop"]))
                        or not 0 <= leg_filled <= number(leg["qty"])):
                    raise LoopError("bracket leg mismatch: " + client_id)
                known.add(leg["id"])
                sold += leg_filled
                if leg_filled:
                    exit_fills.append((leg, leg_filled))
            remaining = filled - sold
            terminal = status in TERMINAL and all(leg["status"] in TERMINAL for leg in legs)
            if eod_flat and terminal and remaining >= 0:
                if remaining:
                    if eod_orders is None:
                        midnight = entry.eastern_to_utc(dt.datetime.fromisoformat(day))
                        eod_orders = self.broker.list_orders("all", after=midnight)
                    prefix = "orb-eod-" + day + "-" + rec["symbol"] + "-"
                    for order in eod_orders:
                        client_order_id = order["client_order_id"]
                        if (client_order_id.startswith(prefix) and client_order_id[len(prefix):].isdecimal()
                                and order["symbol"] == rec["symbol"] and order["side"] == "sell"
                                and order["type"] == "market" and order["status"] in TERMINAL):
                            close_filled = number(order["filled_qty"])
                            if 0 < close_filled <= number(order["qty"]):
                                exit_fills.append((order, close_filled))
                remaining = Decimal(0)
            for leg in legs:
                if (leg["type"] == "stop"
                        and (leg["status"] in WORKING_STOP or (leg["status"] == "held" and status == "filled"))
                        and number(leg["stop_price"]) == number(rec["stop"])
                        and number(leg["qty"]) - number(leg["filled_qty"]) == remaining):
                    stop_ok = True
            if remaining < 0:
                unsafe.append("bracket sold more than it filled: " + client_id)
            elif remaining:
                held[rec["symbol"]] = held.get(rec["symbol"], 0) + remaining
                if not stop_ok:
                    unsafe.append("position lacks an active matching stop: " + client_id)
            if status in ACTIVE:
                reserved += (qty - filled) * number(rec["limit_price"])
                if (cancel_entries or rec["date"] != day) and filled == 0 and status != "pending_cancel":
                    self.broker.cancel(parent["id"])
                    self.log("cancel_requested", client_order_id=client_id)
            settled = terminal and remaining == 0
            changes = {"status": status, "filled_qty": str(filled), "remaining": str(remaining), "settled": settled,
                       "broker_id": parent["id"], "broker_ids": sorted([parent["id"]] + [leg["id"] for leg in legs])}
            if settled:
                changes["closed_on"] = day
                costs = fill_notional(parent, filled)
                proceeds = [fill_notional(order, qty) for order, qty in exit_fills]
                if (sum(qty for _, qty in exit_fills) == filled and costs is not None
                        and all(value is not None for value in proceeds)):
                    pnl = sum(proceeds) - costs
                    if exit_fills:
                        try:
                            stamps = [utc(order["filled_at"]) for order, _ in exit_fills]
                            changes["closed_on"] = entry.to_eastern(max(stamps)).date().isoformat()
                        except (AttributeError, KeyError, TypeError, ValueError, LoopError):
                            if rec["date"] != day:
                                pnl = min(pnl, Decimal(0))
                    changes["realized_pnl"] = str(pnl)
            elif exit_fills and 0 < sold <= filled:
                risk_per_share = number(rec["max_loss"]) / qty
                costs = fill_notional(parent, filled)
                entry_price = costs / filled if costs is not None else number(rec["limit_price"])
                realized_loss = Decimal(0)
                for order, exit_qty in exit_fills:
                    proceeds = fill_notional(order, exit_qty)
                    realized_loss += (entry_price * exit_qty - proceeds if proceeds is not None
                                      else risk_per_share * exit_qty)
                pending = qty - filled if status in ACTIVE else Decimal(0)
                exposure = max(realized_loss, Decimal(0)) + risk_per_share * (remaining + pending)
                changes["open_risk"] = str(max(number(rec["max_loss"]), exposure))
            if any(rec.get(key) != value for key, value in changes.items()):
                rec.update(changes)
                self.journal.save()
                self.log("reconciled", client_order_id=client_id, **changes)

        if any(row["id"] not in known for row in orders):
            unsafe.append("untracked orders")
        if not eod_flat and self.cfg.get("pdt_guard") and number(account["daytrade_count"]) >= 3:
            unsafe.append("broker day-trade count has reached the PDT guard")
        actual = {p["symbol"]: number(p["qty"]) for p in positions}
        if actual != held:
            unsafe.append("positions do not match reconciled fills")
        if unsafe:
            raise LoopError("; ".join(unsafe))
        gross_cash = number(account["cash"])
        cash = min(gross_cash, number(account["buying_power"])) - reserved
        allocated = reserved + sum(number(p["cost_basis"]) for p in positions)
        return {"cash": float(cash), "gross_cash": float(gross_cash), "positions": positions,
                "allocated": float(allocated)}

    def flatten(self, day):
        self.checked_account()
        prefix = "orb-eod-" + day + "-"
        orders = self.broker.list_orders("open")
        if orders:
            for order in orders:
                if (not (order["client_order_id"].startswith(prefix) and order["type"] == "market")
                        and order["status"] != "pending_cancel"):
                    self.broker.cancel(order["id"])
                    self.log("eod_cancel_requested", broker_order_id=order["id"])
            return False
        positions = self.broker.positions()
        if not positions:
            if any(not rec.get("settled") for rec in self.orders.values()):
                self.reconcile(day, cancel_entries=False, eod_flat=True)
            if self.flat_day != day:
                self.flat_day = day
                self.log("eod_flat")
            return True

        midnight = entry.eastern_to_utc(dt.datetime.fromisoformat(day))
        exits = [o for o in self.broker.list_orders("all", after=midnight)
                 if o["client_order_id"].startswith(prefix) and o["type"] == "market"]
        failures = []
        for position in positions:
            symbol, qty = position["symbol"], number(position["qty"])
            previous = [o for o in exits if o["symbol"] == symbol]
            if not qty or any(o["status"] not in TERMINAL for o in previous):
                continue
            if previous:
                last = max(previous, key=lambda o: int(o["client_order_id"].rsplit("-", 1)[1]))
                if (last["side"] != ("sell" if qty > 0 else "buy")
                        or abs(qty) > number(last["qty"]) - number(last["filled_qty"])):
                    failures.append(symbol + ": position does not match the latest end-of-day close fill")
                    continue
            market, stamp = self.market_clock()
            if not self.is_closing(market, stamp):
                raise LoopError("market is no longer in the end-of-day close window")
            client_id = prefix + symbol + "-" + str(len(previous) + 1)
            try:
                ack = self.broker.close_position(client_id, symbol, qty)
                if not isinstance(ack, dict) or ack.get("client_order_id") != client_id or not ack.get("id"):
                    raise LoopError("invalid end-of-day closure acknowledgement")
            except LoopError as exc:
                failures.append(f"{symbol}: {exc}")
                continue
            self.log("eod_close_submitted", symbol=symbol, qty=str(qty), client_order_id=client_id,
                     broker_order_id=ack["id"])
        if failures:
            raise LoopError("; ".join(failures))
        return False

    def risk_state(self):
        return {"orders": [dict(rec, status="placed", kind="entry", side="buy")
                           for rec in self.orders.values()]}

    def daily_risk_used(self, day):
        planned = realized = Decimal(0)
        for rec in self.orders.values():
            if not self.paper:
                if rec["date"] == day:
                    planned += number(rec["max_loss"])
            elif not rec.get("settled"):
                planned += number(rec.get("open_risk", rec["max_loss"]))
            elif rec.get("closed_on", rec["date"]) == day:
                if "realized_pnl" in rec:
                    realized += number(rec["realized_pnl"])
                elif rec["status"] == "rejected" and rec.get("filled_qty", "0") == "0":
                    continue
                else:
                    planned += number(rec.get("open_risk", rec["max_loss"]))
        return planned + max(-realized, Decimal(0))

    def tick(self, symbols):
        try:
            return self.run_tick(symbols)
        except (LoopError, risk.RiskError, entry.EntryError) as exc:
            self.log("halt", reason=str(exc))
        except (KeyError, TypeError, ValueError, DecimalException, OverflowError, OSError):
            self.log("halt", reason="invalid data or journal I/O failure")

    def market_clock(self):
        market = self.broker.clock()
        stamp = utc(market["timestamp"])
        if abs((stamp - self.clock()).total_seconds()) > 30:
            raise LoopError("broker clock is not synchronized")
        return market, stamp

    def eod_start(self, market):
        return utc(market["next_close"]) - dt.timedelta(minutes=self.cfg["eod_close_minutes"])

    def is_closing(self, market, stamp):
        return market["is_open"] is True and stamp >= self.eod_start(market)

    def close_session(self, market, now, day):
        self.poll_by = min(utc(market["next_close"]), now + dt.timedelta(seconds=15))
        if (not self.paper or self.flatten(day)) and self.cfg["wait_for_open"]:
            return utc(market["next_open"])

    def session_symbols(self, day, now):
        if self.scan_day != day:
            timeout = min(300, (self.poll_by - self.clock()).total_seconds())
            if timeout <= 0:
                return []
            self.scan_day = day
            self.scan_watchlist = []
            try:
                self.scan_watchlist = scan_symbols(now, timeout)[:int(self.cfg["scanner_watchlist_limit"])]
            except LoopError as exc:
                self.log("scanner_unavailable", date=day, reason=str(exc))
            else:
                self.log("scanner_watchlist", date=day, symbols=self.scan_watchlist)
        return self.scan_watchlist

    def run_tick(self, symbols):
        self.poll_by = None
        market, now = self.market_clock()
        local = entry.to_eastern(now)
        day = local.date().isoformat()
        if market["is_open"] is not True:
            self.poll_by = utc(market["next_open"])
            if self.paper and self.flat_day != day:
                try:
                    self.reconcile(day, cancel_entries=True)
                except LoopError as exc:
                    self.log("halt", reason=str(exc))
            return self.poll_by if self.cfg["wait_for_open"] else None
        self.poll_by = self.eod_start(market)
        if self.is_closing(market, now):
            return self.close_session(market, now, day)
        window = risk.window_check(local, self.cfg)[0]
        killed = self.killed()
        if self.paper:
            portfolio = self.reconcile(day, killed or bool(window))
        else:
            allocated = sum(float(r["qty"]) * float(r["limit_price"]) for r in self.orders.values()
                            if r["date"] == day)
            gross_cash = float(self.cfg["budget"])
            portfolio = {"cash": gross_cash - allocated, "gross_cash": gross_cash,
                         "positions": [], "allocated": allocated}
        if killed:
            self.log("halt", reason="kill switch is active")
            return
        if symbols is None:
            symbols = self.session_symbols(day, now)
            if not symbols:
                return
        if window:
            return
        start = self.broker.session_start(day)
        if entry.to_eastern(start).time() != entry.OPEN:
            raise LoopError("broker session open does not match ORB session")
        if now <= start:
            return
        try:
            if self.cfg["timemachine_enabled"]:
                signals = []
                for symbol in symbols:
                    if self.is_closing(market, self.clock()):
                        break
                    signal = self.find_signal(symbol, day, start, portfolio)
                    if signal and not self.is_closing(market, self.clock()):
                        score = self.score_signal(symbol, day, start)
                        if score is not None:
                            signals.append((score, symbol, signal))
                        else:
                            self.seen.add((signal[0], signal[3]))
                for _, symbol, signal in sorted(signals, key=lambda row: row[0], reverse=True):
                    if self.is_closing(market, self.clock()) or self.consider(symbol, day, start, portfolio, signal):
                        break
            else:
                for symbol in symbols:
                    if self.is_closing(market, self.clock()) or self.consider(symbol, day, start, portfolio):
                        break
        except Exception:
            now = self.clock()
            if self.is_closing(market, now):
                self.close_session(market, now, day)
            raise
        now = self.clock()
        if self.is_closing(market, now):
            return self.close_session(market, now, day)

    def score_signal(self, symbol, day, start):
        if self.score_day != day:
            self.score_day = day
            self.scores.clear()
        if symbol in self.scores:
            return self.scores[symbol]
        try:
            history_start = entry.eastern_to_utc(entry.to_eastern(start) - dt.timedelta(days=HISTORY_DAYS))
            chart = self.broker.chart(symbol, history_start, start, self.interval)
            stats = historical_expectancy(chart, day, self.interval, self.cfg)
        except (LoopError, entry.EntryError, KeyError, TypeError, ValueError, DecimalException):
            self.log("timemachine_skip", symbol=symbol, reason="history unavailable")
            return
        score = stats["expectancy_r"]
        if stats["samples"] < self.cfg["timemachine_min_trades"]:
            self.log("timemachine_skip", symbol=symbol, reason="insufficient samples", **stats)
            return
        if score < self.cfg["timemachine_min_expectancy_r"]:
            self.log("timemachine_skip", symbol=symbol, reason="expectancy below minimum", **stats)
            return
        self.log("timemachine_pass", symbol=symbol, **stats)
        self.scores[symbol] = score
        return score

    def find_signal(self, symbol, day, start, portfolio):
        client_id = "orb-paper-" + day + "-" + symbol
        if client_id in self.orders or any(p["symbol"] == symbol for p in portfolio["positions"]):
            return
        if any(r["symbol"] == symbol and not r.get("settled") for r in self.orders.values()):
            return
        chart = self.broker.chart(symbol, start, self.clock(), self.interval)
        now = self.clock()
        res = entry.evaluate(chart, now, interval=self.interval, cfg=self.cfg)
        opening = res["opening_range"]
        if opening is None or opening["bars"] != opening["of"]:
            self.log("skip", symbol=symbol, reason="incomplete opening range")
            return
        trigger = res["trigger"]
        if not trigger:
            return
        step = entry.INTERVALS[self.interval]
        bar_end = start + dt.timedelta(seconds=(trigger["bar_index"] + 1) * step)
        signal = (client_id, bar_end)
        if signal in self.seen:
            return
        latest = res["_bars"][-1]["slot"]
        if (bar_end <= self.started or latest != trigger["bar_index"]
                or not 0 <= (now - bar_end).total_seconds() < step):
            self.seen.add(signal)
            self.log("skip", symbol=symbol, reason="stale breakout")
            return
        return client_id, trigger, opening, bar_end, step

    def consider(self, symbol, day, start, portfolio, signal=None):
        signal = signal or self.find_signal(symbol, day, start, portfolio)
        if signal is None:
            return
        client_id, trigger, opening, bar_end, step = signal
        self.seen.add((client_id, bar_end))
        if not 0 <= (self.clock() - bar_end).total_seconds() < step:
            self.log("skip", symbol=symbol, reason="stale breakout")
            return
        state = self.risk_state()
        used = self.daily_risk_used(day)
        remaining = number(self.cfg["max_daily_loss_usd"]) - used
        remaining = remaining.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if remaining <= 0:
            self.log("blocked", symbol=symbol, reasons=["daily loss: no planned risk remaining"])
            return
        sizing_cfg = self.cfg
        if remaining < number(self.cfg["max_loss_per_trade_usd"]):
            sizing_cfg = dict(self.cfg, max_loss_per_trade_usd=float(remaining))
        prices = {p["symbol"]: float(number(p["current_price"])) for p in portfolio["positions"]}
        account, _ = risk.account(self.cfg, portfolio, prices)
        cash = account["cash"]
        buffer = risk.cash_buffer(self.cfg, portfolio["gross_cash"], account["values"])
        try:
            plan = orb_plan(symbol, day, trigger, opening)
            budget = self.cfg["budget"]
            budget_buffer = round(budget * (risk.limit(self.cfg, "cash_buffer_pct") or 0) / 100, 2)
            spendable_cash = min(cash - buffer, budget - budget_buffer - portfolio["allocated"])
            sized = size.size_trade(plan, sizing_cfg, budget=budget,
                                    limit=plan["entry"], today=day, spendable_cash=spendable_cash)
        except (size.SizeError, exits.PlanError) as exc:
            self.log("blocked", symbol=symbol, reason=str(exc))
            return
        order = size.bracket_order(sized)
        if order is None:
            if sizing_cfg is not self.cfg and sized["qty"] == 0 and sized["bound_by"] == "max loss":
                self.log("blocked", symbol=symbol, reasons=["daily loss: not enough planned risk for one share"])
            else:
                self.log("blocked", symbol=symbol, reason=sized["refusal"])
            return
        order.update(time_in_force="gtc", client_order_id=client_id)
        verdict = risk.check([order], self.cfg, portfolio=portfolio, prices=prices, state=state,
                             now=self.clock(), cash_buffer_base=portfolio["gross_cash"],
                             daily_loss_used=float(used))["results"][0]
        if verdict["verdict"] != "PASS":
            self.log("blocked", symbol=symbol, reasons=verdict["reasons"])
            return
        if self.killed():
            raise LoopError("kill switch is active")
        if self.paper:
            market, stamp = self.market_clock()
            if (market["is_open"] is not True or self.is_closing(market, stamp)
                    or not 0 <= (stamp - bar_end).total_seconds() < step
                    or risk.window_check(entry.to_eastern(stamp), self.cfg)[0]):
                raise LoopError("entry window or bar freshness changed before submission")
            if self.killed():
                raise LoopError("kill switch is active")
        rec = {key: order[key] for key in ("symbol", "qty", "limit_price")}
        rec.update(date=day, max_loss=verdict["max_loss"], stop=order["stop_loss_stop_price"],
                   target=order["take_profit_limit_price"], status="reserved", settled=not self.paper, broker_ids=[])
        if not self.paper:
            rec["bar_end"] = wire_time(bar_end)
        self.orders[client_id] = rec
        self.journal.save()
        cost = float(rec["qty"]) * float(rec["limit_price"])
        portfolio["cash"] -= cost
        portfolio["allocated"] += cost
        self.log("reserved" if self.paper else "dry_run", client_order_id=client_id, **rec, verdict="PASS")
        if self.paper:
            if self.killed():
                rec.update(status="aborted", settled=True)
                self.journal.save()
                raise LoopError("kill switch is active")
            try:
                ack = self.broker.submit(client_id, order)
                if not isinstance(ack, dict) or ack.get("client_order_id") != client_id or not ack.get("id"):
                    raise LoopError("invalid order acknowledgement")
            except OrderRejected as exc:
                rec.update(status="rejected", settled=True, filled_qty="0", closed_on=day, realized_pnl="0")
                self.journal.save()
                self.log("rejected", client_order_id=client_id, reason=str(exc))
                return True
            except LoopError:
                self.log("submission_uncertain", client_order_id=client_id)
                raise
            rec["broker_id"] = ack["id"]
            self.journal.save()
            self.log("submitted", client_order_id=client_id, broker_order_id=ack["id"])
            return True


class Replay:
    def __init__(self, path, clock):
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as fixture:
            self.chart_data = entry.parse_chart(fixture.read(), "")
        self.symbol = self.chart_data["symbol"]
        self.now = clock
        self.chart_data["data_time"] = None
        self.days = group_bars(self.chart_data["bars"])

    def chart(self, symbol, start, now, interval):
        first = entry.to_eastern(start).date().isoformat()
        last = entry.to_eastern(now).date().isoformat()
        if first == last:
            bars = self.days.get(first, [])
        else:
            bars = [bar for day, rows in self.days.items() if first <= day < last for bar in rows
                    if entry.ts_of(start) <= bar["t"] < entry.ts_of(now)]
        return dict(self.chart_data, bars=bars)

    def performance(self, orders, interval, cfg):
        results = []
        pnl = 0.0
        step = entry.INTERVALS[interval]
        for order in orders:
            day = dt.date.fromisoformat(order["date"])
            close = dt.datetime.combine(day, entry.session(day)[1])
            cutoff = close - dt.timedelta(minutes=cfg["eod_close_minutes"])
            trigger_bar = entry.ts_of(utc(order["bar_end"])) - step
            last_bar = entry.ts_of(entry.eastern_to_utc(cutoff)) // step * step - step
            slots = {bar["t"]: bar for bar in self.days[order["date"]]}
            stamps = range(trigger_bar, last_bar + 1, step)
            if not stamps or any(ts not in slots for ts in stamps):
                continue
            price, stop, target = (float(order[k]) for k in ("limit_price", "stop", "target"))
            _, result = timemachine.replay_outcome([slots[ts] for ts in stamps], price, stop, target)
            results.append(result)
            pnl += result * (price - stop) * float(order["qty"])
        return {"modeled_trades": len(results),
                "win_rate": round(sum(r > 0 for r in results) / len(results), 4) if results else None,
                "expectancy_r": round(mean(results), 4) if results else None,
                "pnl_usd": round(pnl, 2)}

    def clock(self):
        now = self.now()
        local = entry.to_eastern(now)
        close = entry.eastern_to_utc(dt.datetime.combine(local.date(), entry.session(local.date())[1]))
        return {"timestamp": wire_time(now), "is_open": now < close, "next_close": wire_time(close),
                "next_open": wire_time(entry.eastern_to_utc(dt.datetime.combine(
                    local.date() + dt.timedelta(days=1), entry.OPEN)))}

    def session_start(self, day):
        return entry.eastern_to_utc(dt.datetime.combine(dt.date.fromisoformat(day), entry.OPEN))


def emit(event):
    print(json.dumps(event, sort_keys=True), flush=True)


def run(args):
    default_config = Path("trader/config.json")
    config_path = args.config or (default_config if default_config.exists() else None)
    raw = json.loads(config_path.read_text(encoding="utf-8")) if config_path else {}
    if args.timemachine is not None:
        raw["timemachine_enabled"] = args.timemachine
    interval = args.interval or "5m"
    killed = lambda: args.kill_file.exists()
    if args.replay:
        clock = lambda: now
        feed = Replay(args.replay, clock)
        interval = args.interval or feed.chart_data["meta"].get("dataGranularity") or "5m"
        if interval not in entry.INTERVALS:
            raise LoopError("replay requires 1m or 5m bars")
        step = entry.INTERVALS[interval]
        ends = sorted({entry.utc_of(b["t"] + step) for b in feed.chart_data["bars"] if b["t"] % step == 0})
        if not ends:
            raise LoopError("no replay bars")
        now = ends[0] - dt.timedelta(seconds=step)
        runner = Runner(feed, Journal(), raw, clock, emit, killed, interval=interval)
        for now in ends:
            runner.tick([feed.symbol])
        runner.log("replay_complete", symbol=feed.symbol, bars=len(ends), proposals=len(runner.orders),
                   timemachine_enabled=runner.cfg["timemachine_enabled"],
                   **feed.performance(runner.orders.values(), interval, runner.cfg))
        return
    symbols = list(dict.fromkeys(s.upper() for s in args.symbols)) if args.symbols else None
    if symbols is not None and not all(risk.TICKER.fullmatch(s) for s in symbols):
        raise LoopError("only US stock and ETF tickers are supported")
    broker = Alpaca(args.feed, args.paper)

    def loop(journal):
        runner = Runner(broker, journal, raw, entry.utc_now, emit, killed, args.paper, interval)
        runner.log("started", mode="paper" if args.paper else "dry_run", feed=args.feed, symbols=symbols)
        while True:
            next_open = runner.tick(symbols)
            if args.once:
                break
            delay = (next_open - runner.clock()).total_seconds() if next_open else 0
            if delay > 0:
                runner.log("waiting_for_open", next_open=wire_time(next_open))
            elif runner.poll_by is not None:
                delay = min(args.every, max(1, (runner.poll_by - runner.clock()).total_seconds()))
            else:
                delay = args.every
            time.sleep(delay)

    if args.paper:
        args.state.parent.mkdir(parents=True, exist_ok=True)
        with args.state.with_suffix(args.state.suffix + ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise LoopError("journal is already locked by another runner") from None
            loop(Journal(args.state))
    else:
        loop(Journal())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--paper", action="store_true", help="submit paper orders; omitted means read-only dry run")
    mode.add_argument("--replay", type=Path, help="replay a saved Yahoo chart fixture without network or credentials")
    parser.add_argument("--symbols", nargs="+", help="US stocks or ETFs to watch instead of the daily scanner")
    parser.add_argument("--config", type=Path, help="budget config (default: trader/config.json if present)")
    parser.add_argument("--state", type=Path, default=Path("trader/state/alpaca-paper.json"))
    parser.add_argument("--kill-file", type=Path, default=Path("trader/state/alpaca-paper.kill"))
    parser.add_argument("--feed", choices=("iex", "sip"), default="iex")
    parser.add_argument("--interval", choices=("1m", "5m"))
    scoring = parser.add_mutually_exclusive_group()
    scoring.add_argument("--timemachine", action="store_true", help="opt in to historical filtering and ranking")
    scoring.add_argument("--no-timemachine", action="store_false", dest="timemachine",
                         help="bypass historical filtering and ranking even if enabled in config")
    parser.set_defaults(timemachine=None)
    parser.add_argument("--every", type=int, default=15, help="seconds between polls")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    if args.every <= 0:
        parser.error("--every must be positive")
    try:
        run(args)
        return 0
    except KeyboardInterrupt:
        return 130
    except LoopError as exc:
        print("paper_loop.py: %s" % exc, file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError, DecimalException):
        print("paper_loop.py: invalid input or journal I/O failure", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
