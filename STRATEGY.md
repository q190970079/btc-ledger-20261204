# Strategy

## Goal

The score is `final BTC x (1 - worst drawdown)`. A 10% drawdown cuts the
score by 10% even if the balance later recovers, so this bot is built to
lose slowly and rarely, and to make its money only in confirmed trends.
Every trade also pays 0.3%, so a round trip costs 0.6% before the market
moves: entries must expect an edge well above that.

## Signals (per asset, on BTC-quoted closes)

- **Trend:** EMA(8) above EMA(30) and the close above EMA(30).
- **Momentum:** the 24-step (6-hour) return must be at least +2%.
- **Strength:** the momentum z-score — momentum divided by
  `volatility x sqrt(24)`, where volatility is the standard deviation of
  the last 16 log returns — must be at least 0.45.
- **Volatility filter:** no new entries when 16-step volatility exceeds
  1.2% per candle.
- **Rising fast EMA:** EMA(8) must be higher than it was 4 steps ago, so
  the bot does not buy a trend that has already stalled.

## Position sizing

- Discrete 20% steps of total holdings, never overshooting the target.
- Target 20% of holdings per asset, or 30% when the signal is strong
  (z >= 1.25) and volatility is calm (<= 0.65%).
- Soft total exposure target 45%; hard caps 60% total and 40% per asset.
- **Pyramiding:** an add-on buy only goes to a position already up at
  least 1% from its entry fill and still showing a strong signal. The
  bot never averages down.

## Exits and risk control

- **Equity circuit breaker:** if total holdings fall 3.5% below their
  peak, everything is sold back to BTC and no new entries open for 16
  steps. The breaker then re-arms from the post-breaker equity level.
- **Trailing stop:** a position is closed when its close falls more than
  `max(1.5%, 3.5 x volatility)` (capped at 6%) below the highest close
  since entry.
- **Trend exit:** EMA(8) below EMA(30), or a close below EMA(30) with
  negative momentum, closes the position.
- **Minimum hold:** 4 steps before trailing/trend exits apply (the
  circuit breaker and a 6% collapse override it), plus a 3-step
  re-entry cooldown after any exit, to avoid fee churn.
- **Late window:** no new entries from step 260; from step 280 the
  trailing stop tightens and any trend weakening exits.
- **Eligibility fallback:** an entry with no filled trade ranks below
  every traded entry, so if nothing has traded by step 240 the bot takes
  a 20% position in the first asset showing positive momentum, and by
  step 275 it takes a 20% position unconditionally.

## Accounting

The bot mirrors the harness ledger in exact integer arithmetic (pBTC
and 10^-12 asset units): orders fill at the next candle's open with the
0.3% fee floored as `x * 9970 // 10000`, buys are checked against the
BTC balance less other pending buys, and sells are capped at the
position held. Position sizes are computed from this mirrored equity,
so the bot does not emit orders the replay would reject for
insufficient BTC. A pending fill is applied when the asset's next line
arrives, since that line carries the open the fill used.

## Validation

Parameters were chosen by stress-test lower quartile, not by the
practice score: the practice window split into halves, parameters
perturbed ±25%, and 20 synthetic paths built by joint block bootstrap
(12-step blocks resampled across all three assets together, preserving
cross-correlation). The chosen set trades less often and smaller than
the first draft, which the bootstrap paths rewarded: its practice score
is 1.0057 (final BTC 1.0145, worst drawdown 0.87%, 9 trades) with a
bootstrap lower quartile of 0.981, against 0.621 for the kit's momentum
baseline. On flat and steadily falling synthetic paths the fallback
keeps the score at 0.994-0.998; on a steady +0.2%-per-step uptrend it
reaches 1.27.

The bot is deterministic (no randomness), standard-library only, and
answers each line in well under a millisecond of compute.
