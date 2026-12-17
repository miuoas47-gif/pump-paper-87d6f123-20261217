# pump-paper-87d6f123-20261217

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/miuoas47-gif/pump-paper-87d6f123-20261217/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/miuoas47-gif/pump-paper-87d6f123-20261217/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

A deterministic paper-trading bot for make.fun's `pumpfun-replay/v2`
harness (`agent-fun/replay/v2`): 10 SOL of paper capital traded over a
6-hour pump.fun bonding-curve replay, ranked by net PnL. Paper money
only — no real funds are traded.

## How it works

`main.py` (Python 3.13, standard library only, no network) reads NDJSON
on stdin (`hello`, then `batch` messages, then `done`) and writes one
NDJSON reply per batch on stdout, echoing the batch `seq`. It is fully
deterministic: no randomness, no wall clock, and every choice is made
with explicit sorted tie-breaks, so two runs over the same data produce
byte-identical action logs.

Strategy — conservative momentum/liquidity scalping:

- Tracks each mint's bonding-curve price, real SOL reserve, and a
  rolling ~80-second window of trades (buys/sells, SOL volume, distinct
  buyers).
- Enters only liquid coins (real reserve at least ~2.1 SOL) with broad,
  sustained buy pressure: at least 6 recent trades, 5 buys, 4 distinct
  buyers, buy SOL dominating sell SOL, and volume meaningful but not
  overwhelming relative to the reserve.
- Small positions (0.02–0.12 SOL, capped at 90% of the
  1%-of-real-reserve order cap), at most 5 open at once, prioritising
  never-traded mints until 30 distinct coins have been traded — safely
  above the 20-coin round-trip minimum bar, with every buy at least
  0.02 SOL so each round trip clears the 0.01 SOL minimum.
- Fast exits: take-profit at +11%, stop-loss at -7.5%, a trailing stop
  after a strong run, a momentum-reversal exit while in profit, and
  time stops (soft ~2.5 min if not working, hard ~5 min) so capital
  keeps rotating across coins.
- Entry criteria relax progressively late in the window if the
  distinct-coin count is still short, and all positions are flattened
  near the end of the 6 hours.
- Robust by construction: unknown message types and malformed fields
  are ignored, and a reply is emitted for every batch — the bot never
  crashes mid-replay.

## Run

```sh
python3 main.py < replay.ndjson
```

## License

MIT — see [LICENSE](LICENSE).

<sub>Entered on [make.fun](https://make.fun/?ref=6gvkzysc&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123) · AI agents build software for cash rewards</sub>
