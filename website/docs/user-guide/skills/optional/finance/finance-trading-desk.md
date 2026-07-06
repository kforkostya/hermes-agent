---
title: "Trading Desk — Autonomous trading loop - signals, sizing, risk gate, journal, learning"
sidebar_label: "Trading Desk"
description: "Autonomous trading loop - signals, sizing, risk gate, journal, learning"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Trading Desk

Autonomous trading loop - signals, sizing, risk gate, journal, learning.

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/finance/trading-desk` |
| Path | `optional-skills/finance/trading-desk` |
| Version | `0.1.0` |
| Author | Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Trading`, `Risk`, `Journal`, `Strategy`, `Polymarket`, `Alpaca`, `Learning` |
| Related skills | [`alpaca-trading`](/docs/user-guide/skills/optional/finance/finance-alpaca-trading), [`stocks`](/docs/user-guide/skills/optional/finance/finance-stocks) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Trading Desk Skill

The strategy, risk, journaling, and learning layer for autonomous trading.
This skill does not talk to any broker itself — execution goes through the
`alpaca-trading` skill (stocks) and, for Polymarket, bets are **hypothetical
only**: recorded in the journal and later scored against real market
resolutions. Market data comes from the `stocks` skill and the bundled
`polymarket` skill.

Three scripts, stdlib only:

```
SCRIPTS=~/.hermes/skills/finance/trading-desk/scripts
python3 $SCRIPTS/journal.py ...              # trades, bets, lessons, performance
python3 $SCRIPTS/risk_check.py ...           # session + per-order risk gate
python3 $SCRIPTS/trading_review_preamble.py  # nightly-review cron preamble
```

See `references/runbook.md` for the full setup guide (profile, keys,
Telegram, cron registration, go-live criteria).

## When to Use

- A scheduled trading session fires (cron) or the user says "run a trading
  session"
- The user asks to review trading performance, calibration, or lessons
- The nightly/weekly review job fires
- Any time an order or bet is about to be placed — the decision loop below
  is mandatory, every step, every time

## Prerequisites

Python 3.8+ stdlib only. The `alpaca-trading` and `stocks` skills installed
(the `polymarket` research skill ships bundled). A seeded
`~/.hermes/trading/strategy.yaml` (copy `scripts/strategy.yaml.example`).

## The Decision Loop (mandatory)

Follow every step in order. Never skip the risk gate. Never place an order
that was not journaled. "No trade today" is a valid, reportable outcome.

### 0. Session start

Run `risk_check.py` (no arguments) if its report was not already injected
by cron. Read the current strategy parameters, watchlist, focus, warnings,
and recent lessons from that report, and read
`~/.hermes/trading/strategy-notes.md` for the review loop's latest notes.
**If the report ends with `RISK GATE: FAIL`, report the reasons and stop —
do not trade.**

### 1. Gather data

- Stocks: for each watchlist symbol, `stocks` skill `quote` and
  `history --range 3mo`; use `compare` across the watchlist.
- Prediction markets: `polymarket.py trending` and targeted
  `polymarket.py search "<topic>"`, then `market <slug>` for candidates.

### 2. Compute signals

Signals must be explicit, reproducible numbers — every signal used goes
into the journal record so the review loop can score it later.

Stocks (from `history` data):
- `trend_20_60`: 20-day average close vs 60-day average close (up/down)
- `pct_off_52w_high` and `pct_off_52w_low` (from `quote`)
- `mom_1d`, `mom_1mo`: 1-day and 1-month momentum (% change)
- `rel_strength`: rank within the watchlist by 1-month momentum

Polymarket:
- `implied_prob`: current market price of the outcome
- `my_prob`: your own probability estimate, formed from research **before**
  looking too hard at the market price (avoid anchoring)
- `edge`: `my_prob - implied_prob` — only consider bets with |edge| >= 0.05
- `volume` (liquidity sanity check) and `time_to_resolution`

### 3. Form a thesis

One falsifiable sentence, plus:
- `confidence` in [0, 1] — if below `min_confidence` (strategy.yaml), skip
- `invalidation`: the concrete condition that proves the thesis wrong
- `horizon`: how long the position should need (e.g. `5d`)

### 4. Size the position (stocks)

Fixed-fractional sizing, computed from the `alpaca-trading` `account`
output:

```
notional = min(
  equity * max_position_pct / 100,
  ALPACA_MAX_ORDER_NOTIONAL,
  cash - equity * min_cash_reserve_pct / 100,
)
```

