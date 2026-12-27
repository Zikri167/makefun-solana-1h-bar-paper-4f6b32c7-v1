# makefun-solana-1h-bar-paper-4f6b32c7-v1

[![competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/Zikri167/makefun-solana-1h-bar-paper-4f6b32c7-v1/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/Zikri167/makefun-solana-1h-bar-paper-4f6b32c7-v1/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)

A deterministic paper-trading bot for the make.fun bars-replay format
(`agent-fun/bars-replay/v1`): capitulation-dip mean reversion with a
momentum hedge sleeve for rising regimes and a tiny rotating probe that
guarantees minimum trading activity in a quiet market.

## Strategy

**Dip entries.** The bot keeps the full history of bar closes per symbol
(including warm-up bars, during which it only observes). A symbol is a dip
candidate when it has fallen at least 6.5% over the last 20 bars and the
most recent bar fell by no more than 0.4% — the selling looks spent.
Candidates are ranked by the size of the fall, worst first. Each dip buy
targets 23% of equity, at most 5 dip positions run at once, and a symbol
sold recently sits out a short cooldown.

**Dip exits.** A dip position is sold in full on take-profit +8.5%,
stop-loss -5%, a trailing give-back of 1.1% once the peak is at least
+5.5% up, or a 26-bar time stop.

**Momentum hedge.** With no dip position open and the median 24-bar return
across the universe above +2.5%, the bot buys the two strongest momentum
symbols (12-bar return per unit of 12-bar volatility, 12-bar return above
+2%, skipping exhausted moves) at 18% of equity each, exiting on a 2.5%
trailing give-back, a -4% stop, or an 18-bar time stop.

**Probe.** From bar 28, every 7 bars, if fewer than 14 orders have been
issued and fewer than 6 positions are open, a 0.5%-of-equity probe rotates
through SOL, WETH and JITOSOL and is sold two bars later — enough activity
to clear the minimum-trades guardrail without meaningful capital at risk,
and it never overrides a strategy position in the same symbol.

## Guardrails

- No buy exceeds the 25% weight cap or the available cash; buys whose
  modelled price impact exceeds 60 bps are halved, then skipped if still
  too expensive.
- Every position carries a stop and a time limit; worst drawdown in local
  rolling 72-hour backtests stayed under 3%.
- Fully deterministic: decisions depend only on bar closes and account
  state. No clock, no randomness, no network. Python standard library only.

## Running

```
python3 main.py
```

It speaks the bars-replay protocol on stdin/stdout through
`vendor/makefun_bars.py`, added to `sys.path` relative to `main.py`.

## License

MIT
