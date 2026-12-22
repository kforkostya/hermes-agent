---
title: "Alpaca Trading — Alpaca brokerage execution - account, positions, fractional orders"
sidebar_label: "Alpaca Trading"
description: "Alpaca brokerage execution - account, positions, fractional orders"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Alpaca Trading

Alpaca brokerage execution - account, positions, fractional orders. Paper-first.

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/finance/alpaca-trading` |
| Path | `optional-skills/finance/alpaca-trading` |
| Version | `0.1.0` |
| Author | Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Alpaca`, `Stocks`, `Trading`, `Brokerage`, `Orders`, `Finance` |
| Related skills | [`stocks`](/docs/user-guide/skills/optional/finance/finance-stocks), [`trading-desk`](/docs/user-guide/skills/optional/finance/finance-trading-desk) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Alpaca Trading Skill

Order execution against an Alpaca brokerage account. Nine commands:
`account`, `clock`, `positions`, `orders`, `buy`, `sell`, `close`,
`cancel`, `portfolio-history`. Python stdlib only — raw Alpaca REST, no
pip installs. **Paper trading by default**; the live API is locked behind
an explicit sentinel plus a per-command flag.

This skill is the execution layer only. Market data comes from the
`stocks` skill; strategy, position sizing, risk limits, and journaling
come from the `trading-desk` skill. **When running an autonomous trading
session, always pass the trading-desk risk gate before placing an order.**

## When to Use

- The trading-desk decision loop has approved a stock entry or exit
- User asks for their Alpaca account balance, positions, or order status
- User asks to place, modify, or cancel a specific order
- User wants their portfolio equity curve

## Prerequisites

Python 3.8+ stdlib only. An Alpaca account with API keys — a free paper
account works out of the box: https://alpaca.markets (Dashboard → API Keys).

Environment (set in `~/.hermes/.env`, or the profile's `.env`):

```
ALPACA_API_KEY_ID=...          # required
ALPACA_API_SECRET_KEY=...      # required
ALPACA_PAPER=true              # default; false targets the LIVE API
ALPACA_LIVE_TRADING=           # must be I_UNDERSTAND_THE_RISKS for live
ALPACA_MAX_ORDER_NOTIONAL=25   # per-order USD cap for buys
```

## How to Run

Invoke through the `terminal` tool. Once installed:

```
SCRIPT=~/.hermes/skills/finance/alpaca-trading/scripts/alpaca_client.py
python3 $SCRIPT account
```

All output is JSON on stdout and always includes a `"mode": "paper"|"live"`
field — check it if in doubt about which account you are touching.

## Quick Reference

```
python3 $SCRIPT account
python3 $SCRIPT clock
python3 $SCRIPT positions
python3 $SCRIPT positions AAPL
python3 $SCRIPT orders --status open
python3 $SCRIPT buy AAPL --notional 5
python3 $SCRIPT buy AAPL --qty 2 --limit-price 210.50
python3 $SCRIPT sell AAPL --notional 5
python3 $SCRIPT sell AAPL --all
python3 $SCRIPT close AAPL
python3 $SCRIPT cancel ORDER_ID
python3 $SCRIPT cancel --all
python3 $SCRIPT portfolio-history --period 1M --timeframe 1D
```

## Commands

### `account`

Equity, cash, buying power, and account status. Use this to size positions.

### `clock`

Whether the market is open, plus next open/close timestamps.

### `positions [SYMBOL]`

All open positions, or one symbol's position (null if not held).

### `orders [--status open|closed|all] [--limit N]`

Recent orders, newest first. Default: open orders.

### `buy SYMBOL (--notional USD | --qty N) [--limit-price P] [--live-ack]`

Market buy by dollar amount (fractional shares, minimum $1) or by share
quantity. `--limit-price` requires `--qty` — Alpaca only fills notional
orders as market/day orders. Buys are rejected above
`ALPACA_MAX_ORDER_NOTIONAL` (qty orders are checked against the latest
trade price).

### `sell SYMBOL (--notional USD | --qty N | --all) [--limit-price P] [--live-ack]`

Sell part of a position, or `--all` to close it. Selling more than held
is refused — short selling is disabled by design.

### `close SYMBOL [--live-ack]`

Close the entire position at market.

### `cancel (ORDER_ID | --all) [--live-ack]`

Cancel one open order, or all of them.

### `portfolio-history [--period 1M] [--timeframe 1D]`

Account equity curve — the raw material for performance review.

## Safety Model

1. `ALPACA_PAPER=true` (the default) can never touch real money.
2. With `ALPACA_PAPER=false`, every command refuses to run unless
   `ALPACA_LIVE_TRADING=I_UNDERSTAND_THE_RISKS` is set.
3. In live mode, mutating commands (`buy`/`sell`/`close`/`cancel`)
   additionally require the `--live-ack` flag on each invocation.
4. If `${HERMES_HOME}/trading/KILL` exists, all mutating commands refuse
   to run, in paper and live mode alike. `touch` that file to freeze the
   agent instantly; delete it to resume.
5. Buys are capped per order by `ALPACA_MAX_ORDER_NOTIONAL` (default $25).
6. Short selling is refused at the client.

## Pitfalls

- Fractional (`--notional`) orders must be market + day orders; combining
  `--notional` with `--limit-price` is rejected before it reaches Alpaca.
- Orders placed while the market is closed are queued for the next open —
  check `clock` first and prefer trading during regular hours.
- Paper fills are simulated at quoted prices; live fills will differ
  slightly (spread, slippage). Expect paper results to flatter you.
- `--qty` buys need a data-API price lookup for the notional cap check;
  if the lookup fails, use `--notional` instead.
- After every fill, log the trade in the trading-desk journal — order
  output includes a `journal_hint` reminder.

## Verification

```
python3 ~/.hermes/skills/finance/alpaca-trading/scripts/alpaca_client.py account
```

Returns JSON with `"mode": "paper"` and an `account` object containing
numeric `equity` and `cash` fields.
