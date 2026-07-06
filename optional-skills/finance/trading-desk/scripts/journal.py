#!/usr/bin/env python3
"""
Trading Journal CLI Tool for Hermes Agent
-----------------------------------------
Append-only journal for stock trades, hypothetical Polymarket bets, and
lessons learned. The journal is the memory the learning loop runs on.
Uses only Python standard library - no external packages required.

Usage:
  python3 journal.py log-trade --symbol AAPL --side buy --notional 5 --entry-price 213.4
                     --thesis "..." --confidence 0.7 [--signals JSON] [--order-id ID]
                     [--invalidation "..."] [--stop-loss-pct -5] [--horizon 5d] [--qty N]
  python3 journal.py close-trade --id T20260706-001 --exit-price 220.1
                     --reason target|stop|thesis-invalid|review [--order-id ID]
  python3 journal.py log-bet --market-slug SLUG --condition-id 0x... --side YES
                     --my-prob 0.72 --implied-prob 0.61 --stake 10 --thesis "..."
                     --confidence 0.7 [--question "..."] [--signals JSON] [--close-date DATE]
  python3 journal.py resolve-bets
  python3 journal.py open-positions
  python3 journal.py open-bets
  python3 journal.py show [--limit 10]
  python3 journal.py performance [--days 30]
  python3 journal.py calibration
  python3 journal.py lesson add --text "..." [--ref ID] [--source manual]
  python3 journal.py lessons [--limit 10]

Data directory: ${HERMES_HOME:-~/.hermes}/trading/
  trades.jsonl        stock trades (paper and live)
  bets.jsonl          hypothetical Polymarket bets
  lessons.jsonl       lessons from the review loop
  strategy.yaml       tunable strategy parameters (see trading-desk skill)
  strategy-notes.md   free-form notes written by the nightly review

All output is JSON on stdout.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


USER_AGENT = "HermesAgent/1.0"
GAMMA = "https://gamma-api.polymarket.com"


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


def _trading_dir() -> Path:
    directory = _hermes_home() / "trading"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _trades_path() -> Path:
    return _trading_dir() / "trades.jsonl"


def _bets_path() -> Path:
    return _trading_dir() / "bets.jsonl"


def _lessons_path() -> Path:
    return _trading_dir() / "lessons.jsonl"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _now_iso() -> str:
    return _now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    records: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def _rewrite_jsonl(path: Path, records: List[Dict[str, Any]]) -> None:
    text = "".join(json.dumps(record, sort_keys=True) + "\n" for record in records)
    path.write_text(text, encoding="utf-8")


def _next_id(prefix: str, records: List[Dict[str, Any]]) -> str:
    stamp = _now().strftime("%Y%m%d")
    day_prefix = f"{prefix}{stamp}-"
    taken = [record.get("id", "") for record in records]
    sequence = 1
    while f"{day_prefix}{sequence:03d}" in taken:
        sequence += 1
    return f"{day_prefix}{sequence:03d}"


def _parse_signals(raw: str) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        sys.exit(f"--signals must be valid JSON: {exc}")
    if not isinstance(parsed, dict):
        sys.exit("--signals must be a JSON object")
    return parsed


def _paper_mode() -> str:
    raw = os.environ.get("ALPACA_PAPER", "true").strip().lower()
    return "live" if raw in {"false", "0", "no"} else "paper"


def _parse_json_field(value: Any) -> Any:
    """Parse double-encoded JSON fields (outcomePrices, outcomes)."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value
    return value


def _get(url: str, timeout: int = 15) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        sys.exit(f"Polymarket HTTP error: {exc}")
    except urllib.error.URLError as exc:
        sys.exit(f"Polymarket connection error: {exc}")
    except json.JSONDecodeError as exc:
        sys.exit(f"Polymarket response was not valid JSON: {exc}")


def _fetch_market_resolution(condition_id: str) -> Optional[Dict[str, Any]]:
    """Return {outcome, final_price} for a closed market, else None."""
    markets = _get(f"{GAMMA}/markets?condition_ids={urllib.parse.quote(condition_id)}")
    if not isinstance(markets, list) or not markets:
        return None
    market = markets[0]
    if not isinstance(market, dict) or not market.get("closed"):
        return None

    prices = _parse_json_field(market.get("outcomePrices", "[]"))
    outcomes = _parse_json_field(market.get("outcomes", "[]"))
    if not isinstance(prices, list) or not isinstance(outcomes, list) or not prices:
        return None

    numeric: List[float] = []
    for price in prices:
        try:
            numeric.append(float(price))
        except (TypeError, ValueError):
            numeric.append(0.0)

    winner_index = max(range(len(numeric)), key=lambda index: numeric[index])
    if numeric[winner_index] < 0.5:
        return None
    label = outcomes[winner_index] if winner_index < len(outcomes) else str(winner_index)
    return {"outcome": str(label), "final_price": numeric[winner_index]}


