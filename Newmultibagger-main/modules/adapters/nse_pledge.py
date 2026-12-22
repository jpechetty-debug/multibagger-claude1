"""Dated promoter encumbrance evidence from official NSE disclosures."""

import csv
import io
from datetime import date, datetime
from math import isfinite
from urllib.parse import urlsplit
from xml.etree import ElementTree

from modules.adapters.nse_bhavcopy import _NSE_HEADERS

MAX_REPORT_AGE_DAYS = 135
BULK_SOURCE = "nse_pledge_disclosure"
FILING_SOURCE = "nse_shareholding_xbrl"
_SOURCES = {BULK_SOURCE, FILING_SOURCE}


def _number(value):
    try:
        result = float(value)
        return result if isfinite(result) and result >= 0 else None
    except (ValueError, TypeError):
        return None


def _name(value):
    return " ".join(str(value or "").split()).casefold()


def _dates(report, published, today):
    try:
        report = datetime.strptime(str(report), "%d-%b-%Y").date()
        published = datetime.strptime(str(published), "%d-%b-%Y %H:%M:%S").date()
    except (ValueError, TypeError):
        return None
    if not report <= published <= today or (today - report).days > MAX_REPORT_AGE_DAYS:
        return None
    return report.isoformat(), published.isoformat()


def _evidence(percent, dates, source):
    return {"Pledge_Pct": percent, "Pledge_Report_Date": dates[0],
            "Pledge_Published_Date": dates[1], "Pledge_Source": source}


def verified_pledge(record: dict, reference: date) -> float | None:
    """Validate persisted proof; legacy undated zeros cannot establish no pledge."""
    from db.date_utils import strict_normalize_date

    if record.get("pledge_source") not in _SOURCES:
        return None
    try:
        report = date.fromisoformat(strict_normalize_date(record.get("pledge_report_date")))
        published = date.fromisoformat(strict_normalize_date(record.get("pledge_published_date")))
    except (ValueError, TypeError, OverflowError):
        return None
    percent = _number(record.get("pledge_pct"))
    if (percent is None or percent > 100 or not report <= published <= reference
            or (reference - report).days > MAX_REPORT_AGE_DAYS):
        return None
    return percent


def parse_bulk(listing_csv: str, payload: dict, today: date) -> dict:
    """Join exchange company names exactly to its equity listing; keep explicit counts."""
    names = {}
    for row in csv.DictReader(io.StringIO(listing_csv.lstrip("\ufeff"))):
        row = {key.strip(): value for key, value in row.items() if key is not None}
        company, symbol = _name(row.get("NAME OF COMPANY")), str(row.get("SYMBOL") or "").strip()
        if company and symbol:
            names.setdefault(company, set()).add(symbol.upper())
    records, ambiguous = {}, set()
    for row in payload.get("data", []):
        if not isinstance(row, dict):
            continue
        matches = names.get(_name(row.get("comName")), set())
        if len(matches) != 1:
            continue
        symbol = next(iter(matches))
        dates = _dates(row.get("shp"), row.get("broadcastDt"), today)
        encumbered = _number(row.get("totPromoterShares"))
        holding = _number(row.get("totPromoterHolding"))
        reported = _number(row.get("percPromoterShares"))
        if not dates or encumbered is None or holding is None or encumbered > holding:
            continue
        percent = encumbered / holding * 100 if holding else 0.0
        # A rounded-down displayed percentage must not hide actual encumbered shares.
        if holding and (reported is None or abs(percent - reported) > 0.02):
            continue
        if not holding and reported not in (None, 0):
            continue
        evidence = _evidence(percent, dates, BULK_SOURCE)
        previous = records.get(symbol)
        if previous is None or previous["Pledge_Report_Date"] < dates[0]:
            records[symbol] = evidence
            ambiguous.discard(symbol)
        elif previous["Pledge_Report_Date"] == dates[0] and previous["Pledge_Pct"] != percent:
            ambiguous.add(symbol)
    return {symbol: evidence for symbol, evidence in records.items() if symbol not in ambiguous}


