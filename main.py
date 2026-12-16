"""Polar Night washout-harvest bot for agent-fun/bars-replay/v1.

Hello/batch/orders protocol over stdin/stdout, one JSON line each way.
Orders decided on a bar fill at the next bar open, so every signal here
uses only closes already seen: no lookahead, no clock, no network.

Engines, in priority order:
  1. Washout harvest: an asset 6.5%+ below its trailing 36-bar high is
     bought into one of four 25% seats, deepest drawdown first. A seat
     is harvested at +4% over its cost, trailed out 5% under its peak
     close, or closed after 32 bars; a 6-bar cooldown follows.
  2. Strict trend rider: only when breadth is near-unanimous (6+ of 7
     up over 12 bars), SOL itself is up 1%+ over 12 bars and the leader
     is up 4%+, the top three 12-bar names are ridden with a 2.5%
     trail, a +6% harvest and an 18-bar cap.
  3. Late participation: if neither engine has traded by bar 54, the
     four strongest 24-bar names are bought so the entry still meets
     the minimum-trades guardrail instead of sitting in cash.
Cash is the default whenever no engine fires.
"""

import json
import sys

WASH_LB = 36
WASH_DIP = -0.065
WASH_SEATS = 4
WASH_TRAIL = 0.95
WASH_TAKE = 1.04
WASH_HOLD = 32
TREND_TRAIL = 0.975
TREND_TAKE = 1.06
TREND_HOLD = 18
COOLDOWN = 6
LATE_BAR = 54
MAX_SLIPPAGE_BPS = 10000


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scales = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.entry_seq = {}
        self.peak = {}
        self.tag = {}
        self.cooldown_until = {}
        self.trades = 0
        self.counter = 0
        self.pending = set()

    def client_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def value(self, symbol, qty):
        s = self.scales[symbol]
        price = self.latest.get(symbol)
        if price is None:
            return 0
        return qty * price * 10 ** self.quote_scale // 10 ** (s["qty_scale"] + s["price_scale"])

    def drawdown(self, symbol, lb):
        hist = self.closes[symbol]
        if not hist:
            return 0.0
        window = hist[-lb:]
        return hist[-1] / max(window) - 1.0

    def ret(self, symbol, lb):
        hist = self.closes[symbol]
        if len(hist) < 2:
            return 0.0
        return hist[-1] / hist[-min(lb + 1, len(hist))] - 1.0

    def buys(self, names, cash, equity, tag):
        orders = []
        if not names:
            return orders
        slice_ = min(cash // len(names), self.max_weight_bps * equity // 10000)
        if slice_ < self.min_notional:
            return orders
        for name in names:
            self.tag[name] = tag
            self.pending.add(name)
            orders.append({
                "side": "buy",
                "client_id": self.client_id(),
                "symbol": name,
                "notional_quote_units": str(slice_),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
        return orders

    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            self.latest[bar["symbol"]] = int(bar["c"])
        for symbol in self.symbols:
            if symbol in self.latest:
                self.closes[symbol].append(self.latest[symbol])
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: p for p in account["positions"]}
        for fill in batch["fills"]:
            self.pending.discard(fill["symbol"])
            if fill["status"] == "filled":
                self.trades += 1
                if fill["side"] == "buy":
                    self.entry_seq[fill["symbol"]] = seq
                    self.peak[fill["symbol"]] = self.latest.get(fill["symbol"], 0)
        if seq < self.warmup:
            return []
        # Exits first: sell proceeds never fund a buy in the same reply.
        orders = []
        for symbol, pos in positions.items():
            qty = int(pos["qty"])
            cost = int(pos["cost_quote_units"])
            worth = self.value(symbol, qty)
            self.peak[symbol] = max(self.peak.get(symbol, 0), self.latest.get(symbol, 0))
            peak_worth = self.value(symbol, qty) * self.peak[symbol] // max(self.latest.get(symbol, 1), 1)
            held = seq - self.entry_seq.get(symbol, seq)
            if self.tag.get(symbol) == "trend":
                exit_now = worth < peak_worth * TREND_TRAIL or worth >= cost * TREND_TAKE or held >= TREND_HOLD
            else:
                exit_now = worth < peak_worth * WASH_TRAIL or worth >= cost * WASH_TAKE or held >= WASH_HOLD
            if exit_now and qty > 0:
                orders.append({
                    "side": "sell",
                    "client_id": self.client_id(),
                    "symbol": symbol,
                    "qty": str(qty),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                self.cooldown_until[symbol] = seq + COOLDOWN
                self.tag.pop(symbol, None)
        if orders:
            return orders
        # Engine 1: washout harvest.
        room = WASH_SEATS - len(positions)
        if room > 0:
            cands = []
            for symbol in self.symbols:
                if symbol in positions or symbol in self.pending or self.cooldown_until.get(symbol, -1) > seq:
                    continue
                dd = self.drawdown(symbol, WASH_LB)
                if dd <= WASH_DIP:
                    cands.append((dd, symbol))
            cands.sort()
            if cands:
                return self.buys([s for _, s in cands[:room]], cash, equity, "wash")
        if positions or self.pending:
            return []
        # Engine 2: strict trend rider.
        if seq - self.warmup >= 12:
            breadth = sum(1 for s in self.symbols if self.ret(s, 12) > 0)
            ranked = sorted(self.symbols, key=lambda s: -self.ret(s, 12))
            sol_ret = self.ret("SOL", 12) if "SOL" in self.symbols else 0.0
            if breadth >= 6 and sol_ret > 0.01 and self.ret(ranked[0], 12) > 0.04:
                return self.buys(ranked[:3], cash, equity, "trend")
            # Engine 3: late participation.
            if seq - self.warmup >= LATE_BAR and self.trades < 8:
                ranked24 = sorted(self.symbols, key=lambda s: -self.ret(s, 24))
                return self.buys(ranked24[:4], cash, equity, "trend")
        return []


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if msg["type"] == "hello":
            bot = Bot(msg)
        elif msg["type"] == "batch":
            orders = bot.on_batch(msg) if bot else []
            sys.stdout.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders}) + "\n")
            sys.stdout.flush()
        elif msg["type"] == "done":
            break


if __name__ == "__main__":
    main()
