"""Cross-sectional price leadership for the current, unfiltered NSE universe."""

from datetime import date
from math import isclose

import pandas as pd

from core.observability.logger import get_logger
from db.date_utils import strict_normalize_date
from modules.adapters.bhavcopy_history import market_returns

logger = get_logger("modules.leadership")
MIN_PEERS = 5
MIN_MARKET = 30


def _symbol(row: dict) -> str:
    return str(row.get("symbol") or "").strip().upper().removesuffix(".NS")


def _percentiles(frame: pd.DataFrame) -> pd.Series:
    """Average the share of other stocks beaten over 3 and 6 months, splitting ties."""
    ranks = frame[["r3", "r6"]].rank(method="average")
    return (ranks.mean(axis=1) - 1) * 100 / (len(frame) - 1)


def _peer_median(series: pd.Series) -> pd.Series:
    """Median excluding each stock, from the central values of one sorted array."""
    ordered = series.sort_values()
    n = len(ordered)
    # Removing an observation before a middle index shifts that index by one.
    def middle(i: int) -> pd.Series:
        positions = pd.RangeIndex(n)
        return pd.Series(ordered.to_numpy()[i + (positions <= i).astype(int)], index=ordered.index)

    return (middle((n - 2) // 2) + middle((n - 1) // 2)) / 2


def universe_leadership(records: list[dict], reference: date) -> dict[str, dict]:
    """Use common closing dates, including peers that fail the fundamental screen."""
    sectors = {}
    for row in records:
        symbol = _symbol(row)
        if symbol and not symbol.endswith(".BO"):
            sector = str(row.get("sector") or "").strip().casefold()
            if sector in {"unknown", "nan", "none", "n/a", "other", "unclassified", "-"}:
                sector = ""
            # Conflicting classifications cannot establish sector membership.
            sectors[symbol] = sector if sectors.get(symbol, sector) == sector else ""
    if len(sectors) < MIN_MARKET:
        return {}
    try:
        end, prices = market_returns(reference)
    except (OSError, ValueError, KeyError, TypeError, pd.errors.EmptyDataError) as exc:
        logger.warning(f"Sector comparison unavailable: {exc}")
        return {}
    if end is None or not 0 <= (reference - end).days <= 7:
        return {}
    universe = prices.loc[prices.index.isin(sectors)].copy()
    if len(universe) < MIN_MARKET:
        return {}
    universe["sector"] = universe.index.map(sectors)
    universe["market_rs_percentile"] = _percentiles(universe)
    market = universe[["r3", "r6"]].median()
    evidence = {}
    for sector, group in universe.groupby("sector"):
        if not sector or len(group) <= MIN_PEERS:
            continue
        ranks = _percentiles(group)
        # Exclude the candidate so its own rally cannot lift its sector benchmark.
        spreads = 100 * (group[["r3", "r6"]].apply(_peer_median) - market)
        for symbol, row in group.iterrows():
            peer_rank = ranks[symbol]
            market_rank = row["market_rs_percentile"]
            evidence[symbol] = {
                "leadership_date": end.isoformat(),
                "sector_peer_count": len(group) - 1,
                "market_sample_size": len(universe),
                "sector_rs_percentile": round(peer_rank, 2),
                "market_rs_percentile": round(market_rank, 2),
                "sector_excess_3m_pp": round(spreads.at[symbol, "r3"], 2),
                "sector_excess_6m_pp": round(spreads.at[symbol, "r6"], 2),
                "leadership_score": round((peer_rank + market_rank) / 2, 2),
                "prior_low_20d": float(row["prior_low_20d"]) if pd.notna(row["prior_low_20d"]) else None,
                "close": row["close"],
            }
    return evidence


def evaluate_leadership(record: dict, universe: dict[str, dict]) -> tuple[dict, list[str]]:
    item = universe.get(_symbol(record))
    if not item:
        return {}, ["Sector comparison needs aligned NSE history and at least five peers"]
    try:
        quote = strict_normalize_date(record.get("last_price_date"))
        if quote != item["leadership_date"] or not isclose(float(record["price"]), item["close"], abs_tol=0.01):
            return {}, ["Refresh quote to match sector comparison"]
    except (KeyError, ValueError, TypeError, OverflowError):
        return {}, ["Quote unavailable for sector comparison"]
    reasons = []
    if item["sector_rs_percentile"] < 70:
        reasons.append("Relative strength below the 70th percentile in sector")
    if item["market_rs_percentile"] < 70:
        reasons.append("Relative strength below the 70th percentile in tracked universe")
    if item["sector_excess_3m_pp"] + item["sector_excess_6m_pp"] <= 0:
        reasons.append("Sector peers lag or match the universe median across 3 and 6 months")
    fields = {key: value for key, value in item.items() if key != "close"}
    fields["leadership_ok"] = not reasons
    return fields, reasons
