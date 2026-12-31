# modules/symbol_utils.py
"""
Sovereign AI — Symbol Canonicalization

Single source of truth for transforming raw symbol strings into the
canonical forms used by Yahoo Finance APIs and the runtime database.
"""

from __future__ import annotations

# Verified exchange renames. Effective dates are the first sessions under
# the new ticker. ISINs refer to the transition, before subsequent splits.
# Mergers and changed ISINs require separate review.
NSE_RENAMES = {
    "SURANI": ("SINGLON", "2026-12-11"),  # NSE/CML/77794, INE01ZJ01015
    "AKZOINDIA": ("JSWDULUX", "2026-04-15"),  # NSE/CML/73652, INE133A01011 at transition
    "IBULHSGFIN": ("SAMMAANCAP", "2024-07-26"),  # NSE/CML/63024
    "GUJGASLTD": ("GUJENERGY", "2026-07-01"),  # INE844O01030
    "ICICIPRULI": ("ICICILIFE", "2026-10-23"),  # INE726G01019
    "SILLYMONKS": ("CRESTO", "2026-09-10"),  # INE203Y01012
    "VISASTEEL": ("VISACHROME", "2026-05-20"),  # INE286H01012
    "MAHSCOOTER": ("BAJAJNIV", "2026-12-08"),  # INE288A01013
    "HEG": ("HEGAM", "2026-09-22"),  # INE545A01024
}


# First suspended session under the merger scheme. Keep the original identifiers
# in historical data because the surviving companies have separate histories.
NSE_MERGER_SUSPENSIONS = {
    "HDFC.NS": "2023-07-13",
    "GSPL.NS": "2026-05-12",  # NSE/CML/74078
    "CIGNITITEC.NS": "2026-05-15",  # NSE/CML/74196
    "JBCHEPHARM.NS": "2026-07-17",  # NSE/CML/75178
    "DRAGARWQ.NS": "2026-11-18",  # NSE/CML/77433
}


# Some BSE quotes are indexed by exchange security ID rather than scrip number.
# Keep the configured identifier in snapshots and in the fundamentals request.
BSE_QUOTE_SYMBOLS = {"506528.BO": "KELENRG.BO"}


# Suffixes that map to a known exchange
_EXCHANGE_SUFFIX_MAP = {
    ".NS": ".NS",
    ".NSE": ".NS",
    ".BO": ".BO",
    ".BSE": ".BO",
    ".N": ".NS",
}

# Suffixes to strip before re-applying the canonical one
_KNOWN_SUFFIXES = tuple(_EXCHANGE_SUFFIX_MAP.keys())


def canonical_symbol(raw: str, *, default_exchange: str = ".NS") -> str:
    """Normalize a raw symbol into its canonical Yahoo Finance form.

    Examples:
        canonical_symbol("reliance")       -> "RELIANCE.NS"
        canonical_symbol("RELIANCE.N")     -> "RELIANCE.NS"
        canonical_symbol("RELIANCE.NSE")   -> "RELIANCE.NS"
        canonical_symbol("SBIN.BO")        -> "SBIN.BO"
        canonical_symbol("  tcs  ")        -> "TCS.NS"
    """
    if not raw:
        return ""

    symbol = raw.strip().upper()

    # Detect and resolve known exchange suffixes
    for suffix, canonical_suffix in _EXCHANGE_SUFFIX_MAP.items():
        if symbol.endswith(suffix.upper()):
            base = symbol[: -len(suffix)]
            return f"{base}{canonical_suffix}" if base else ""

    # No recognized suffix — apply the default exchange
    if "." not in symbol:
        return f"{symbol}{default_exchange}"

    return symbol


def db_symbol(raw: str) -> str:
    """Strip the exchange suffix for use as a database key.

    Examples:
        db_symbol("RELIANCE.NS") -> "RELIANCE"
        db_symbol("SBIN.BO")     -> "SBIN"
        db_symbol("TCS")         -> "TCS"
    """
    symbol = raw.strip().upper()
    for suffix in _KNOWN_SUFFIXES:
        if symbol.endswith(suffix.upper()):
            return symbol[: -len(suffix)]
    return symbol


def normalize_symbol(symbol: str) -> str:
    """Legacy alias — delegates to canonical_symbol()."""
    return canonical_symbol(symbol)


def active_scan_symbols() -> list[str]:
    """Return the current scanner universe, in its configured order."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from ticker_list import STOCK_LIST

    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    symbols = []
    for raw in STOCK_LIST:
        if not isinstance(raw, str) or not raw.strip():
            continue
        symbol = canonical_symbol(raw)
        if symbol in NSE_MERGER_SUSPENSIONS and today >= NSE_MERGER_SUSPENSIONS[symbol]:
            continue
        rename = NSE_RENAMES.get(symbol.removesuffix(".NS")) if symbol.endswith(".NS") else None
        if rename and today >= rename[1]:
            symbol = rename[0] + ".NS"
        symbols.append(symbol)
    return list(dict.fromkeys(symbols))
