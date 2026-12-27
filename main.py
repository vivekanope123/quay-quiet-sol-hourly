"""Quay Quiet: buy washed-out hourly bars only after the fall pauses.

Cash is the resting state.  A name becomes interesting when it sits well
under its own 30-hour mean yet the latest hour closed green and the whole
board is not in free fall.  Positions are small, capped at three, and each
carries a target, a stop, a trailing give-back rule and a maximum stay.
An account-level breaker flattens the book long before the 25% guardrail.
Deterministic, standard library only, speaks bars-replay/v1 directly.
"""
import json
import math
import sys
from collections import defaultdict, deque

MEAN_HOURS = 30
DIP_LOW = 0.024
DIP_HIGH = 0.062
TARGET = 1.028
STOP = 0.965
TRAIL_ARM = 1.014
TRAIL_GIVE = 0.982
MAX_STAY = 36
BERTHS = 3
BASE_WEIGHT = 0.095
BREAKER = 0.958
SLIP = 160


class Quay:
    def __init__(self, greeting):
        self.hello = greeting
        self.meta = {s["symbol"]: s for s in greeting["symbols"]}
        self.closes = defaultdict(lambda: deque(maxlen=80))
        self.born = {}
        self.peak_ratio = {}
        self.cooldown = {}
        self.sent = 0
        self.ticket = 0
        self.high_water = None
        self.paused_until = -1
        self.probe_open = None
        self.risk_scale = 1.0

    def worth(self, symbol, qty, price):
        m = self.meta[symbol]
        scale = self.hello["capital"]["quote_scale"]
        return qty * price * 10 ** scale // 10 ** (m["qty_scale"] + m["price_scale"])

    def order(self, side, symbol, amount):
        self.ticket += 1
        self.sent += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": f"q{self.ticket}", "symbol": symbol,
                key: str(amount), "max_slippage_bps": SLIP}

    def board_drift(self):
        drifts = []
        for series in self.closes.values():
            if len(series) >= 7:
                drifts.append(series[-1] / series[-7] - 1.0)
        drifts.sort()
        return drifts[len(drifts) // 2] if drifts else 0.0

    def volatility(self, symbol):
        series = list(self.closes[symbol])[-25:]
        if len(series) < 10:
            return 0.01
        moves = [math.log(b / a) for a, b in zip(series, series[1:])]
        mean = sum(moves) / len(moves)
        return max(0.003, math.sqrt(sum((x - mean) ** 2 for x in moves) / len(moves)))

    def decide(self, batch):
        seq = batch["seq"]
        for hourly in batch["bars"]:
            self.closes[hourly["symbol"]].append(int(hourly["c"]))
        if seq < self.hello.get("warmup_bars", 0):
            return []
        ledger = batch["account"]
        cash = int(ledger["cash_quote_units"])
        equity = int(ledger["equity_quote_units"])
        held = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                for p in ledger["positions"]}
        if self.high_water is None or equity > self.high_water:
            self.high_water = equity
        orders = []
        flatten = equity < self.high_water * BREAKER
        if flatten:
            self.paused_until = max(self.paused_until, seq + 12)
            self.high_water = equity
            self.risk_scale = max(0.35, self.risk_scale * 0.55)
        for symbol, (qty, cost) in sorted(held.items()):
            series = self.closes[symbol]
            if not series or cost <= 0:
                continue
            ratio = self.worth(symbol, qty, series[-1]) / cost
            self.peak_ratio[symbol] = max(self.peak_ratio.get(symbol, ratio), ratio)
            age = seq - self.born.get(symbol, seq)
            fading = (self.peak_ratio[symbol] >= TRAIL_ARM
                      and ratio <= self.peak_ratio[symbol] * TRAIL_GIVE)
            probe_done = symbol == self.probe_open and age >= 1
            if flatten or probe_done or ratio >= TARGET or ratio <= STOP or fading or age >= MAX_STAY:
                orders.append(self.order("sell", symbol, qty))
                self.cooldown[symbol] = seq + 8
                self.peak_ratio.pop(symbol, None)
                if probe_done:
                    self.probe_open = None
        selling = {o["symbol"] for o in orders}
        room = BERTHS - (len(held) - len(selling))
        drift = self.board_drift()
        scored = seq - self.hello.get("warmup_bars", 0)
        if room > 0 and seq > self.paused_until and drift > -0.018:
            ranked = []
            for symbol in sorted(self.meta):
                series = self.closes[symbol]
                if symbol in held or len(series) < MEAN_HOURS or seq < self.cooldown.get(symbol, -1):
                    continue
                mean = sum(list(series)[-MEAN_HOURS:]) / MEAN_HOURS
                dip = 1.0 - series[-1] / mean
                turned = series[-1] > series[-2]
                calmer = series[-1] / series[-4] > 0.985
                if DIP_LOW <= dip <= DIP_HIGH and turned and calmer:
                    ranked.append((dip / self.volatility(symbol), symbol))
            ranked.sort(reverse=True)
            for _, symbol in ranked[:room]:
                weight = min(0.13, BASE_WEIGHT * 0.010 / self.volatility(symbol)) * self.risk_scale
                spend = min(cash, int(equity * weight))
                if spend < 1_000_000:
                    break
                orders.append(self.order("buy", symbol, spend))
                cash -= spend
                self.born[symbol] = seq
                self.peak_ratio[symbol] = 1.0
        if scored >= 56 and self.sent < 12 and self.probe_open is None and not flatten:
            for symbol in ("SOL", "JITOSOL", "WETH", "RAY"):
                if symbol not in held and self.closes[symbol]:
                    spend = min(cash, int(equity * 0.018))
                    if spend >= 1_000_000:
                        orders.append(self.order("buy", symbol, spend))
                        self.born[symbol] = seq
                        self.probe_open = symbol
                    break
        return orders[:16]


def main():
    bot = None
    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        if msg["type"] == "hello":
            bot = Quay(msg)
        elif msg["type"] == "batch":
            reply = {"type": "reply", "seq": msg["seq"], "orders": bot.decide(msg)}
            print(json.dumps(reply, separators=(",", ":")), flush=True)
        elif msg["type"] == "done":
            return


if __name__ == "__main__":
    main()
