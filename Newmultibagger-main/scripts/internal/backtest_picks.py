from datetime import date, timedelta

import numpy as np
import pandas as pd
import yfinance as yf

import modules.adapters.yf_patch  # noqa: F401


def backtest_picks():
    """Show trailing performance of today's picks; selection is retrospective."""
    try:
        picks_df = pd.read_csv("screener_results.csv")
        if "Symbol" not in picks_df.columns:
            print("screener_results.csv has no Symbol column.")
            return
        if "Score" in picks_df.columns:
            picks_df["Score"] = pd.to_numeric(picks_df["Score"], errors="coerce")
            picks_df = picks_df.sort_values(by="Score", ascending=False, kind="stable")
        symbols = picks_df["Symbol"].dropna().astype(str).str.strip()
        symbols = symbols[symbols.ne("")].drop_duplicates().head(5).tolist()
    except FileNotFoundError:
        print("screener_results.csv not found. No current picks to evaluate.")
        return

    if not symbols:
        print("No current picks to evaluate.")
        return
    print(f"Trailing performance of current picks: {symbols}")
    print("Retrospective selection: these stocks were selected today.")

    # Add Benchmark
    benchmark_symbol = "^NSEI"  # Nifty 50
    all_symbols = symbols + [benchmark_symbol]

    # Request consistent split/dividend-adjusted closes. Exclude today's bar,
    # which may still be in progress when the scanner is run.
    downloaded = yf.download(all_symbols, period="1y", progress=False, auto_adjust=True)
    if downloaded is None or downloaded.empty:
        print("No data fetched.")
        return
    if not isinstance(downloaded.columns, pd.MultiIndex) or "Close" not in downloaded.columns.get_level_values(0):
        print("No identifiable adjusted close series for these tickers.")
        return
    data = downloaded["Close"].reindex(columns=all_symbols).sort_index()
    data.index = pd.to_datetime(data.index)
    if data.index.tz is not None:
        data.index = data.index.tz_localize(None)
    data = data.loc[data.index.normalize() <= pd.Timestamp(date.today() - timedelta(days=1))]
    data = data.where(np.isfinite(data) & (data > 0)).dropna(how="all")
    if len(data) < 2:
        print("Insufficient completed trading sessions.")
        return

    # Require common start and end dates. A missing constituent does not
    # cause its portfolio weight to be redistributed to surviving stocks.
    normalized = data / data.iloc[0] * 100
    final_returns = (normalized.iloc[-1][symbols] - 100).dropna()
    print(f"\n--- TRAILING PERFORMANCE ({data.index[0].date()} to {data.index[-1].date()}) ---")
    print(f"Price coverage: {len(final_returns)}/{len(symbols)} picks")
    if len(final_returns) == len(symbols):
        port_return = final_returns.mean()
        print(f"Portfolio Return:   {port_return:.2f}%")
        benchmark_return = normalized[benchmark_symbol].iloc[-1] - 100
        if pd.notna(benchmark_return):
            print(f"Benchmark (Nifty):  {benchmark_return:.2f}%")
            print(f"Excess Return:      {port_return - benchmark_return:.2f}%")
        else:
            print("Benchmark / excess return: unavailable on matching sessions")
        if normalized[symbols].notna().all().all():
            portfolio_curve = normalized[symbols].mean(axis=1)
            max_drawdown = (portfolio_curve / portfolio_curve.cummax() - 1).min() * 100
            print(f"Max Drawdown:       {max_drawdown:.2f}%")
        else:
            print("Max Drawdown:       unavailable due to missing daily closes")
    else:
        print("Portfolio return: unavailable due to incomplete price coverage")

    print("\n--- INDIVIDUAL WINNERS ---")
    sorted_ret = final_returns.sort_values(ascending=False).items()
    for sym, r in sorted_ret:
        print(f"{sym:<15}: {r:.1f}%")

if __name__ == "__main__":
    backtest_picks()
