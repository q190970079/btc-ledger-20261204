#!/usr/bin/env python3
"""BTC Ledger trading bot: capital-preservation-first trend following.

Trades ETH, SOL and RAY quoted in BTC on 15-minute candles. The score is
final BTC x (1 - worst drawdown), so avoiding losses matters more than
chasing gains: exposure is capped, entries need a confirmed trend with an
expected edge well above the 0.6% round-trip fee, and a 3.5% equity
drawdown liquidates everything into BTC for a cooling-off period.

Protocol (agent-fun/btc-ledger/v1): one JSON candle per line on stdin,
exactly one JSON decision per line on stdout, flushed at once, until EOF.
Standard library only, fully deterministic (no randomness at all).

Accounting mirror: the bot reproduces the harness ledger exactly as far
as the lines it has seen allow -- orders fill at the next candle's open
with a 0.3% fee (x9970/10000), floored integer arithmetic in pBTC and in
10^-12 asset units, buys rejected when their spend exceeds the BTC
balance less other pending buys, sells capped at the position held.
A pending fill for an asset is applied when that asset's next line
arrives (it carries the open the fill used); decisions for earlier
assets in a step therefore value later assets' pending fills at their
previous closes, a sub-percent approximation that the sizing buffers
below absorb.
"""

import json
import math
import sys

STEP_MS = 15 * 60_000
START_PBTC = 1_000_000_000_000
QTY_PER_UNIT = 10 ** 12
FEE_NUM = 9970
FEE_DEN = 10000
ASSETS = ("ETH", "SOL", "RAY")

# Strategy parameters (chosen on stress-test lower quartiles, see STRATEGY.md).
# Hard exposure caps are 60% total / 40% per asset; the operating targets
# below them (30% strong / 20% base, 45% soft total) are what the stress
# suite's lower quartile favoured.
PARAMS = {
    "ema_fast": 8,
    "ema_slow": 30,
    "mom_lookback": 24,
    "vol_window": 16,
    "min_history": 24,
    "mom_min": 0.02,
    "z_min": 0.45,
    "z_strong": 1.25,
    "vol_max": 0.012,
    "vol_calm": 0.0065,
    "target_strong": 0.30,
    "target_base": 0.20,
    "total_target": 0.45,
    "asset_cap": 0.40,
    "total_cap": 0.60,
    "breaker_dd": 0.035,
    "breaker_cooldown": 16,
    "trail_mult": 3.5,
    "trail_min": 0.015,
    "trail_max": 0.06,
    "min_hold": 4,
    "reentry_cooldown": 3,
    "late_no_buy": 260,
    "late_tighten": 280,
    "fallback_step": 240,
    "fallback_hard_step": 275,
}

HOLD = {"action": "hold"}


def value(qty, price):
    return qty * price // QTY_PER_UNIT


def after_fee(x):
    return x * FEE_NUM // FEE_DEN


class AssetState:
    __slots__ = (
        "closes", "ema_fast", "ema_slow", "ema_fast_hist", "qty", "latest_close",
        "pending", "entry_step", "entry_close", "last_buy_step", "last_sell_step",
        "peak_close",
    )

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.ema_fast_hist = []
        self.qty = 0
        self.latest_close = None
        self.pending = None  # (side, amount, decided_t); amount = spend or qty
        self.entry_step = None
        self.entry_close = None
        self.last_buy_step = -10 ** 9
        self.last_sell_step = -10 ** 9
        self.peak_close = None


