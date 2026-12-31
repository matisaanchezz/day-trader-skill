"""Paper broker, indicators and account reconciliation for daily swing bots."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException, ROUND_DOWN, ROUND_UP
import fcntl
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from ticket import to_eastern


PAPER = "https://paper-api.alpaca.markets"
DATA = "https://data.alpaca.markets"
TERMINAL = {"filled", "canceled", "expired", "rejected", "replaced"}
CENT = Decimal("0.01")
SYMBOL = re.compile(r"[A-Z]{1,5}(?:\.[A-Z])?")
ENTRY_BUFFER = Decimal("0.001")
FILL_WAIT_SECONDS = 30


class BotError(Exception):
    pass


class OrderRejected(BotError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def require_paper_host():
    if os.environ.get("APCA_API_BASE_URL", PAPER).rstrip("/") != PAPER:
        raise BotError("APCA_API_BASE_URL must be " + PAPER)


class AlpacaDailyClient:
    def __init__(self, feed="iex", paper=False, dry_run=True):
        require_paper_host()
        key = os.environ.get("APCA_API_KEY_ID")
        secret = os.environ.get("APCA_API_SECRET_KEY")
        if not key or not secret:
            raise BotError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY or use --replay")
        self.headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret,
                        "Content-Type": "application/json", "Accept": "application/json"}
        self.opener = build_opener(NoRedirect())
        self.feed = feed
        self.paper = paper
        self.dry_run = dry_run

    def request(self, host, path, method="GET", params=None, payload=None, missing=False):
        require_paper_host()
        if host not in (PAPER, DATA) or not path.startswith("/v2/"):
            raise BotError("unsupported Alpaca host")
        if method != "GET" and (not self.paper or self.dry_run or host != PAPER):
            raise BotError("writes require --paper without --dry-run")
        url = host + path + ("?" + urlencode(params) if params else "")
        data = json.dumps(payload).encode() if payload is not None else None
        try:
            with self.opener.open(Request(url, data=data, headers=self.headers, method=method), timeout=10) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except HTTPError as exc:
            if missing and exc.code == 404:
                return None
            message = "%s %s returned HTTP %s" % (method, path, exc.code)
            if method == "POST" and path == "/v2/orders" and exc.code in {400, 401, 403, 422}:
                try:
                    error = json.loads(exc.read())
                    detail = error["message"].lower()
                    if type(error["code"]) is int and detail and not any(
                            word in detail for word in ("client_order_id", "client order id", "duplicate", "unique")):
                        raise OrderRejected(message) from None
                except (AttributeError, HTTPException, KeyError, OSError, TypeError, ValueError):
                    pass
            raise BotError(message) from None
        except (HTTPException, URLError, OSError, ValueError):
            raise BotError("%s %s failed or returned invalid JSON" % (method, path)) from None

    def account(self):
        return self.request(PAPER, "/v2/account")

    def clock(self):
        return self.request(PAPER, "/v2/clock")

    def calendar(self, start, end):
        return self.request(PAPER, "/v2/calendar", params={"start": start, "end": end})

    def positions(self):
        return self.request(PAPER, "/v2/positions")

    def list_orders(self, status="open", after=None, nested=True, symbol=None):
        params = {"status": status, "limit": 500, "nested": str(nested).lower()}
        if after:
            params["after"] = after
        if symbol:
            params["symbols"] = symbol
        rows = self.request(PAPER, "/v2/orders", params=params)
        if len(rows) >= 500:
            raise BotError("order listing may be incomplete; refusing to reconcile")
        return rows

    def lookup(self, client_id, order_id=None):
        if order_id is None:
            order = self.request(PAPER, "/v2/orders:by_client_order_id",
                                 params={"client_order_id": client_id}, missing=True)
            if order is None:
                return None
            order_id = order["id"]
        return self.request(PAPER, "/v2/orders/" + quote(order_id, safe=""),
                            params={"nested": "true"}, missing=True)

    def daily_bars(self, symbol, start_date, end_date):
        path = "/v2/stocks/%s/bars" % quote(symbol, safe="")
        params = {"timeframe": "1Day", "adjustment": "split", "feed": self.feed,
                  "start": start_date, "end": end_date}
        bars = []
        for _ in range(10):
            page = self.request(DATA, path, params=params)
            bars.extend(page["bars"] or [])
            token = page.get("next_page_token")
            if not token:
                return bars
            params["page_token"] = token
        raise BotError("daily bars exceeded the page limit")

    def latest_quote(self, symbol):
        return self.request(DATA, "/v2/stocks/%s/quotes/latest" % quote(symbol, safe=""),
                            params={"feed": self.feed})["quote"]

    def submit_oto_buy(self, client_id, symbol, qty, stop_price, limit_price):
        return self.request(PAPER, "/v2/orders", method="POST", payload={
            "client_order_id": client_id, "symbol": symbol, "side": "buy", "qty": str(qty),
            "type": "limit", "limit_price": str(limit_price), "order_class": "oto",
            "time_in_force": "gtc", "stop_loss": {"stop_price": str(stop_price)}})

    def submit_market_sell(self, client_id, symbol, qty):
        return self.request(PAPER, "/v2/orders", method="POST", payload={
            "client_order_id": client_id, "symbol": symbol, "side": "sell", "qty": str(qty),
            "type": "market", "time_in_force": "day"})

    def cancel(self, order_id):
        self.request(PAPER, "/v2/orders/" + quote(order_id, safe=""), method="DELETE")


def sma(values, period):
    return sum(map(number, values[-period:])) / period if len(values) >= period else None


def wilder(values, period):
    if len(values) < period:
        return None
    average = sum(values[:period]) / period
    for value in values[period:]:
        average = (average * (period - 1) + value) / period
    return average


def rsi_wilder(closes, period=2):
    changes = [curr - prev for prev, curr in zip(closes, closes[1:])]
    gain = wilder([max(x, x * 0) for x in changes], period)
    loss = wilder([max(-x, x * 0) for x in changes], period)
    if gain is None:
        return None
    if not loss:
        return 100.0 if gain else 50.0
    return 100 - 100 / (1 + gain / loss)


def atr_wilder(bars, period=14):
    return wilder([max(curr["h"] - curr["l"], abs(curr["h"] - prev["c"]),
                       abs(curr["l"] - prev["c"])) for prev, curr in zip(bars, bars[1:])], period)


def highest_close(closes, period=20):
    return max(closes[-period - 1:-1]) if len(closes) > period else None


def number(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise BotError("expected a finite number")
    return result


def compute_allocation(account, allocation_pct, deployed_notional):
    allocation_pct = number(allocation_pct)
    if not 0 < allocation_pct <= 1:
        raise BotError("allocation-pct must be positive and at most 1")
    equity = number(account["equity"])
    cash = number(account["cash"])
    non_marginable = account.get("non_marginable_buying_power")
    if non_marginable not in (None, ""):
        cash = min(cash, number(non_marginable))
    allocated = equity * allocation_pct
    return equity, allocated, max(Decimal(0), min(allocated - deployed_notional, cash))


def size_position(entry_price, stop_price, allocated_capital, available_capital, risk_pct=CENT):
    entry_price, stop_price, allocated_capital, available_capital, risk_pct = map(
        number, (entry_price, stop_price, allocated_capital, available_capital, risk_pct))
    if not 0 < risk_pct <= CENT:
        raise BotError("risk-pct must be positive and at most 0.01")
    if not entry_price > stop_price > 0:
        raise BotError("expected entry_price > stop_price > 0")
    risk_qty = (allocated_capital * risk_pct / (entry_price - stop_price)).to_integral_value(rounding=ROUND_DOWN)
    cash_qty = (available_capital / entry_price).to_integral_value(rounding=ROUND_DOWN)
    return max(0, int(min(risk_qty, cash_qty)))


@contextmanager
def file_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BotError("another daily bot is using " + str(path)) from None
        yield


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def checked_account(broker):
    account = broker.account()
    if (account["status"] != "ACTIVE" or account["trading_blocked"] is not False
            or account["account_blocked"] is not False
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", account["id"])):
        raise BotError("paper account is inactive, blocked or missing a valid id")
    return account


def active(order):
    return order["status"] not in TERMINAL


def filled(order):
    return number(order["filled_qty"])


def flatten(orders):
    for order in orders:
        yield order
        yield from flatten(order.get("legs") or [])


class BotLedger:
    def __init__(self, path, bot_id, prefix, read_only=False, seed=None):
        self.path = Path(path).resolve() if path is not None else None
        self.read_only = read_only
        self.state = {"account_id": None, "bot_id": bot_id, "prefix": prefix,
                      "positions": {}, "closed": []}
        if self.path and self.path.exists():
            self.state = read_json(self.path)
        elif seed is not None:
            self.state.update(seed)
        if (self.state["bot_id"] != bot_id or self.state["prefix"] != prefix
                or not isinstance(self.state["positions"], dict) or not isinstance(self.state["closed"], list)):
            raise BotError("ledger does not belong to this bot or is invalid")
        self.entry_orders = {}
        self.stop_orders = {}
        self.exit_orders = {}
        self.held = {}
        self.open_orders = {}

    @property
    def positions(self):
        return self.state["positions"]

    @property
    def prefix(self):
        return self.state["prefix"]

    def save(self):
        if self.path and not self.read_only:
            save_json(self.path, self.state)

    def close(self, symbol, reason):
        self.state["closed"].append(dict(self.positions.pop(symbol), symbol=symbol, reason=reason))

    def owned_order(self, broker, symbol, record, role):
        client_id = record[role + "_client_id"]
        if not client_id.startswith(self.prefix):
            raise BotError("ledger contains a foreign order for " + symbol)
        order = broker.lookup(client_id, record.get(role + "_order_id"))
        if order is None:
            raise BotError("unresolved %s order for %s: %s" % (role, symbol, client_id))
        side = "buy" if role == "entry" else "sell"
        if order["client_order_id"] != client_id or order["side"] != side or order["symbol"] != symbol:
            raise BotError("ledger order does not match Alpaca for " + symbol)
        record[role + "_order_id"] = order["id"]
        return order

    def reconcile(self, broker):
        account = checked_account(broker)
        account_id = self.state["account_id"]
        if account_id not in (None, account["id"]) or (account_id is None and self.positions):
            raise BotError("ledger belongs to a different paper account")
        self.state["account_id"] = account["id"]
        self.open_orders = {o["id"]: o for o in flatten(broker.list_orders()) if active(o)}
        self.held = {p["symbol"]: p for p in broker.positions()}
        self.entry_orders.clear()
        self.stop_orders.clear()
        self.exit_orders.clear()
        for symbol, record in list(self.positions.items()):
            entry = self.owned_order(broker, symbol, record, "entry")
            legs = entry.get("legs") or []
            if legs and (len(legs) != 1 or legs[0]["symbol"] != symbol or legs[0]["side"] != "sell"
                         or legs[0]["type"] != "stop"):
                raise BotError("unexpected protective legs for " + symbol)
            exit_order = self.owned_order(broker, symbol, record, "exit") if record.get("exit_client_id") else None
            exit_fills = filled(exit_order) if exit_order else 0
            attached_stop = legs[0] if legs else None
            stop = attached_stop
            prior_stop_fills = 0
            if record.get("stop_client_id"):
                if active(entry) or not attached_stop or active(attached_stop):
                    raise BotError("replacement stop conflicts with the entry or attached stop for " + symbol)
                prior_stop_fills = filled(attached_stop)
                stop = self.owned_order(broker, symbol, record, "stop")
                prior_exit_fills = (exit_fills if exit_fills
                                    and timestamp(exit_order["submitted_at"]) < timestamp(stop["submitted_at"])
                                    else 0)
                if (stop["type"] != "stop" or stop["time_in_force"] != "gtc"
                        or number(stop["stop_price"]) != number(record["stop_price"])
                        or number(stop["qty"]) != filled(entry) - prior_stop_fills - prior_exit_fills):
                    raise BotError("replacement stop does not match the position for " + symbol)
            elif record.get("stop_order_id") and (not stop or stop["id"] != record["stop_order_id"]):
                raise BotError("protective stop identity changed for " + symbol)
            self.entry_orders[symbol] = entry
            if stop:
                self.stop_orders[symbol] = stop
                record["stop_order_id"] = stop["id"]
            if exit_order:
                self.exit_orders[symbol] = exit_order
            owns_qty = filled(entry) - prior_stop_fills - (filled(stop) if stop else 0) - exit_fills
            held = self.held.get(symbol)
            if not active(entry) and not (stop and active(stop)) and not (exit_order and active(exit_order)):
                if owns_qty == 0 or held is None:
                    reason = "stopped_out" if stop and filled(stop) else "exit_filled" if exit_order else (
                        "no_position" if filled(entry) else "entry_unfilled")
                    self.close(symbol, reason)
                    continue
            if owns_qty < 0 or (owns_qty and (not held or held["side"] != "long"
                                             or number(held["qty"]) != owns_qty)):
                raise BotError("cannot verify exclusive owned quantity for " + symbol)
            if not owns_qty and held:
                raise BotError("foreign position conflicts with pending entry for " + symbol)
            record["qty"] = str(owns_qty)
        self.save()
        return account, set(self.held), {o["symbol"] for o in self.open_orders.values()}

    def deployed(self):
        total = Decimal(0)
        for symbol, record in self.positions.items():
            entry = self.entry_orders[symbol]
            price = number(record["entry_price"])
            if symbol in self.held:
                cost = number(record["qty"]) * max(price, number(entry["filled_avg_price"]))
                total += max(cost, number(self.held[symbol]["market_value"]))
            if active(entry):
                total += (number(entry["qty"]) - filled(entry)) * price
        return total

    def verify_exclusive(self, broker, symbol):
        entry = self.entry_orders[symbol]
        related = {order["id"] for order in flatten([entry])}
        if symbol in self.stop_orders:
            related.add(self.stop_orders[symbol]["id"])
        if symbol in self.exit_orders:
            related.add(self.exit_orders[symbol]["id"])
        if any(o["symbol"] == symbol and o["id"] not in related for o in self.open_orders.values()):
            raise BotError("foreign open orders conflict with " + symbol)
        start = timestamp(entry["submitted_at"]) - timedelta(seconds=1)
        history = broker.list_orders(status="all", after=start.isoformat(), symbol=symbol)
        if any(o["id"] not in related and filled(o) for o in flatten(history) if o["symbol"] == symbol):
            raise BotError("foreign fills conflict with " + symbol)


class EntryReservations:
    def __init__(self, path=None):
        self.path = path
        self.pending = read_json(path) if path and path.exists() else {}

    def save(self):
        if self.path:
            save_json(self.path, self.pending)

    def reconcile(self, broker, held_symbols, open_symbols, writable):
        for symbol, client_id in list(self.pending.items()):
            order = broker.lookup(client_id)
            if order is None:
                continue
            if order["client_order_id"] != client_id or order["symbol"] != symbol or order["side"] != "buy":
                raise BotError("account entry reservation conflicts with Alpaca for " + symbol)
            legs = order.get("legs") or []
            stopped_out = (len(legs) == 1 and legs[0]["side"] == "sell"
                           and legs[0]["symbol"] == symbol and legs[0]["type"] == "stop"
                           and legs[0]["status"] == "filled" and filled(legs[0]) == filled(order) > 0)
            if (symbol in held_symbols or symbol in open_symbols
                    or (not active(order) and (not filled(order) or stopped_out))):
                del self.pending[symbol]
        if writable:
            self.save()

    def add(self, symbol, client_id):
        self.pending[symbol] = client_id
        self.save()

    def discard(self, symbol):
        del self.pending[symbol]
        self.save()


def timestamp(stamp):
    stamp = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), stamp)
    result = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise BotError("broker returned timezone-naive timestamp")
    return result


class ReplayBroker:
    def __init__(self, fixture_doc):
        self.doc = fixture_doc

    def account(self):
        return self.doc["account"]

    def clock(self):
        return self.doc["clock"]

    def calendar(self, start, end):
        return [row for row in self.doc["calendar"] if start <= row["date"] <= end]

    def positions(self):
        return self.doc.get("positions", [])

    def list_orders(self, status="open", after=None, nested=True, symbol=None):
        return [order for order in self.doc.get("orders", [])
                if (status == "all" or any(active(o) for o in flatten([order])))
                and (not symbol or order["symbol"] == symbol)
                and (not after or timestamp(order["submitted_at"]) >= timestamp(after))]

    def lookup(self, client_id, order_id=None):
        for order in flatten(self.doc.get("orders", [])):
            if order["id"] == order_id or order["client_order_id"] == client_id:
                return order
        return None

    def daily_bars(self, symbol, start_date, end_date):
        return [bar for bar in self.doc.get("bars", {}).get(symbol, [])
                if start_date <= bar["t"][:10] <= end_date[:10]]

    def latest_quote(self, symbol):
        return self.doc.get("quotes", {}).get(symbol)

    def _write(self, *args, **kwargs):
        raise BotError("replay is read-only")

    submit_oto_buy = submit_market_sell = cancel = _write


class DailyRun:
    def __init__(self, broker, ledger, reservations, strategy, options, emit):
        self.broker = broker
        self.ledger = ledger
        self.reservations = reservations
        self.strategy = strategy
        self.options = options
        self.emit = emit
        self.bars = {}

    def load_session(self):
        clock = self.broker.clock()
        now = timestamp(clock["timestamp"])
        local = to_eastern(now.astimezone(timezone.utc))
        day = local.date()
        self.today = day.isoformat()
        self.start = (day - timedelta(days=365)).isoformat()
        sessions = self.broker.calendar((day - timedelta(days=14)).isoformat(), self.today)
        completed = [row["date"] for row in sessions if row["date"] < self.today]
        if not completed:
            raise BotError("no previous completed market session")
        self.as_of = max(completed)
        current = next((row for row in sessions if row["date"] == self.today), None)
        self.is_open = clock["is_open"] is True and current is not None
        self.opened = datetime.fromisoformat(self.today + "T" + current["open"]) if current else None
        self.entry_window = self.in_entry_window(clock)

    def in_entry_window(self, clock):
        if clock["is_open"] is not True or self.opened is None:
            return False
        local = to_eastern(timestamp(clock["timestamp"]).astimezone(timezone.utc))
        return self.opened <= local < self.opened + timedelta(minutes=30)

    def history(self, symbol):
        if symbol not in self.bars:
            rows = self.broker.daily_bars(symbol, self.start, self.as_of + "T23:59:59Z")
            bars = {}
            for row in rows:
                day = timestamp(row["t"]).date().isoformat()
                if day > self.as_of:
                    continue
                if day in bars:
                    raise BotError("duplicate daily bar for " + symbol)
                bar = {k: number(row[k]) for k in ("h", "l", "c")}
                if not 0 < bar["l"] <= bar["c"] <= bar["h"]:
                    raise BotError("invalid daily OHLC for " + symbol)
                bars[day] = bar
            self.bars[symbol] = [bars[day] for day in sorted(bars)] if self.as_of in bars else []
        bars = self.bars[symbol]
        return bars, [bar["c"] for bar in bars]

    def reconcile(self):
        account, held, opened = self.ledger.reconcile(self.broker)
        self.reservations.reconcile(self.broker, held, opened, self.options.paper)
        return account, held, opened

    def new_id(self, role):
        return "%s%s-%s" % (self.ledger.prefix, role, uuid4().hex)

    def entry_price(self, symbol, previous_close, stop):
        if not self.entry_window:
            return number(previous_close).quantize(CENT, rounding=ROUND_DOWN)
        quote_ = self.broker.latest_quote(symbol)
        if quote_:
            local = to_eastern(timestamp(quote_["t"]).astimezone(timezone.utc))
            ask = number(quote_["ap"])
            if local >= self.opened and ask > 0:
                if ask <= stop:
                    return None
                return (ask * (1 + ENTRY_BUFFER)).quantize(CENT, rounding=ROUND_UP)
        self.emit("missing_open_quote", symbol=symbol)
        return None

    def wait_for_fill(self, order):
        deadline = time.monotonic() + FILL_WAIT_SECONDS
        while active(order):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(1, remaining))
            try:
                order = self.broker.lookup(order["client_order_id"], order["id"]) or order
            except BotError:
                pass

    def cancel_and_wait(self, order):
        if order["status"] != "pending_cancel":
            self.broker.cancel(order["id"])
        for attempt in range(6):
            if attempt:
                time.sleep(1)
            found = self.broker.lookup(order["client_order_id"], order["id"])
            if found is not None and not active(found):
                return True
        return False

    def exits(self, symbols=None, cancel_remaining=False):
        for symbol in sorted(self.ledger.positions if symbols is None else symbols):
            if symbol not in self.ledger.positions:
                continue
            record = self.ledger.positions[symbol]
            entry = self.ledger.entry_orders[symbol]
            stop = self.ledger.stop_orders.get(symbol)
            if active(entry):
                if record["entry_date"] < self.today or filled(entry) or cancel_remaining:
                    self.ledger.verify_exclusive(self.broker, symbol)
                    reason = ("partial_fill" if filled(entry) else "stale_entry"
                              if record["entry_date"] < self.today else "entry_not_filled")
                    self.emit("cancel_entry" if self.options.paper else "plan_cancel_entry",
                              symbol=symbol, client_order_id=entry["client_order_id"], reason=reason)
                    if self.options.paper:
                        if not self.cancel_and_wait(entry):
                            raise BotError("entry cancellation remains pending for " + symbol)
                        self.reconcile()
                if symbol not in self.ledger.positions or active(self.ledger.entry_orders[symbol]):
                    continue
                stop = self.ledger.stop_orders.get(symbol)
            if not self.is_open and self.options.paper:
                continue
            protective = (stop is not None
                          and (stop["status"] in {"new", "partially_filled", "accepted"}
                               or (stop["status"] in {"held", "pending_new"} and entry["status"] == "filled"))
                          and number(stop["qty"]) - filled(stop) == number(record["qty"]))
            if protective and self.as_of <= record["entry_date"]:
                continue
            _, closes = self.history(symbol)
            reason = self.strategy.exit_signal(closes) if protective else "missing_protective_stop"
            if not reason:
                continue
            if symbol in self.ledger.exit_orders:
                exit_order = self.ledger.exit_orders[symbol]
                if active(exit_order):
                    continue
                if filled(exit_order) or exit_order["status"] != "expired":
                    raise BotError("manual reconciliation required for incomplete exit: " + symbol)
                record.pop("exit_client_id")
                record.pop("exit_order_id")
            self.ledger.verify_exclusive(self.broker, symbol)
            qty = record["qty"]
            if not self.options.paper:
                self.emit("plan_exit", symbol=symbol, qty=qty, reason=reason,
                          close=float(closes[-1]) if closes else None)
                continue
            if stop and active(stop) and not self.cancel_and_wait(stop):
                self.emit("stop_cancel_pending", symbol=symbol)
                continue
            # A stop can fill while cancellation is pending. Re-read holdings
            # and linked fills before submitting a sell.
            self.reconcile()
            if symbol not in self.ledger.positions:
                continue
            if symbol in self.ledger.stop_orders and active(self.ledger.stop_orders[symbol]):
                continue
            self.ledger.verify_exclusive(self.broker, symbol)
            record = self.ledger.positions[symbol]
            qty = record["qty"]
            client_id = self.new_id("exit")
            record["exit_client_id"] = client_id
            self.ledger.save()
            try:
                order = self.broker.submit_market_sell(client_id, symbol, qty)
            except OrderRejected as exc:
                record.pop("exit_client_id")
                self.ledger.save()
                self.emit("exit_rejected_unprotected", symbol=symbol, reason=str(exc))
                raise
            record["exit_order_id"] = self.acknowledged(order, client_id)
            self.ledger.save()
            self.emit("submitted_exit", symbol=symbol, qty=qty, reason=reason, client_order_id=client_id)

    @staticmethod
    def acknowledged(order, client_id):
        if not isinstance(order, dict) or order.get("client_order_id") != client_id or not order.get("id"):
            raise BotError("unconfirmed order submission: " + client_id)
        return order["id"]

    def entries(self, account, held, opened):
        cash = number(account["cash"])
        for order in self.ledger.open_orders.values():
            if order["side"] != "buy":
                continue
            if not order.get("limit_price"):
                cash = Decimal(0)
                break
            cash -= (number(order["qty"]) - filled(order)) * number(order["limit_price"])
        account = dict(account, cash=cash)
        equity, allocated, available = compute_allocation(account, self.options.allocation_pct, self.ledger.deployed())
        self.emit("allocation", equity=str(equity), allocated_capital=str(allocated),
                  available_capital=str(available), as_of=self.as_of, entry_window=self.entry_window)
        if not self.entry_window and self.options.paper:
            self.emit("entry_window_closed")
            return
        if self.reservations.pending:
            self.emit("unresolved_account_entries", symbols=sorted(self.reservations.pending))
            return
        if self.strategy.market_filter:
            _, closes = self.history("SPY")
            average = sma(closes, 200)
            if average is None or closes[-1] <= average:
                self.emit("market_filter_blocked", symbol="SPY")
                return
        blocked = held | opened | set(self.ledger.positions) | {
            record["symbol"] for record in self.ledger.state["closed"] if record["entry_date"] == self.today
        }
        candidates = []
        for symbol in self.options.symbols:
            if symbol in blocked:
                continue
            bars, closes = self.history(symbol)
            score = self.strategy.entry_signal(closes)
            if score is None:
                continue
            atr = atr_wilder(bars)
            if atr is None:
                continue
            stop = number(closes[-1] - 2 * atr).quantize(CENT, rounding=ROUND_DOWN)
            if stop <= 0:
                continue
            candidates.append((score, symbol, closes[-1], stop))

        for score, symbol, close, stop in sorted(candidates):
            limit = self.entry_price(symbol, close, stop)
            if limit is None or limit <= stop:
                continue
            qty = size_position(limit, stop, allocated, available, self.options.risk_pct)
            if not qty:
                self.emit("entry_not_sized", symbol=symbol)
                continue
            event = "plan_entry"
            fields = {"symbol": symbol, "qty": qty, "entry_price": str(limit), "stop_price": str(stop),
                      "notional": str(qty * limit), "planned_risk": str(qty * (limit - stop)),
                      "score": float(self.strategy.report_score(score))}
            if self.options.paper:
                if (any(o["symbol"] == symbol for o in flatten(self.broker.list_orders()))
                        or any(p["symbol"] == symbol for p in self.broker.positions())):
                    self.emit("account_symbol_conflict", symbol=symbol)
                    continue
                client_id = self.new_id("entry")
                self.reservations.add(symbol, client_id)
                record = {"qty": "0", "entry_price": str(limit), "stop_price": str(stop),
                          "entry_date": self.today, "entry_client_id": client_id,
                          "entry_order_id": None, "stop_order_id": None}
                self.ledger.positions[symbol] = record
                self.ledger.save()
                try:
                    can_submit = self.in_entry_window(self.broker.clock())
                except Exception:
                    del self.ledger.positions[symbol]
                    self.ledger.save()
                    self.reservations.discard(symbol)
                    raise
                if not can_submit:
                    del self.ledger.positions[symbol]
                    self.ledger.save()
                    self.reservations.discard(symbol)
                    self.emit("entry_window_closed")
                    return
                try:
                    order = self.broker.submit_oto_buy(client_id, symbol, qty, stop, limit)
                except OrderRejected as exc:
                    self.ledger.close(symbol, "entry_rejected")
                    self.ledger.save()
                    self.reservations.discard(symbol)
                    self.emit("entry_rejected", symbol=symbol, reason=str(exc))
                    continue
                record["entry_order_id"] = self.acknowledged(order, client_id)
                self.ledger.save()
                event = "submitted_entry"
                fields["client_order_id"] = client_id
            self.emit(event, **fields)
            if self.options.paper:
                self.wait_for_fill(order)
                self.reconcile()
                self.exits((symbol,), cancel_remaining=True)
                final_entry = self.ledger.entry_orders[symbol]
                filled_qty = filled(final_entry)
                if filled_qty:
                    available -= filled_qty * max(number(final_entry["filled_avg_price"]), limit)
                if active(final_entry):
                    available -= (number(final_entry["qty"]) - filled_qty) * limit
            else:
                available -= qty * limit

    def run(self):
        self.load_session()
        self.reconcile()
        self.exits()
        self.entries(*self.reconcile())


def main(strategy, argv=None):
    parser = argparse.ArgumentParser(description=strategy.description)
    parser.add_argument("--allocation-pct", default="0.50", help="fraction of total account equity (default: 0.50)")
    parser.add_argument("--risk-pct", default="0.01", help="fraction of allocation at risk per entry (maximum 0.01)")
    parser.add_argument("--symbols", nargs="+", help="override the US equities/ETFs universe")
    parser.add_argument("--state", type=Path, help="override the account-specific bot ledger path")
    parser.add_argument("--feed", choices=("iex", "sip"), default="iex")
    parser.add_argument("--dry-run", action="store_true", help="read-only even if --paper is specified (default)")
    parser.add_argument("--paper", action="store_true", help="enable order writes on Alpaca Paper only")
    parser.add_argument("--replay", type=Path, help="evaluate a deterministic fixture without network or writes")
    parser.add_argument("--json", action="store_true", help="emit newline-delimited JSON events")
    args = parser.parse_args(argv)

    def emit(event, **fields):
        doc = dict(fields, bot=strategy.bot_id, event=event)
        if args.json:
            print(json.dumps(doc, sort_keys=True))
        else:
            print("%s: %s %s" % (strategy.bot_id, event, " ".join("%s=%s" % item for item in fields.items())))

    def run(path, reservations, seed=None):
        ledger = BotLedger(path, strategy.bot_id, strategy.prefix, read_only=not args.paper, seed=seed)
        DailyRun(broker, ledger, reservations, strategy, args, emit).run()

    try:
        require_paper_host()
        args.allocation_pct = number(args.allocation_pct)
        args.risk_pct = number(args.risk_pct)
        if not 0 < args.allocation_pct <= 1 or not 0 < args.risk_pct <= CENT:
            raise BotError("require 0 < allocation-pct <= 1 and 0 < risk-pct <= 0.01")
        args.symbols = tuple(dict.fromkeys(s.upper() for s in (args.symbols or strategy.universe)))
        if not all(SYMBOL.fullmatch(s) for s in args.symbols):
            raise BotError("only US stock and ETF tickers are supported")
        args.paper = args.paper and not args.dry_run and not args.replay
        if args.replay:
            if args.state:
                raise BotError("--replay uses fixture ledgers; omit --state")
            doc = read_json(args.replay)
            broker = ReplayBroker(doc)
            run(None, EntryReservations(), doc.get("ledgers", {}).get(strategy.bot_id))
            return 0
        broker = AlpacaDailyClient(args.feed, paper=bool(args.paper), dry_run=not args.paper)
        account_id = checked_account(broker)["id"]
        root = Path.home() / ".local" / "state" / "day-trader-skill" / account_id
        path = (args.state or root / (strategy.bot_id + ".json")).resolve()
        lock = path.with_suffix(path.suffix + ".lock")
        if path in (root / "account.lock", root / "entry-reservations.json"):
            raise BotError("--state conflicts with reserved account coordination files")
        if args.paper:
            with file_lock(root / "account.lock"), file_lock(lock):
                run(path, EntryReservations(root / "entry-reservations.json"))
        else:
            run(path, EntryReservations(root / "entry-reservations.json"))
        return 0
    except KeyboardInterrupt:
        return 130
    except BotError as exc:
        print("%s: %s" % (strategy.bot_id, exc), file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError, DecimalException):
        print("%s: invalid broker data, fixture or ledger I/O failure" % strategy.bot_id, file=sys.stderr)
    return 1
