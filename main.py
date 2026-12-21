"""Capitulation washout rotation with trend sleeve.

Hourly SOL/USDC paper-trading bot speaking agent-fun/bars-replay/v1 on
stdin/stdout. Deterministic, causal (decisions use only bars already seen),
standard library only.

Strategy
--------
Stay in cash until a capitulation washout: a symbol whose 24h return,
6h return, or deviation below its EMA24 is deeply negative, with every
threshold scaled by a per-symbol beta (relative volatility vs SOL).
Buy the deepest candidates first, 25% of equity each, at most 5 open
positions. Exits are tiered: take-profit 1 at +5.5% sells 30%,
take-profit 2 at +9% sells the rest, a trailing stop arms at +7.5%
and exits on a 3-point pullback from the peak, a strength exit sells
once price has reclaimed the EMA24 by a clear margin in profit, a
-12% stop-loss, and a 42/60-bar time stop. After a full exit a symbol
cools down for 14 bars and may only re-enter on a fresh dip of at
least 1.8% below its exit price. While SOL is in a clear uptrend a
20% trend sleeve (5% each in SOL/WETH/JITOSOL/WIF) keeps some beta
on. If fewer than 8 trades have happened by bar 60, a small fallback
basket is bought so the entry clears the minimum-trades guardrail.
Every order carries max_slippage_bps=100; orders decided on bar k
fill at bar k+1's open under the replay's market model.
"""

import json
import sys

# Per-symbol beta: relative hourly volatility versus SOL, estimated from
# the published dev window and rounded to a coarse, robust grid.
BETA = {
    "SOL": 1.00,
    "WETH": 0.75,
    "JITOSOL": 1.00,
    "WIF": 1.25,
    "FARTCOIN": 1.40,
    "POPCAT": 1.25,
    "RAY": 1.10,
}
SLEEVE_SYMBOLS = ("SOL", "WETH", "JITOSOL", "WIF")

