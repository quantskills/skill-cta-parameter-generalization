"""Build a separate SC validation tape from the existing PandaData SC export."""
import argparse
from pathlib import Path
import sys

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from replay_adapter import daily_dates, prepare_indexes, replay


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output directory")
    years = range(2019, 2026)
    bars = pd.concat([pd.read_csv(args.archive / f"sc_daily_{y}.csv", dtype={"date":str})
                      for y in years], ignore_index=True)
    calendar = pd.concat([pd.read_csv(args.archive / f"sc_daily_m2_{y}.csv", dtype={"date":str})[["date", "symbol"]]
                          for y in years], ignore_index=True)
    expected = "SC" + (daily_dates(calendar.date).dt.to_period("M") + 2).dt.strftime("%y%m") + ".INE"
    if calendar.date.duplicated().any() or not calendar.symbol.eq(expected).all():
        raise ValueError("SC calendar is not the frozen month-plus-two selection")
    indexes = prepare_indexes(calendar, bars, map_lag=2)
    result = replay(indexes, 20, 120, args.output / "engine", fee_bps=4, slip_bps=4)
    result.assign(symbol="SC", parameter="20_120").to_csv(args.output / "execution-ledger.csv", index=False)
    bars.to_csv(args.output / "bars.csv", index=False)


if __name__ == "__main__":
    main()