class Bot:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.assets = {a: AssetState() for a in ASSETS}
        self.btc = START_PBTC
        self.t0 = None
        self.step = 0
        self.trades = 0
        self.peak_equity = START_PBTC
        self.cooldown_until = -1
        self.breaker_fired_step = -10 ** 9

    # -- ledger mirror -----------------------------------------------------
    def equity(self):
        e = self.btc
        for st in self.assets.values():
            if st.qty > 0 and st.latest_close:
                e += value(st.qty, st.latest_close)
        return e

    def pending_buy_spend(self):
        total = 0
        for st in self.assets.values():
            if st.pending and st.pending[0] == "buy":
                total += st.pending[1]
        return total

    def exposure(self, e):
        if e <= 0:
            return 0.0
        held = 0
        for st in self.assets.values():
            if st.qty > 0 and st.latest_close:
                held += value(st.qty, st.latest_close)
        return (held + self.pending_buy_spend()) / e

    def apply_pending(self, st, t, open_price):
        pend = st.pending
        if pend is None:
            return
        st.pending = None
        side, amount, decided_t = pend
        if t != decided_t + STEP_MS:
            return  # no candle at the next step: the order never filled
        if side == "buy":
            qty = after_fee(amount) * QTY_PER_UNIT // open_price
            if qty <= 0:
                return
            self.btc -= amount
            if st.qty == 0:
                st.entry_step = self.step
                st.entry_close = open_price / QTY_PER_UNIT
                st.peak_close = None
            st.qty += qty
            self.trades += 1
        else:
            qty = min(amount, st.qty)
            if qty <= 0:
                return
            self.btc += after_fee(value(qty, open_price))
            st.qty -= qty
            self.trades += 1
            if st.qty == 0:
                st.entry_step = None
                st.entry_close = None
                st.peak_close = None
                st.last_sell_step = self.step

    # -- signals ------------------------------------------------------------
    def signals(self, st):
        p = self.p
        closes = st.closes
        n = len(closes)
        if n < 2:
            return None
        look = min(p["mom_lookback"], n - 1)
        mom = closes[-1] / closes[-1 - look] - 1.0
        vw = p["vol_window"]
        vol = None
        if n > vw:
            rets = [math.log(closes[i] / closes[i - 1]) for i in range(n - vw, n)]
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        z = None
        if vol and vol > 0:
            z = mom / (vol * math.sqrt(look))
        return mom, vol, z

    # -- decision ------------------------------------------------------------
    def decide(self, asset, t, open_price, close_price):
        p = self.p
        if self.t0 is None:
            self.t0 = t
        self.step = (t - self.t0) // STEP_MS
        st = self.assets.get(asset)
        if st is None:
            st = self.assets[asset] = AssetState()

        self.apply_pending(st, t, open_price)
        st.latest_close = close_price
        cf = close_price / QTY_PER_UNIT
        st.closes.append(cf)
        if len(st.closes) > 400:
            st.closes = st.closes[-400:]
        af = 2.0 / (p["ema_fast"] + 1)
        asl = 2.0 / (p["ema_slow"] + 1)
        st.ema_fast = cf if st.ema_fast is None else st.ema_fast + af * (cf - st.ema_fast)
        st.ema_slow = cf if st.ema_slow is None else st.ema_slow + asl * (cf - st.ema_slow)
        st.ema_fast_hist.append(st.ema_fast)
        if len(st.ema_fast_hist) > 8:
            st.ema_fast_hist = st.ema_fast_hist[-8:]
        if st.qty > 0:
            st.peak_close = cf if st.peak_close is None else max(st.peak_close, cf)

        e = self.equity()
        if e > self.peak_equity:
            self.peak_equity = e
        dd = 1.0 - e / self.peak_equity if self.peak_equity > 0 else 0.0
        if dd >= p["breaker_dd"] and self.step - self.breaker_fired_step > p["breaker_cooldown"]:
            self.breaker_fired_step = self.step
            self.cooldown_until = self.step + p["breaker_cooldown"]
            self.peak_equity = e  # re-arm from the post-breaker level
        breaker = self.step <= self.cooldown_until

        sig = self.signals(st)
        mom, vol, z = sig if sig else (0.0, None, None)
        held_frac = value(st.qty, close_price) / e if st.qty > 0 and e > 0 else 0.0
        held_steps = self.step - st.entry_step if st.entry_step is not None else 0

        # ---- exits ----
        if st.qty > 0 and st.pending is None:
            exit_now = False
            if breaker:
                exit_now = True
            else:
                trail = None
                if st.peak_close:
                    mult = p["trail_mult"] * (0.6 if self.step >= p["late_tighten"] else 1.0)
                    raw = mult * vol if vol else p["trail_min"]
                    trail = min(p["trail_max"], max(p["trail_min"], raw))
                trend_down = st.ema_fast < st.ema_slow
                if self.step >= p["late_tighten"] and (trend_down or mom < 0.005):
                    exit_now = True
                elif trail is not None and cf < st.peak_close * (1.0 - trail):
                    if held_steps >= p["min_hold"] or cf < st.peak_close * 0.94:
                        exit_now = True
                elif held_steps >= p["min_hold"] and (trend_down or (cf < st.ema_slow and mom < 0.0)):
                    exit_now = True
            if exit_now:
                want = e  # sell 100%: the harness caps at the whole position
                qty = want * QTY_PER_UNIT // close_price
                qty = min(qty, st.qty)
                if qty > 0:
                    st.pending = ("sell", qty, t)
                    return {"action": "sell", "pct": 100}
            if held_frac > p["asset_cap"] + 0.04 and held_steps >= p["min_hold"]:
                want = e * 20 // 100
                qty = min(want * QTY_PER_UNIT // close_price, st.qty)
                if qty > 0:
                    st.pending = ("sell", qty, t)
                    return {"action": "sell", "pct": 20}

        # ---- entries ----
        if breaker or st.pending is not None:
            return HOLD
        # Eligibility fallback: an entry with no filled trade ranks below
        # every traded entry, so late in the window a single small trade
        # is worth far more than staying flat.
        if self.trades == 0 and st.qty == 0 and self.pending_buy_spend() == 0:
            if self.step >= p["fallback_hard_step"]:
                spend = e * 20 // 100
                if 0 < spend <= self.btc:
                    st.pending = ("buy", spend, t)
                    st.last_buy_step = self.step
                    return {"action": "buy", "pct": 20}
            elif self.step >= p["fallback_step"] and mom > 0.0 and st.ema_fast > st.ema_slow * 0.995:
                spend = e * 20 // 100
                if 0 < spend <= self.btc:
                    st.pending = ("buy", spend, t)
                    st.last_buy_step = self.step
                    return {"action": "buy", "pct": 20}
        if self.step >= p["late_no_buy"]:
            return HOLD
        if len(st.closes) < p["min_history"]:
            return HOLD
        if self.step - st.last_sell_step < p["reentry_cooldown"]:
            return HOLD
        if self.step - st.last_buy_step < 2:
            return HOLD
        if not (st.ema_fast > st.ema_slow and cf > st.ema_slow):
            return HOLD
        # The fast EMA must still be rising, not merely above the slow one.
        if len(st.ema_fast_hist) >= 5 and st.ema_fast <= st.ema_fast_hist[-5]:
            return HOLD
        if mom < p["mom_min"] or z is None or z < p["z_min"]:
            return HOLD
        if vol is None or vol > p["vol_max"]:
            return HOLD
        # Pyramiding: an add-on buy only goes to a position that is
        # already winning, never to average down.
        if st.qty > 0:
            if st.entry_close is None or cf < st.entry_close * 1.01:
                return HOLD
            if z < p["z_strong"]:
                return HOLD
        target = p["target_strong"] if (z >= p["z_strong"] and vol <= p["vol_calm"]) else p["target_base"]
        if held_frac >= target - 0.03:
            return HOLD
        need = target - held_frac
        # Discrete 20% steps that never overshoot the target by much.
        pct = 40 if need >= 0.35 else 20
        total_exp = self.exposure(e)
        while pct >= 20:
            if held_frac + pct / 100.0 > target + 0.05:
                pct -= 20
                continue
            if held_frac + pct / 100.0 > p["asset_cap"] + 0.02:
                pct -= 20
                continue
            if total_exp + pct / 100.0 > p["total_target"] + 0.02:
                pct -= 20
                continue
            if total_exp + pct / 100.0 > p["total_cap"] + 0.02:
                pct -= 20
                continue
            spend = e * pct // 100
            avail = self.btc - self.pending_buy_spend()
            if spend > avail * 0.995:
                pct -= 20
                continue
            break
        if pct < 20:
            return HOLD
        spend = e * pct // 100
        if spend <= 0:
            return HOLD
        st.pending = ("buy", spend, t)
        st.last_buy_step = self.step
        return {"action": "buy", "pct": pct}


def parse_line(line):
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    asset, t = c.get("asset"), c.get("t")
    o, k = c.get("open"), c.get("close")
    if not isinstance(asset, str) or type(t) is not int:
        return None
    for s in (o, k):
        if not (isinstance(s, str) and s.isascii() and s.isdigit() and 0 < len(s) <= 20):
            return None
    open_price, close_price = int(o), int(k)
    if open_price <= 0 or close_price <= 0:
        return None
    return asset, t, open_price, close_price


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        parsed = parse_line(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        if parsed is None:
            decision = HOLD
        else:
            decision = bot.decide(*parsed)
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
