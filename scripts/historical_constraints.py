"""Paired constraints replay of a frozen CTA execution ledger, not a fill record."""
import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path

import pandas as pd

from execution_constraints import number
from replay_adapter import daily_dates, trade_costs


MODES = ("fractional", "integer", "integer_margin", "all_constraints")


def quotes_and_tape(ledger, bars, margin_assumed):
    ledger_fields = ["entry_date", "date", "held_contract", "weight"]
    bar_fields = ["symbol", "date", "day_session_open", "close", "limit_down", "limit_up"]
    if margin_assumed is None:
        bar_fields.append("margin_rate")
    for table, fields in ((ledger, ledger_fields), (bars, bar_fields)):
        missing = [field for field in fields if field not in table]
        if missing:
            raise ValueError("Missing columns: " + ", ".join(missing))
    if "execution_return" in ledger:
        ledger_fields.append("execution_return")
    tape, b = ledger[ledger_fields].copy(), bars[bar_fields].copy()
    for table, columns in ((tape, ("entry_date", "date")), (b, ("date",))):
        for column in columns:
            table[column] = daily_dates(table[column]).to_numpy()
    if tape.empty or tape.isna().any().any() or b[["symbol", "date"]].isna().any().any():
        raise ValueError("Empty tape or missing date, contract or target")
    if b.duplicated(["symbol", "date"]).any():
        raise ValueError("Duplicate contract and date in bars")
    tape = tape.sort_values("entry_date").reset_index(drop=True)
    if not (tape.entry_date < tape.date).all() or not (tape.entry_date.iloc[1:].to_numpy() == tape.date.iloc[:-1].to_numpy()).all():
        raise ValueError("Frozen intervals must be contiguous and non-overlapping")
    b = b.sort_values(["symbol", "date"])
    b["previous_close"] = b.groupby("symbol").close.shift()
    return list(tape.itertuples(index=False)), b.set_index(["symbol", "date"])


