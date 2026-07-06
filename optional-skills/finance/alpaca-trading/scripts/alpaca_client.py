#!/usr/bin/env python3
"""
Alpaca Trading CLI Tool for Hermes Agent
----------------------------------------
Places and manages orders on an Alpaca brokerage account (paper by default).
Uses only Python standard library - no external packages required.

Usage:
  python3 alpaca_client.py account
  python3 alpaca_client.py clock
  python3 alpaca_client.py positions [SYMBOL]
  python3 alpaca_client.py orders [--status open|closed|all] [--limit N]
  python3 alpaca_client.py buy SYMBOL (--notional USD | --qty N) [--limit-price P] [--live-ack]
  python3 alpaca_client.py sell SYMBOL (--notional USD | --qty N | --all) [--limit-price P] [--live-ack]
  python3 alpaca_client.py close SYMBOL [--live-ack]
  python3 alpaca_client.py cancel (ORDER_ID | --all)
  python3 alpaca_client.py portfolio-history [--period 1M] [--timeframe 1D]

Environment:
  ALPACA_API_KEY_ID          Alpaca API key id (required)
  ALPACA_API_SECRET_KEY      Alpaca API secret key (required)
  ALPACA_PAPER               "true" (default) targets paper-api.alpaca.markets,
                             "false" targets the live api.alpaca.markets
  ALPACA_LIVE_TRADING        Must equal I_UNDERSTAND_THE_RISKS before any
                             command runs against the live API
  ALPACA_MAX_ORDER_NOTIONAL  Per-order USD cap for buys (default: 25)

Safety:
  - Live mode requires both the ALPACA_LIVE_TRADING sentinel and, for
    mutating commands (buy/sell/close/cancel), an explicit --live-ack flag.
  - Mutating commands refuse to run while ${HERMES_HOME}/trading/KILL exists.
  - Short selling is refused: sells are capped at the currently held quantity.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


USER_AGENT = "HermesAgent/1.0"
PAPER_BASE = "https://paper-api.alpaca.markets"
LIVE_BASE = "https://api.alpaca.markets"
DATA_BASE = "https://data.alpaca.markets"
LIVE_SENTINEL = "I_UNDERSTAND_THE_RISKS"
DEFAULT_MAX_ORDER_NOTIONAL = 25.0
JOURNAL_HINT = (
    "Log this order with: python3 ~/.hermes/skills/finance/trading-desk/"
    "scripts/journal.py log-trade ... (see the trading-desk skill)"
)


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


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


def _api_base() -> str:
    return PAPER_BASE if _is_paper() else LIVE_BASE


def _credentials() -> Dict[str, str]:
    key_id = _env_lookup("ALPACA_API_KEY_ID")
    secret = _env_lookup("ALPACA_API_SECRET_KEY")
    if not key_id or not secret:
        sys.exit(
            "Missing Alpaca credentials. Set ALPACA_API_KEY_ID and "
            f"ALPACA_API_SECRET_KEY in your environment or {_hermes_home() / '.env'}."
        )
    return {
        "APCA-API-KEY-ID": key_id,
        "APCA-API-SECRET-KEY": secret,
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }


def _max_order_notional() -> float:
    raw = _env_lookup("ALPACA_MAX_ORDER_NOTIONAL", str(DEFAULT_MAX_ORDER_NOTIONAL))
    try:
        value = float(raw)
    except ValueError:
        sys.exit(f"ALPACA_MAX_ORDER_NOTIONAL is not a number: {raw!r}")
    if value <= 0:
        sys.exit(f"ALPACA_MAX_ORDER_NOTIONAL must be positive, got {value}")
    return value


def _kill_switch_path() -> Path:
    return _hermes_home() / "trading" / "KILL"


def _check_live_gate(mutating: bool, live_ack: bool) -> None:
    if _is_paper():
        return
    if _env_lookup("ALPACA_LIVE_TRADING") != LIVE_SENTINEL:
        sys.exit(
            "Refusing to touch the LIVE Alpaca API: ALPACA_PAPER is false but "
            f"ALPACA_LIVE_TRADING is not set to {LIVE_SENTINEL}. "
            "Set ALPACA_PAPER=true to use the paper account instead."
        )
    if mutating and not live_ack:
        sys.exit(
            "Refusing LIVE order without explicit acknowledgement. "
            "Re-run with --live-ack to place real-money orders."
        )


def _check_kill_switch() -> None:
    kill = _kill_switch_path()
    if kill.exists():
        sys.exit(
            f"Kill switch active: {kill} exists. All order placement is disabled. "
            "Remove the file to re-enable trading."
        )


def _request(method: str, url: str, body: Optional[Dict[str, Any]] = None,
             timeout: int = 20, retries: int = 2) -> Any:
    headers = dict(_credentials())
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    for attempt in range(retries + 1):
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:  # noqa: BLE001 - best-effort error body
                pass
            sys.exit(f"Alpaca HTTP error: {exc}{' - ' + detail if detail else ''}")
        except urllib.error.URLError as exc:
            sys.exit(f"Alpaca connection error: {exc}")
        except json.JSONDecodeError as exc:
            sys.exit(f"Alpaca response was not valid JSON: {exc}")

    return None


def _api(method: str, path: str, body: Optional[Dict[str, Any]] = None,
         params: Optional[Dict[str, Any]] = None) -> Any:
    url = f"{_api_base()}{path}"
    if params:
        clean = {key: value for key, value in params.items() if value not in (None, "")}
        if clean:
            url = f"{url}?{urllib.parse.urlencode(clean)}"
    return _request(method, url, body=body)


def _safe_float(value: Any) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _latest_price(symbol: str) -> float:
    url = f"{DATA_BASE}/v2/stocks/{urllib.parse.quote(symbol)}/trades/latest"
    payload = _request("GET", url)
    price = _safe_float((payload or {}).get("trade", {}).get("p"))
    if price is None or price <= 0:
        sys.exit(
            f"Could not fetch a latest price for {symbol} to validate the order "
            "size. Use --notional instead of --qty."
        )
    return price


def _held_position(symbol: str) -> Optional[Dict[str, Any]]:
    positions = _api("GET", "/v2/positions")
    if not isinstance(positions, list):
        return None
    for position in positions:
        if isinstance(position, dict) and position.get("symbol", "").upper() == symbol.upper():
            return position
    return None


def _validate_order_flags(args: argparse.Namespace, allow_all: bool = False) -> None:
    selectors = [args.notional is not None, args.qty is not None]
    if allow_all:
        selectors.append(bool(args.all))
    if sum(1 for chosen in selectors if chosen) != 1:
        choices = "--notional or --qty" + (" or --all" if allow_all else "")
        sys.exit(f"Pick exactly one of {choices}.")
    if args.limit_price is not None and args.notional is not None:
        sys.exit(
            "Alpaca does not support limit orders with --notional. "
            "Fractional/notional orders must be market orders; use --qty with --limit-price."
        )
    if args.notional is not None and args.notional < 1:
        sys.exit("Alpaca requires notional orders of at least $1.")
    if args.qty is not None and args.qty <= 0:
        sys.exit("--qty must be positive.")


def _order_body(symbol: str, side: str, args: argparse.Namespace) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "symbol": symbol.upper(),
        "side": side,
        "time_in_force": "day",
    }
    if args.limit_price is not None:
        body["type"] = "limit"
        body["limit_price"] = str(args.limit_price)
    else:
        body["type"] = "market"
    if args.notional is not None:
        body["notional"] = str(round(args.notional, 2))
    else:
        body["qty"] = str(args.qty)
    return body


def _order_result(order: Any) -> Dict[str, Any]:
    return {
        "mode": _mode(),
        "order": order,
        "journal_hint": JOURNAL_HINT,
    }


def run_account(_args: argparse.Namespace) -> Dict[str, Any]:
    account = _api("GET", "/v2/account")
    return {"mode": _mode(), "api_base": _api_base(), "account": account}


def run_clock(_args: argparse.Namespace) -> Dict[str, Any]:
    clock = _api("GET", "/v2/clock")
    return {"mode": _mode(), "clock": clock}


def run_positions(args: argparse.Namespace) -> Dict[str, Any]:
    if args.symbol:
        position = _held_position(args.symbol)
        return {
            "mode": _mode(),
            "symbol": args.symbol.upper(),
            "position": position,
        }
    positions = _api("GET", "/v2/positions")
    return {
        "mode": _mode(),
        "count": len(positions) if isinstance(positions, list) else 0,
        "positions": positions,
    }


def run_orders(args: argparse.Namespace) -> Dict[str, Any]:
    orders = _api(
        "GET",
        "/v2/orders",
        params={"status": args.status, "limit": args.limit, "direction": "desc"},
    )
    return {
        "mode": _mode(),
        "status_filter": args.status,
        "count": len(orders) if isinstance(orders, list) else 0,
        "orders": orders,
    }


def run_buy(args: argparse.Namespace) -> Dict[str, Any]:
    _check_kill_switch()
    _check_live_gate(mutating=True, live_ack=args.live_ack)
    _validate_order_flags(args)

    cap = _max_order_notional()
    if args.notional is not None:
        estimated_notional = args.notional
    else:
        estimated_notional = args.qty * _latest_price(args.symbol)
    if estimated_notional > cap:
        sys.exit(
            f"Order notional ~${estimated_notional:.2f} exceeds the per-order cap "
            f"ALPACA_MAX_ORDER_NOTIONAL=${cap:.2f}. Reduce the size."
        )

    order = _api("POST", "/v2/orders", body=_order_body(args.symbol, "buy", args))
    return _order_result(order)


def run_sell(args: argparse.Namespace) -> Dict[str, Any]:
    _check_kill_switch()
    _check_live_gate(mutating=True, live_ack=args.live_ack)
    _validate_order_flags(args, allow_all=True)

    position = _held_position(args.symbol)
    if position is None:
        sys.exit(
            f"No open position in {args.symbol.upper()}: short selling is disabled."
        )

    if args.all:
        closed = _api("DELETE", f"/v2/positions/{urllib.parse.quote(args.symbol.upper())}")
        return _order_result(closed)

    held_qty = _safe_float(position.get("qty_available") or position.get("qty")) or 0.0
    market_value = abs(_safe_float(position.get("market_value")) or 0.0)
    if args.qty is not None and args.qty > held_qty + 1e-9:
        sys.exit(
            f"Sell qty {args.qty} exceeds held qty {held_qty} for {args.symbol.upper()}: "
            "short selling is disabled."
        )
    if args.notional is not None and market_value and args.notional > market_value * 1.02:
        sys.exit(
            f"Sell notional ${args.notional:.2f} exceeds the position's market value "
            f"~${market_value:.2f} for {args.symbol.upper()}: short selling is disabled. "
            "Use --all to close the whole position."
        )

    order = _api("POST", "/v2/orders", body=_order_body(args.symbol, "sell", args))
    return _order_result(order)


def run_close(args: argparse.Namespace) -> Dict[str, Any]:
    _check_kill_switch()
    _check_live_gate(mutating=True, live_ack=args.live_ack)
    if _held_position(args.symbol) is None:
        sys.exit(f"No open position in {args.symbol.upper()} to close.")
    closed = _api("DELETE", f"/v2/positions/{urllib.parse.quote(args.symbol.upper())}")
    return _order_result(closed)


def run_cancel(args: argparse.Namespace) -> Dict[str, Any]:
    _check_kill_switch()
    _check_live_gate(mutating=True, live_ack=args.live_ack)
    if bool(args.all) == bool(args.order_id):
        sys.exit("Pass exactly one of ORDER_ID or --all.")
    if args.all:
        cancelled = _api("DELETE", "/v2/orders")
        return {"mode": _mode(), "cancelled": cancelled}
    cancelled = _api("DELETE", f"/v2/orders/{urllib.parse.quote(args.order_id)}")
    return {"mode": _mode(), "cancelled_order_id": args.order_id, "response": cancelled}


def run_portfolio_history(args: argparse.Namespace) -> Dict[str, Any]:
    history = _api(
        "GET",
        "/v2/account/portfolio/history",
        params={"period": args.period, "timeframe": args.timeframe},
    )
    return {"mode": _mode(), "period": args.period, "timeframe": args.timeframe, "history": history}


def _add_live_ack(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--live-ack",
        action="store_true",
        help="Required acknowledgement for mutating commands in live mode",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Alpaca Trading CLI Tool for Hermes Agent")
    subparsers = parser.add_subparsers(dest="command", required=True)

    account = subparsers.add_parser("account", help="Show account equity, cash, and status")
    account.set_defaults(func=run_account)

    clock = subparsers.add_parser("clock", help="Show market open/close state")
    clock.set_defaults(func=run_clock)

    positions = subparsers.add_parser("positions", help="List open positions")
    positions.add_argument("symbol", nargs="?", default="", help="Optional single symbol")
    positions.set_defaults(func=run_positions)

    orders = subparsers.add_parser("orders", help="List orders")
    orders.add_argument("--status", choices=["open", "closed", "all"], default="open")
    orders.add_argument("--limit", type=int, default=20)
    orders.set_defaults(func=run_orders)

    buy = subparsers.add_parser("buy", help="Place a buy order (market unless --limit-price)")
    buy.add_argument("symbol")
    buy.add_argument("--notional", type=float, default=None, help="USD amount (fractional shares)")
    buy.add_argument("--qty", type=float, default=None, help="Share quantity")
    buy.add_argument("--limit-price", type=float, default=None, help="Limit price (requires --qty)")
    _add_live_ack(buy)
    buy.set_defaults(func=run_buy)

    sell = subparsers.add_parser("sell", help="Place a sell order against an existing position")
    sell.add_argument("symbol")
    sell.add_argument("--notional", type=float, default=None, help="USD amount to sell")
    sell.add_argument("--qty", type=float, default=None, help="Share quantity to sell")
    sell.add_argument("--all", action="store_true", help="Close the whole position")
    sell.add_argument("--limit-price", type=float, default=None, help="Limit price (requires --qty)")
    _add_live_ack(sell)
    sell.set_defaults(func=run_sell)

    close = subparsers.add_parser("close", help="Close an entire position at market")
    close.add_argument("symbol")
    _add_live_ack(close)
    close.set_defaults(func=run_close)

    cancel = subparsers.add_parser("cancel", help="Cancel an open order (or all)")
    cancel.add_argument("order_id", nargs="?", default="", help="Order id to cancel")
    cancel.add_argument("--all", action="store_true", help="Cancel all open orders")
    _add_live_ack(cancel)
    cancel.set_defaults(func=run_cancel)

    history = subparsers.add_parser("portfolio-history", help="Equity curve for the account")
    history.add_argument("--period", default="1M", help="e.g. 1D, 1W, 1M, 3M, 1A")
    history.add_argument("--timeframe", default="1D", help="e.g. 1Min, 15Min, 1H, 1D")
    history.set_defaults(func=run_portfolio_history)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _check_live_gate(mutating=False, live_ack=False)
    payload = args.func(args)
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