def run_log_trade(args: argparse.Namespace) -> Dict[str, Any]:
    if not 0.0 <= args.confidence <= 1.0:
        sys.exit("--confidence must be between 0 and 1")
    if args.notional <= 0 or args.entry_price <= 0:
        sys.exit("--notional and --entry-price must be positive")

    records = _read_jsonl(_trades_path())
    qty = args.qty if args.qty is not None else round(args.notional / args.entry_price, 6)
    record = {
        "id": _next_id("T", records),
        "ts": _now_iso(),
        "status": "open",
        "mode": _paper_mode(),
        "symbol": args.symbol.upper(),
        "side": args.side,
        "notional": args.notional,
        "qty": qty,
        "entry_price": args.entry_price,
        "entry_order_id": args.order_id,
        "thesis": args.thesis,
        "invalidation": args.invalidation,
        "confidence": args.confidence,
        "signals": _parse_signals(args.signals),
        "stop_loss_pct": args.stop_loss_pct,
        "horizon": args.horizon,
        "exit": None,
        "pnl": None,
        "pnl_pct": None,
        "lesson_id": None,
    }
    _append_jsonl(_trades_path(), record)
    return {"logged": record}


def run_close_trade(args: argparse.Namespace) -> Dict[str, Any]:
    if args.exit_price <= 0:
        sys.exit("--exit-price must be positive")

    records = _read_jsonl(_trades_path())
    target = None
    for record in records:
        if record.get("id") == args.id:
            target = record
            break
    if target is None:
        sys.exit(f"No trade found with id {args.id}")
    if target.get("status") == "closed":
        sys.exit(f"Trade {args.id} is already closed")

    entry_price = float(target.get("entry_price") or 0)
    qty = float(target.get("qty") or 0)
    direction = -1.0 if target.get("side") == "sell" else 1.0
    pnl = round(direction * qty * (args.exit_price - entry_price), 4)
    pnl_pct = (
        round(direction * (args.exit_price - entry_price) / entry_price * 100, 4)
        if entry_price
        else None
    )

    target["status"] = "closed"
    target["exit"] = {
        "ts": _now_iso(),
        "price": args.exit_price,
        "order_id": args.order_id,
        "reason": args.reason,
    }
    target["pnl"] = pnl
    target["pnl_pct"] = pnl_pct
    _rewrite_jsonl(_trades_path(), records)
    return {"closed": target}


def run_log_bet(args: argparse.Namespace) -> Dict[str, Any]:
    for name, value in (("--my-prob", args.my_prob), ("--implied-prob", args.implied_prob)):
        if not 0.0 < value < 1.0:
            sys.exit(f"{name} must be strictly between 0 and 1")
    if not 0.0 <= args.confidence <= 1.0:
        sys.exit("--confidence must be between 0 and 1")
    if args.stake <= 0:
        sys.exit("--stake must be positive")

    records = _read_jsonl(_bets_path())
    record = {
        "id": _next_id("B", records),
        "ts": _now_iso(),
        "status": "open",
        "market_slug": args.market_slug,
        "condition_id": args.condition_id,
        "question": args.question,
        "side": args.side,
        "implied_prob": args.implied_prob,
        "my_prob": args.my_prob,
        "edge": round(args.my_prob - args.implied_prob, 4),
        "stake": args.stake,
        "thesis": args.thesis,
        "confidence": args.confidence,
        "signals": _parse_signals(args.signals),
        "close_date": args.close_date,
        "resolution": None,
        "pnl_hypothetical": None,
        "brier": None,
        "lesson_id": None,
    }
    _append_jsonl(_bets_path(), record)
    return {"logged": record}


def _score_bet(bet: Dict[str, Any], resolution: Dict[str, Any]) -> None:
    """Fill in resolution, hypothetical P&L, and Brier score in place."""
    side = str(bet.get("side", "")).strip().lower()
    outcome = str(resolution.get("outcome", "")).strip().lower()
    won = side == outcome

    stake = float(bet.get("stake") or 0)
    implied = float(bet.get("implied_prob") or 0)
    if won and implied > 0:
        pnl = stake / implied - stake
    else:
        pnl = -stake

    my_prob = float(bet.get("my_prob") or 0)
    result = 1.0 if won else 0.0

    bet["status"] = "resolved"
    bet["resolution"] = {
        "ts": _now_iso(),
        "outcome": resolution["outcome"],
        "final_price": resolution["final_price"],
    }
    bet["pnl_hypothetical"] = round(pnl, 4)
    bet["brier"] = round((my_prob - result) ** 2, 4)


