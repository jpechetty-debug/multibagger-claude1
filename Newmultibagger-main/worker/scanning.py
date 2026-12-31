"""Shared scan execution and atomic aggregation for local and Celery workers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import config
from core.observability.logger import get_logger
from db.date_utils import strict_normalize_date
from modules.symbol_utils import active_scan_symbols, canonical_symbol
from worker import jobs
from worker.redis_cache import cache

logger = get_logger("sovereign.scanning")


def normalize_regime(value) -> str:
    regime = " ".join(str(value or "SIDEWAYS").strip().upper().split())
    aliases = {
        "BULLISH": "BULL", "BULL MARKET": "BULL",
        "BEARISH": "BEAR", "BEAR MARKET": "BEAR",
        "NEUTRAL": "SIDEWAYS", "BALANCED": "SIDEWAYS", "UNKNOWN": "SIDEWAYS",
        "VOLATILE": "SIDEWAYS", "VOL": "SIDEWAYS",
    }
    return aliases.get(regime, regime) or "SIDEWAYS"


def _json_payload(value):
    """Normalize the provider's scalar/container types for hashing and Celery."""
    from modules.data_layer.data_utils import _json_safe_clean

    def default(obj):
        if hasattr(obj, "isoformat"):
            return obj.isoformat()
        if hasattr(obj, "item"):
            return obj.item()
        return str(obj)

    return json.loads(json.dumps(_json_safe_clean(value), default=default, allow_nan=False))


def scoring_version() -> str:
    metadata = {
        "model": config.MODEL_VERSION,
        "commit": config.get_git_hash(),
        "weights": config.SCORING_WEIGHTS,
        "fundamental_age": config.MAX_FUNDAMENTAL_AGE_DAYS,
        "stale_warning": config.STALE_DATA_WARNING_DAYS,
        "revision": os.getenv("SCORING_CACHE_VERSION", "2"),
    }
    digest = hashlib.sha256(json.dumps(metadata, sort_keys=True).encode())
    # Include the installed scoring source, even for a local uncommitted
    # change or a container image without Git metadata.
    root = Path(__file__).resolve().parents[1]
    paths = sorted((root / "modules" / "scoring").glob("*.py"))
    paths += [root / "research" / "conviction_engine.py", root / "modules" / "data_layer" / "dq_gates.py"]
    for path in paths:
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _observation_day():
    return datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()


def _validate_dates(stock: dict):
    from modules.pit_auditor import enforce_pit_gate

    capture = _observation_day()
    source = strict_normalize_date(stock["As_Of_Date"]) if stock.get("As_Of_Date") is not None else capture
    if source > capture:
        raise ValueError("Fundamental availability date is after capture date")
    if stock.get("Quarter_End") is not None:
        report = strict_normalize_date(stock["Quarter_End"])
        enforce_pit_gate(source, report, symbol=stock["Symbol"], lag_days=60 if report[5:7] == "03" else 45)


