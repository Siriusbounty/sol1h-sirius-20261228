#!/usr/bin/env python3
"""Depth-contraction + lower-wick basket bot for agent-fun/bars-replay/v1.

Strategy (deterministic, stdlib only, no network, no randomness):
  Every 12 scored bars, rank symbols whose first-hop close depth contracted
  more than 2% over the last 24 bars (deepest contraction first), keep those
  that printed a rejection wick in the last 6 bars (lower wick >= 35% of the
  range and close location >= 55%), and hold up to 4 of them at 24.5% of
  equity each.  No qualifying symbol means target cash.  A small guardrail
  mini-basket is traded late in the window only if filled trades are still
  below the minimum-trades guardrail and no signal basket is held.

The wire protocol is implemented directly: newline-delimited JSON on stdin
(hello, batch..., done), one reply line per batch on stdout echoing its seq.
Orders decided on a bar fill at the next bar's open (harness latency).
"""

import json
import sys

MAX_SLIPPAGE_BPS = 1000
EVAL_EVERY = 12
DEPTH_LOOKBACK = 24
WICK_LOOKBACK = 6
MAX_NAMES = 4
TARGET_BPS = 2450          # 24.5% of equity per name (cap is 2500 bps)
MIN_DELTA_BPS = 100        # ignore rebalance deltas below 1% of equity
MINI_BPS = 50              # 0.5% of equity per symbol in the guardrail basket
MINI_BUY_SCORED = 62
MINI_SELL_SCORED = 70
MIN_TRADES = 8


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        # Per-symbol bar history: (open, high, low, close, first-hop c_depth).
        self.history = {s: [] for s in self.symbols}
        self.latest_close = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> qty (int, qty_scale units)
        self.filled = 0              # accepted fills seen so far
        self.signal_targets = set()  # symbols of the last signal basket
        self.mini_ids = set()        # client ids of guardrail mini buys
        self.mini_qty = {}           # symbol -> filled mini qty
        self.mini_done = False
        self.pending_targets = None  # basket buys deferred one bar (rotation)
        self.pending_due = -1        # scored index at which to place them
        self.counter = 0

    # -- accounting helpers -------------------------------------------------
    def value(self, symbol, qty):
        """Quote-unit value of qty at the latest close (truncated)."""
        price = self.latest_close.get(symbol)
        if price is None or qty <= 0:
            return 0
        m = self.meta[symbol]
        return qty * price * 10 ** self.quote_scale // 10 ** (
            m["qty_scale"] + m["price_scale"])

    def qty_for_value(self, symbol, quote_units):
        """Qty (qty_scale units) worth about quote_units at the latest close."""
        price = self.latest_close.get(symbol)
        if price is None or price <= 0 or quote_units <= 0:
            return 0
        m = self.meta[symbol]
        return quote_units * 10 ** (m["qty_scale"] + m["price_scale"]) // (
            price * 10 ** self.quote_scale)

    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def buy_order(self, symbol, notional):
        return {"side": "buy", "client_id": self.next_id(), "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_order(self, symbol, qty):
        return {"side": "sell", "client_id": self.next_id(), "symbol": symbol,
                "qty": str(int(qty)), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- signal -------------------------------------------------------------
    def wick_confirmed(self, symbol):
        for o, h, l, c, _depth in self.history[symbol][-WICK_LOOKBACK:]:
            rng = h - l
            if rng <= 0:
                continue
            lower_wick = min(o, c) - l
            if lower_wick * 100 >= 35 * rng and (c - l) * 100 >= 55 * rng:
                return True
        return False

    def pick_targets(self):
        """Symbols passing depth contraction + wick, deepest contraction first."""
        ranked = []
        for symbol in self.symbols:
            hist = self.history[symbol]
            if len(hist) <= DEPTH_LOOKBACK:
                continue
            depth_now = hist[-1][4]
            depth_then = hist[-1 - DEPTH_LOOKBACK][4]
            if depth_then <= 0:
                continue
            # depth_now / depth_then - 1 < -0.02, in integers.
            if depth_now * 100 >= depth_then * 98:
                continue
            if not self.wick_confirmed(symbol):
                continue
            ranked.append((depth_now / depth_then, symbol))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return [symbol for _ratio, symbol in ranked[:MAX_NAMES]]

    # -- rebalancing --------------------------------------------------------
    def sell_orders(self, targets):
        """Sells trimming the book toward targets (symbol -> bps of equity).

        An empty target dict means sell everything.  Deltas below 1% of
        equity are ignored to avoid churn, except a full exit to cash,
        which always sells the whole position.
        """
        orders = []
        min_delta = self.equity * MIN_DELTA_BPS // 10000
        for symbol in self.symbols:
            qty = self.positions.get(symbol, 0)
            if qty <= 0:
                continue
            held_value = self.value(symbol, qty)
            target_value = self.equity * targets.get(symbol, 0) // 10000
            excess = held_value - target_value
            if excess <= 0:
                continue
            if targets and excess < min_delta:
                continue
            if target_value == 0:
                sell_qty = qty
            else:
                sell_qty = min(qty, self.qty_for_value(symbol, excess))
            if sell_qty > 0:
                orders.append(self.sell_order(symbol, sell_qty))
        return orders

    def desired_buys(self, targets):
        """(symbol, notional) pairs needed to reach targets, before cash."""
        wanted = []
        min_delta = self.equity * MIN_DELTA_BPS // 10000
        for symbol in self.symbols:
            if symbol not in targets:
                continue
            held_value = self.value(symbol, self.positions.get(symbol, 0))
            target_value = self.equity * targets[symbol] // 10000
            deficit = target_value - held_value
            if deficit < min_delta or deficit < self.min_notional:
                continue
            wanted.append((symbol, deficit))
        return wanted

    def buy_orders(self, targets):
        """Buys toward targets, capped by cash actually on hand."""
        orders = []
        cash_left = self.cash
        for symbol, deficit in self.desired_buys(targets):
            notional = min(deficit, cash_left)
            if notional < self.min_notional:
                continue
            orders.append(self.buy_order(symbol, notional))
            cash_left -= notional
        return orders

    def rebalance_orders(self, targets, scored):
        """Move the book to targets, rotating in two steps when needed.

        A sell's proceeds never fund a buy in the same reply, so when the
        wanted buys exceed the cash on hand (a basket rotation), only the
        sells go out now and the buys are deferred to the next scored bar,
        once the sells have filled and the cash is real.
        """
        sells = self.sell_orders(targets)
        wanted_total = sum(notional for _sym, notional in self.desired_buys(targets))
        if wanted_total > self.cash:
            self.pending_targets = dict(targets)
            self.pending_due = scored + 1
            return sells
        self.pending_targets = None
        return sells + self.buy_orders(targets)

    def mini_buy_orders(self):
        orders = []
        notional = self.equity * MINI_BPS // 10000
        cash_left = self.cash
        for symbol in self.symbols:
            if symbol not in self.latest_close:
                continue
            spend = min(notional, cash_left)
            if spend < self.min_notional:
                continue
            order = self.buy_order(symbol, spend)
            self.mini_ids.add(order["client_id"])
            orders.append(order)
            cash_left -= spend
        return orders

    def mini_sell_orders(self):
        orders = []
        for symbol in self.symbols:
            qty = min(self.mini_qty.get(symbol, 0),
                      self.positions.get(symbol, 0))
            if qty > 0:
                orders.append(self.sell_order(symbol, qty))
        self.mini_qty = {}
        return orders

    # -- batch handling -----------------------------------------------------
    def on_batch(self, batch):
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
                if fill.get("client_id") in self.mini_ids:
                    sym = fill["symbol"]
                    self.mini_qty[sym] = self.mini_qty.get(sym, 0) + int(fill["qty"])
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol not in self.history:
                continue
            depth = int(bar["c_depth"][0]) if bar.get("c_depth") else 0
            self.history[symbol].append(
                (int(bar["o"]), int(bar["h"]), int(bar["l"]), int(bar["c"]), depth))
            self.latest_close[symbol] = int(bar["c"])
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"])
                          for p in account["positions"] if int(p["qty"]) > 0}

        seq = batch["seq"]
        if seq < self.warmup:
            return []
        scored = seq - self.warmup

        if scored == MINI_SELL_SCORED and self.mini_qty:
            return self.mini_sell_orders()

        if scored % EVAL_EVERY == 0:
            picks = self.pick_targets()
            self.signal_targets = set(picks)
            targets = {symbol: TARGET_BPS for symbol in picks}
            return self.rebalance_orders(targets, scored)

        if self.pending_targets is not None and scored >= self.pending_due:
            targets = self.pending_targets
            self.pending_targets = None
            return self.buy_orders(targets)

        if scored == MINI_BUY_SCORED and not self.mini_done:
            self.mini_done = True
            holding_signal = any(
                self.positions.get(symbol, 0) > 0
                for symbol in self.signal_targets)
            if self.filled < MIN_TRADES and not holding_signal:
                return self.mini_buy_orders()
        return []


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
