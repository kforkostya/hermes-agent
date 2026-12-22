from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


SCRIPT_PATH = (
    Path(__file__).resolve().parents[2]
    / "optional-skills"
    / "finance"
    / "alpaca-trading"
    / "scripts"
    / "alpaca_client.py"
)


def load_module():
    spec = importlib.util.spec_from_file_location("alpaca_trading_skill", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("ALPACA_API_KEY_ID", "test-key")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "test-secret")
    monkeypatch.delenv("ALPACA_PAPER", raising=False)
    monkeypatch.delenv("ALPACA_LIVE_TRADING", raising=False)
    monkeypatch.delenv("ALPACA_MAX_ORDER_NOTIONAL", raising=False)
    return tmp_path


def test_paper_is_default_base_url(env):
    mod = load_module()
    assert mod._is_paper() is True
    assert mod._api_base() == "https://paper-api.alpaca.markets"
    assert mod._mode() == "paper"


def test_live_base_url_when_paper_false(env, monkeypatch):
    mod = load_module()
    monkeypatch.setenv("ALPACA_PAPER", "false")
    assert mod._is_paper() is False
    assert mod._api_base() == "https://api.alpaca.markets"
    assert mod._mode() == "live"


def test_live_mode_refused_without_sentinel_even_for_reads(env, monkeypatch):
    mod = load_module()
    monkeypatch.setenv("ALPACA_PAPER", "false")

    with pytest.raises(SystemExit) as exc:
        mod.main(["account"])

    assert "ALPACA_LIVE_TRADING" in str(exc.value)


def test_live_mutation_refused_without_live_ack(env, monkeypatch):
    mod = load_module()
    monkeypatch.setenv("ALPACA_PAPER", "false")
    monkeypatch.setenv("ALPACA_LIVE_TRADING", "I_UNDERSTAND_THE_RISKS")

    with pytest.raises(SystemExit) as exc:
        mod.run_buy(mod.build_parser().parse_args(["buy", "AAPL", "--notional", "5"]))

    assert "--live-ack" in str(exc.value)


def test_missing_credentials_error(env, monkeypatch):
    mod = load_module()
    monkeypatch.delenv("ALPACA_API_KEY_ID", raising=False)

    with pytest.raises(SystemExit) as exc:
        mod._credentials()

    assert "ALPACA_API_KEY_ID" in str(exc.value)


def test_buy_notional_over_cap_is_refused(env):
    mod = load_module()

    with pytest.raises(SystemExit) as exc:
        mod.main(["buy", "AAPL", "--notional", "30"])

    assert "ALPACA_MAX_ORDER_NOTIONAL" in str(exc.value)


def test_buy_qty_cap_uses_latest_price(env):
    mod = load_module()

    with patch.object(mod, "_latest_price", return_value=200.0):
        with pytest.raises(SystemExit) as exc:
            mod.main(["buy", "AAPL", "--qty", "1"])

    assert "exceeds the per-order cap" in str(exc.value)


def test_buy_refused_when_kill_switch_present(env):
    mod = load_module()
    kill = mod._kill_switch_path()
    kill.parent.mkdir(parents=True, exist_ok=True)
    kill.write_text("frozen", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        mod.main(["buy", "AAPL", "--notional", "5"])

    assert "Kill switch" in str(exc.value)


def test_buy_builds_notional_market_day_order(env, capsys):
    mod = load_module()

    with patch.object(mod, "_api", return_value={"id": "order-1"}) as mock_api:
        exit_code = mod.main(["buy", "AAPL", "--notional", "5"])

    method, path = mock_api.call_args[0]
    body = mock_api.call_args[1]["body"]
    rendered = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert (method, path) == ("POST", "/v2/orders")
    assert body["symbol"] == "AAPL"
    assert body["side"] == "buy"
    assert body["type"] == "market"
    assert body["time_in_force"] == "day"
    assert float(body["notional"]) == 5.0
    assert "qty" not in body
    assert rendered["mode"] == "paper"
    assert rendered["order"]["id"] == "order-1"
    assert "journal" in rendered["journal_hint"]


def test_buy_limit_price_requires_qty_not_notional(env):
    mod = load_module()

    with pytest.raises(SystemExit) as exc:
        mod.main(["buy", "AAPL", "--notional", "5", "--limit-price", "210"])

    assert "limit" in str(exc.value).lower()


def test_buy_notional_below_one_dollar_is_refused(env):
    mod = load_module()

    with pytest.raises(SystemExit) as exc:
        mod.main(["buy", "AAPL", "--notional", "0.5"])

    assert "$1" in str(exc.value)


def test_buy_limit_order_with_qty(env, capsys):
    mod = load_module()

    with patch.object(mod, "_latest_price", return_value=10.0), patch.object(
        mod, "_api", return_value={"id": "order-2"}
    ) as mock_api:
        exit_code = mod.main(["buy", "AAPL", "--qty", "2", "--limit-price", "9.5"])

    body = mock_api.call_args[1]["body"]

    assert exit_code == 0
    assert body["type"] == "limit"
    assert body["limit_price"] == "9.5"
    assert body["qty"] == "2.0"


def test_sell_without_position_refuses_short(env):
    mod = load_module()

    with patch.object(mod, "_held_position", return_value=None):
        with pytest.raises(SystemExit) as exc:
            mod.main(["sell", "AAPL", "--qty", "1"])

    assert "short selling is disabled" in str(exc.value)


def test_sell_qty_above_held_refuses_short(env):
    mod = load_module()
    position = {"symbol": "AAPL", "qty": "1", "qty_available": "1", "market_value": "200"}

    with patch.object(mod, "_held_position", return_value=position):
        with pytest.raises(SystemExit) as exc:
            mod.main(["sell", "AAPL", "--qty", "2"])

    assert "short selling is disabled" in str(exc.value)


def test_sell_all_closes_position(env, capsys):
    mod = load_module()
    position = {"symbol": "AAPL", "qty": "1", "qty_available": "1", "market_value": "200"}

    with patch.object(mod, "_held_position", return_value=position), patch.object(
        mod, "_api", return_value={"id": "close-1"}
    ) as mock_api:
        exit_code = mod.main(["sell", "AAPL", "--all"])

    method, path = mock_api.call_args[0]

    assert exit_code == 0
    assert (method, path) == ("DELETE", "/v2/positions/AAPL")


def test_cancel_requires_exactly_one_selector(env):
    mod = load_module()

    with pytest.raises(SystemExit):
        mod.main(["cancel"])


def test_account_reads_hermes_dotenv(env, monkeypatch, capsys):
    mod = load_module()
    hermes_home = Path(env) / ".hermes"
    hermes_home.mkdir(parents=True, exist_ok=True)
    (hermes_home / ".env").write_text("ALPACA_PAPER=false\n", encoding="utf-8")
    monkeypatch.setenv("ALPACA_LIVE_TRADING", "I_UNDERSTAND_THE_RISKS")

    with patch.object(mod, "_api", return_value={"equity": "50"}):
        exit_code = mod.main(["account"])

    rendered = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert rendered["mode"] == "live"
    assert rendered["api_base"] == "https://api.alpaca.markets"