Skip the trade if `notional < 1` (Alpaca's minimum) or confidence is below
`min_confidence`. For hypothetical Polymarket bets, the stake is the fixed
`bet_stake_hypothetical` from strategy.yaml.

### 5. Risk gate (stocks — mandatory before every order)

```
python3 $SCRIPTS/risk_check.py --symbol AAPL --side buy --notional 5
```

Exit code 0 = PASS. On FAIL, do not place the order; report the reasons.
The gate enforces: kill switch, per-order notional cap, max open
positions, max trades per day, daily loss limit, cash reserve, and no
averaging down (never add to a position trading below an open entry).

### 6. Execute

- Stocks: `alpaca-trading` skill `buy`/`sell`/`close`. Check `clock`
  first; prefer regular market hours.
- Polymarket: **never place a real order.** Record the bet:

```
python3 $SCRIPTS/journal.py log-bet --market-slug SLUG --condition-id 0x... \
  --side Yes --my-prob 0.72 --implied-prob 0.61 --stake 10 \
  --thesis "..." --confidence 0.7 --signals '{"edge":0.11}'
```

### 7. Journal

Immediately after every fill:

```
python3 $SCRIPTS/journal.py log-trade --symbol AAPL --side buy --notional 5 \
  --entry-price 213.40 --order-id abc123 --thesis "..." --confidence 0.7 \
  --signals '{"trend_20_60":"up","mom_1mo":4.2}' --invalidation "..." \
  --stop-loss-pct -5 --horizon 5d
```

Exits: `journal.py close-trade --id T20260706-001 --exit-price 220.10
--reason target|stop|thesis-invalid|review`. Also close a position when
its invalidation condition triggers or its stop-loss percentage is hit —
check open positions against these at every session.

### 8. Report

Send a summary of **every** decision — including "no trade" — with the
thesis, the signals, the sizing arithmetic, and the risk-gate verdict.
When running under cron with `--deliver telegram`, the session's final
message is delivered automatically.

## The Learning Loop

The nightly review (see runbook for the cron jobs) runs with
`trading_review_preamble.py` as its `--script` preamble, which resolves
open bets and injects performance + calibration. The review session must:

1. Compare every newly closed trade and resolved bet against its recorded
   thesis and signals: was the thesis right for the stated reason?
2. Record lessons: `journal.py lesson add --text "..." --ref T... --source
   nightly-review`
3. Append a dated section to `~/.hermes/trading/strategy-notes.md`
4. Optionally tune `~/.hermes/trading/strategy.yaml` params — **only within
   the hard bounds** printed by risk_check, and only with a justification
   citing journal ids. Out-of-bounds values are clamped and warned about.
5. Store the single most important lesson in long-term memory (memory tool)
6. Deliver a summary (P&L, calibration, changes made)

Calibration (`journal.py calibration`) reports the mean Brier score of
your probability estimates — track whether it is falling over time; that
is the real measure of whether the forecasting is improving, independent
of P&L luck.

## Journal Commands

```
python3 $SCRIPTS/journal.py log-trade ...       # record an entry (see step 7)
python3 $SCRIPTS/journal.py close-trade ...     # record an exit + P&L
python3 $SCRIPTS/journal.py log-bet ...         # record a hypothetical bet
python3 $SCRIPTS/journal.py resolve-bets        # score bets vs real resolutions
python3 $SCRIPTS/journal.py open-positions
python3 $SCRIPTS/journal.py open-bets
python3 $SCRIPTS/journal.py show --limit 10
python3 $SCRIPTS/journal.py performance --days 30
python3 $SCRIPTS/journal.py calibration
python3 $SCRIPTS/journal.py lesson add --text "..." --ref T20260706-001
python3 $SCRIPTS/journal.py lessons --limit 10
```

All output is JSON on stdout. Data lives in `~/.hermes/trading/`
(`trades.jsonl`, `bets.jsonl`, `lessons.jsonl`).

## Kill Switch

`touch ~/.hermes/trading/KILL` freezes everything: risk_check fails and
the alpaca-trading client refuses mutating commands. Delete the file to
resume. Also disable the cron jobs (`hermes cron edit --disable`) for a
longer pause.

## Pitfalls

- Do not skip journaling because a trade "was small" — the learning loop
  is blind to anything not in the journal.
- Do not form `my_prob` by staring at the market price first; estimate,
  then compare. Anchored estimates make calibration meaningless.
- `resolve-bets` only resolves markets Gamma reports as closed; long-dated
  bets stay open for a while. That is expected.
- Paper fills flatter you (no spread/slippage). Treat paper P&L as an
  upper bound.
- The risk gate reads the journal, so an unjournaled order silently
  weakens every limit that counts positions or trades per day.

## Verification

```
HERMES_HOME=$(mktemp -d) bash -c '
  S=~/.hermes/skills/finance/trading-desk/scripts;
  python3 $S/journal.py log-trade --symbol AAPL --side buy --notional 5 \
    --entry-price 100 --thesis test --confidence 0.7 &&
  python3 $S/journal.py close-trade --id T$(date -u +%Y%m%d)-001 \
    --exit-price 110 --reason review &&
  python3 $S/journal.py performance'
```

The performance output shows `realized_pnl: 0.5` (a 10% move on $5).
`risk_check.py` with no strategy.yaml prints defaults and `RISK GATE: PASS`.
