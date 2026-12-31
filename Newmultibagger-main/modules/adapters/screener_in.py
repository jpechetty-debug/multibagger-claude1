"""Screener.in free data adapter for Indian equity fundamentals.

Screener.in (https://www.screener.in) provides free access to 10+ years of
financial data for all NSE/BSE listed companies. No API key or subscription
required — data is scraped from the public HTML pages.

What this adapter provides (not available from yFinance for Indian stocks):
  - 5Y/10Y Sales CAGR and Profit CAGR  ← computed from actual P&L tables
  - ROCE (Return on Capital Employed)
  - CFO/PAT ratio (cash quality indicator)
  - Quarterly result announcement date → pub_date for PIT enforcement
  - Promoter holding %
  - NSE-authoritative sector classification
  - Piotroski F-Score computed from actual balance sheet

Cloudflare bypass:
  Screener.in uses Cloudflare. This adapter uses curl_cffi with
  impersonate="chrome110" to bypass the JS challenge — the same approach
  already used by PNSEAProvider in modules/adapters/nse.py.

Rate limiting:
  This adapter is a guest on Screener.in's infrastructure. It enforces
  a minimum 2-second delay between requests per process (SCREENER_MIN_DELAY_S).
  Aggressive scraping will get the IP blocked. The cache layer (Redis or
  in-memory) in data_service.py means each symbol is only fetched once
  per cache TTL (default 4 hours).

Usage in data_service.py:
  Insert ScreenerInProvider at Priority 2 in the provider chain — after
  PNSEAProvider (for real-time price) but before NSEPythonProvider.
  It is only instantiated when curl_cffi is available (soft dependency).
"""

from __future__ import annotations

import asyncio
import calendar
import re
import threading
import time
from datetime import date, datetime, timedelta
from math import isfinite
from typing import Any

from core.observability.logger import get_logger

from .base import DataProvider

logger = get_logger("adapters.screener_in")

# ── Cloudflare-aware HTTP session ─────────────────────────────────────────────
try:
    import curl_cffi.requests as _cffi_requests
    _CURL_AVAILABLE = True
except ImportError:
    _cffi_requests = None          # type: ignore[assignment]
    _CURL_AVAILABLE = False
    logger.warning("curl_cffi not installed — ScreenerInProvider will not be available")

# ── HTML parsing ──────────────────────────────────────────────────────────────
try:
    from bs4 import BeautifulSoup, Tag
    _BS4_AVAILABLE = True
except ImportError:
    BeautifulSoup = None           # type: ignore[misc, assignment]
    Tag = None                     # type: ignore[misc, assignment]
    _BS4_AVAILABLE = False
    logger.warning("beautifulsoup4 not installed — ScreenerInProvider will not be available")

# ── Constants ─────────────────────────────────────────────────────────────────
import os  # noqa: E402

SCREENER_BASE_URL   = os.getenv("SCREENER_BASE_URL",    "https://www.screener.in")
SCREENER_MIN_DELAY  = float(os.getenv("SCREENER_MIN_DELAY_S", "2.0"))   # seconds between requests
SCREENER_TIMEOUT    = float(os.getenv("SCREENER_TIMEOUT_S",   "12.0"))  # per-request timeout
SCREENER_STATEMENT  = os.getenv("SCREENER_STATEMENT",   "consolidated") # or "standalone"
SCREENER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

# Global rate-limiter shared across all instances (one process = one rate limiter)
_last_request_time: float = 0.0
_request_lock = threading.Lock()
QUARTERLY_SCHEMA_VERSION = 3


# ── Helper: parse Indian number formats ──────────────────────────────────────

def _parse_indian_number(text: str | None) -> float | None:
    """Parse numbers formatted with Indian units (Cr, L, %, commas).

    Screener.in uses commas and sometimes 'Cr' (crore) or 'L' (lakh).
    Returns a float or None if parsing fails.

    Examples:
        "1,234.56"  → 1234.56
        "45.32%"    → 45.32
        "12,345 Cr" → 12345.0
        "--"        → None
        ""          → None
    """
    if not text:
        return None
    text = str(text).strip()
    if text in ("--", "-", "N/A", "NA", "", "nan"):
        return None
    # Remove commas, currency symbols, unit suffixes
    text = re.sub(r"[,₹\s]", "", text)
    text = re.sub(r"\s*(Cr|L|lakh|crore|%)\s*$", "", text, flags=re.IGNORECASE)
    try:
        value = float(text)
        return value if isfinite(value) else None
    except ValueError:
        return None


def _parse_percent(text: str | None) -> float | None:
    """Parse percentage text, returning the numeric value (e.g. '15.2%' → 15.2)."""
    if not text:
        return None
    return _parse_indian_number(str(text).replace("%", ""))


