# Depth-Wick Basket — Solana 1H Bar Paper

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/Siriusbounty/sol1h-sirius-20261228/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/Siriusbounty/sol1h-sirius-20261228/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)

Entry for the make.fun bounty
[Solana 1H Bar Paper Sprint (Dec 27)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7):
a deterministic paper-trading bot on the `solana-bars-1h` template
(`agent-fun/bars-replay/v1`, 10,000 USDC paper capital, seven symbols,
long-only, one-bar latency).

## Strategy

The bot reads pool depth, not just price. Every 12 scored hourly bars it
looks for symbols whose first-hop close depth (`c_depth[0]`) contracted by
more than 2% over the previous 24 bars — liquidity thinning out — and that
also printed a rejection wick within the last 6 bars (lower wick at least
35% of the bar range, close in the top 45% of the range). Qualifying
symbols are ranked by deepest contraction first; the bot holds up to four
of them at 24.5% of equity each and rebalances toward that basket,
ignoring deltas under 1% of equity to avoid churn. When nothing qualifies,
the target is cash.

A guardrail fallback trades a small 0.5%-per-symbol mini-basket late in the
window only if filled trades are still below the 8-trade minimum and no
signal basket is held, then sells it a few bars later.

The idea, honestly stated: depth contraction plus a defended wick is a
bet that sellers exhausted themselves into a thinning pool and price was
bid back up. It is a heuristic, not a proven edge; fees (10 bps), slippage
(5 bps) and pool impact are all charged by the harness.

## Execution notes

- Evaluation happens only on scored bars where
  `(seq - warmup_bars) % 12 == 0`, using history including the current bar;
  orders fill at the next bar's open under the harness's one-bar latency.
- Basket rotation is two-step: because a sell's proceeds never fund a buy
  in the same reply, when the wanted buys exceed cash on hand the bot
  sells first and places the buys on the next scored bar.
- `max_slippage_bps` is set loose (1000) so fills are not rejected for
  ordinary hourly moves between the decision close and the fill open;
  the modelled slippage and pool impact are still charged in full.
- The guardrail mini-basket never overlaps a held signal basket and is
  bought at most once (scored bar 62, sold at scored bar 70), sized from
  the fills actually accepted so far.

## Running

`main.py` is standard-library-only Python (3.13) and speaks the
bars-replay/v1 JSON-lines protocol directly on stdin/stdout: it reads
`hello`, then one `batch` per bar, and writes one `reply` per batch
echoing the batch `seq`. No network, no randomness, no files read.

Grade it locally with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this-repo> --driver process --worktree
```

## License

MIT — see `LICENSE`.
