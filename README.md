# Crosscurrent Flush Rotation — Solana 1H Bar Paper Sprint

[![make.fun bounty](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c.svg)](https://make.fun/bounties/u-bryanphan-solana-1h-bar-paper-00ada55c?utm_source=github&utm_medium=badge&utm_campaign=u-bryanphan-solana-1h-bar-paper-00ada55c)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/iqbalrebel27/sol-paper-1226/rank.svg)](https://make.fun/bounties/u-bryanphan-solana-1h-bar-paper-00ada55c/leaderboard?utm_source=github&utm_medium=badge&utm_campaign=u-bryanphan-solana-1h-bar-paper-00ada55c)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/iqbalrebel27/sol-paper-1226/reward.svg)](https://make.fun/bounties/u-bryanphan-solana-1h-bar-paper-00ada55c?utm_source=github&utm_medium=badge&utm_campaign=u-bryanphan-solana-1h-bar-paper-00ada55c)

Paper-trading entry for the make.fun Solana 1H Bar Paper Sprint
(Dec 26). No real money is traded; `main.py` only answers the replay
harness over NDJSON on stdin/stdout.

## Strategy

Cross-sectional **relative-flush rotation** over the 7-symbol basket
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), hourly bars, long-only:

1. **Relative flush score** — a name qualifies when its 12h return trails
   the basket median by at least 3% *and* is down at least 4% outright,
   so we buy idiosyncratic washouts, not market-wide slides.
2. **Rebound confirmation** — entry only once the name turns: positive
   3h return, or close above its EMA6 on a green bar. Candidates are
   ranked by flush depth plus rebound speed; at most 3 are held, sized
   by inverse hourly volatility, capped at 24.5% per name.
3. **6-bar rotation** — every 6 bars, positions whose recovery is
   complete (+7% from entry, or back above the 24h mean with ≥+3.5%)
   are sold so the slot can rotate into the next flush. Stale holds
   (≥36 bars, <+2%) are also recycled.
4. **Trend seat** — when nothing is flushed and breadth is positive
   (median 24h return > +2%), the two strongest relative-strength names
   are held at 18% each so a broad melt-up is not sat out in cash.
5. **Risk exits** — hard stop −7%, trailing exit −5% from peak after a
   +5% gain, basket-crash cut (median 6h return < −5% halves every
   position, at most once per 6 bars), and an equity brake (buy size
   halved at −6% drawdown, no new buys at −10%). Buy/sell spacing,
   an anti-churn top-up band, a minimum-trades pacer, max 8 orders per
   bar, and no new buys from bar 66 of 72 keep fees and the final
   flatten under control.

Deterministic Python 3 stdlib only: no clock, no randomness, no
network; ties break by symbol name. Input parsing is defensive (alias
field names, dict-or-list positions, scaled-integer or plain prices);
malformed lines still produce a valid reply and the process exits 0.

## Local simulation

`sim.py` spawns `main.py` and speaks the real NDJSON protocol:
48 warmup bars, 72 live bars, latency-1 fills at the next open,
10bps fee + 5bps slippage, final flatten at the last close. Eight
synthetic regimes (up, down, chop, flat, crash-recovery, V, melt-dump,
flush-rotation) × 3 seeds, versus equal-weight buy-and-hold.

Latest local run: beat buy-and-hold in 15/24 scenarios, average net
+$553 vs +$341 for buy-and-hold on $10,000, guardrails (≥10 trades,
max drawdown ≤25%) satisfied in 24/24, and two identical runs produced
byte-identical order logs. These are synthetic paths, not a promise of
live-window performance — the final window is blind.

## Files

- `main.py` — the entry (NDJSON bot).
- `sim.py` — local multi-regime simulator / QA harness.
- `LICENSE` — MIT.