def _session():
    from curl_cffi import requests

    return requests.Session(impersonate="chrome", headers=_NSE_HEADERS)


def fetch_bulk(today: date) -> dict:
    with _session() as session:
        listing = session.get("https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv", timeout=15)
        listing.raise_for_status()
        session.get("https://www.nseindia.com/companies-listing/corporate-filings-pledged-data", timeout=10).raise_for_status()
        response = session.get("https://www.nseindia.com/api/corporate-pledgedata",
                               params={"index": "equities"}, timeout=15)
        response.raise_for_status()
        return parse_bulk(listing.text, response.json(), today)


def parse_filing_encumbrance(xml: bytes, report_date: str | None = None) -> float | None:
    """Read the promoter-group aggregate, including explicit absence of encumbrance."""
    root = ElementTree.fromstring(xml)
    if report_date is not None:
        for context_id in ("MainI", "ShareholdingOfPromoterAndPromoterGroup_ContextI"):
            instants = {node.text for context in root if context.get("id") == context_id
                        for node in context.iter() if node.tag.rsplit("}", 1)[-1] == "instant"}
            if instants != {report_date}:
                return None
    flags = []
    for kind in ("UnderPledged", "UnderNonDisposalUndertaking", "OtherThanByWayOfPledgeOrNDU"):
        tag = f"WhetherAnySharesHeldByPromotersAreEncumbered{kind}ForPromoterAndPromoterGroup"
        values = {str(node.text).strip().lower() for node in root
                  if node.tag.rsplit("}", 1)[-1] == tag and node.get("contextRef") == "MainI"}
        if values not in ({"false"}, {"true"}):
            return None
        flags.append(values == {"true"})
    facts = {}
    for node in root:
        if node.get("contextRef") == "ShareholdingOfPromoterAndPromoterGroup_ContextI":
            tag = node.tag.rsplit("}", 1)[-1]
            facts.setdefault(tag, set()).add(node.text)

    def count(tag):
        values = facts.get(tag, set())
        return _number(next(iter(values))) if len(values) == 1 else None

    encumbered = count("NumberOfSharesEncumbered")
    if not any(flags):
        return 0.0 if encumbered in (None, 0) else None
    holding = count("NumberOfShares")
    if holding and encumbered is not None and 0 < encumbered <= holding:
        fraction = count("EncumberedSharesHeldAsPercentageOfTotalNumberOfShares")
        percent = encumbered / holding * 100
        if fraction is not None and abs(percent - fraction * 100) <= 0.02:
            return percent
    return None


def fetch_filing(symbol: str, today: date) -> dict | None:
    """Resolve missing bulk records using the latest symbol-specific XBRL filing."""
    with _session() as session:
        session.get("https://www.nseindia.com/companies-listing/corporate-filings-shareholding-pattern",
                    timeout=10).raise_for_status()
        response = session.get("https://www.nseindia.com/api/corporate-share-holdings-master",
                               params={"index": "equities", "symbol": symbol}, timeout=12)
        response.raise_for_status()
        candidates = []
        for entry in response.json():
            if entry.get("symbol") != symbol:
                continue
            dates = _dates(entry.get("date"), entry.get("broadcastDate"), today)
            if dates:
                candidates.append((dates, entry))
        if not candidates:
            return None
        dates, latest = max(candidates, key=lambda item: (
            item[0][0], datetime.strptime(item[1]["broadcastDate"], "%d-%b-%Y %H:%M:%S")))
        url = urlsplit(str(latest.get("xbrl") or ""))
        if (url.scheme != "https" or url.netloc not in {"nsearchives.nseindia.com", "nsearchives.nseindia.in"}
                or not url.path.startswith("/corporate/xbrl/") or not url.path.endswith(".xml")):
            return None
        filing = session.get(url.geturl(), timeout=15)
        filing.raise_for_status()
        percent = parse_filing_encumbrance(filing.content, dates[0])
        if percent is not None:
            return _evidence(percent, dates, FILING_SOURCE)
    return None
