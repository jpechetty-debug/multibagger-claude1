# modules/adapters/bhavcopy_history.py
"""
Daily OHLCV price history built from cached NSE UDiFF bhavcopy files.

Replaces yfinance ``Ticker.history()`` for NSE equities:

* ``update_cache(days)`` downloads each missing NSE trading day once (cookie-free
  public archive) and stores a slim equity-only CSV per day.
* ``get_history(symbol, period)`` returns a yfinance-shaped frame
  (Open/High/Low/Close/Volume, DatetimeIndex) read purely from the cache — no
  network — or an empty frame when the cache can't cover the request, so callers
  can fall back.

Corporate actions: bhavcopy prices are unadjusted, but on an ex-date NSE reports
the *adjusted* previous close (``PrvsClsgPric``). The ratio
``prev_close[t] / close[t-1]`` therefore reveals each split/bonus, and all earlier
prices are scaled by it (volume inversely) — the same back-adjustment yfinance
applies. Regular dividends don't change ``PrvsClsgPric`` and are not adjusted.
"""

from __future__ import annotations

import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from functools import lru_cache
from io import StringIO
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from core.observability.logger import get_logger
from modules.adapters.nse_bhavcopy import _BHAVCOPY_URL, _NSE_HEADERS, _parse_bhavcopy_zip

logger = get_logger("adapters.bhavcopy_history")

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
HISTORY_DIR = _PROJECT_ROOT / "runtime" / "bhavcopy_history"

EQUITY_SERIES = ("EQ", "BE", "SM", "ST", "BZ", "E1")
_KEEP = {
    "TckrSymb": "symbol",
    "SctySrs": "series",
    "OpnPric": "Open",
    "HghPric": "High",
    "LwPric": "Low",
    "ClsPric": "Close",
    "PrvsClsgPric": "PrevClose",
    "TtlTradgVol": "Volume",
}
PERIOD_DAYS = {"5d": 7, "1mo": 31, "3mo": 92, "6mo": 183, "1y": 366, "2y": 731, "5y": 1827}
# Ratio deviation that counts as a corporate action rather than price rounding.
ADJUST_TOLERANCE = 0.005
# Cache is unusable for "current" analysis if its last day lags the last trading day by more.
MAX_STALE_TRADING_DAYS = 3

# If more than this share of symbols "adjust" on one date, it's a data gap, not a split.
MARKET_WIDE_GAP_SHARE = 0.02

_panel_lock = threading.Lock()
_panel: pd.DataFrame | None = None
_panel_files: frozenset[str] = frozenset()
_gap_dates: frozenset[pd.Timestamp] = frozenset()


def _today_ist() -> date:
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


@lru_cache(maxsize=32)
def _trading_days(start: date, end: date) -> tuple[date, ...]:
    from modules.data_layer.data_utils import get_valid_trading_days

    return tuple(get_valid_trading_days(start.isoformat(), end.isoformat()))


def _day_file(d: date) -> Path:
    return HISTORY_DIR / f"eq_{d:%Y%m%d}.csv"


def _missing_marker(d: date) -> Path:
    return HISTORY_DIR / f"eq_{d:%Y%m%d}.missing"


@lru_cache(maxsize=1)
def _listing_dates() -> dict:
    """Use the project's listing-date register to recognise legitimate short histories."""
    path = _PROJECT_ROOT / "data" / "nse_listing_dates.csv"
    if not path.is_file():
        return {}
    frame = pd.read_csv(path, usecols=["Symbol", "Listing_Date"])
    frame["Listing_Date"] = pd.to_datetime(frame["Listing_Date"], errors="coerce")
    return frame.dropna(subset=["Listing_Date"]).set_index("Symbol")["Listing_Date"].to_dict()


def _slim(df: pd.DataFrame) -> pd.DataFrame:
    cols = [c for c in _KEEP if c in df.columns]
    out = df[cols].rename(columns=_KEEP)
    out = out[out["series"].isin(EQUITY_SERIES)]
    return out


