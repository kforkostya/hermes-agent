#!/usr/bin/env python3
"""
Nightly Review Preamble for Hermes Agent
----------------------------------------
Cron `--script` preamble for the nightly/weekly trading review jobs. It
resolves open hypothetical bets against real Polymarket outcomes, then
prints performance, calibration, open positions/bets, the current
strategy file, and recent notes — everything the review session needs as
context. Designed to be copied to ~/.hermes/scripts/ (cron requirement).

Usage:
  python3 trading_review_preamble.py [--days 1]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


def _journal_script() -> Optional[Path]:
    candidates = [
        _hermes_home() / "skills" / "finance" / "trading-desk" / "scripts" / "journal.py",
        Path(__file__).resolve().parent / "journal.py",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _run_journal(journal: Path, args: List[str]) -> str:
    try:
        completed = subprocess.run(
            [sys.executable, str(journal), *args],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"(journal {' '.join(args)} failed: {exc})"
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        return f"(journal {' '.join(args)} exited {completed.returncode}: {detail})"
    return completed.stdout.strip()


def _tail_file(path: Path, max_chars: int = 2000) -> str:
    if not path.exists():
        return f"(no file at {path})"
    text = path.read_text(encoding="utf-8").strip()
    if len(text) > max_chars:
        return "...\n" + text[-max_chars:]
    return text or "(empty)"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Nightly Review Preamble for Hermes Agent")
    parser.add_argument("--days", type=int, default=1, help="Performance lookback window")
    args = parser.parse_args(argv)

    journal = _journal_script()
    print("=== TRADING REVIEW PREAMBLE ===")
    if journal is None:
        print(
            "ERROR: journal.py not found. Install the trading-desk skill "
            "(hermes skills install official/finance/trading-desk) first."
        )
        return 0

    sections = [
        ("Resolved bets (fresh Polymarket resolutions)", ["resolve-bets"]),
        (f"Performance (last {args.days} day(s))", ["performance", "--days", str(args.days)]),
        ("Bet calibration", ["calibration"]),
        ("Open positions", ["open-positions"]),
        ("Open bets", ["open-bets"]),
        ("Recent lessons", ["lessons", "--limit", "5"]),
    ]
    for title, journal_args in sections:
        print(f"\n--- {title} ---")
        print(_run_journal(journal, journal_args))

    trading_dir = _hermes_home() / "trading"
    print("\n--- strategy.yaml ---")
    print(_tail_file(trading_dir / "strategy.yaml"))
    print("\n--- strategy-notes.md (tail) ---")
    print(_tail_file(trading_dir / "strategy-notes.md"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