def compare(ledger, bars, scenario):
    capital = number(scenario["initial_capital"], "initial_capital", positive=True)
    mult = number(scenario["multiplier"], "multiplier", positive=True)
    fee = number(scenario["fee_bps_one_way"], "fee_bps_one_way", minimum=0)
    slip = number(scenario["slippage_bps_one_way"], "slippage_bps_one_way", minimum=0)
    assumed = scenario.get("margin_rate_assumed")
    if assumed is not None:
        assumed = number(assumed, "margin_rate_assumed", positive=True)
        if assumed > 1:
            raise ValueError("margin_rate_assumed must be <= 1")
    tape, quotes = quotes_and_tape(ledger, bars, assumed)

    def quote(contract, date):
        try:
            q = quotes.loc[(contract, date)]
        except KeyError as exc:
            raise ValueError(f"Missing day open or rules for {contract} {date.date()}") from exc
        opening = number(q.day_session_open, "day_session_open", positive=True)
        down = number(q.limit_down, "limit_down", positive=True)
        up = number(q.limit_up, "limit_up", positive=True)
        rate = assumed if assumed is not None else number(q.margin_rate, "margin_rate", positive=True)
        if not down <= opening <= up or not down < up or rate > 1:
            raise ValueError(f"Invalid open, limits or margin for {contract} {date.date()}")
        return opening, down, up, rate

    targets, gross = [], []
    for row in tape:
        opening = quote(row.held_contract, row.entry_date)[0]
        ending = quote(row.held_contract, row.date)[0]
        prior = number(quotes.loc[(row.held_contract, row.entry_date), "previous_close"], "previous_close", positive=True)
        weight = number(row.weight, "weight")
        if abs(weight) > 1:
            raise ValueError("weight must be between -1 and 1")
        interval_return = ending / opening - 1
        if hasattr(row, "execution_return") and not math.isclose(
            number(row.execution_return, "execution_return"), interval_return, rel_tol=1e-9, abs_tol=1e-12
        ):
            raise ValueError(f"Execution return does not match raw opens for {row.held_contract} {row.date.date()}")
        targets.append(capital * weight / (prior * mult))
        gross.append(weight * interval_return)
    fee_returns, slip_returns, _ = trade_costs(
        [row.weight for row in tape], [row.held_contract for row in tape], fee, slip,
    )
    baseline = (1 + pd.Series(gross) - fee_returns - slip_returns).cumprod()
    rows, summaries = [], []
    for mode in MODES:
        use_margin = mode in ("integer_margin", "all_constraints")
        use_limits = mode == "all_constraints"
        equity, position, held, paid = capital, 0, None, 0.0
        peak, drawdown = capital, 0.0
        counts = Counter()
        position_intervals = 0
        for row, raw_target in [*zip(tape, targets), (None, 0.0)]:
            terminal = row is None
            session = tape[-1].date if terminal else row.entry_date
            contract = held if terminal else row.held_contract
            target = raw_target if mode == "fractional" else math.trunc(raw_target)
            events = set()
            orders = []
            equity_start, fees_start = equity, paid
            if target != raw_target:
                events.add("rounded_target")
            if use_margin and position:
                opening, _, _, rate = quote(held, session)
                if equity < abs(position) * opening * mult * rate:
                    events.add("margin_deficit_before_trades")

            def trade(symbol, change, opening_order=False):
                nonlocal equity, position, held, paid
                if not change:
                    return
                price, down, up, rate = quote(symbol, session)
                order = dict(contract=symbol, requested=change, filled=0, open=price)
                orders.append(order)
                if use_limits and (
                    (change > 0 and (price >= up or price * (1 + slip / 10000) > up))
                    or (change < 0 and (price <= down or price * (1 - slip / 10000) < down))
                ):
                    events.add("limit_blocked")
                    order["blocked"] = "price_limit"
                    return
                unit_cost = price * mult * (fee + slip) / 10000
                if use_margin and opening_order:
                    unit_margin = price * mult * rate
                    room = max(0, math.floor((equity - abs(position) * unit_margin) / (unit_margin + unit_cost)))
                    if abs(change) > room:
                        events.add("margin_limited")
                        order["blocked"] = "margin"
                        change = math.copysign(room, change)
                order["filled"] = change
                cost = abs(change) * unit_cost
                equity -= cost
                paid += cost
                position += change
                held = symbol if position else None

            if position and held != contract:
                trade(held, -position)
                if position:
                    events.add("roll_deferred")
            if not position or held == contract:
                if position and (not target or position * target < 0 or abs(target) < abs(position)):
                    remaining = target if position * target > 0 else 0
                    trade(held, remaining - position)
                if abs(target) > abs(position) and (not position or target * position > 0):
                    trade(contract, target - position, opening_order=True)
            if position:
                opening, _, _, rate = quote(held, session)
                if use_margin and equity < abs(position) * opening * mult * rate:
                    events.add("margin_deficit_at_open")
                if not terminal:
                    position_intervals += 1
                    ending, _, _, end_rate = quote(held, row.date)
                    equity += position * (ending - opening) * mult
                    if use_margin and equity < abs(position) * ending * mult * end_rate:
                        events.add("margin_deficit_at_end")
            if terminal and position:
                events.add("terminal_position_open")
            if not math.isfinite(equity):
                raise ValueError("Nonfinite scenario equity")
            peak = max(peak, equity)
            drawdown = min(drawdown, equity / peak - 1)
            counts.update(events)
            rows.append(dict(mode=mode, session=session.date().isoformat(), terminal=terminal,
                target_contract=contract, contract=held, target_fractional=raw_target, target_lots=target,
                position=position, equity_start=equity_start, equity_end=equity, cost=paid-fees_start,
                events="|".join(sorted(events)), simulated_orders=json.dumps(orders, allow_nan=False)))
        summaries.append(dict(mode=mode, ending_equity=equity, total_return=equity/capital-1,
            max_drawdown=drawdown, costs=paid, open_lots_at_end=position, position_intervals=position_intervals,
            event_days=dict(counts)))
    baseline_return = float(baseline.iloc[-1]-1)
    for index, scenario_result in enumerate(summaries):
        previous = summaries[index-1]["total_return"] if index else baseline_return
        scenario_result["delta_vs_previous_pp"] = 100 * (scenario_result["total_return"] - previous)
    return dict(status="historical_price_scenario_not_fills", executable=False,
        start=tape[0].entry_date.date().isoformat(), end=tape[-1].date.date().isoformat(),
        intervals=len(tape), inputs=scenario,
        margin_basis="assumed_constant" if assumed is not None else "supplied_not_independently_verified",
        original_economic_replay_return=baseline_return, scenarios=summaries), pd.DataFrame(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("ledger", "bars", "scenario", "output"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--parameter", required=True)
    parser.add_argument("--from-date", required=True, help="First included entry date")
    parser.add_argument("--through-date", required=True, help="Last included ending date")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("输出目录已存在，请换一个新目录")
    source = pd.read_csv(args.ledger, dtype={"parameter":str})
    select = (source.symbol.eq(args.symbol) & source.parameter.eq(args.parameter)
              & daily_dates(source.entry_date).ge(pd.Timestamp(args.from_date))
              & daily_dates(source.date).le(pd.Timestamp(args.through_date)))
    bars = pd.read_csv(args.bars, dtype={"date":str})
    report, rows = compare(source[select], bars, json.loads(args.scenario.read_text(encoding="utf-8")))
    report.update(symbol=args.symbol, parameter=args.parameter,
                  requested_start=args.from_date, requested_end=args.through_date,
                  input_sha256={name:hashlib.sha256(getattr(args, name).read_bytes()).hexdigest()
                                for name in ("ledger", "bars", "scenario")})
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output/"report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    rows.to_csv(args.output/"ledger.csv", index=False, encoding="utf-8-sig")
    names = dict(fractional="可用小数手", integer="整数手", integer_margin="整数手＋保证金",
                 all_constraints="整数手＋保证金＋涨跌停")
    md = ["# CTA 历史成交限制对照", "", "使用历史行情做情景回放，不是成交记录。", "",
          f"品种 {args.symbol}，参数 {args.parameter}，{report['start']} 至 {report['end']}，"
          f"共 {report['intervals']} 个开盘到开盘区间。", "",
          f"同区间原经济口径累计收益 {report['original_economic_replay_return']:.2%}。"
          "它按日复利；下表的资金账本使用固定初始资金定目标，首行差异不应归因于成交限制。", "",
          "| 情景 | 累计收益 | 较上一行变动（百分点） | 最大回撤 | 持仓区间 | 保证金限制窗口 | 涨跌停挡单窗口 |",
          "| --- | --- | --- | --- | --- | --- | --- |"]
    for item in report["scenarios"]:
        counts = item["event_days"]
        md.append(f"| {names[item['mode']]} | {item['total_return']:.2%} | {item['delta_vs_previous_pp']:+.2f} | "
                  f"{item['max_drawdown']:.2%} | {item['position_intervals']} | {counts.get('margin_limited',0)} | "
                  f"{counts.get('limit_blocked',0)} |")
    basis = "固定情景假设" if report["margin_basis"] == "assumed_constant" else "由输入提供，未独立核实"
    md.extend(["", f"保证金口径为{basis}。手续费、滑点、成交量和排队未按券商或交易所成交回执核实。",
               "没有订单簿就不能证明开盘价有足够数量可成交；保证金缺口只标记，不模拟强平。",
               "期末未平仓手数见原始报告。", "", "[逐日账本](ledger.csv) · [原始报告](report.json)"])
    (args.output/"使用结果.md").write_text("\n".join(md)+"\n", encoding="utf-8")


if __name__ == "__main__":
    main()
