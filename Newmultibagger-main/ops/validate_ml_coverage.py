"""Replay frozen ML observations against one adjusted-price panel and Nifty 50.

Run with python -m ops.validate_ml_coverage --as-of YYYY-MM-DD --prices <parquet>.
The evaluation is isolated from model promotion and production price updates.
"""

import argparse
import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import numpy as np
import pandas as pd

from modules.data_layer.price_history import BENCHMARK_SYMBOL, load_closes
from modules.adapters.bhavcopy_history import _load_panel, valid_traded_bars
from modules.scoring.walk_forward import walk_forward_validate
from modules.symbol_utils import NSE_RENAMES
from modules.target_engineering import ENTRY_TOLERANCE_DAYS, _label_prices, build_training_targets


def _benchmark_sessions(prices: pd.DataFrame) -> pd.Series:
    """Reject ambiguous closes instead of choosing a vendor revision by row order."""
    index = prices.loc[prices["symbol"] == BENCHMARK_SYMBOL, ["date", "close"]].copy()
    index["close"] = pd.to_numeric(index["close"], errors="coerce")
    index = index[np.isfinite(index["close"]) & index["close"].gt(0)].drop_duplicates()
    return index.drop_duplicates("date", keep=False).set_index("date")["close"].sort_index()


def exchange_sessions(panel: pd.DataFrame, cutoff: date) -> pd.DataFrame:
    """Identify NSE sessions with actual trades. Raw closes never supply adjusted labels."""
    if panel.empty:
        raise ValueError("NSE trading archive unavailable")
    traded = panel.loc[panel["Date"].le(pd.Timestamp(cutoff)) & valid_traded_bars(panel), ["symbol", "Date", "Close"]].copy()
    for previous, (current, effective) in NSE_RENAMES.items():
        if effective <= cutoff.isoformat():
            traded.loc[traded["symbol"].eq(previous) & traded["Date"].lt(effective), "symbol"] = current
    traded["symbol"] += ".NS"
    return traded.rename(columns={"Date": "date", "Close": "close"}).drop_duplicates()


def validate_horizons(features: pd.DataFrame, prices: pd.DataFrame, cutoff: date,
                      traded: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    """Keep unmatched, pending and realized observations distinguishable at cutoff."""
    stop = pd.Timestamp(cutoff)
    raw = features.copy()
    raw["as_of_date"] = pd.to_datetime(raw["as_of_date"], errors="raise").dt.normalize()
    raw = raw.loc[raw["as_of_date"].le(stop)].reset_index(drop=True)
    if raw.duplicated(["symbol", "as_of_date"]).any():
        raise ValueError("Duplicate ticker and observation date in verified features")
    prices = prices.copy()
    prices["date"] = pd.to_datetime(prices["date"], errors="coerce").dt.normalize()
    prices = prices.loc[prices["date"].le(stop)]
    benchmark = _benchmark_sessions(prices)
    if benchmark.empty:
        raise ValueError("No usable Nifty 50 sessions through the cutoff")
    audit = raw[["symbol", "as_of_date"]].copy()
    # Use a single continuous adjusted series for verified exchange renames.
    # Preserve the captured ticker in the audit and in peer/feature history.
    audit["quote_symbol"] = raw["symbol"]
    for previous, (current, effective) in NSE_RENAMES.items():
        if effective <= cutoff.isoformat():
            prior = raw["symbol"].eq(previous + ".NS") & raw["as_of_date"].lt(pd.Timestamp(effective))
            audit.loc[prior, "quote_symbol"] = current + ".NS"
    raw["symbol"] = audit["quote_symbol"]
    # A vendor can carry a previous close across a session without any trades.
    # Only use actual NSE prints, retaining the provider's adjustment basis.
    traded = traded.loc[traded["date"].le(stop)].drop_duplicates()
    valid = pd.MultiIndex.from_frame(traded[["symbol", "date"]])
    nse = prices["symbol"].str.endswith(".NS")
    confirmed = pd.MultiIndex.from_frame(prices[["symbol", "date"]]).isin(valid)
    prices = prices.loc[~nse | confirmed]
    entry, _ = _label_prices(raw, 3, prices)
    audit["entry_date"] = entry["date"]
    audit["entry_close"] = entry["close"]
    audit["nifty_entry"] = entry["date"].map(benchmark)
    deadline = raw["as_of_date"] + pd.Timedelta(days=ENTRY_TOLERANCE_DAYS + 1)
    audit["entry_deadline"] = deadline
    trades, _ = _label_prices(raw, 3, traded)
    audit["first_nse_trade"] = trades["date"]
    audit["entry_status"] = np.select(
        [entry["date"].isna() & deadline.le(benchmark.index.max()), entry["date"].isna(),
         audit["nifty_entry"].isna()],
        ["missing_entry", "entry_window_open", "missing_benchmark"], default="matched",
    )
    result = {
        "as_of": cutoff.isoformat(), "benchmark": BENCHMARK_SYMBOL,
        "last_benchmark_session": benchmark.index.max().date().isoformat(),
        "observations": len(raw), "symbols": int(audit["symbol"].nunique()),
        "nse_trade_without_entry_price": int((trades["date"].notna() & entry["date"].isna()).sum()),
        "adjusted_entry_later_than_trade": int((entry["date"] > trades["date"]).sum()),
        "snapshot_quarters": sorted(raw["as_of_date"].dt.to_period("Q").astype(str).unique().tolist()),
        "renamed_snapshots": int(audit["symbol"].ne(audit["quote_symbol"]).sum()),
        "entry_status": audit["entry_status"].value_counts().to_dict(),
        "horizons": {}, "model_promoted": False,
    }
    for months in (3, 6, 12):
        labels = build_training_targets(raw, horizon_months=months, prices=prices)
        audit[f"due_{months}m"] = entry["date"] + pd.DateOffset(months=months)
        start = labels["entry_date"].map(benchmark)
        end = labels["label_end_date"].map(benchmark)
        labels["benchmark_return"] = end / start - 1
        matched = labels["benchmark_return"].notna()
        # Neither the benchmark nor the stock may move to a different session.
        audit.loc[labels.index, f"exit_{months}m"] = labels["label_end_date"]
        audit.loc[labels.index, f"nifty_return_{months}m"] = labels["benchmark_return"]
        audit.loc[labels.index, f"stock_return_{months}m"] = labels["forward_return"]
        result["horizons"][str(months)] = {
            "coverage": labels.attrs["coverage"],
            "mature": len(labels), "benchmark_matched": int(matched.sum()),
            "missing_benchmark": int((~matched).sum()),
            "walk_forward": walk_forward_validate(labels),
        }
    return result, audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    parser.add_argument("--dataset-dir", type=Path, default=Path("runtime/ml-validation"))
    parser.add_argument("--prices", type=Path, help="Separate adjusted price panel in long Parquet format")
    args = parser.parse_args()
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    if args.as_of > now.date() or (args.as_of == now.date() and now.hour < 16):
        parser.error("Choose a completed market day")
    with duckdb.connect() as conn:
        features = conn.read_parquet(str(args.dataset_dir / "verified_features.parquet")).df()
        prices = conn.read_parquet(str(args.prices)).df() if args.prices else load_closes()
    report, audit = validate_horizons(features, prices, args.as_of, exchange_sessions(_load_panel(), args.as_of))
    report["price_source"] = str(args.prices or "runtime/pit_store.db")
    audit.to_csv(args.dataset_dir / "benchmark_sessions.csv", index=False, date_format="%Y-%m-%d")
    path = args.dataset_dir / "horizon_validation.json"
    path.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    print(path)


if __name__ == "__main__":
    main()
