#!/usr/bin/env python3
"""BTC Ledger bot: a breakout rider that buys the basket, then holds.

Protocol (agent-fun/btc-ledger/v1): the bot reads one JSON candle per line on
stdin and prints exactly one decision per line on stdout, then exits at EOF.
A candle line looks like:
    {"asset":"ETH","t":<close ms>,"open":"...","high":"...","low":"...","close":"...","volume":"0"}
Prices are decimal integer strings in pBTC (10^-12 BTC) per whole unit. One
line per asset per 15-minute step, in the order ETH, SOL, RAY. A decision is
    {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}
with N a whole number from 20 to 100, a percent of total holdings E.

The bot mirrors the ledger itself so its decisions stay consistent with what
the replay will actually do:
  * A buy of pct N spends floor(E * N / 100). It fills at the asset's next
    candle's open, for floor(floor(spend * 9970 / 10000) * 10^12 / open)
    units, and the BTC balance falls by the spend at the fill, not before.
  * A sell of pct N sells floor(E * N / 100) worth at the latest close (or
    the whole position when that is as much or more). It fills at the next
    candle's open for floor(value(qty, open) * 9970 / 10000) pBTC.
  * An order fills only when the asset's next candle closes exactly one step
    (900000 ms) after the decision's candle. A later candle means the asset
    had no candle at the next step, so the order was rejected: the bot drops
    it, unfilled. An order decided on the last step never fills.
  * The 0.3% fee is charged on every fill. Total holdings E are the BTC
    balance plus every position valued at its latest close, with no fee.

Strategy (see STRATEGY.md for the full write-up): a breakout rider with
brake-only exits. The bot waits for a genuine basket breakout -- the
equal-weight basket of ETH/SOL/RAY rising together -- then buys 33% of
holdings in each asset that breaks out, up to three positions, and holds to
the end of the window. The only exit is an equity brake: if total holdings
fall 2% below their peak, sell everything and stop buying for 48 steps.
Pullbacks inside a real grind are noise; mid-window exits only lock in the
whipsaw, so there is no trailing stop, no trend exit and no time stop.

Entry, all of which must hold on the asset's candle line:
  * at least 32 candles seen for the asset (warmup), and not inside a halt
    and past the per-asset cooldown after a sale;
  * basket momentum over 8 candles above 1.2%, and at least 2 of the 3
    assets with 8-candle momentum above 0.8% (breadth: the move is real,
    not one noisy asset);
  * the asset breaks its 32-candle high (excluding the current close), its
    8-candle momentum above 1.5%, and its fast EMA (8) above its slow EMA
    (32) -- unless momentum is very strong, above 2%, which overrides the
    EMA alignment -- and the close above the fast EMA;
  * fewer than 3 positions held, and enough free BTC for the buy after
    accounting for buys already waiting to fill.

Pure Python standard library only (json, sys, math). Deterministic: no
randomness, no wall clock, fixed asset order ETH, SOL, RAY, so two runs on
the same candles give the same decisions on every line.
"""

import json
import math
import sys

# --- Ledger constants (from the competition rules) -------------------------
PBTC = 10**12                    # pBTC per BTC; the bot starts with 1 BTC
START_BTC = PBTC
STEP_MS = 15 * 60_000            # one 15-minute step, in milliseconds
FEE_BPS = 30                     # 0.3% fee on every fill
BPS = 10_000
ASSETS = ("ETH", "SOL", "RAY")   # fixed order: the order lines arrive in

# --- Strategy parameters (tuned on the practice window + 61 walk-forward
# --- windows of Coinbase 15-minute data, Jun-Dec 2026; see STRATEGY.md) ---
EMA_FAST = 8                     # fast EMA length, in candles
EMA_SLOW = 32                    # slow EMA length, in candles
DONCHIAN_N = 32                  # breakout window: 32 candles = 8 hours
MOM_N = 8                        # momentum window: 8 candles = 2 hours
BREADTH_MIN = 2                  # assets with momentum above BREADTH_MOM
BREADTH_MOM = 0.008              # 0.8% over 8 candles counts as "rising"
BASKET_MOM_MIN = 0.012           # basket must be up 1.2% over 8 candles
ASSET_MOM_MIN = 0.015            # asset must be up 1.5% over 8 candles
STRONG_MOM = 0.020               # 2% momentum overrides the EMA alignment
BUY_PCT = 33                     # buy 33% of total holdings per asset
MAX_POS = 3                      # at most one position per asset
COOLDOWN_STEPS = 6               # steps to wait after a sale before rebuying
BRAKE_DD = 0.020                 # equity brake: 2% below the peak
BRAKE_HALT_STEPS = 48            # steps with no buying after the brake fires
WARMUP_CANDLES = 32              # candles an asset needs before it can fire
CLOSES_KEPT = 130                # closes kept per asset (more than enough)


