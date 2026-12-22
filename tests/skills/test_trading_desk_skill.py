from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


SCRIPTS_DIR = (
    Path(__file__).resolve().parents[2]
    / "optional-skills"
    / "finance"
    / "trading-desk"
    / "scripts"
)


def load_module(name: str):
    spec = importlib.util.spec_from_file_location(f"trading_desk_{name}", SCRIPTS_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.delenv("ALPACA_PAPER", raising=False)
    monkeypatch.delenv("ALPACA_API_KEY_ID", raising=False)
    monkeypatch.delenv("ALPACA_API_SECRET_KEY", raising=False)
    monkeypatch.delenv("ALPACA_MAX_ORDER_NOTIONAL", raising=False)
    return tmp_path


def _today_id(prefix: str, sequence: int = 1) -> str:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    return f"{prefix}{stamp}-{sequence:03d}"


def _run(mod, argv, capsys):
    exit_code = mod.main(argv)
    output = json.loads(capsys.readouterr().out)
    return exit_code, output


# --- journal.py: trades -------------------------------------------------------


def test_journal_trade_roundtrip_and_performance(env, capsys):
    journal = load_module("journal")

    exit_code, logged = _run(
        journal,
        [
            "log-trade",
            "--symbol", "aapl",
            "--side", "buy",
            "--notional", "5",
            "--entry-price", "100",
            "--thesis", "test thesis",
            "--confidence", "0.7",
            "--signals", '{"trend_20_60": "up"}',
        ],
        capsys,
    )
    assert exit_code == 0
    trade = logged["logged"]
    assert trade["id"] == _today_id("T")
    assert trade["symbol"] == "AAPL"
    assert trade["mode"] == "paper"
    assert trade["qty"] == 0.05
    assert trade["signals"] == {"trend_20_60": "up"}
    assert trade["status"] == "open"

    exit_code, closed = _run(
        journal,
        ["close-trade", "--id", trade["id"], "--exit-price", "110", "--reason", "review"],
        capsys,
    )
    assert exit_code == 0
    assert closed["closed"]["status"] == "closed"
    assert closed["closed"]["pnl"] == 0.5
    assert closed["closed"]["pnl_pct"] == 10.0
    assert closed["closed"]["exit"]["reason"] == "review"

    exit_code, performance = _run(journal, ["performance", "--days", "1", "--json"], capsys)
    assert exit_code == 0
    assert performance["closed_trades"] == 1
    assert performance["realized_pnl"] == 0.5
    assert performance["win_rate_pct"] == 100.0
    assert performance["per_symbol_pnl"] == {"AAPL": 0.5}
    assert performance["realized_pnl_today"] == 0.5
    assert performance["trades_opened_today"] == 1


def test_journal_close_unknown_trade_errors(env, capsys):
    journal = load_module("journal")

    with pytest.raises(SystemExit) as exc:
        journal.main(["close-trade", "--id", "T00000000-001", "--exit-price", "1", "--reason", "review"])

    assert "No trade found" in str(exc.value)


def test_journal_ids_increment_within_a_day(env, capsys):
    journal = load_module("journal")

    for _ in range(2):
        journal.main(
            [
                "log-trade",
                "--symbol", "MSFT",
                "--notional", "5",
                "--entry-price", "100",
                "--thesis", "t",
                "--confidence", "0.6",
            ]
        )
    capsys.readouterr()

    exit_code, shown = _run(journal, ["show"], capsys)
    assert exit_code == 0
    ids = [record["id"] for record in shown["trades"]]
    assert ids == [_today_id("T", 1), _today_id("T", 2)]


# --- journal.py: bets + resolution --------------------------------------------


def _log_bet(journal, capsys, my_prob="0.72", side="Yes"):
    return _run(
        journal,
        [
            "log-bet",
            "--market-slug", "will-x-happen",
            "--condition-id", "0xabc",
            "--question", "Will X happen?",
            "--side", side,
            "--my-prob", my_prob,
            "--implied-prob", "0.61",
            "--stake", "10",
            "--thesis", "base rates",
            "--confidence", "0.7",
        ],
        capsys,
    )


def test_log_bet_records_edge(env, capsys):
    journal = load_module("journal")

    exit_code, logged = _log_bet(journal, capsys)
    bet = logged["logged"]

    assert exit_code == 0
    assert bet["id"] == _today_id("B")
    assert bet["edge"] == 0.11
    assert bet["status"] == "open"
    assert bet["brier"] is None


def test_resolve_bets_scores_win_loss_and_leaves_unresolved(env, capsys):
    journal = load_module("journal")

    _log_bet(journal, capsys, side="Yes")   # will win
    _log_bet(journal, capsys, side="No")    # will lose
    _log_bet(journal, capsys, side="Yes")   # stays unresolved

    responses = {
        _today_id("B", 1): {"outcome": "Yes", "final_price": 1.0},
        _today_id("B", 2): {"outcome": "Yes", "final_price": 1.0},
        _today_id("B", 3): None,
    }
    calls = iter([responses[_today_id("B", 1)], responses[_today_id("B", 2)], None])

    with patch.object(journal, "_fetch_market_resolution", side_effect=lambda _cid: next(calls)):
        exit_code, resolved = _run(journal, ["resolve-bets"], capsys)

    assert exit_code == 0
    assert resolved["resolved_count"] == 2
    assert resolved["still_open"] == 1

    won, lost = resolved["resolved"]
    # Won: stake 10 at implied 0.61 -> payout 10/0.61, pnl = 6.3934
    assert won["pnl_hypothetical"] == pytest.approx(10 / 0.61 - 10, abs=1e-3)
    assert won["brier"] == pytest.approx((0.72 - 1.0) ** 2, abs=1e-3)
    # Lost: side No but Yes resolved -> -stake
    assert lost["pnl_hypothetical"] == -10
    assert lost["brier"] == pytest.approx((0.72 - 0.0) ** 2, abs=1e-3)

    exit_code, calibration = _run(journal, ["calibration"], capsys)
    assert exit_code == 0
    assert calibration["resolved_bets"] == 2
    assert calibration["open_bets"] == 1
    assert calibration["mean_brier"] == pytest.approx((0.0784 + 0.5184) / 2, abs=1e-3)
    assert calibration["total_staked"] == 20
    bucket = calibration["buckets"]["70-80%"]
    assert bucket["count"] == 2
    assert bucket["hit_rate_pct"] == 50.0


def test_fetch_market_resolution_parses_double_encoded_fields(env):
    journal = load_module("journal")
    gamma_market = [
        {
            "closed": True,
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["1", "0"]',
        }
    ]

    with patch.object(journal, "_get", return_value=gamma_market):
        resolution = journal._fetch_market_resolution("0xabc")

    assert resolution == {"outcome": "Yes", "final_price": 1.0}


def test_fetch_market_resolution_returns_none_for_open_market(env):
    journal = load_module("journal")

    with patch.object(journal, "_get", return_value=[{"closed": False}]):
        assert journal._fetch_market_resolution("0xabc") is None


# --- journal.py: lessons -------------------------------------------------------


def test_lesson_add_and_list(env, capsys):
    journal = load_module("journal")

    exit_code, logged = _run(
        journal,
        ["lesson", "add", "--text", "avoid earnings days", "--ref", "T20260101-001",
         "--source", "nightly-review"],
        capsys,
    )
    assert exit_code == 0
    assert logged["logged"]["id"] == _today_id("L")
    assert logged["logged"]["refs"] == ["T20260101-001"]

    exit_code, lessons = _run(journal, ["lessons"], capsys)
    assert exit_code == 0
    assert lessons["count"] == 1


# --- risk_check.py -------------------------------------------------------------


def _write_strategy(env: Path, params: str) -> None:
    trading = Path(env) / ".hermes" / "trading"
    trading.mkdir(parents=True, exist_ok=True)
    (trading / "strategy.yaml").write_text(
        "version: 1\nparams:\n" + params + "watchlist: [AAPL, MSFT]\nfocus: >-\n  test focus\n",
        encoding="utf-8",
    )


def test_risk_check_session_pass_by_default(env, capsys):
    risk = load_module("risk_check")

    with patch.object(risk, "_alpaca_get", return_value=None):
        exit_code = risk.main([])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "RISK GATE: PASS" in output
    assert "Mode: PAPER" in output


def test_risk_check_fails_when_kill_switch_present(env, capsys):
    risk = load_module("risk_check")
    kill = Path(env) / ".hermes" / "trading" / "KILL"
    kill.parent.mkdir(parents=True, exist_ok=True)
    kill.write_text("frozen", encoding="utf-8")

    with patch.object(risk, "_alpaca_get", return_value=None):
        exit_code = risk.main([])

    output = capsys.readouterr().out
    assert exit_code == 1
    assert "RISK GATE: FAIL" in output
    assert "kill switch" in output


def test_risk_check_clamps_out_of_bounds_params(env, capsys):
    risk = load_module("risk_check")
    _write_strategy(env, "  max_position_pct: 40\n  max_trades_per_day: 3\n")

    with patch.object(risk, "_alpaca_get", return_value=None):
        exit_code = risk.main([])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "max_position_pct: 15" in output  # clamped to the hard bound
    assert "WARNING" in output and "HARD_BOUNDS" in output
    assert "Watchlist: AAPL, MSFT" in output
    assert "Focus: test focus" in output


def test_risk_check_order_gate_passes_clean_order(env, capsys):
    risk = load_module("risk_check")

    with patch.object(risk, "_alpaca_get", return_value=None):
        exit_code, verdict = _run(risk, ["--symbol", "AAPL", "--side", "buy", "--notional", "5"], capsys)

    assert exit_code == 0
    assert verdict["verdict"] == "PASS"
    assert verdict["reasons"] == []


def test_risk_check_order_gate_enforces_notional_cap(env, capsys):
    risk = load_module("risk_check")

    with patch.object(risk, "_alpaca_get", return_value=None):
        exit_code, verdict = _run(risk, ["--symbol", "AAPL", "--notional", "30"], capsys)

    assert exit_code == 1
    assert verdict["verdict"] == "FAIL"
    assert any("per-order cap" in reason for reason in verdict["reasons"])


def _seed_open_trades(env: Path, count: int, symbol_prefix: str = "SYM") -> None:
    journal = load_module("journal")
    for index in range(count):
        journal.main(
            [
                "log-trade",
                "--symbol", f"{symbol_prefix}{index}",
                "--notional", "5",
                "--entry-price", "100",
                "--thesis", "t",
                "--confidence", "0.6",
            ]
        )


def test_risk_check_order_gate_enforces_max_open_positions(env, capsys):
    _write_strategy(env, "  max_open_positions: 2\n  max_trades_per_day: 5\n")
    _seed_open_trades(env, 2)
    capsys.readouterr()
    risk = load_module("risk_check")

    with patch.object(risk, "_alpaca_get", return_value=None):
        exit_code, verdict = _run(risk, ["--symbol", "NEW", "--notional", "5"], capsys)

    assert exit_code == 1
    assert any("max open positions" in reason for reason in verdict["reasons"])


def test_risk_check_order_gate_refuses_averaging_down(env, capsys):
    _write_strategy(env, "  max_trades_per_day: 5\n")
    _seed_open_trades(env, 1, symbol_prefix="AAPL")  # entry at 100 as AAPL0
    journal = load_module("journal")
    journal.main(
        ["log-trade", "--symbol", "AAPL", "--notional", "5", "--entry-price", "100",
         "--thesis", "t", "--confidence", "0.6"]
    )
    capsys.readouterr()
    risk = load_module("risk_check")

    with patch.object(risk, "_alpaca_get", return_value=None), patch.object(
        risk, "_latest_price", return_value=90.0
    ):
        exit_code, verdict = _run(risk, ["--symbol", "AAPL", "--notional", "5"], capsys)

    assert exit_code == 1
    assert any("averaging down" in reason.lower() for reason in verdict["reasons"])


def test_risk_check_order_gate_enforces_daily_loss_limit(env, capsys):
    _write_strategy(env, "  max_daily_loss_pct: 3\n  max_trades_per_day: 5\n")
    journal = load_module("journal")
    journal.main(
        ["log-trade", "--symbol", "AAPL", "--notional", "10", "--entry-price", "100",
         "--thesis", "t", "--confidence", "0.6"]
    )
    journal.main(
        ["close-trade", "--id", _today_id("T"), "--exit-price", "50", "--reason", "stop"]
    )
    capsys.readouterr()
    risk = load_module("risk_check")

    # Equity 50 -> loss limit -1.5; realized today is -5.
    account = {"equity": "50", "cash": "45", "status": "ACTIVE"}

    with patch.object(risk, "_alpaca_get", side_effect=lambda path, base=None: account if path == "/v2/account" else None):
        exit_code, verdict = _run(risk, ["--symbol", "MSFT", "--notional", "5"], capsys)

    assert exit_code == 1
    assert any("daily loss limit" in reason for reason in verdict["reasons"])


def test_risk_check_order_gate_enforces_cash_reserve(env, capsys):
    risk = load_module("risk_check")
    # Equity 50, reserve 20% -> 10; cash 12, order 5 -> 7 < 10 -> FAIL.
    account = {"equity": "50", "cash": "12", "status": "ACTIVE"}

    with patch.object(risk, "_alpaca_get", side_effect=lambda path, base=None: account if path == "/v2/account" else None):
        exit_code, verdict = _run(risk, ["--symbol", "AAPL", "--notional", "5"], capsys)

    assert exit_code == 1
    assert any("reserve" in reason for reason in verdict["reasons"])


def test_strategy_yaml_parser_handles_expected_subset(env):
    risk = load_module("risk_check")
    path = Path(env) / "strategy.yaml"
    path.write_text(
        "# comment\n"
        "version: 1\n"
        "updated: 2026-07-06\n"
        "params:\n"
        "  max_position_pct: 10  # inline comment\n"
        "  min_confidence: 0.6\n"
        "watchlist: [AAPL, MSFT, NVDA]\n"
        "focus: >-\n"
        "  line one\n"
        "  line two\n",
        encoding="utf-8",
    )

    parsed = risk._load_strategy_yaml(path)

    assert parsed["version"] == 1
    assert parsed["params"]["max_position_pct"] == 10
    assert parsed["params"]["min_confidence"] == 0.6
    assert parsed["watchlist"] == ["AAPL", "MSFT", "NVDA"]
    assert parsed["focus"] == "line one line two"