def _score_payload(symbol: str, stock: dict, regime: str, version: str) -> dict:
    from modules.scoring import calculate_institutional_score
    from scripts.internal.screener import _merge_data_quality_flags, rating_for_score

    stock = _json_payload(stock)
    stock["Symbol"] = symbol
    _validate_dates(stock)
    price = float(stock.get("Price") or 0)
    if not math.isfinite(price) or price <= 0:
        raise ValueError("Missing or invalid stock price")
    regime = normalize_regime(regime)
    # Fetch first, then fingerprint actual scoring inputs. A new filing,
    # quote, trading day or config revision must bypass previous scores.
    snapshot = hashlib.sha256(json.dumps(
        {"day": _observation_day(), "data": stock}, sort_keys=True, allow_nan=False,
    ).encode()).hexdigest()
    cached = cache.get_stock_score(symbol, regime=regime, snapshot_id=snapshot, scoring_version=version)
    payload = cached if cached is not None else _json_payload(calculate_institutional_score(stock, market_regime=regime))
    score = float(payload["total_score"])
    if not math.isfinite(score) or not 0 <= score <= 100:
        raise ValueError("Scoring engine returned an invalid score")
    if cached is None:
        cache.cache_stock_score(
            symbol, payload, regime=regime, snapshot_id=snapshot, scoring_version=version,
            ttl=max(1, int(os.getenv("SCORE_CACHE_TTL_SECONDS", "300"))),
        )
    stock.update({
        "Score": score,
        "Rating": rating_for_score(score, stock.get("Value_Gap%")),
        "Data_Confidence": payload.get("data_confidence", 0),
        "Data_Quality_Flags": _merge_data_quality_flags(
            stock.get("Data_Quality_Flags") or "", payload.get("data_quality_flags", []),
        ),
        "Conviction_Score": payload.get("conviction_score", 0),
        "Conviction_Boost": payload.get("conviction_boost", 0),
        "Institutional_Interest": payload.get("institutional_interest", False),
        "Super_Investors": payload.get("super_investors", ""),
        "factor_penalties": payload.get("factor_penalties", []),
        "symbol": symbol, "score": score, "price": price,
        "sector": stock.get("Sector"), "pe_ratio": stock.get("PE_Ratio"), "roe": stock.get("ROE%"),
        "data_quality": stock.get("Data_Quality", payload.get("data_confidence", 0)),
        "regime": regime, "snapshot_id": snapshot, "scoring_version": version,
        "cached": cached is not None, "scanned_at": datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(),
    })
    return _json_payload(stock)


async def scan_stock(symbol: str, regime: str, version: str, manager) -> dict:
    """Fetch and score exactly one symbol; provider failures are explicit."""
    from scripts.internal.screener import get_stock_data

    stock = await get_stock_data(symbol, dm=manager, include_quarterly=False)
    if not stock or stock.get("_fetch_error"):
        reason = (stock or {}).get("_fetch_error") or "No data available"
        if reason == "fetch_exception" and stock.get("_fetch_error_detail"):
            reason = f"{reason}: {stock['_fetch_error_detail']}"
        return {"symbol": symbol, "error": reason}
    result = await asyncio.to_thread(_score_payload, symbol, stock, regime, version)
    if not stock.get("Pledge_Source") and hasattr(manager, "async_fetch_pledge"):
        from modules.field_names import FIELD_MAPPING
        from modules.pick_selection import evaluate_pick

        record = {FIELD_MAPPING.get(key, key): value for key, value in result.items()}
        record["updated_at"] = _observation_day()
        decision = evaluate_pick(record, datetime.now(ZoneInfo("Asia/Kolkata")).date())
        if decision["pick_status"] == "WATCH":
            evidence = await manager.async_fetch_pledge(symbol, allow_filing=True)
            if evidence:
                result = await asyncio.to_thread(_score_payload, symbol, {**stock, **evidence}, regime, version)
    return result


def prepare_market_data():
    """Refresh shared price and pledge evidence once before fan-out."""
    from modules.adapters.bhavcopy_history import update_cache
    from modules.data_layer.data_service import DataManager

    try:
        update_cache()
    except Exception as exc:
        logger.warning("scan.history_refresh_failed", error=str(exc))

    async def warm_pledges():
        async with DataManager(max_concurrency=1) as manager:
            await manager.async_fetch_pledge("RELIANCE.NS")

    try:
        asyncio.run(warm_pledges())
    except Exception as exc:
        logger.warning("scan.pledge_refresh_failed", error=str(exc))


def scan_plan(regime: str | None = None):
    symbols = active_scan_symbols()
    chosen = regime or config.FORCED_REGIME or (cache.get_regime() or {}).get("regime")
    if not chosen:
        try:
            from modules.data_layer.data_service import MarketDataProvider

            detected = MarketDataProvider().get_market_regime()
            cache.cache_regime(detected)
            chosen = detected.get("regime")
        except Exception as exc:
            logger.warning("scan.regime_unavailable", error=str(exc))
    if not symbols:
        raise ValueError("Scan universe is empty")
    return symbols, normalize_regime(chosen), scoring_version()


