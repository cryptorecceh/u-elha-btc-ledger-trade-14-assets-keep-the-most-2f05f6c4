# STRATEGY.md — BTC Ledger bot: breakout rider, brake-only exits

## The idea in one paragraph

The practice window (1–4 Dec 2026) taught one lesson: the alt/BTC ratio does
nothing for two days, then grinds up steadily for the last day. A bot that
trades every wiggle dies on fees and whipsaw (the kit's momentum baseline
scores 0.62 on practice with 440 trades). A bot that waits for a genuine
basket breakout, buys once, and holds to the end keeps almost the whole move.
So this bot does exactly that: **one coordinated basket entry at the
breakout, held to the end of the window**. The only exit is an equity brake
for a real reversal.

## How it decides

The bot reads one 15-minute candle per line (ETH, SOL, RAY, quoted in BTC)
and answers `hold`, `buy` or `sell` with a percent of total holdings. It
mirrors the ledger itself: pending orders, BTC balance, positions, equity
peak. A pending order fills at the asset's next candle's open only when that
candle closes exactly one step (15 minutes) after the decision; a gap means
the order was rejected and is dropped.

**Entry — all of these must hold on the asset's candle line:**

- Warmup: at least 32 candles seen for the asset; not inside a brake halt;
  past the 6-step cooldown after a sale.
- Basket momentum: the equal-weight basket of ETH/SOL/RAY is up more than
  1.2% over the last 8 candles (2 hours), and at least 2 of the 3 assets
  are up more than 0.8% over the same window (breadth). The move has to be
  a basket move, not one noisy asset — RAY alone false-triggers constantly.
- Breakout: the asset's close breaks its 32-candle high (8 hours,
  excluding the current close), its own 8-candle momentum is above 1.5%,
  the close sits above its fast EMA (8), and the fast EMA is above the slow
  EMA (32) — unless momentum is very strong (above 2%), which overrides
  the EMA alignment.
- Sizing: buy 33% of total holdings in that asset, at most 3 positions
  (one per asset), and only when the BTC balance covers the buy after
  accounting for buys already waiting to fill.

**Exit — one rule only:**

- Equity brake: if total holdings fall 2% below their peak, sell every
  position (100% each, on its own line) and stop buying for 48 steps
  (12 hours). There is no trailing stop, no trend exit and no time stop:
  in a 3-day grind, pullbacks are noise, and mid-window exits only lock
  in the whipsaw.

## Parameters

| Parameter | Value | Meaning |
|---|---|---|
| EMA fast / slow | 8 / 32 | trend alignment filter |
| Donchian breakout | 32 candles | 8-hour high |
| Momentum window | 8 candles | 2-hour log return |
| Basket momentum min | 1.2% | basket must be rising together |
| Asset momentum min | 1.5% | asset must be rising with it |
| Strong momentum | 2.0% | overrides the EMA alignment |
| Breadth | ≥ 2 assets > 0.8% | the move is broad, not one asset |
| Buy size | 33% of holdings | up to 3 positions = 99% invested |
| Equity brake | 2% below peak | liquidate all, halt buys 48 steps |
| Cooldown after sale | 6 steps | before the asset may buy again |
| Warmup | 32 candles | before any asset may buy |

## Why these numbers

Tuned on the practice window plus 61 disjoint 288-step windows of Coinbase
15-minute data (1 Jun – 1 Dec 2026), classified by equal-weight alt-ratio
drift (up > +3%, down < −3%, otherwise sideways). Variants tested: plain
momentum/trend riders, dip-buying, early allocation, basket-only entries,
trailing stops, EMA exits, time stops, looser/tighter brakes, faster and
stricter momentum thresholds. What survived:

- Exits other than the brake all hurt: they sell pullbacks inside real
  grinds and the bot misses the continuation.
- A slower momentum entry (48 candles) and dip-buying both lose: they
  enter false rallies in chop and ride reversals down.
- Stricter momentum (1.5% asset / 1.2% basket, 8-candle window, 32-candle
  Donchian) beats looser thresholds: fewer false entries in chop, and
  when it fires the move is real.

## Backtest evidence

Practice window (kit dataset, exact-ledger replay, 1–4 Dec 2026):

- **Score 1.0539, final 1.0748 BTC, worst drawdown 1.95%, 3 trades.**
- Trace: buys decided at step 229 (RAY) and step 230 (ETH, SOL), filled at
  the next candle's open, all three positions held to the step-287 close.
  No exit fired. Buy-and-hold of the three alts scores 1.0544 on the same
  window; the bot is within 0.05% of it while trading only 3 times.
- Deterministic: two replays give byte-identical decisions.

Walk-forward, 61 disjoint windows (Coinbase data, before the practice
window):

- Median score **0.9944**, mean 0.9893, worst window 0.9161.
- By regime: up 0.9905, down **1.0000**, sideways 0.9944.
- Beats buy-and-hold in **43 of 61** windows; scores below 0.97 in 11.
- Down windows are where the bot earns its keep: it stays out (median
  1.0000) while buy-and-hold loses ~10%.

## What it will not do

- It will not catch a move that happens entirely inside the first 32
  candles (warmup), and it will not beat buy-and-hold in a steadily rising
  window by much — a timing bot enters later than a bot invested from
  step 0. Its edge is refusing to lose: no trades in chop, no riding
  reversals down, and a brake that caps the damage when a breakout fails.
- It never trades on high/low/volume (high and low are widened ratio
  bounds, volume is always 0 in this feed); only open and close matter.