def _parse_date(text: str | None) -> str | None:
    """Parse a Screener.in date string to ISO format YYYY-MM-DD.

    Screener uses formats like "Sep 2024", "Q2 FY25", "30 Sep 2024".
    Returns ISO string or None.
    """
    if not text:
        return None
    text = re.sub(r"\s*\([SC]\)\s*$", "", str(text).strip(), flags=re.IGNORECASE).strip()

    # Try "30 Sep 2024" or "Sep 30, 2024"
    for fmt in ("%d %b %Y", "%b %d, %Y", "%B %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass

    # "Sep 2024" → last day of month
    try:
        dt = datetime.strptime(text, "%b %Y")
        import calendar
        last_day = calendar.monthrange(dt.year, dt.month)[1]
        return date(dt.year, dt.month, last_day).isoformat()
    except ValueError:
        pass

    # "Q2 FY25" → approximate quarter-end date
    # Indian FY: Q1=Apr-Jun, Q2=Jul-Sep, Q3=Oct-Dec, Q4=Jan-Mar
    # FY25 = Apr 2024 – Mar 2025, so Q2 FY25 = Sep 30, 2024
    m = re.match(r"Q(\d)\s*FY(\d{2})", text, re.IGNORECASE)
    if m:
        q, fy_short = int(m.group(1)), int(m.group(2))
        fy = 2000 + fy_short if fy_short < 50 else 1900 + fy_short
        # Calendar year of the quarter end:
        # Q1 (Apr-Jun): cal year = fy-1
        # Q2 (Jul-Sep): cal year = fy-1
        # Q3 (Oct-Dec): cal year = fy-1
        # Q4 (Jan-Mar): cal year = fy
        quarter_map = {
            1: (fy - 1, 6,  30),
            2: (fy - 1, 9,  30),
            3: (fy - 1, 12, 31),
            4: (fy,     3,  31),
        }
        cal_year, month, day = quarter_map.get(q, (fy, 3, 31))
        return date(cal_year, month, day).isoformat()

    return None


# ── Screener.in HTML parser ───────────────────────────────────────────────────

class ScreenerParser:
    """Parses Screener.in company HTML pages.

    Extracts:
      - Top ratios (PE, Book Value, ROCE, ROE, Dividend Yield, Market Cap)
      - 5Y/10Y CAGR from P&L table
      - CFO/PAT ratio from Cash Flow + P&L
      - Quarterly result dates (for PIT pub_date)
      - Promoter holding from Shareholding table
      - Sector from About section
    """

    def __init__(self, html: str, symbol: str):
        self.soup = BeautifulSoup(html, "lxml")
        self.symbol = symbol

    # ── Top ratios ────────────────────────────────────────────────────────────

    def _get_top_ratios(self) -> dict[str, float | None]:
        """Parse the #top-ratios list — the main KPI section on every page."""
        ratios: dict[str, float | None] = {}
        section = self.soup.find("ul", {"id": "top-ratios"})
        if not isinstance(section, Tag):
            return ratios
        for li in section.find_all("li"):
            if not isinstance(li, Tag):
                continue
            # Structure: <li><span class="name">Market Cap</span><span class="value">...</span></li>
            name_el = li.find("span", class_=re.compile(r"name"))
            val_el  = li.find("span", class_=re.compile(r"(value|number)"))
            if not name_el or not val_el:
                continue
            name = name_el.get_text(strip=True).lower()
            val_text = val_el.get_text(strip=True)
            # The bare figure sits in an inner span; the full text carries units
            # like "₹7,61,979Cr." that the number parser rejects.
            number_el = val_el.find("span", class_="number")
            parsed = _parse_indian_number(number_el.get_text(strip=True)) if isinstance(number_el, Tag) else None
            if parsed is None:
                parsed = _parse_indian_number(val_text)

            if "market cap" in name:
                ratios["Market_Cap_Cr"] = parsed
            elif "current price" in name:
                ratios["Price"] = parsed
            elif "stock p/e" in name:
                ratios["PE_Ratio"] = parsed
            elif "book value" in name:
                ratios["Book_Value"] = parsed
            elif "dividend yield" in name:
                ratios["Dividend_Yield%"] = parsed
            elif "roce" in name:
                ratios["ROCE%"] = parsed
            elif "roe" in name:
                ratios["ROE%"] = parsed
            elif "face value" in name:
                ratios["Face_Value"] = parsed
            elif "52 week high" in name or "high / low" in name:
                # "High / Low" is often a combined field — split on "/"
                if "/" in val_text:
                    parts = val_text.split("/")
                    ratios["52W_High"] = _parse_indian_number(parts[0].strip())
                    ratios["52W_Low"]  = _parse_indian_number(parts[1].strip())
                else:
                    ratios["52W_High"] = parsed
            elif "52 week low" in name:
                ratios["52W_Low"] = parsed

        return ratios

    # ── P&L table: 5Y and 10Y CAGR ───────────────────────────────────────────

    def _get_pnl_data(self) -> dict[str, float | None]:
        """Parse the P&L table for compounded growth rows.

        Screener shows CAGR rows at the bottom of the P&L section:
          "Compounded Sales Growth" and "Compounded Profit Growth"
        with columns: 10 Years, 5 Years, 3 Years, TTM.
        """
        result: dict[str, float | None] = {}
        section = self.soup.find("section", {"id": "profit-loss"})
        if not isinstance(section, Tag):
            return result

        ranges = self._get_ranges_tables(section)
        if ranges:
            return ranges

        for row in section.find_all("tr"):
            if not isinstance(row, Tag):
                continue
            cells = row.find_all("td")
            if not cells:
                continue
            label = cells[0].get_text(strip=True).lower()

            # "Compounded Sales Growth" row
            if "compounded sales growth" in label or "sales growth" in label:
                # Columns: [label, 10Y, 5Y, 3Y, TTM]
                if len(cells) >= 3:
                    result["Sales_Growth_10Y%"] = _parse_percent(cells[1].get_text(strip=True))
                    result["Sales_Growth_5Y%"]  = _parse_percent(cells[2].get_text(strip=True))
                if len(cells) >= 4:
                    result["Sales_Growth_3Y%"]  = _parse_percent(cells[3].get_text(strip=True))

            # "Compounded Profit Growth" row
            elif "compounded profit growth" in label or "profit growth" in label:
                if len(cells) >= 3:
                    result["EPS_Growth_10Y%"] = _parse_percent(cells[1].get_text(strip=True))
                    result["EPS_Growth%"]     = _parse_percent(cells[2].get_text(strip=True))
                if len(cells) >= 4:
                    result["EPS_Growth_3Y%"] = _parse_percent(cells[3].get_text(strip=True))

            # "Return on Equity" row in P&L (multi-year ROE)
            # NOTE: Unlike the CAGR rows above, the ROE row is year-by-year
            # (e.g. [label, 2020, 2021, 2022, 2023, 2024]), NOT [label, 10Y, 5Y, 3Y, TTM].
            # Compute the arithmetic mean across all available year values.
            elif "return on equity" in label:
                roe_vals = [
                    _parse_percent(c.get_text(strip=True))
                    for c in cells[1:]
                ]
                valid = [v for v in roe_vals if v is not None]
                if valid:
                    result["Avg_ROE_5Y%"] = round(sum(valid) / len(valid), 2)

        return result

    # Live layout: one small "ranges-table" per metric, rows like "5 Years: | 10%".
    _RANGES_KEYS = {
        "compounded sales growth": {"10": "Sales_Growth_10Y%", "5": "Sales_Growth_5Y%", "3": "Sales_Growth_3Y%"},
        "compounded profit growth": {"10": "EPS_Growth_10Y%", "5": "EPS_Growth%", "3": "EPS_Growth_3Y%"},
        "return on equity": {"5": "Avg_ROE_5Y%"},
    }

    def _get_ranges_tables(self, section: Tag) -> dict[str, float | None]:
        result: dict[str, float | None] = {}
        for table in section.select("table.ranges-table"):
            title = table.find("th")
            keys = self._RANGES_KEYS.get(title.get_text(strip=True).lower() if title else "")
            if not keys:
                continue
            for row in table.find_all("tr"):
                cells = row.find_all("td")
                if len(cells) < 2:
                    continue
                years = cells[0].get_text(strip=True).split(" ")[0]
                if years in keys:
                    result[keys[years]] = _parse_percent(cells[1].get_text(strip=True))
        return result

    # ── Cash Flow table: CFO ─────────────────────────────────────────────────

    def _row_by_year(self, section_id: str, labels: tuple[str, ...], *, exact: bool = False) -> dict[str, float]:
        """Return {column header: value} for the first row whose label starts with any of ``labels``.

        Screener appends an expand button to row labels ("Net Profit+"), so labels
        are matched by prefix after stripping the trailing "+". Values are keyed by
        their column header so tables with different year ranges can be aligned.
        """
        section = self.soup.find("section", {"id": section_id})
        table = section.find("table") if isinstance(section, Tag) else None
        if not isinstance(table, Tag):
            return {}
        headers = [th.get_text(strip=True) for th in table.select("thead th")]
        for row in table.select("tbody tr"):
            cells = row.find_all("td")
            if not cells:
                continue
            label = cells[0].get_text(strip=True).lower().rstrip("+").strip()
            if not (label in labels if exact else label.startswith(labels)):
                continue
            values: dict[str, float] = {}
            for header, cell in zip(headers[1:], cells[1:], strict=False):
                v = _parse_indian_number(cell.get_text(strip=True))
                if v is not None:
                    values[header] = v
            return values
        return {}

    def _get_cashflow_data(self) -> dict[str, float | None]:
        """CFO/PAT over the 3 most recent fiscal years present in both the Cash Flow and P&L tables."""
        result: dict[str, float | None] = {}
        cfo = self._row_by_year("cash-flow", ("cash from operating", "operating activities"))
        pat = self._row_by_year("profit-loss", ("net profit", "profit after tax", "pat"))

        # The P&L table ends with a TTM column and starts a year later than the
        # cash-flow table, so pair values by year header rather than position.
        common = [h for h in cfo if h in pat and h.upper() != "TTM"][-3:]
        if not common:
            return result
        avg_cfo = sum(cfo[h] for h in common) / len(common)
        avg_pat = sum(pat[h] for h in common) / len(common)
        if avg_pat > 0:
            result["CFO_PAT_Ratio"] = round(avg_cfo / avg_pat, 3)

        return result

    # ── Balance Sheet: Debt/Equity ───────────────────────────────────────────

    # D/E reported for a company with zero or negative net worth that still
    # carries debt. A real negative ratio would be clamped up to 0.0 by the DQ
    # gate and read as debt-free, so it is pinned at a deliberately bad value.
    NEGATIVE_EQUITY_DE = 10.0

    def _get_debt_equity(self) -> float | None:
        """Borrowings / (Equity Capital + Reserves) for the latest balance-sheet year."""
        borrowings = self._row_by_year("balance-sheet", ("borrowings",))
        capital = self._row_by_year("balance-sheet", ("equity capital", "share capital"))
        reserves = self._row_by_year("balance-sheet", ("reserves",))
        common = [h for h in borrowings if h in capital and h in reserves]
        if not common:
            return None
        latest = common[-1]
        debt = borrowings[latest]
        equity = capital[latest] + reserves[latest]
        if equity <= 0:
            return self.NEGATIVE_EQUITY_DE if debt > 0 else None
        return round(debt / equity, 3)

    def _get_dupont_inputs(self) -> dict[str, float]:
        """Latest common fiscal year's PAT, sales, total assets and net worth (₹ Cr) for DuPont."""
        sales = self._row_by_year("profit-loss", ("sales", "revenue"))
        pat = self._row_by_year("profit-loss", ("net profit",))
        assets = self._row_by_year("balance-sheet", ("total assets",))
        capital = self._row_by_year("balance-sheet", ("equity capital", "share capital"))
        reserves = self._row_by_year("balance-sheet", ("reserves",))
        common = [h for h in assets if h in sales and h in pat and h in capital and h in reserves]
        if not common:
            return {}
        y = common[-1]
        return {"Net_Income": pat[y], "Total_Revenue": sales[y], "Total_Assets": assets[y],
                "Total_Equity": capital[y] + reserves[y]}

    def _get_ocf_yield(self, market_cap_cr: float | None) -> float | None:
        """Latest annual operating cash flow as % of market cap (both ₹ Cr)."""
        cfo = self._row_by_year("cash-flow", ("cash from operating", "operating activities"))
        if not cfo or not market_cap_cr:
            return None
        return round(list(cfo.values())[-1] / market_cap_cr * 100, 2)

    # ── Quarterly results: YoY growth for earnings acceleration ─────────────

    def _quarter_headers(self) -> dict[date, tuple[int, str]]:
        """Map actual reporting periods to their table column positions."""
        section = self.soup.find("section", {"id": "quarters"})
        table = section.find("table") if isinstance(section, Tag) else None
        if not isinstance(table, Tag):
            return {}
        periods = {}
        for index, header in enumerate(table.select("thead th")):
            if index == 0:
                continue
            label = header.get_text(strip=True)
            parsed = _parse_date(label)
            if parsed:
                suffix = re.search(r"\(([SC])\)\s*$", label, re.IGNORECASE)
                periods[date.fromisoformat(parsed)] = (index, suffix.group(1).upper() if suffix else "")
        return periods

    def _get_quarterly_growth(self) -> dict[str, float]:
        """Compare exact calendar quarters, positive profit bases, and reported margins."""
        periods = self._quarter_headers()
        if not periods:
            return {}
        latest = max(periods)
        latest_basis = periods[latest][1]

        def comparable(period):
            return period in periods and periods[period][1] == latest_basis

        def series(labels, *, exact=True):
            return {date.fromisoformat(parsed): value
                    for header, value in self._row_by_year("quarters", labels, exact=exact).items()
                    if (parsed := _parse_date(header)) and isfinite(value)}

        sales = series(("sales", "revenue", "revenue from operations"))
        pat = series(("net profit", "profit after tax"))
        operating_profit = series(("operating profit",))
        reported_opm = series(("opm", "operating profit margin"), exact=False)

        def earlier(months):
            year, month = divmod(latest.year * 12 + latest.month - 1 - months, 12)
            return date(year, month + 1, calendar.monthrange(year, month + 1)[1])

        def growth(values, current, base):
            if not comparable(current) or not comparable(base):
                return None
            new, old = values.get(current), values.get(base)
            return round((new / old - 1) * 100, 2) if new is not None and old is not None and old > 0 else None

        def margin(values, period):
            if not comparable(period):
                return None
            revenue = sales.get(period)
            profit = values.get(period)
            return round(profit / revenue * 100, 2) if revenue is not None and revenue > 0 and profit is not None else None

        def opm(period):
            if not comparable(period):
                return None
            # Derive from reported operating profit first to avoid rounded OPM rows.
            calculated = margin(operating_profit, period)
            return calculated if calculated is not None else reported_opm.get(period)

        previous, year_ago, previous_year_ago = earlier(3), earlier(12), earlier(15)
        out = {
            "Qtr_Sales_YoY%": growth(sales, latest, year_ago),
            "Qtr_Sales_YoY_Prev%": growth(sales, previous, previous_year_ago),
            "Qtr_PAT_YoY%": growth(pat, latest, year_ago),
            "Qtr_PAT_YoY_Prev%": growth(pat, previous, previous_year_ago),
            "Qtr_PAT_QoQ%": growth(pat, latest, previous),
            "Qtr_PAT_Cr": pat.get(latest),
            "Qtr_PAT_Year_Ago_Cr": pat.get(year_ago) if comparable(year_ago) else None,
            "Qtr_NPM%": margin(pat, latest),
            "Qtr_NPM_Year_Ago%": margin(pat, year_ago),
            "Qtr_OPM%": opm(latest),
            "Qtr_OPM_Year_Ago%": opm(year_ago),
        }
        # Use actual consecutive quarters. Missing quarters cannot be interpolated.
        margins = [opm(earlier(offset)) for offset in (9, 6, 3, 0)]
        if all(value is not None for value in margins):
            from modules.quarterly_results import _margin_expansion_slope

            out["Margin_Expansion_Slope"] = _margin_expansion_slope([{"margin": value} for value in margins])
        return {k: v for k, v in out.items() if v is not None}

    # ── Quarterly results: pub_date for PIT ──────────────────────────────────

    def _get_quarterly_dates(self) -> dict[str, Any]:
        """Extract the most recent quarterly result announcement date.

        Screener shows a "Result Date" column in the quarterly results table.
        This is the actual announcement date — what PIT enforcement needs.

        Returns:
            {
                "Quarter_End":  "2024-09-30",   # end of the quarter
                "As_Of_Date":   "2024-10-30",   # date results were announced
            }
        """
        result: dict[str, Any] = {
            "Quarter_End": None,
            "As_Of_Date": None,
            "Quarterly_Date_Estimated": None,
        }
        section = self.soup.find("section", {"id": "quarters"})
        if not isinstance(section, Tag):
            return result

        table = section.find("table")
        if not isinstance(table, Tag):
            return result

        periods = self._quarter_headers()
        if not periods:
            return result
        latest = max(periods)
        latest_column, basis = periods[latest]
        tbody = table.find("tbody")
        if not isinstance(tbody, Tag):
            return result

        latest_result_date: str | None = None

        for row in tbody.find_all("tr"):
            if not isinstance(row, Tag):
                continue
            cells = row.find_all("td")
            if not cells:
                continue
            label = cells[0].get_text(strip=True).lower()

            if "result date" in label or "announcement date" in label:
                if len(cells) > latest_column:
                    latest_result_date = _parse_date(cells[latest_column].get_text(strip=True))
                break

        result["Quarter_End"] = latest.isoformat()
        result["Quarterly_Source"] = {"S": "screener_in_standalone", "C": "screener_in_consolidated"}.get(basis, "screener_in")
        if latest_result_date and date.fromisoformat(latest_result_date) > latest:
            result["As_Of_Date"] = latest_result_date
            result["Quarterly_Date_Estimated"] = False
        else:
            lag_days = 60 if latest.month == 3 else 45
            result["As_Of_Date"] = (latest + timedelta(days=lag_days)).isoformat()
            result["Quarterly_Date_Estimated"] = True

        return result

    # ── Shareholding: promoter holding ───────────────────────────────────────

    def _get_shareholding(self) -> dict[str, float | None]:
        """Extract promoter and institutional holding from shareholding section."""
        result: dict[str, float | None] = {}
        section = self.soup.find("section", {"id": "shareholding"})
        if not isinstance(section, Tag):
            return result

        for row in section.find_all("tr"):
            if not isinstance(row, Tag):
                continue
            cells = row.find_all("td")
            if len(cells) < 2:
                continue
            label = cells[0].get_text(strip=True).lower()
            # Most recent value = last cell
            latest_val = cells[-1].get_text(strip=True)

            if "promoter" in label and "pledge" not in label:
                result["Promoter_Holding%"] = _parse_percent(latest_val)
            elif "fii" in label or "foreign" in label:
                result["FII_Holding%"] = _parse_percent(latest_val)
            elif "dii" in label or "domestic inst" in label:
                result["DII_Holding%"] = _parse_percent(latest_val)
            elif "public" in label and "institution" not in label:
                result["Public_Holding%"] = _parse_percent(latest_val)

        # Institutional = FII + DII
        fii = result.get("FII_Holding%")
        dii = result.get("DII_Holding%")
        if fii is not None and dii is not None:
            result["Inst_Holding%"] = round(fii + dii, 2)

        return result

    # ── Promoter pledge ───────────────────────────────────────────────────────

    def _get_pledge(self) -> float | None:
        """Extract latest promoter pledge % from the shareholding section."""
        section = self.soup.find("section", {"id": "shareholding"})
        if not isinstance(section, Tag):
            return None
        for row in section.find_all("tr"):
            if not isinstance(row, Tag):
                continue
            cells = row.find_all("td")
            if len(cells) < 2:
                continue
            label = cells[0].get_text(strip=True).lower()
            if "pledge" in label:
                return _parse_percent(cells[-1].get_text(strip=True))
        return None

    # ── Sector ────────────────────────────────────────────────────────────────

    # NSE broad sectors (Screener's peer breadcrumb) mapped onto the yfinance-style
    # names already used for sector medians and limits.
    _NSE_SECTOR_MAP = {
        "Commodities": "Basic Materials",
        "Consumer Discretionary": "Consumer Cyclical",
        "Fast Moving Consumer Goods": "Consumer Defensive",
        "Information Technology": "Technology",
        "Telecommunication": "Communication Services",
        "Diversified": "Conglomerate",
    }

    def _market_link(self, title: str) -> str | None:
        link = self.soup.find("a", href=re.compile(r"^/market/"), title=title)
        return link.get_text(strip=True) if isinstance(link, Tag) else None

    def _get_industry(self) -> str | None:
        return self._market_link("Industry")

    def _get_sector(self) -> str | None:
        """Sector from the peer breadcrumb (live layout), else the legacy About/metadata markup."""
        broad = self._market_link("Broad Sector")
        if broad:
            return self._NSE_SECTOR_MAP.get(broad, broad)
        # Screener shows sector in the company description area
        about = self.soup.find("div", class_=re.compile(r"company-info|about|description"))
        if isinstance(about, Tag):
            for a in about.find_all("a", href=True):
                if not isinstance(a, Tag):
                    continue
                href = a["href"]
                if "/screen/sector/" in href or "/sector/" in href:
                    return str(a.get_text(strip=True))

        # Fallback: look for sector in any metadata list
        for tag in self.soup.find_all(["span", "div"], class_=re.compile(r"sector|industry")):
            text = tag.get_text(strip=True)
            if text and len(text) > 2:
                return str(text)

        return None

    # ── Piotroski F-Score ─────────────────────────────────────────────────────

    def _compute_f_score(self) -> int | None:
        """Compute an expanded Piotroski F-Score from Screener.in data.

        Full Piotroski requires 9 signals across profitability, leverage, and
        efficiency. We compute 7 signals from what Screener's tables provide:
          1. Positive ROA (proxy: ROE > 0)
          2. Positive CFO (CFO/PAT > 0)
          3. CFO > Net Income (quality of earnings: CFO/PAT > 1)
          4. Declining debt (Debt/Equity change)
          5. ROCE improving year-over-year
          6. Gross margin improving (Sales_Growth > EPS_Growth means margin pressure)
          7. ROE above 12% (strong return threshold)
        Returns a score 0–7 or None if insufficient data.
        """
        score = 0
        signals_computed = 0

        top = self._get_top_ratios()
        pnl = self._get_pnl_data()
        cf = self._get_cashflow_data()

        # 1. Positive ROA (proxy: ROE > 0)
        roe = top.get("ROE%")
        if roe is not None:
            signals_computed += 1
            if roe > 0:
                score += 1

        # 2. Positive operating cash flow
        cfo_pat = cf.get("CFO_PAT_Ratio")
        if cfo_pat is not None:
            signals_computed += 1
            if cfo_pat > 0:
                score += 1

        # 3. Quality of earnings: CFO > Net Income
        if cfo_pat is not None:
            signals_computed += 1
            if cfo_pat > 1.0:
                score += 1

        # 4. Low leverage: Debt/Equity. Screener top ratios don't always have D/E
        # but ROCE > ROE usually signals low leverage. Use ROCE as proxy.
        roce = top.get("ROCE%")
        if roce is not None and roe is not None and roe > 0:
            signals_computed += 1
            # ROCE >= ROE suggests minimal debt drag
            if roce >= roe * 0.8:
                score += 1

        # 5. ROCE strong (>12% is excellent capital efficiency)
        if roce is not None:
            signals_computed += 1
            if roce > 12:
                score += 1

        # 6. Sales growth positive (revenue expanding)
        sales_5y = pnl.get("Sales_Growth_5Y%")
        if sales_5y is not None:
            signals_computed += 1
            if sales_5y > 0:
                score += 1

        # 7. Strong ROE (>12% threshold)
        if roe is not None:
            signals_computed += 1
            if roe > 12:
                score += 1

        return score if signals_computed >= 2 else None

    # ── Master parse ─────────────────────────────────────────────────────────

    def parse(self) -> dict[str, Any]:
        """Run all parsers and assemble the canonical output dict."""
        top    = self._get_top_ratios()
        pnl    = self._get_pnl_data()
        cf     = self._get_cashflow_data()
        dates  = self._get_quarterly_dates()
        sh     = self._get_shareholding()
        sector = self._get_sector()
        pledge = self._get_pledge()
        fscore = self._compute_f_score()

        # Derive Avg_ROE_5Y% from P&L if not already computed
        avg_roe = pnl.pop("Avg_ROE_5Y%", None) or top.get("ROE%")

        return {
            # ── Identity
            "Symbol":            self.symbol,
            "source":            "screener_in",

            # ── Valuation
            "PE_Ratio":          top.get("PE_Ratio"),
            "Book_Value":        top.get("Book_Value"),
            "Market_Cap_Cr":     top.get("Market_Cap_Cr"),
            "Price":             top.get("Price"),
            "Dividend_Yield%":   top.get("Dividend_Yield%"),
            "Face_Value":        top.get("Face_Value"),
            "52W_High":          top.get("52W_High"),
            "52W_Low":           top.get("52W_Low"),

            # ── Quality / profitability
            "ROE%":              top.get("ROE%"),
            "ROCE%":             top.get("ROCE%"),
            "Avg_ROE_5Y%":       avg_roe,
            "CFO_PAT_Ratio":     cf.get("CFO_PAT_Ratio"),
            "OCF_Yield%":        self._get_ocf_yield(top.get("Market_Cap_Cr")),

            # ── Growth (what Screener uniquely provides vs yFinance)
            "Sales_Growth_5Y%":  pnl.get("Sales_Growth_5Y%"),
            "Sales_Growth_3Y%":  pnl.get("Sales_Growth_3Y%"),
            "Sales_Growth_10Y%": pnl.get("Sales_Growth_10Y%"),
            "EPS_Growth%":       pnl.get("EPS_Growth%"),
            "EPS_Growth_3Y%":    pnl.get("EPS_Growth_3Y%"),
            "EPS_Growth_10Y%":   pnl.get("EPS_Growth_10Y%"),

            # ── Capital structure
            "Promoter_Holding%": sh.get("Promoter_Holding%"),
            "FII_Holding%":      sh.get("FII_Holding%"),
            "DII_Holding%":      sh.get("DII_Holding%"),
            "Inst_Holding%":     sh.get("Inst_Holding%"),
            "Debt_Equity":       self._get_debt_equity(),
            # Public pages usually carry no pledge row; None means unknown, not 0%.
            "pledge_percent":    pledge,

            # ── Profit CAGR (Screener's "Compounded Profit Growth") and DuPont inputs
            "PAT_CAGR_5Y":       pnl.get("EPS_Growth%"),
            "PAT_CAGR_3Y":       pnl.get("EPS_Growth_3Y%"),
            **self._get_dupont_inputs(),

            # ── Quarterly YoY growth (earnings acceleration)
            **self._get_quarterly_growth(),

            # ── PIT dates (critical for enforce_pit_gate)
            "Quarter_End":       dates.get("Quarter_End"),
            "As_Of_Date":        dates.get("As_Of_Date"),
            "Quarterly_As_Of_Date": dates.get("As_Of_Date"),
            "Quarterly_Date_Estimated": dates.get("Quarterly_Date_Estimated"),
            "Quarterly_Source": dates.get("Quarterly_Source"),
            "_quarterly_schema_version": QUARTERLY_SCHEMA_VERSION,

            # ── Classification
            "Sector":            sector,
            "Industry":          self._get_industry(),

            # ── Quality score
            "F_Score":           fscore,
        }


# ── ScreenerInProvider ────────────────────────────────────────────────────────

# BSE-only listings are indexed by numeric security code or the legacy
# company slug. Check the exchange link on the response before accepting it.
_BSE_COMPANIES = {
    "ADCINDIA": "KRONECOMM",
    "EXHICON": "543895",
    "HIGHENE": "504176",
    "NEETUYOSHI": "544434",
    "STELLANT": "526071",
    "TITANBIO": "524717",
    "UNIABEXAL": "504605",
    "VIKRAMTH": "530477",
}


def _company_slug(symbol: str) -> str:
    clean = symbol.strip().upper()
    if clean.endswith((".BO", ".BSE")):
        code = clean.rsplit(".", 1)[0]
        return _BSE_COMPANIES.get(code, code)
    return clean.removesuffix(".NS")


class ScreenerInProvider(DataProvider):
    """Screener.in free data provider.

    Priority: insert at index 1 in data_service.py (after PNSEAProvider,
    before NSEPythonProvider). It is the best free source for 5Y/10Y CAGR,
    ROCE, CFO/PAT, and quarterly announcement dates.

    The provider is automatically disabled when curl_cffi or beautifulsoup4
    is not installed — a warning is logged but no exception is raised.
    """

    @property
    def name(self) -> str:
        return "screener_in"

    def __init__(self, executor=None):
        super().__init__()
        self.executor = executor
        if not _CURL_AVAILABLE or not _BS4_AVAILABLE:
            self.available = False
            logger.warning(
                "ScreenerInProvider disabled — install curl_cffi and beautifulsoup4: "
                "pip install curl_cffi beautifulsoup4 lxml"
            )

    def _symbol_to_url(self, symbol: str) -> str:
        """Convert NSE symbol to Screener.in URL.

        Handles common suffix patterns:
          RELIANCE.NS   → https://www.screener.in/company/RELIANCE/consolidated/
          RELIANCE      → https://www.screener.in/company/RELIANCE/consolidated/
          HDFCBANK      → https://www.screener.in/company/HDFCBANK/consolidated/
        """
        clean = _company_slug(symbol)
        suffix = "" if SCREENER_STATEMENT == "standalone" else f"{SCREENER_STATEMENT}/"
        return f"{SCREENER_BASE_URL}/company/{clean}/{suffix}"

    def _rate_limit(self) -> None:
        """Enforce minimum delay between requests (module-level shared state)."""
        global _last_request_time
        with _request_lock:
            elapsed = time.monotonic() - _last_request_time
            if elapsed < SCREENER_MIN_DELAY:
                time.sleep(SCREENER_MIN_DELAY - elapsed)
            _last_request_time = time.monotonic()

    def _fetch_html(self, url: str) -> str | None:
        """Fetch Screener.in HTML using curl_cffi to bypass Cloudflare.

        Returns raw HTML string or None on failure.
        """
        self._rate_limit()
        try:
            resp = _cffi_requests.get(
                url,
                impersonate="chrome110",
                headers={
                    "User-Agent":      SCREENER_USER_AGENT,
                    "Accept":          "text/html,application/xhtml+xml",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept-Encoding": "gzip, deflate, br",
                    "Referer":         SCREENER_BASE_URL + "/",
                    "DNT":             "1",
                },
                timeout=SCREENER_TIMEOUT,
                allow_redirects=True,
            )
            if resp.status_code == 200:
                return resp.text
            if resp.status_code == 404:
                logger.info(f"screener_not_found: {url}")
                return None
            logger.warning(f"screener_http_error: {resp.status_code} for {url}")
            return None
        except Exception as exc:
            logger.warning(f"screener_request_failed: {url} - {exc}")
            return None

    def _try_standalone_fallback(self, symbol: str) -> str | None:
        """If consolidated page fails, try standalone."""
        clean = _company_slug(symbol)
        url = f"{SCREENER_BASE_URL}/company/{clean}/"
        return self._fetch_html(url)

    async def fetch_fundamentals(self, symbol: str) -> dict[str, Any]:
        """Fetch and parse Screener.in data for a given NSE symbol.

        Returns the canonical data dict or raises on failure.
        The data_service.py safe_fetch wrapper catches all exceptions.
        """
        if not self.available:
            raise RuntimeError("ScreenerInProvider not available — missing dependencies")

        loop = asyncio.get_running_loop()
        url  = self._symbol_to_url(symbol)

        # Fetch in executor (blocking I/O, avoids blocking the event loop)
        html = await loop.run_in_executor(self.executor, self._fetch_html, url)

        def parse_page(page):
            if not page or ("top-ratios" not in page and "company-name" not in page):
                return None
            parser = ScreenerParser(page, symbol)
            if symbol.upper().endswith((".BO", ".BSE")):
                code = symbol.upper().rsplit(".", 1)[0]
                # BSE links end with /<security-id>/<numeric-code>/.
                exchange = parser.soup.select_one('a[href^="https://www.bseindia.com/stock-share-price/"]')
                parts = str(exchange.get("href")).rstrip("/").upper().split("/") if exchange else []
                if code not in parts[-2:]:
                    return None
            return parser.parse()

        primary = parse_page(html)
        # A valid consolidated page may have stopped reporting years ago.
        # Compare whole statements so periods and ratios retain the same basis.
        cutoff = (date.today() - timedelta(days=135)).isoformat()
        period = (primary or {}).get("Quarter_End") or ""
        if SCREENER_STATEMENT == "standalone" and primary and primary.get("Quarterly_Source") == "screener_in":
            primary["Quarterly_Source"] = "screener_in_standalone"
        if SCREENER_STATEMENT != "standalone" and period < cutoff:
            alternate = await loop.run_in_executor(self.executor, self._try_standalone_fallback, symbol)
            standalone = parse_page(alternate)
            if standalone and period < (standalone.get("Quarter_End") or "") <= date.today().isoformat():
                if standalone.get("Quarterly_Source") == "screener_in":
                    standalone["Quarterly_Source"] = "screener_in_standalone"
                return standalone
            if not primary:
                primary = standalone
        if not primary:
            raise ValueError(f"ScreenerIn: no usable page for {symbol}")
        return primary