def run_resolve_bets(_args: argparse.Namespace) -> Dict[str, Any]:
    records = _read_jsonl(_bets_path())
    resolved: List[Dict[str, Any]] = []
    still_open = 0

    for bet in records:
        if bet.get("status") != "open":
            continue
        condition_id = str(bet.get("condition_id") or "")
        if not condition_id:
            still_open += 1
            continue
        resolution = _fetch_market_resolution(condition_id)
        if resolution is None:
            still_open += 1
            continue
        _score_bet(bet, resolution)
        resolved.append(bet)

    if resolved:
        _rewrite_jsonl(_bets_path(), records)

    return {
        "resolved_count": len(resolved),
        "still_open": still_open,
        "resolved": resolved,
    }


def run_open_positions(_args: argparse.Namespace) -> Dict[str, Any]:
    trades = [record for record in _read_jsonl(_trades_path()) if record.get("status") == "open"]
    return {"count": len(trades), "open_trades": trades}


def run_open_bets(_args: argparse.Namespace) -> Dict[str, Any]:
    bets = [record for record in _read_jsonl(_bets_path()) if record.get("status") == "open"]
    return {"count": len(bets), "open_bets": bets}


def run_show(args: argparse.Namespace) -> Dict[str, Any]:
    trades = _read_jsonl(_trades_path())
    bets = _read_jsonl(_bets_path())
    return {
        "trades": trades[-args.limit:],
        "bets": bets[-args.limit:],
    }


def _within_days(record: Dict[str, Any], key: str, days: Optional[int]) -> bool:
    if days is None:
        return True
    raw = record.get(key)
    if isinstance(raw, dict):
        raw = raw.get("ts")
    if not isinstance(raw, str):
        return False
    try:
        stamp = dt.datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return False
    return stamp >= _now() - dt.timedelta(days=days)


def run_performance(args: argparse.Namespace) -> Dict[str, Any]:
    trades = _read_jsonl(_trades_path())
    closed = [
        record
        for record in trades
        if record.get("status") == "closed" and _within_days(record, "exit", args.days)
    ]
    open_trades = [record for record in trades if record.get("status") == "open"]

    pnls = [float(record.get("pnl") or 0) for record in closed]
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]

    per_symbol: Dict[str, float] = {}
    for record in closed:
        symbol = str(record.get("symbol", "?"))
        per_symbol[symbol] = round(per_symbol.get(symbol, 0.0) + float(record.get("pnl") or 0), 4)

    today = _now().strftime("%Y-%m-%d")
    trades_today = [record for record in trades if str(record.get("ts", "")).startswith(today)]
    realized_today = sum(
        float(record.get("pnl") or 0)
        for record in trades
        if record.get("status") == "closed"
        and str((record.get("exit") or {}).get("ts", "")).startswith(today)
    )

    return {
        "window_days": args.days,
        "closed_trades": len(closed),
        "open_trades": len(open_trades),
        "realized_pnl": round(sum(pnls), 4),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / (len(wins) + len(losses)) * 100, 2)
        if (wins or losses)
        else None,
        "avg_win": round(sum(wins) / len(wins), 4) if wins else None,
        "avg_loss": round(sum(losses) / len(losses), 4) if losses else None,
        "per_symbol_pnl": per_symbol,
        "trades_opened_today": len(trades_today),
        "realized_pnl_today": round(realized_today, 4),
    }


def run_calibration(_args: argparse.Namespace) -> Dict[str, Any]:
    bets = _read_jsonl(_bets_path())
    resolved = [record for record in bets if record.get("status") == "resolved"]

    briers = [float(record.get("brier") or 0) for record in resolved]
    pnls = [float(record.get("pnl_hypothetical") or 0) for record in resolved]
    staked = sum(float(record.get("stake") or 0) for record in resolved)

    buckets: Dict[str, Dict[str, Any]] = {}
    for record in resolved:
        my_prob = float(record.get("my_prob") or 0)
        low = int(my_prob * 10) * 10
        label = f"{low}-{min(low + 10, 100)}%"
        bucket = buckets.setdefault(label, {"count": 0, "hits": 0, "prob_sum": 0.0})
        bucket["count"] += 1
        bucket["prob_sum"] += my_prob
        pnl = float(record.get("pnl_hypothetical") or 0)
        if pnl > 0:
            bucket["hits"] += 1

    calibration_buckets = {
        label: {
            "count": bucket["count"],
            "hit_rate_pct": round(bucket["hits"] / bucket["count"] * 100, 2),
            "avg_my_prob_pct": round(bucket["prob_sum"] / bucket["count"] * 100, 2),
        }
        for label, bucket in sorted(buckets.items())
    }

    return {
        "resolved_bets": len(resolved),
        "open_bets": len([record for record in bets if record.get("status") == "open"]),
        "mean_brier": round(sum(briers) / len(briers), 4) if briers else None,
        "hypothetical_pnl": round(sum(pnls), 4),
        "total_staked": round(staked, 4),
        "hypothetical_roi_pct": round(sum(pnls) / staked * 100, 2) if staked else None,
        "buckets": calibration_buckets,
    }