def _download_day(session, d: date) -> str:
    url = _BHAVCOPY_URL.format(date=f"{d:%Y%m%d}")
    try:
        resp = session.get(url, headers=_NSE_HEADERS, timeout=30)
    except Exception as exc:  # transient — retried on the next update
        return f"error: {exc}"
    if resp.status_code == 404:
        # Published files never 404; mark only settled past days so today's
        # not-yet-published file is retried later.
        if d < _today_ist() - timedelta(days=2):
            _missing_marker(d).touch()
        return "missing"
    if resp.status_code != 200:
        return f"error: HTTP {resp.status_code}"
    try:
        # Readers only see a complete session file, even during concurrent scans.
        with tempfile.NamedTemporaryFile(dir=HISTORY_DIR, suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
        try:
            _slim(_parse_bhavcopy_zip(resp.content)).to_csv(temporary, index=False)
            temporary.replace(_day_file(d))
        finally:
            temporary.unlink(missing_ok=True)
    except Exception as exc:
        return f"error: parse {exc}"
    return "ok"


def update_cache(days: int = 400, workers: int = 4) -> dict[str, int]:
    """Download every day in the last ``days`` calendar days not yet cached.

    Every calendar day is tried, not just the exchange calendar's trading days:
    NSE holds special sessions the calendar omits (Diwali Muhurat trading,
    Sunday Budget sessions), and the day after such a session reports its close
    as PrvsClsgPric. Missing it makes that ordinary price move look like a
    market-wide corporate action. Non-trading days 404 once and are marked.
    """
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    end = _today_ist()
    start = end - timedelta(days=days)
    wanted = [
        start + timedelta(days=i) for i in range((end - start).days + 1)
        if not _day_file(start + timedelta(days=i)).exists()
        and not _missing_marker(start + timedelta(days=i)).exists()
    ]
    stats = {"wanted": len(wanted), "ok": 0, "missing": 0, "error": 0}
    if not wanted:
        return stats

    from curl_cffi import requests as curl_requests

    def worker(chunk: list[date]) -> list[str]:
        session = curl_requests.Session(impersonate="chrome")
        try:
            session.get("https://www.nseindia.com/", headers=_NSE_HEADERS, timeout=15)
        except Exception as exc:
            logger.warning(f"bhavcopy_history: NSE warm-up failed: {exc}")
        return [_download_day(session, d) for d in chunk]

    chunks = [wanted[i::workers] for i in range(workers)]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for results in pool.map(worker, chunks):
            for r in results:
                stats["ok" if r == "ok" else "missing" if r == "missing" else "error"] += 1
    logger.info(f"bhavcopy_history: cache update {stats}")
    return stats


def _load_panel() -> pd.DataFrame:
    """All cached days as one frame (symbol, Date, OHLCV, PrevClose); reloads when files change."""
    global _panel, _panel_files, _gap_dates
    files = frozenset(p.name for p in HISTORY_DIR.glob("eq_*.csv")) if HISTORY_DIR.exists() else frozenset()
    with _panel_lock:
        if _panel is not None and files == _panel_files:
            return _panel
        frames = []
        for name in sorted(files):
            day = pd.read_csv(HISTORY_DIR / name)
            day["Date"] = pd.Timestamp(datetime.strptime(name[3:11], "%Y%m%d"))
            frames.append(day)
        panel = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        if not panel.empty:
            panel = panel[panel["series"].isin(EQUITY_SERIES)]
            # A symbol occasionally trades in two series on one day; keep EQ first.
            panel["_rank"] = (panel["series"] != "EQ").astype(int)
            panel = (
                panel.sort_values(["symbol", "Date", "_rank"])
                .drop_duplicates(["symbol", "Date"])
                .drop(columns=["_rank", "series"])
            )
        _gap_dates = _find_gap_dates(panel)
        if _gap_dates:
            logger.warning(
                "bhavcopy_history: ignoring prev-close jumps on data-gap dates "
                f"{sorted(str(d.date()) for d in _gap_dates)} — a session file is missing"
            )
        _panel, _panel_files = panel, files
        return panel


def _find_gap_dates(panel: pd.DataFrame) -> frozenset[pd.Timestamp]:
    if panel.empty:
        return frozenset()
    prev = panel.groupby("symbol")["Close"].shift(1)
    jumped = ((panel["PrevClose"] / prev) - 1).abs() > ADJUST_TOLERANCE
    share = jumped.groupby(panel["Date"]).mean()
    return frozenset(share[share > MARKET_WIDE_GAP_SHARE].index)


def _adjustment_factor(close, previous, ignore_dates):
    """Shared by single-symbol series and aligned market panels."""
    ratio = previous / close.shift(1)
    ratio = ratio.where((ratio - 1).abs() > ADJUST_TOLERANCE, 1.0).fillna(1.0)
    if ignore_dates:
        ratio[close.index.isin(list(ignore_dates))] = 1.0
    # Factor for day t = product of ratios on all later days.
    return ratio[::-1].cumprod()[::-1].shift(-1).fillna(1.0)


def market_returns(reference: date) -> tuple[date | None, pd.DataFrame]:
    """Comparable returns using the same 63/126 bars as the momentum screen."""
    panel = _load_panel()
    if panel.empty:
        return None, pd.DataFrame()
    sessions = pd.Index(panel["Date"].unique()).sort_values()
    sessions = sessions[sessions <= pd.Timestamp(reference)][-126:]
    if len(sessions) < 126 or (reference - sessions[-1].date()).days > 7:
        return None, pd.DataFrame()
    end = sessions[-1].date()
    expected = set(_trading_days(sessions[0].date(), end))
    if not expected or expected.difference(sessions.date) or _gap_dates.intersection(sessions[1:]):
        return None, pd.DataFrame()

    window = panel.loc[panel["Date"].between(sessions[0], sessions[-1])]
    prices = window.pivot(index="Date", columns="symbol", values=["Close", "PrevClose"])
    close, previous = prices["Close"], prices["PrevClose"]
    # Missing sessions can turn a price move into a spurious split adjustment.
    valid = (close > 0).all() & (previous.iloc[1:] > 0).all()
    close = close.loc[:, valid]
    factor = _adjustment_factor(close, previous.loc[:, valid], frozenset())
    adjusted = close * factor
    returns = pd.DataFrame({"close": close.iloc[-1],
                            "r3": adjusted.iloc[-1] / adjusted.iloc[-63] - 1,
                            "r6": adjusted.iloc[-1] / adjusted.iloc[-126] - 1})
    # Align the prior range to this close, including splits on the quote date.
    # Exclude the current bar so a breakout cannot raise its own objective.
    returns["prior_low_20d"] = None
    if "Low" in window:
        prior = window.loc[window["Date"].between(sessions[-21], sessions[-2])]
        lows = prior.pivot(index="Date", columns="symbol", values="Low").reindex(columns=close.columns)
        lows = lows * factor.iloc[-21:-1]
        valid_low = ((lows > 0) & (lows <= adjusted.iloc[-21:-1])).all()
        returns["prior_low_20d"] = lows.min().where(valid_low)
    return end, returns.replace([float("inf"), -float("inf")], None).dropna(subset=["close", "r3", "r6"])


def _back_adjust(df: pd.DataFrame, ignore_dates: frozenset = frozenset()) -> pd.DataFrame:
    """Scale prices before each split/bonus ex-date so the series is continuous."""
    factor = _adjustment_factor(df["Close"], df["PrevClose"], ignore_dates)
    out = df.copy()
    for col in ("Open", "High", "Low", "Close"):
        out[col] = out[col] * factor
    out["Volume"] = out["Volume"] / factor
    return out


def symbol_tape(panel: pd.DataFrame, clean: str, today: date) -> pd.DataFrame:
    """Join only the verified predecessor's sessions before the ticker switch."""
    from modules.symbol_utils import NSE_RENAMES

    selected = panel["symbol"] == clean
    for previous, (current, effective) in NSE_RENAMES.items():
        if current == clean and today >= date.fromisoformat(effective):
            switch = pd.Timestamp(effective)
            selected = ((selected & (panel["Date"] >= switch))
                        | ((panel["symbol"] == previous) & (panel["Date"] < switch)))
            break
    return panel[selected].set_index("Date").sort_index()


def valid_traded_bars(rows: pd.DataFrame) -> pd.Series:
    """Check raw NSE prints before using them as evidence of trading."""
    bars = rows[["Open", "High", "Low", "Close", "Volume"]]
    return (
        (bars > 0).all(axis=1)
        & (bars < float("inf")).all(axis=1)
        & (bars["Low"] <= bars[["Open", "Close"]].min(axis=1))
        & (bars["High"] >= bars[["Open", "Close"]].max(axis=1))
    )


def get_history(symbol: str, period: str = "1y", *, observed_only: bool = False) -> pd.DataFrame:
    """yfinance-shaped daily history for an NSE symbol from the local cache.

    Returns an empty frame (caller should fall back) when the symbol is not an
    NSE equity, the cache doesn't reach back far enough, or it is stale.
    """
    if symbol.endswith(".BO") or symbol.startswith("^"):
        return pd.DataFrame()
    panel = _load_panel()
    if panel.empty:
        return pd.DataFrame()

    today = _today_ist()
    recent = _trading_days(today - timedelta(days=14), today)
    last_cached = panel["Date"].max().date()
    lag = sum(1 for d in recent if d > last_cached and d < today)
    if lag > MAX_STALE_TRADING_DAYS:
        logger.warning(f"bhavcopy_history: cache stale ({last_cached}); run update_cache()")
        return pd.DataFrame()

    days = PERIOD_DAYS.get(period, 366)
    start = pd.Timestamp(today - timedelta(days=days))
    clean = symbol.upper().removesuffix(".NS")
    listing_date = _listing_dates().get(clean)
    if listing_date is not None and start < listing_date <= pd.Timestamp(today):
        start = listing_date
    if panel["Date"].min() > start + pd.Timedelta(days=10):
        return pd.DataFrame()  # cache doesn't cover the requested window

    rows = symbol_tape(panel, clean, today)
    if rows.empty:
        return pd.DataFrame()
    # Check the individual equity, since a market-wide fresh cache may contain
    # a suspended stock or one with incomplete trading sessions.
    last_trade = rows.index[-1].date()
    if last_trade > today or (observed_only and (today - last_trade).days > 7):
        return pd.DataFrame()
    if last_trade != last_cached and not observed_only:
        return pd.DataFrame()
    sessions = pd.Index(panel.loc[panel["Date"] >= start, "Date"].unique()).sort_values()
    expected = [day for day in _trading_days(start.date(), last_cached) if not _missing_marker(day).exists()]
    if expected and len(sessions) < 0.9 * len(expected):
        return pd.DataFrame()
    # Only coverage repair may use a sparse tape. Keep its provenance distinct
    # so entry rules requiring continuous price history still reject it.
    observed = rows.loc[rows.index >= start]
    sparse = (last_trade != last_cached or len(observed) < 0.9 * len(sessions)
              or (len(sessions) >= 10 and not sessions[-10:].isin(rows.index).all()))
    if sparse and (not observed_only or len(observed) < 50):
        return pd.DataFrame()
    if sparse and not valid_traded_bars(observed).all():
        return pd.DataFrame()
    adjusted = _back_adjust(rows, _gap_dates)
    out = adjusted.loc[adjusted.index >= start, ["Open", "High", "Low", "Close", "Volume"]]
    out.attrs["source"] = "nse_bhavcopy_sparse" if sparse else "nse_bhavcopy"
    return out


def nifty_close(day: date) -> float | None:
    """Read the official Nifty 50 close for the exact stock trading date."""
    from modules.data_layer.data_service import PersistentCache
    from curl_cffi import requests

    cache = PersistentCache()
    key = f"nse_nifty_close_v1_{day.isoformat()}"
    cached = cache.get(key)
    if cached is not None:
        return cached.get("close")
    try:
        response = requests.get(
            f"https://nsearchives.nseindia.com/content/indices/ind_close_all_{day:%d%m%Y}.csv",
            headers=_NSE_HEADERS, impersonate="chrome", timeout=10,
        )
        response.raise_for_status()
        frame = pd.read_csv(StringIO(response.text))
        rows = frame.loc[(frame["Index Name"].str.strip() == "Nifty 50")
                         & (frame["Index Date"].str.strip() == day.strftime("%d-%m-%Y"))]
        if len(rows) == 1:
            close = float(rows["Closing Index Value"].iloc[0])
            if isfinite(close) and close > 0:
                cache.set(key, {"close": close})
                return close
    except Exception as exc:
        logger.warning(f"Nifty archive unavailable for {day}: {exc}")
    return None
