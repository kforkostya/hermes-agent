#!/usr/bin/env python3
"""
Trading Risk Gate for Hermes Agent
----------------------------------
Two modes:

1. No arguments — session preamble. Prints a human-readable risk report
   (mode, kill switch, account snapshot, open positions, today's activity
   vs limits, clamped strategy parameters, recent lessons) ending with a
   final "RISK GATE: PASS|FAIL — reasons" line. Designed to run as a cron
   `--script` so its stdout is injected into the trading session prompt.

2. Per-order gate:
     python3 risk_check.py --symbol AAPL --side buy --notional 5
   Prints a JSON verdict and exits 0 (PASS) or 1 (FAIL).

This script is self-contained (stdlib only, no imports from other skill
scripts) so it can be copied to ~/.hermes/scripts/ for cron use.

Strategy parameters come from ${HERMES_HOME}/trading/strategy.yaml and are
clamped to HARD_BOUNDS below. The learning loop may tune parameters inside
those bounds; it can never disable risk limits, because the bounds live in
code, not config.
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
from typing import Any, Dict, List, Optional, Tuple


USER_AGENT = "HermesAgent/1.0"
PAPER_BASE = "https://paper-api.alpaca.markets"
LIVE_BASE = "https://api.alpaca.markets"
DATA_BASE = "https://data.alpaca.markets"

# The learning loop may tune strategy.yaml only inside these bounds.
HARD_BOUNDS: Dict[str, Tuple[float, float]] = {
    "max_position_pct": (1, 15),
    "min_cash_reserve_pct": (10, 90),
    "max_open_positions": (1, 6),
    "max_daily_loss_pct": (1, 5),
    "max_trades_per_day": (1, 5),
    "min_confidence": (0.5, 0.95),
}

DEFAULT_PARAMS: Dict[str, float] = {
    "max_position_pct": 10,
    "min_cash_reserve_pct": 20,
    "max_open_positions": 4,
    "max_daily_loss_pct": 3,
    "max_trades_per_day": 3,
    "min_confidence": 0.6,
    "bet_stake_hypothetical": 10,
}


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


def _trading_dir() -> Path:
    return _hermes_home() / "trading"


def _dotenv_paths() -> List[Path]:
    paths: List[Path] = []
    project_env = Path.cwd() / ".env"
    if project_env.exists():
        paths.append(project_env)

    user_env = _hermes_home() / ".env"
    if user_env.exists():
        paths.append(user_env)

    return paths


def _load_dotenv_values() -> Dict[str, str]:
    values: Dict[str, str] = {}
    for env_path in _dotenv_paths():
        try:
            lines = env_path.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            lines = env_path.read_text(encoding="latin-1").splitlines()

        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = raw_line.partition("=")
            key = key.strip()
            value = value.strip()
            if value.startswith('"') and value.endswith('"') and len(value) >= 2:
                value = value[1:-1].replace('\\"', '"').replace('\\\\', '\\')
            values[key] = value
    return values


def _env_lookup(key: str, default: str = "") -> str:
    value = os.environ.get(key, "").strip()
    if value:
        return value
    dotenv_value = _load_dotenv_values().get(key, "").strip()
    if dotenv_value:
        return dotenv_value
    return default


def _is_paper() -> bool:
    return _env_lookup("ALPACA_PAPER", "true").strip().lower() not in {"false", "0", "no"}


def _mode() -> str:
    return "paper" if _is_paper() else "live"


def _max_order_notional() -> float:
    try:
        return float(_env_lookup("ALPACA_MAX_ORDER_NOTIONAL", "25"))
    except ValueError:
        return 25.0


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


# --- Minimal YAML-subset parser for strategy.yaml ---------------------------
# Handles exactly the shape documented in the trading-desk skill: top-level
# scalars, one nested "params:" mapping, inline lists, and ">-" folded text.


def _parse_scalar(raw: str) -> Any:
    text = raw.strip()
    if " #" in text:
        text = text.split(" #", 1)[0].rstrip()
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        return [item.strip() for item in inner.split(",") if item.strip()] if inner else []
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text.strip("'\"")


def _load_strategy_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}

    result: Dict[str, Any] = {}
    current_map: Optional[str] = None
    folded_key: Optional[str] = None
    folded_lines: List[str] = []

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        indented = raw_line.startswith(" ") or raw_line.startswith("\t")

        if folded_key is not None:
            if indented and stripped:
                folded_lines.append(stripped)
                continue
            result[folded_key] = " ".join(folded_lines)
            folded_key = None
            folded_lines = []

        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            continue

        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()

        if indented and current_map is not None:
            mapping = result.setdefault(current_map, {})
            if isinstance(mapping, dict) and value:
                mapping[key] = _parse_scalar(value)
            continue

        current_map = None
        if not value:
            current_map = key
            result[key] = {}
        elif value in {">-", ">", "|", "|-"}:
            folded_key = key
            folded_lines = []
        else:
            result[key] = _parse_scalar(value)

    if folded_key is not None:
        result[folded_key] = " ".join(folded_lines)

    return result


def load_strategy() -> Tuple[Dict[str, Any], List[str]]:
    """Return (strategy with clamped params, warnings)."""
    path = _trading_dir() / "strategy.yaml"
    strategy = _load_strategy_yaml(path)
    warnings: List[str] = []
    if not strategy:
        warnings.append(f"strategy.yaml not found at {path}; using built-in defaults.")

    raw_params = strategy.get("params") if isinstance(strategy.get("params"), dict) else {}
    params: Dict[str, float] = dict(DEFAULT_PARAMS)
    for key, value in raw_params.items():
        try:
            params[key] = float(value)
        except (TypeError, ValueError):
            warnings.append(f"Ignoring non-numeric strategy param {key}={value!r}.")

    for key, (low, high) in HARD_BOUNDS.items():
        value = params.get(key, DEFAULT_PARAMS[key])
        if value < low or value > high:
            clamped = min(max(value, low), high)
            warnings.append(
                f"strategy param {key}={value} is outside HARD_BOUNDS "
                f"[{low}, {high}]; clamped to {clamped}."
            )
            params[key] = clamped

    strategy["params"] = params
    return strategy, warnings


# --- Alpaca snapshot (graceful when unconfigured) ---------------------------


def _alpaca_get(path: str, base: Optional[str] = None) -> Optional[Any]:
    key_id = _env_lookup("ALPACA_API_KEY_ID")
    secret = _env_lookup("ALPACA_API_SECRET_KEY")
    if not key_id or not secret:
        return None
    url = f"{base or (PAPER_BASE if _is_paper() else LIVE_BASE)}{path}"
    request = urllib.request.Request(
        url,
        headers={
            "APCA-API-KEY-ID": key_id,
            "APCA-API-SECRET-KEY": secret,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode())
    except (urllib.error.URLError, json.JSONDecodeError, OSError):
        return None


def _latest_price(symbol: str) -> Optional[float]:
    payload = _alpaca_get(
        f"/v2/stocks/{urllib.parse.quote(symbol)}/trades/latest", base=DATA_BASE
    )
    if not isinstance(payload, dict):
        return None
    try:
        price = float(payload.get("trade", {}).get("p"))
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


# --- Journal-derived state ---------------------------------------------------


def _today() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def journal_state() -> Dict[str, Any]:
    trades = _read_jsonl(_trading_dir() / "trades.jsonl")
    open_trades = [record for record in trades if record.get("status") == "open"]
    today = _today()
    opened_today = [record for record in trades if str(record.get("ts", "")).startswith(today)]
    realized_today = sum(
        float(record.get("pnl") or 0)
        for record in trades
        if record.get("status") == "closed"
        and str((record.get("exit") or {}).get("ts", "")).startswith(today)
    )
    return {
        "open_trades": open_trades,
        "opened_today": len(opened_today),
        "realized_pnl_today": round(realized_today, 4),
    }


def recent_lessons(limit: int = 3) -> List[Dict[str, Any]]:
    return _read_jsonl(_trading_dir() / "lessons.jsonl")[-limit:]


# --- Gate logic --------------------------------------------------------------


def _kill_switch_active() -> bool:
    return (_trading_dir() / "KILL").exists()


def evaluate_session_gate(
    params: Dict[str, float],
    state: Dict[str, Any],
    equity: Optional[float],
) -> Tuple[str, List[str]]:
    reasons: List[str] = []

    if _kill_switch_active():
        reasons.append(f"kill switch file exists ({_trading_dir() / 'KILL'})")

    if state["opened_today"] >= params["max_trades_per_day"]:
        reasons.append(
            f"max trades per day reached ({state['opened_today']}/"
            f"{int(params['max_trades_per_day'])})"
        )

    if equity is not None and equity > 0:
        loss_limit = -equity * params["max_daily_loss_pct"] / 100.0
        if state["realized_pnl_today"] <= loss_limit:
            reasons.append(
                f"daily loss limit breached (realized today "
                f"{state['realized_pnl_today']:.2f} <= {loss_limit:.2f})"
            )

    return ("FAIL" if reasons else "PASS"), reasons


def evaluate_order_gate(args: argparse.Namespace) -> Dict[str, Any]:
    strategy, warnings = load_strategy()
    params = strategy["params"]
    state = journal_state()

    account = _alpaca_get("/v2/account")
    equity = None
    cash = None
    if isinstance(account, dict):
        try:
            equity = float(account.get("equity"))
            cash = float(account.get("cash"))
        except (TypeError, ValueError):
            pass

    verdict, reasons = evaluate_session_gate(params, state, equity)
    reasons = list(reasons)

    symbol = args.symbol.upper()
    open_symbols = {str(record.get("symbol", "")).upper() for record in state["open_trades"]}

    if args.side == "buy":
        if args.notional > _max_order_notional():
            reasons.append(
                f"order notional {args.notional:.2f} exceeds per-order cap "
                f"ALPACA_MAX_ORDER_NOTIONAL={_max_order_notional():.2f}"
            )

        if len(state["open_trades"]) >= params["max_open_positions"]:
            reasons.append(
                f"max open positions reached ({len(state['open_trades'])}/"
                f"{int(params['max_open_positions'])})"
            )

        if equity is not None and equity > 0:
            if args.notional > equity * params["max_position_pct"] / 100.0:
                reasons.append(
                    f"order notional {args.notional:.2f} exceeds max_position_pct "
                    f"({params['max_position_pct']}% of equity {equity:.2f})"
                )
            if cash is not None:
                reserve = equity * params["min_cash_reserve_pct"] / 100.0
                if cash - args.notional < reserve:
                    reasons.append(
                        f"order would drop cash below the reserve "
                        f"({cash:.2f} - {args.notional:.2f} < {reserve:.2f})"
                    )

        if symbol in open_symbols:
            entry_prices = [
                float(record.get("entry_price") or 0)
                for record in state["open_trades"]
                if str(record.get("symbol", "")).upper() == symbol
            ]
            price = _latest_price(symbol)
            if price is None:
                reasons.append(
                    f"already holding {symbol} and no live price available to prove "
                    "this is not averaging down"
                )
            elif any(price < entry for entry in entry_prices if entry > 0):
                reasons.append(
                    f"averaging down refused: {symbol} trades at {price:.2f}, below an "
                    "open entry price"
                )

    verdict = "FAIL" if reasons else "PASS"
    return {
        "verdict": verdict,
        "symbol": symbol,
        "side": args.side,
        "notional": args.notional,
        "reasons": reasons,
        "warnings": warnings,
        "params": params,
        "mode": _mode(),
    }


# --- Session preamble report -------------------------------------------------


def session_report() -> Tuple[str, str]:
    strategy, warnings = load_strategy()
    params = strategy["params"]
    state = journal_state()

    lines: List[str] = []
    lines.append("=== TRADING RISK REPORT ===")
    lines.append(f"Mode: {_mode().upper()}")
    lines.append(f"Kill switch: {'ACTIVE' if _kill_switch_active() else 'clear'}")

    account = _alpaca_get("/v2/account")
    clock = _alpaca_get("/v2/clock")
    equity = None
    if isinstance(account, dict):
        try:
            equity = float(account.get("equity"))
        except (TypeError, ValueError):
            pass
        lines.append(
            f"Alpaca account: equity={account.get('equity')} cash={account.get('cash')} "
            f"status={account.get('status')}"
        )
    else:
        lines.append("Alpaca account: credentials not configured or API unreachable")

    if isinstance(clock, dict):
        lines.append(
            f"Market: {'OPEN' if clock.get('is_open') else 'CLOSED'} "
            f"(next open {clock.get('next_open')}, next close {clock.get('next_close')})"
        )

    lines.append(
        f"Open journal positions: {len(state['open_trades'])} "
        f"({', '.join(sorted({str(t.get('symbol')) for t in state['open_trades']})) or 'none'})"
    )
    lines.append(
        f"Today: {state['opened_today']} trade(s) opened "
        f"(limit {int(params['max_trades_per_day'])}), realized P&L "
        f"{state['realized_pnl_today']:.2f}"
    )

    lines.append("Strategy params (clamped to hard bounds):")
    for key in sorted(params):
        lines.append(f"  {key}: {params[key]}")
    if isinstance(strategy.get("watchlist"), list) and strategy["watchlist"]:
        lines.append(f"Watchlist: {', '.join(str(item) for item in strategy['watchlist'])}")
    if strategy.get("focus"):
        lines.append(f"Focus: {strategy['focus']}")

    for warning in warnings:
        lines.append(f"WARNING: {warning}")

    lessons = recent_lessons()
    if lessons:
        lines.append("Recent lessons:")
        for lesson in lessons:
            lines.append(f"  [{lesson.get('id')}] {lesson.get('text')}")

    verdict, reasons = evaluate_session_gate(params, state, equity)
    suffix = f" — {'; '.join(reasons)}" if reasons else ""
    lines.append(f"RISK GATE: {verdict}{suffix}")
    return "\n".join(lines), verdict


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Trading Risk Gate for Hermes Agent")
    parser.add_argument("--symbol", default="", help="Per-order mode: symbol to check")
    parser.add_argument("--side", choices=["buy", "sell"], default="buy")
    parser.add_argument("--notional", type=float, default=None)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.symbol or args.notional is not None:
        if not args.symbol or args.notional is None:
            parser.error("Per-order mode needs both --symbol and --notional.")
        result = evaluate_order_gate(args)
        print(json.dumps(result, indent=2))
        return 0 if result["verdict"] == "PASS" else 1

    report, verdict = session_report()
    print(report)
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