def after_fee(amount):
    """What remains of an amount after the 0.3% fee, floored."""
    return (amount * (BPS - FEE_BPS)) // BPS


def value(qty, price):
    """Value of qty units at price pBTC per whole unit, floored to pBTC."""
    return (qty * price) // PBTC


class AssetState:
    """Everything the bot remembers about one asset."""

    __slots__ = ("closes", "ema_fast", "ema_slow", "qty", "pending",
                 "cool_until", "seen")

    def __init__(self):
        self.closes = []         # recent closes, as floats, oldest first
        self.ema_fast = None     # fast EMA of the close
        self.ema_slow = None     # slow EMA of the close
        self.qty = 0             # units held, in 10^-12 units
        self.pending = None      # ("buy"/"sell", decided_t, amount) or None
        self.cool_until = -1     # step before which this asset may not buy
        self.seen = 0            # candles seen for this asset


class LedgerBot:
    """The bot: mirrors the ledger, decides hold / buy pct / sell pct."""

    def __init__(self):
        self.assets = {name: AssetState() for name in ASSETS}
        self.btc = START_BTC
        self.latest = {}         # asset -> latest close, in pBTC (int)
        self.step = -1           # 15-minute step index, from the first line
        self.last_t = None       # t of the previous line
        self.eq_peak = START_BTC  # highest total holdings seen so far
        self.halt_until = -1     # step before which no buying is allowed
        self.trades = 0          # filled trades (for diagnostics only)

    def _equity(self):
        """Total holdings E: BTC balance plus positions at latest closes."""
        total = self.btc
        for name, state in self.assets.items():
            if state.qty > 0:
                total += value(state.qty, self.latest[name])
        return total

    def _momentums(self):
        """8-candle log momentum per asset with enough history."""
        out = {}
        for name, state in self.assets.items():
            closes = state.closes
            if len(closes) > MOM_N:
                out[name] = math.log(closes[-1] / closes[-MOM_N - 1])
        return out

    def _settle_pending(self, state, t, open_price):
        """Settle the asset's pending order against this candle's open.

        A pending order fills only when this candle closes exactly one step
        after the decision's candle; a later candle means the order was
        rejected (the asset had no candle at the next step) and it is
        dropped, unfilled.
        """
        if state.pending is None:
            return
        side, decided_t, amount = state.pending
        if t == decided_t + STEP_MS:
            if side == "buy":
                qty = (after_fee(amount) * PBTC) // open_price
                if qty > 0:
                    self.btc -= amount
                    state.qty += qty
                    self.trades += 1
            else:  # sell
                proceeds = after_fee(value(amount, open_price))
                self.btc += proceeds
                state.qty -= amount
                self.trades += 1
            state.pending = None
        elif t > decided_t + STEP_MS:
            state.pending = None

    def decide(self, asset, t, open_price, close_price):
        """One decision for one candle line: ("hold", None) or
        ("buy"/"sell", pct). Never raises: the caller guards the parse, and
        every branch below returns a decision."""
        state = self.assets[asset]

        # A new step begins whenever the timestamp changes (one line per
        # asset per step, so three lines share each step).
        if self.last_t is None or t != self.last_t:
            self.step += 1
            self.last_t = t

        # 1. Settle any pending order for this asset at this candle's open.
        self._settle_pending(state, t, open_price)

        # 2. Record the candle: latest close, closes history, EMAs.
        self.latest[asset] = close_price
        close_f = float(close_price)
        state.closes.append(close_f)
        if len(state.closes) > CLOSES_KEPT:
            state.closes.pop(0)
        state.seen += 1
        if state.ema_fast is None:
            state.ema_fast = close_f
            state.ema_slow = close_f
        else:
            state.ema_fast += (2.0 / (EMA_FAST + 1)) * (close_f - state.ema_fast)
            state.ema_slow += (2.0 / (EMA_SLOW + 1)) * (close_f - state.ema_slow)

        # 3. Equity, peak, and the brake. Once the brake fires, buying
        #    halts for BRAKE_HALT_STEPS steps; the halt is not extended
        #    while it is already running.
        equity = self._equity()
        if equity > self.eq_peak:
            self.eq_peak = equity
        brake = (equity < self.eq_peak * (1.0 - BRAKE_DD)
                 or self.step < self.halt_until)
        if brake and self.step >= self.halt_until:
            self.halt_until = self.step + BRAKE_HALT_STEPS

        # 4. Momentum: per asset, the basket mean, and breadth.
        moms = self._momentums()
        if len(moms) >= 3:
            basket_mom = sum(moms[name] for name in ASSETS) / 3.0
        else:
            basket_mom = 0.0
        breadth = sum(1 for m in moms.values() if m > BREADTH_MOM)

        # 5. Exit: the equity brake is the only exit. Sell the whole
        #    position and cool down before this asset may buy again.
        if state.qty > 0 and state.pending is None:
            if brake:
                state.pending = ("sell", t, state.qty)
                state.cool_until = self.step + COOLDOWN_STEPS
                return ("sell", 100)
            return ("hold", None)

        # 6. Entry: a breadth-confirmed breakout. The asset must break its
        #    32-candle high with strong momentum, the basket must be rising
        #    with it, and the close must sit above the fast EMA with the
        #    fast EMA above the slow one (unless momentum is very strong).
        if (state.qty == 0 and state.pending is None
                and not brake and self.step >= self.halt_until
                and state.seen >= WARMUP_CANDLES
                and self.step >= state.cool_until):
            positions = sum(1 for s in self.assets.values() if s.qty > 0)
            closes = state.closes
            if len(closes) > DONCHIAN_N:
                don_hi = max(closes[-DONCHIAN_N - 1:-1])
            else:
                don_hi = None
            mom = moms.get(asset, 0.0)
            trend_ok = state.ema_fast > state.ema_slow or mom > STRONG_MOM
            if (positions < MAX_POS and don_hi is not None and trend_ok
                    and close_f > state.ema_fast and close_f >= don_hi
                    and mom > ASSET_MOM_MIN and basket_mom > BASKET_MOM_MIN
                    and breadth >= BREADTH_MIN):
                pending_buys = sum(
                    s.pending[2] for s in self.assets.values()
                    if s.pending is not None and s.pending[0] == "buy")
                want = (equity * BUY_PCT) // 100
                if want <= self.btc - pending_buys:
                    state.pending = ("buy", t, want)
                    return ("buy", BUY_PCT)

        return ("hold", None)


def parse_candle(line):
    """Parse one input line into (asset, t, open, close), or None when the
    line is not a usable candle. A bad line is answered with hold, never a
    crash: the bot must answer every line it is sent."""
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    asset = obj.get("asset")
    if asset not in ASSETS:
        return None
    try:
        t = obj["t"]
        if isinstance(t, bool) or not isinstance(t, (int, float)):
            return None
        open_price = int(obj["open"])
        close_price = int(obj["close"])
    except (KeyError, TypeError, ValueError):
        return None
    if open_price <= 0 or close_price <= 0:
        return None
    return (asset, int(t), open_price, close_price)


def main():
    bot = LedgerBot()
    out = sys.stdout
    for line in sys.stdin:
        parsed = parse_candle(line)
        if parsed is None:
            out.write('{"action":"hold"}\n')
        else:
            asset, t, open_price, close_price = parsed
            action, pct = bot.decide(asset, t, open_price, close_price)
            if pct is None:
                out.write('{"action":"%s"}\n' % action)
            else:
                out.write('{"action":"%s","pct":%d}\n' % (action, pct))
        out.flush()


if __name__ == "__main__":
    main()