def record_outcome(job_id: str | None, result: dict):
    error = result.get("error")
    if job_id:
        jobs.record_item(job_id, result["symbol"], str(error) if error else None)
    outcome = "error" if error else "cached" if result.get("cached") else "success"
    try:
        from monitoring.metrics import record_scan_result

        record_scan_result(outcome, score=result.get("score"), dq=result.get("data_quality"))
    except Exception as exc:
        logger.warning("scan.metric_failed", error=str(exc))


def finalize_scan(results: list[dict], job_id: str, regime: str, total: int) -> dict:
    """Persist one completed batch. A duplicate callback cannot save it again."""
    if len(results) != total:
        raise RuntimeError(f"Scan returned {len(results)} outcomes for {total} symbols")
    if len({r.get("symbol") for r in results if isinstance(r, dict) and r.get("symbol")}) != total:
        raise RuntimeError("Scan returned missing or duplicate symbol outcomes")
    successful = [r for r in results if isinstance(r, dict) and "error" not in r]
    failed = total - len(successful)
    if not successful:
        raise RuntimeError("No stock was successfully scored; previous results retained")
    if not jobs.claim_finalization(job_id):
        job = jobs.get_job(job_id)
        if job and job["status"] in {"completed", "partial"}:
            return job["result"]
        if job and job["status"] == "finalizing":
            return {"status": "finalizing", "task_id": job_id}
        raise RuntimeError("Scan job is no longer available for persistence")
    try:
        import pandas as pd

        from db.repository import save_multibaggers

        # Never replace the whole current universe when some providers failed.
        # Phase 1 commits successful picks and PIT history atomically.
        save_multibaggers(pd.DataFrame(successful), replace_existing=False)
        summary = {"total": total, "success": len(successful), "failed": failed,
                   "persisted": len(successful), "regime": regime}
        jobs.finish_job(job_id, summary, partial=bool(failed))
        return summary
    except Exception as exc:
        jobs.finish_job(job_id, error=str(exc) or type(exc).__name__)
        raise


def run_full_scan_local(job_id: str, regime: str | None = None, *, refresh_targets: list[str] | None = None):
    """The local task bus runs this blocking coordinator on its own thread."""
    from modules.data_layer.data_service import DataManager
    from monitoring.metrics import set_regime, timed_scan

    symbols, chosen, version = scan_plan(regime)
    if refresh_targets is not None:
        active = set(symbols)
        symbols = [symbol for symbol in refresh_targets if symbol in active]
        if not symbols:
            raise ValueError("No active refresh targets")
    jobs.set_scan_plan(job_id, len(symbols), chosen)
    set_regime(chosen)
    concurrency = max(1, int(os.getenv("LOCAL_SCAN_CONCURRENCY", "4")))
    if refresh_targets is not None:
        concurrency = min(concurrency, 2)
    prepare_market_data()

    async def collect():
        results = []
        async with DataManager(max_concurrency=concurrency) as manager:
            if refresh_targets is not None:
                manager.force_fundamental_refresh = True

            async def process(symbol):
                try:
                    result = await scan_stock(symbol, chosen, version, manager)
                    if refresh_targets is not None and "error" not in result:
                        from worker.auto_refresh import verify_refresh

                        if result.get("symbol") != symbol or result.get("Symbol") != symbol:
                            raise ValueError("Refresh provider returned another symbol")
                        await asyncio.to_thread(verify_refresh, result)
                except Exception as exc:
                    result = {"symbol": symbol, "error": str(exc) or type(exc).__name__}
                record_outcome(job_id, result)
                return result

            for offset in range(0, len(symbols), concurrency):
                job = jobs.get_job(job_id)
                if not job or job["status"] != "running":
                    raise RuntimeError("Scan canceled or expired")
                results.extend(await asyncio.gather(*(
                    process(symbol) for symbol in symbols[offset:offset + concurrency]
                )))
        return results

    with timed_scan():
        outcomes = asyncio.run(collect())
        return finalize_scan(outcomes, job_id, chosen, len(symbols))