def run_lesson_add(args: argparse.Namespace) -> Dict[str, Any]:
    records = _read_jsonl(_lessons_path())
    record = {
        "id": _next_id("L", records),
        "ts": _now_iso(),
        "text": args.text,
        "refs": args.ref or [],
        "source": args.source,
    }
    _append_jsonl(_lessons_path(), record)
    return {"logged": record}


def run_lessons(args: argparse.Namespace) -> Dict[str, Any]:
    records = _read_jsonl(_lessons_path())
    return {"count": len(records), "lessons": records[-args.limit:]}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Trading Journal CLI Tool for Hermes Agent")
    subparsers = parser.add_subparsers(dest="command", required=True)

    log_trade = subparsers.add_parser("log-trade", help="Record a new stock trade entry")
    log_trade.add_argument("--symbol", required=True)
    log_trade.add_argument("--side", choices=["buy", "sell"], default="buy")
    log_trade.add_argument("--notional", type=float, required=True)
    log_trade.add_argument("--entry-price", type=float, required=True)
    log_trade.add_argument("--qty", type=float, default=None)
    log_trade.add_argument("--order-id", default=None)
    log_trade.add_argument("--thesis", required=True)
    log_trade.add_argument("--invalidation", default=None)
    log_trade.add_argument("--confidence", type=float, required=True)
    log_trade.add_argument("--signals", default="", help="JSON object of signals used")
    log_trade.add_argument("--stop-loss-pct", type=float, default=None)
    log_trade.add_argument("--horizon", default=None)
    log_trade.set_defaults(func=run_log_trade)

    close_trade = subparsers.add_parser("close-trade", help="Record a trade exit")
    close_trade.add_argument("--id", required=True)
    close_trade.add_argument("--exit-price", type=float, required=True)
    close_trade.add_argument(
        "--reason", choices=["target", "stop", "thesis-invalid", "review"], required=True
    )
    close_trade.add_argument("--order-id", default=None)
    close_trade.set_defaults(func=run_close_trade)

    log_bet = subparsers.add_parser("log-bet", help="Record a hypothetical Polymarket bet")
    log_bet.add_argument("--market-slug", required=True)
    log_bet.add_argument("--condition-id", required=True)
    log_bet.add_argument("--question", default=None)
    log_bet.add_argument("--side", required=True, help="Outcome label, e.g. Yes or No")
    log_bet.add_argument("--my-prob", type=float, required=True)
    log_bet.add_argument("--implied-prob", type=float, required=True)
    log_bet.add_argument("--stake", type=float, required=True)
    log_bet.add_argument("--thesis", required=True)
    log_bet.add_argument("--confidence", type=float, required=True)
    log_bet.add_argument("--signals", default="", help="JSON object of signals used")
    log_bet.add_argument("--close-date", default=None)
    log_bet.set_defaults(func=run_log_bet)

    resolve_bets = subparsers.add_parser(
        "resolve-bets", help="Score open bets against real Polymarket resolutions"
    )
    resolve_bets.set_defaults(func=run_resolve_bets)

    open_positions = subparsers.add_parser("open-positions", help="List open journal trades")
    open_positions.set_defaults(func=run_open_positions)

    open_bets = subparsers.add_parser("open-bets", help="List open hypothetical bets")
    open_bets.set_defaults(func=run_open_bets)

    show = subparsers.add_parser("show", help="Show recent trades and bets")
    show.add_argument("--limit", type=int, default=10)
    show.set_defaults(func=run_show)

    performance = subparsers.add_parser("performance", help="Realized trade performance")
    performance.add_argument("--days", type=int, default=None)
    performance.add_argument("--json", action="store_true", help="No-op; output is always JSON")
    performance.set_defaults(func=run_performance)

    calibration = subparsers.add_parser("calibration", help="Forecast calibration of resolved bets")
    calibration.add_argument("--json", action="store_true", help="No-op; output is always JSON")
    calibration.set_defaults(func=run_calibration)

    lesson = subparsers.add_parser("lesson", help="Record a lesson learned")
    lesson_sub = lesson.add_subparsers(dest="lesson_command", required=True)
    lesson_add = lesson_sub.add_parser("add")
    lesson_add.add_argument("--text", required=True)
    lesson_add.add_argument("--ref", action="append", default=None, help="Trade/bet id (repeatable)")
    lesson_add.add_argument(
        "--source",
        choices=["nightly-review", "weekly-review", "manual"],
        default="manual",
    )
    lesson_add.set_defaults(func=run_lesson_add)

    lessons = subparsers.add_parser("lessons", help="Show recent lessons")
    lessons.add_argument("--limit", type=int, default=10)
    lessons.set_defaults(func=run_lessons)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    payload = args.func(args)
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
