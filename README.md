# Capitulation washout rotation with trend sleeve

[![make.fun bounty](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/shincanx/hourly-sol-washout-r9154/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/shincanx/hourly-sol-washout-r9154/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)

Entry for the [Hourly SOL/USDC Paper Trading Challenge (Dec 21)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca) on make.fun.

## Strategy

The bot stays in cash until a capitulation washout: a symbol whose 24h
return (at/below -4.2% × beta), 6h return (at/below -4.5% × beta), or
deviation below its EMA24 (at/below -5% × beta) is deeply negative,
where beta is a per-symbol relative-volatility scale versus SOL
(SOL/JITOSOL 1.0, WETH 0.75, WIF/POPCAT 1.25, FARTCOIN 1.4, RAY 1.1).
It buys the deepest beta-normalised candidates first at 25% of equity
each, at most 5 open positions, skipping stub buys under 12% of equity
so partial take-profit cash is kept for the next full-size rotation.

Exits are tiered: TP1 at +5.5% sells 30%, TP2 at +9% sells the rest, a
trailing stop arms at +7.5% and exits on a 3-point pullback from the
peak, a strength exit sells once price has reclaimed the EMA24 by
+1.2% while at least +2.5% in profit, a -12% stop-loss, and a time
stop at 42 bars if not in profit / 60 bars regardless. After a full
exit a symbol cools down for 14 bars and may only re-enter on a fresh
dip of at least 1.8% below its exit price.

While SOL is in a clear uptrend (24h return at least +3% and price at
least +1% above EMA24) a 20% trend sleeve — 5% each in SOL, WETH,
JITOSOL and WIF — keeps some beta on. If fewer than 8 trades have
happened by bar 60, a small fallback basket (3% per symbol) is bought
to clear the minimum-trades guardrail. Every order carries
`max_slippage_bps=100`.

Deterministic and causal: decisions use only bars already seen, no
clock, no randomness, Python standard library only.

## Local grade (dev window)

Graded with the competition kit's `grade-local` on the published dev
window:

- Net PnL: **+823.58 USDC**
- Return: **+8.24%**
- Max drawdown: **1.20%**
- Trades: **19** over 5 symbols, 0 rejected, guardrails met

## Running

`main.py` speaks the `agent-fun/bars-replay/v1` line protocol on
stdin/stdout: it reads `hello`/`batch`/`done` JSON lines and answers
each batch with one reply line of orders. With the competition kit:

```bash
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker
```