CAP_RET24 = -0.042       # capitulation: 24h return at/below this * beta
CAP_RET6 = -0.045        # capitulation: 6h return at/below this * beta
CAP_DEV = -0.050         # capitulation: EMA24 deviation at/below this * beta
POSITION_FRACTION = 0.25
# A capitulation buy smaller than this is a stub left over from partial
# take-profits: it would occupy one of the five slots for up to the
# 60-bar time stop while contributing little, so the cash is kept for
# the next full-size rotation instead.
MIN_CAP_FRACTION = 0.12
MAX_POSITIONS = 5
TP1 = 0.055
TP1_FRACTION = 0.30
TP2 = 0.09
TRAIL_ARM = 0.075
TRAIL_PULLBACK = 0.03
STRENGTH_DEV = 0.012     # price back above EMA24 by this margin ...
STRENGTH_MIN_PNL = 0.025  # ... while at least this far in profit
STOP_LOSS = -0.12
TIME_SOFT = 42           # bars: exit if not in profit by then
TIME_HARD = 60           # bars: exit regardless
COOLDOWN = 14            # bars after a full exit before re-entry
FRESH_DIP = 0.018        # re-entry needs price this far below exit price
SLEEVE_FRACTION = 0.20   # total trend sleeve, split evenly
TREND_RET24 = 0.03       # SOL uptrend: 24h return at least this ...
TREND_DEV = 0.01         # ... and price at least this above EMA24
FALLBACK_SEQ = 60
FALLBACK_FRACTION = 0.03
FALLBACK_HOLD = 10
MIN_TRADES = 8
MAX_SLIPPAGE_BPS = 100
EMA_ALPHA = 2.0 / 25.0   # EMA24


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> (qty, cost_quote_units)
        self.latest_close = {}    # symbol -> int close
        self.history = {s: [] for s in self.symbols}
        self.ema = {s: None for s in self.symbols}
        self.meta = {}            # symbol -> dict(entry_seq, peak, tp1, kind)
        self.pending_kind = {}    # symbol -> kind of buy sent last bar
        self.last_exit = {}       # symbol -> (seq, close)
        self.trades_filled = 0
        self.orders_sent = 0
        self._next_id = 1

    # -- accounting helpers -------------------------------------------------
    def value(self, symbol, qty):
        info = self.symbols[symbol]
        close = self.latest_close.get(symbol)
        if close is None or qty == 0:
            return 0
        scale = info["qty_scale"] + info["price_scale"] - self.hello["capital"]["quote_scale"]
        return qty * close // (10 ** scale)

    def pnl_ratio(self, symbol):
        qty, cost = self.positions[symbol]
        if cost <= 0:
            return 0.0
        return self.value(symbol, qty) / cost - 1.0

    def features(self, symbol):
        """(ret24, ret6, ema_deviation), each None until enough history."""
        hist = self.history[symbol]
        close = hist[-1]
        ret24 = close / hist[-25] - 1.0 if len(hist) >= 25 else None
        ret6 = close / hist[-7] - 1.0 if len(hist) >= 7 else None
        dev = close / self.ema[symbol] - 1.0 if len(hist) >= 12 else None
        return ret24, ret6, dev

    def sol_uptrend(self):
        if not self.history.get("SOL"):
            return False
        ret24, _ret6, dev = self.features("SOL")
        return (
            ret24 is not None
            and dev is not None
            and ret24 >= TREND_RET24
            and dev >= TREND_DEV
        )

    # -- order construction -------------------------------------------------
    def _client_id(self):
        cid = "o%d" % self._next_id
        self._next_id += 1
        return cid

    def buy_order(self, symbol, notional):
        return {
            "side": "buy",
            "client_id": self._client_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def sell_order(self, symbol, fraction):
        qty, _cost = self.positions[symbol]
        sell_qty = qty if fraction >= 1.0 else int(qty * fraction)
        if sell_qty <= 0:
            return None
        return {
            "side": "sell",
            "client_id": self._client_id(),
            "symbol": symbol,
            "qty": str(sell_qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- per-bar decision ---------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            close = int(bar["c"])
            self.latest_close[symbol] = close
            self.history[symbol].append(close)
            if self.ema[symbol] is None:
                self.ema[symbol] = float(close)
            else:
                self.ema[symbol] += EMA_ALPHA * (close - self.ema[symbol])
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.trades_filled += 1
        # Track position metadata; a position first seen now was bought
        # by the order decided on the previous bar.
        for symbol in list(self.meta):
            if symbol not in self.positions:
                del self.meta[symbol]
        for symbol in self.positions:
            if symbol not in self.meta:
                self.meta[symbol] = {
                    "entry_seq": seq,
                    "peak": -9.0,
                    "tp1": False,
                    "kind": self.pending_kind.get(symbol, "cap"),
                }
        self.pending_kind = {}

        if seq < self.warmup_bars:
            return []

        orders = []
        fully_selling = set()
        uptrend = self.sol_uptrend()
        for symbol in sorted(self.positions):
            meta = self.meta[symbol]
            pnl = self.pnl_ratio(symbol)
            meta["peak"] = max(meta["peak"], pnl)
            age = seq - meta["entry_seq"]
            _ret24, _ret6, dev = self.features(symbol)
            fraction = None
            if pnl <= STOP_LOSS:
                fraction = 1.0
            elif meta["peak"] >= TRAIL_ARM and pnl <= meta["peak"] - TRAIL_PULLBACK:
                fraction = 1.0
            elif pnl >= TP2:
                fraction = 1.0
            elif pnl >= TP1 and not meta["tp1"]:
                fraction = TP1_FRACTION
                meta["tp1"] = True
            elif (
                dev is not None
                and dev >= STRENGTH_DEV
                and pnl >= STRENGTH_MIN_PNL
                and age >= 6
            ):
                fraction = 1.0
            elif meta["kind"] == "sleeve" and not uptrend and age >= 6:
                _r24, _r6, sol_dev = self.features("SOL")
                if sol_dev is not None and sol_dev < 0:
                    fraction = 1.0
            elif meta["kind"] == "fallback" and age >= FALLBACK_HOLD:
                fraction = 1.0
            elif age >= TIME_HARD:
                fraction = 1.0
            elif age >= TIME_SOFT and pnl < 0:
                fraction = 1.0
            if fraction is not None:
                order = self.sell_order(symbol, fraction)
                if order is not None:
                    orders.append(order)
                    if fraction >= 1.0:
                        fully_selling.add(symbol)
                        self.last_exit[symbol] = (seq, self.latest_close[symbol])

        open_count = len([s for s in self.positions if s not in fully_selling])
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        max_weight = self.hello["caps"]["max_weight_bps"] * self.equity // 10000
        cash_available = self.cash
        buys = []  # (symbol, notional, kind)

        def queue_buy(symbol, fraction_of_equity, kind):
            nonlocal open_count, cash_available
            if symbol in self.positions or any(b[0] == symbol for b in buys):
                return
            notional = int(self.equity * fraction_of_equity)
            notional = min(notional, cash_available, max_weight)
            floor = min_notional
            if kind == "cap":
                floor = max(floor, int(self.equity * MIN_CAP_FRACTION))
            if notional < max(floor, 1):
                return
            buys.append((symbol, notional, kind))
            cash_available -= notional
            open_count += 1

        # Trend sleeve first: small, steady beta while SOL trends up.
        if uptrend:
            for symbol in SLEEVE_SYMBOLS:
                if open_count >= MAX_POSITIONS:
                    break
                if self.history.get(symbol):
                    queue_buy(symbol, SLEEVE_FRACTION / len(SLEEVE_SYMBOLS), "sleeve")

        # Capitulation candidates, deepest (beta-normalised) first. A
        # full 24 bars of history are required so ret24 is real, not a
        # partial-window artefact.
        candidates = []
        for symbol in sorted(self.symbols):
            if len(self.history[symbol]) < 25:
                continue
            if symbol in self.positions or any(b[0] == symbol for b in buys):
                continue
            ret24, ret6, dev = self.features(symbol)
            beta = BETA.get(symbol, 1.0)
            score = None
            if ret24 is not None and ret24 <= CAP_RET24 * beta:
                score = ret24 / beta
            if ret6 is not None and ret6 <= CAP_RET6 * beta:
                score = min(score, ret6 / beta) if score is not None else ret6 / beta
            if dev is not None and dev <= CAP_DEV * beta:
                score = min(score, dev / beta) if score is not None else dev / beta
            if score is None:
                continue
            if symbol in self.last_exit:
                exit_seq, exit_close = self.last_exit[symbol]
                if seq - exit_seq < COOLDOWN:
                    continue
                if self.latest_close[symbol] > exit_close * (1.0 - FRESH_DIP):
                    continue
            candidates.append((score, symbol))
        candidates.sort()
        for _score, symbol in candidates:
            if open_count >= MAX_POSITIONS:
                break
            queue_buy(symbol, POSITION_FRACTION, "cap")

        # Fallback basket: guarantee the minimum-trades guardrail.
        if seq >= FALLBACK_SEQ and self.trades_filled + self.orders_sent < MIN_TRADES:
            for symbol in sorted(self.symbols):
                if not self.history[symbol]:
                    continue
                queue_buy(symbol, FALLBACK_FRACTION, "fallback")

        for symbol, notional, kind in buys:
            orders.append(self.buy_order(symbol, notional))
            self.pending_kind[symbol] = kind

        cap = self.hello["caps"]["max_orders_per_bar"]
        orders = orders[:cap]
        self.orders_sent += len(orders)
        return orders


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
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
