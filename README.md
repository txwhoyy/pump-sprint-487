# Pump.fun 6H Paper Sprint — flow-momentum bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/txwhoyy/pump-sprint-487/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/txwhoyy/pump-sprint-487/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)

A deterministic paper-trading bot for make.fun's `pumpfun-replay/v2`
template: 10 SOL of paper capital, at most 5 open positions, ranked by
net PnL over a 6-hour pump.fun replay. Paper money only; no real funds
are traded.

## Strategy

Most newborn pump.fun coins die within minutes. The ones that run show a
signature first: several distinct buyers pushing net SOL into the curve
over a short window while the price rises but is not yet vertical. The
bot buys only that signature:

- **Entry** — real reserve 4–60 SOL, coin 250–3,600 slots old (fresh
  curves are mostly bundled launches), at least +0.60 SOL net flow in
  the trailing ~96 seconds from at least 8 buys by at least 5 distinct
  buyers, buys at least 72% of window volume, no single wallet over
  55% of buy flow, price up 6–45% across the window, not already +90%
  from its first print, and flow still accelerating (more net inflow
  in the newer half of the window than the older half).
- **Size** — 0.10–0.24 SOL per position depending on flow strength,
  always inside the 1%-of-reserve order cap, plus one 0.16 SOL pyramid
  add into a position already up 8% with inflow still positive; stakes
  halve if equity falls under 8.5 SOL.
- **Exit, symmetric bracket** — take-profit +30%, stop-loss −12% (the
  most a position can lose is less than the most it can make), a
  trailing stop that arms at +10% and exits 8% under the peak, a
  ~3.7-minute time stop when a position has not reached +5%, a hard
  hold cap, a stale-coin exit, and a flow-reversal exit.
- **Turnover guardrail** — the time stop recycles the five slots into
  fresh coins; if the pace of distinct round-tripped coins falls behind
  what the 20-coin / 0.01 SOL guardrail needs, the flow bar lowers in
  two deterministic steps instead of being missed.

`main.py` is standard-library Python; the wire protocol is the kit's
shim in `vendor/makefun_bot.py`. No clock, no randomness, no network:
two executions produce byte-identical action logs.

Built for the make.fun bounty above. Want to enter bounties like this
one? Join make.fun with referral code `g586rfkm`:
https://make.fun/?ref=g586rfkm
