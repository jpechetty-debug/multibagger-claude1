from datetime import date

from modules.adapters.nse_pledge import parse_bulk, parse_filing_encumbrance, verified_pledge


TODAY = date(2026, 12, 22)
LISTING = "SYMBOL,NAME OF COMPANY,SERIES\nABC,ABC Limited,EQ\nXYZ,XYZ Limited,EQ\n"


def test_bulk_pledge_uses_explicit_counts_and_preserves_unknown():
    row = {"comName": "ABC Limited", "shp": "30-Sep-2026", "broadcastDt": "21-Dec-2026 16:30:00",
           "totPromoterShares": "0", "totPromoterHolding": "100000", "percPromoterShares": "0.00"}
    evidence = parse_bulk(LISTING, {"data": [row]}, TODAY)
    assert evidence["ABC"]["Pledge_Pct"] == 0
    assert "XYZ" not in evidence
    assert not parse_bulk(LISTING, {"data": [{**row, "totPromoterShares": None}]}, TODAY)
    assert not parse_bulk(LISTING, {"data": [{**row, "shp": "30-Jun-2026"}]}, TODAY)
    assert not parse_bulk(LISTING, {"data": [{**row, "broadcastDt": "23-Dec-2026 16:30:00"}]}, TODAY)
    tiny_pledge = parse_bulk(LISTING, {"data": [{**row, "totPromoterShares": "1"}]}, TODAY)
    assert tiny_pledge["ABC"]["Pledge_Pct"] > 0


def test_xbrl_requires_explicit_promoter_group_answers():
    tags = [f"WhetherAnySharesHeldByPromotersAreEncumbered{k}ForPromoterAndPromoterGroup"
            for k in ("UnderPledged", "UnderNonDisposalUndertaking", "OtherThanByWayOfPledgeOrNDU")]
    body = "".join(f'<{tag} contextRef="MainI">false</{tag}>' for tag in tags)
    assert parse_filing_encumbrance(f"<xbrl>{body}</xbrl>".encode()) == 0
    assert parse_filing_encumbrance(b"<xbrl/>") is None
    positive = body.replace('false', 'true', 1)
    assert parse_filing_encumbrance(f"<xbrl>{positive}</xbrl>".encode()) is None
    context = 'contextRef="ShareholdingOfPromoterAndPromoterGroup_ContextI"'
    facts = ''.join(f'<{tag} {context}>{value}</{tag}>' for tag, value in (
        ('NumberOfSharesEncumbered', 25), ('NumberOfShares', 100),
        ('EncumberedSharesHeldAsPercentageOfTotalNumberOfShares', 0.25)))
    assert parse_filing_encumbrance(f"<xbrl>{positive}{facts}</xbrl>".encode()) == 25


def test_legacy_or_stale_pledge_cannot_verify_zero():
    record = {"pledge_pct": 0, "pledge_source": "nse_pledge_disclosure",
              "pledge_report_date": "2026-09-30", "pledge_published_date": "2026-10-21"}
    assert verified_pledge(record, TODAY) == 0
    assert verified_pledge({**record, "pledge_source": None}, TODAY) is None
    assert verified_pledge({**record, "pledge_report_date": "2026-06-30"}, TODAY) is None


def test_benchmark_uses_the_exact_dates_of_the_stock(monkeypatch):
    from scripts.internal.screener import get_benchmark_return

    start, end = date(2026, 6, 21), date(2026, 12, 21)
    closes = {start: 24000, end: 25200}
    monkeypatch.setattr("modules.adapters.bhavcopy_history.nifty_close", closes.get)
    assert round(get_benchmark_return(start, end), 2) == 5.0
