import json

import pandas as pd
import pytest

from historical_constraints import compare


def inputs():
    bars = pd.DataFrame([
        ("X01", "20231229", 100, 100, 90, 110),
        ("X01", "20240102", 150, 100, 90, 150),
        ("X01", "20240103", 120, 120, 90, 140),
        ("X01", "20240104", 110, 110, 90, 140),
    ], columns=["symbol", "date", "day_session_open", "close", "limit_down", "limit_up"])
    ledger = pd.DataFrame([
        ("2024-01-02", "2024-01-03", "X01", .9),
        ("2024-01-03", "2024-01-04", "X01", .9),
    ], columns=["entry_date", "date", "held_contract", "weight"])
    scenario = dict(initial_capital=2500, multiplier=10, margin_rate_assumed=1,
                    fee_bps_one_way=0, slippage_bps_one_way=0)
    return ledger, bars, scenario


def test_same_history_isolates_rounding_margin_and_limits():
    ledger, bars, scenario = inputs()
    report, rows = compare(ledger, bars, scenario)
    first = rows[rows.session == "2024-01-02"].set_index("mode")
    assert first.loc["fractional", "position"] == pytest.approx(2.25)
    assert first.loc["integer", "position"] == 2
    assert first.loc["integer_margin", "position"] == 1
    assert first.loc["all_constraints", "position"] == 0
    assert "margin_limited" in first.loc["integer_margin", "events"]
    assert "limit_blocked" in first.loc["all_constraints", "events"]
    assert json.loads(first.loc["all_constraints", "simulated_orders"])[0]["blocked"] == "price_limit"
    assert report["executable"] is False
    assert report["margin_basis"] == "assumed_constant"
    assert report["intervals"] == 2
    assert {item["mode"] for item in report["scenarios"]} == set(rows["mode"])


def test_limit_blocked_roll_keeps_old_contract_and_marks_its_prices():
    ledger, bars, scenario = inputs()
    ledger["weight"] = .9
    ledger.loc[1, "held_contract"] = "X02"
    bars.loc[1, "limit_up"] = 160
    bars.loc[2, "limit_down"] = 120
    bars = pd.concat([bars, bars.assign(symbol="X02")], ignore_index=True)
    report, rows = compare(ledger, bars, scenario)
    last = rows[(rows.session == "2024-01-03") & (rows["mode"] == "all_constraints")].iloc[0]
    assert last.contract == "X01" and last.position == 1
    assert last.equity_end == pytest.approx(2100)
    assert "roll_deferred" in last.events
    assert report["executable"] is False


def test_missing_price_band_or_assumed_margin_is_not_silently_filled():
    ledger, bars, scenario = inputs()
    with pytest.raises(ValueError, match="limit"):
        compare(ledger, bars.drop(columns="limit_up"), scenario)
    del scenario["margin_rate_assumed"]
    with pytest.raises(ValueError, match="margin_rate"):
        compare(ledger, bars, scenario)


def test_supplied_margin_is_not_certified_and_sizing_uses_prior_close():
    ledger, bars, scenario = inputs()
    del scenario["margin_rate_assumed"]
    bars["margin_rate"] = .2
    before, rows = compare(ledger, bars, scenario)
    bars.loc[1, "close"] = 130
    _, changed = compare(ledger, bars, scenario)
    assert before["margin_basis"] == "supplied_not_independently_verified"
    assert before["executable"] is False
    assert rows.iloc[0].target_fractional == changed.iloc[0].target_fractional
    assert rows[rows.session == "2024-01-03"].iloc[0].target_fractional != changed[changed.session == "2024-01-03"].iloc[0].target_fractional


def test_terminal_limit_block_keeps_a_marked_open_position():
    ledger, bars, scenario = inputs()
    bars.loc[1, "limit_up"] = 160
    bars.loc[3, "limit_down"] = 110
    report, rows = compare(ledger, bars, scenario)
    result = next(item for item in report["scenarios"] if item["mode"] == "all_constraints")
    assert result["open_lots_at_end"] == 1
    terminal = rows[rows.terminal & rows["mode"].eq("all_constraints")].iloc[0]
    assert terminal.equity_start == terminal.equity_end
    assert "terminal_position_open" in terminal.events


def test_rejects_a_frozen_ledger_with_different_open_returns():
    ledger, bars, scenario = inputs()
    ledger["execution_return"] = [0.10, 0.20]
    with pytest.raises(ValueError, match="does not match raw opens"):
        compare(ledger, bars, scenario)
