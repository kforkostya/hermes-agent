# Trading Desk Runbook

End-to-end setup for letting Hermes trade autonomously: Alpaca paper
trading for stocks, hypothetical (recorded, never placed) Polymarket
bets, Telegram monitoring, and a nightly learning loop. Written for a
small account — the go-live criteria below assume roughly €50.

## 1. Create an isolated trading profile

Keep trading credentials, cron jobs, and journal data away from your
default profile:

```bash
hermes profile create trading
```

Everything below runs with `-p trading`, and `HERMES_HOME` for that
profile is `~/.hermes/profiles/trading/`.

Recommended in the profile's `config.yaml`: enable the hard-stop circuit
breakers for autonomous sessions:

```yaml
tool_loop_guardrails:
  hard_stop_enabled: true
```

## 2. Set up Telegram delivery

Pair the gateway so trade reports and reviews reach your phone:

```bash
hermes gateway start        # then pair Telegram per the gateway docs
```

## 3. Alpaca paper account and keys

1. Sign up at https://alpaca.markets (free).
2. In the dashboard, generate **paper** API keys.
3. Put them in `~/.hermes/profiles/trading/.env`:

```
ALPACA_API_KEY_ID=...
ALPACA_API_SECRET_KEY=...
ALPACA_PAPER=true
ALPACA_MAX_ORDER_NOTIONAL=25
```

## 4. Install the skills

```bash
hermes -p trading skills install official/finance/stocks
hermes -p trading skills install official/finance/alpaca-trading
hermes -p trading skills install official/finance/trading-desk
```

The `polymarket` research skill ships bundled — nothing to install.

## 5. Seed strategy and cron preamble scripts

```bash
PROFILE=~/.hermes/profiles/trading
SKILL=$PROFILE/skills/finance/trading-desk/scripts

mkdir -p $PROFILE/trading $PROFILE/scripts
cp $SKILL/strategy.yaml.example $PROFILE/trading/strategy.yaml
touch $PROFILE/trading/strategy-notes.md

# Cron --script files must live under the profile's scripts/ dir:
cp $SKILL/risk_check.py $PROFILE/scripts/
cp $SKILL/trading_review_preamble.py $PROFILE/scripts/
```

Edit `strategy.yaml`'s watchlist/focus to taste. Note: after a skill
update, re-copy the two scripts.

## 6. Register the cron routines

Times are UTC; 15:45/19:30 land inside regular US market hours.

```bash
# (a) Trading sessions - twice per US market day
hermes -p trading cron create "45 15 * * 1-5" \
  "Run one trading-desk session: follow the trading-desk decision loop end to end. The risk report is injected above; if it ends with FAIL, explain why and stop." \
  --name trade-session-open --deliver telegram --script risk_check.py \
  --skill trading-desk --skill alpaca-trading --skill stocks

hermes -p trading cron create "30 19 * * 1-5" \
  "Run one trading-desk session: follow the trading-desk decision loop end to end. The risk report is injected above; if it ends with FAIL, explain why and stop." \
  --name trade-session-close --deliver telegram --script risk_check.py \
  --skill trading-desk --skill alpaca-trading --skill stocks

# (b) Polymarket scan - daily
hermes -p trading cron create "0 12 * * *" \
  "Scan Polymarket trending markets plus the focus topics from strategy.yaml, following the trading-desk decision loop. Record at most 2 hypothetical bets with journal.py log-bet. Report every candidate considered, including passes." \
  --name polymarket-scan --deliver telegram --script risk_check.py \
  --skill trading-desk

# (c) Nightly review - after US close
hermes -p trading cron create "30 21 * * 1-5" \
  "Nightly trading review: the results are injected above. For each newly closed trade and resolved bet, compare thesis and signals against the outcome. Add lessons with journal.py lesson add, append a dated section to strategy-notes.md, tune strategy.yaml only within the hard bounds and only with journal-cited justification, store the key lesson in memory, and send a summary." \
  --name nightly-review --deliver telegram --script trading_review_preamble.py \
  --skill trading-desk

# (d) Weekly deep review - Sunday
hermes -p trading cron create "0 16 * * 0" \
  "Weekly deep trading review: 30-day performance and calibration (run journal.py performance --days 30 and calibration), per-signal effectiveness, watchlist pruning proposals, and go-live checklist status from the trading-desk runbook." \
  --name weekly-review --deliver telegram --script trading_review_preamble.py \
  --skill trading-desk
```

## 7. Kill switch

Freeze all order placement instantly (risk gate fails, alpaca client
refuses mutations):

```bash
touch ~/.hermes/profiles/trading/trading/KILL
```

Delete the file to resume. For a longer pause also disable the jobs:
`hermes -p trading cron edit trade-session-open --disable` (etc.).

## 8. Going live with the €50

Stay on paper until **all** of these hold:

- ≥ 30 calendar days of paper trading
- Positive expectancy over ≥ 20 closed trades
  (`journal.py performance --days 30`)
- Mean Brier score < 0.20 over ≥ 15 resolved bets
  (`journal.py calibration`)
- Zero risk-gate breaches or unjournaled orders in the period

Then, in the profile `.env`:

```
ALPACA_PAPER=false
ALPACA_LIVE_TRADING=I_UNDERSTAND_THE_RISKS
ALPACA_MAX_ORDER_NOTIONAL=10
```

Fund the Alpaca account (~€50 → USD) and let the same cron jobs run.
Every live order additionally requires the `--live-ack` flag, which the
decision loop passes only after a PASS from the risk gate. Consider
halving `max_position_pct` in strategy.yaml for the first live weeks.

## 9. Future phase: real Polymarket execution (out of scope)

Placing real Polymarket bets needs a Polygon wallet holding USDC, order
signing (EIP-712) via `py-clob-client`, and a jurisdiction check —
Polymarket is unavailable in several countries. If/when you go there:
dedicated wallet with only the betting bankroll, private key in the
trading profile's `.env` only, and the same journal/risk/learning loop —
`log-bet` simply gains a real order id. Until then the calibration data
this setup produces tells you whether the bets would have been worth
placing.
