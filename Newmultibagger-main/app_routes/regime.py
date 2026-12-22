from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException

import config
import modules.data_service as market_data_module
from core.observability.logger import get_logger
from modules.cache import (
    _cache_invalidate,
    _cache_set,
    regime_cache,
    regime_cache_lock,
)
from modules.connections import _run_blocking

runtime_logger = get_logger("sovereign.runtime")
from app_routes.contracts import RegimeStatusResponse  # noqa: E402

router = APIRouter()
_REGIME_IO_TIMEOUT_SECONDS = 5.0

_FORCE_REGIME_MAP = {
    "0": "BEAR",
    "1": "BULL",
    "2": "SIDEWAYS",
    "AUTO": None,
    "NONE": None,
    "BEAR": "BEAR",
    "BEARISH": "BEAR",
    "BULL": "BULL",
    "BULLISH": "BULL",
    "VOLATILE": "SIDEWAYS",
    "SIDEWAYS": "SIDEWAYS",
    "VOL": "SIDEWAYS",
}


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return float(default)
    return parsed if parsed == parsed else float(default)


def _normalize_regime(value: Any) -> str:
    text = str(value or "").strip().upper()
    if text in {"BULL", "BULLISH", "MOMENTUM"}:
        return "BULL"
    if text in {"BEAR", "BEARISH", "QUALITY"}:
        return "BEAR"
    if text in {"VOLATILE", "SIDEWAYS", "BALANCED", "VALUE", "UNKNOWN"}:
        return "SIDEWAYS"
    if text == "BLACK":
        return "BLACK"
    return "SIDEWAYS"


def _parse_forced_regime(raw_regime: str | None) -> str | None:
    if raw_regime is None:
        return None
    normalized = str(raw_regime).strip().upper()
    if normalized not in _FORCE_REGIME_MAP:
        raise HTTPException(
            status_code=400,
            detail="Invalid regime override. Use BULL, BEAR, SIDEWAYS, AUTO, or 0/1/2.",
        )
    return _FORCE_REGIME_MAP[normalized]


def _build_payload(
    regime_data: dict[str, Any] | None,
    *,
    forced_regime: str | None,
    stale: bool,
    error: str | None = None,
) -> RegimeStatusResponse:
    regime_data = regime_data or {}
    details = dict(regime_data.get("details") or {})
    detected_regime = (
        _normalize_regime(details.get("detected_regime") or regime_data.get("regime"))
        if regime_data.get("regime") else "UNKNOWN"
    )
    regime = forced_regime or detected_regime

    votes = regime_data.get("votes")
    if not isinstance(votes, dict):
        votes = {}

    if "vix" not in details:
        details["vix"] = _as_float(regime_data.get("vix"))
    if "vix_threshold" not in details:
        details["vix_threshold"] = _as_float(regime_data.get("vix_threshold"))
    if "momentum_accel" not in details:
        details["momentum_accel"] = _as_float(regime_data.get("momentum_accel"))
    details["detected_regime"] = detected_regime
    if forced_regime:
        details["forced_regime"] = forced_regime

    return RegimeStatusResponse(
        regime=regime,
        vix=_as_float(details.get("vix")),
        vix_threshold=_as_float(details.get("vix_threshold")),
        momentum_accel=_as_float(details.get("momentum_accel")),
        votes=votes,
        is_forced=forced_regime is not None,
        details=details,
        timestamp=regime_data.get("timestamp") if stale else datetime.now(UTC).isoformat(),
        stale=stale,
        error=error,
    )


@router.get("/api/regime_status", response_model=RegimeStatusResponse)
async def get_regime_status():
    """Return the current regime using the active MarketDataProvider contract."""
    payload = regime_cache.get_payload()
    if payload is not None:
        return payload

    async with regime_cache_lock:
        payload = regime_cache.get_payload()
        if payload is not None:
            return payload

        forced_regime = _parse_forced_regime(config.FORCED_REGIME)
        try:
            provider = market_data_module.MarketDataProvider()
            regime_data = await asyncio.wait_for(
                _run_blocking(provider.get_market_regime),
                timeout=_REGIME_IO_TIMEOUT_SECONDS,
            )
            if not isinstance(regime_data, dict) or not regime_data.get("regime") or regime_data["regime"] == "UNKNOWN":
                raise RuntimeError("Market regime data unavailable")
            payload = _build_payload(
                regime_data,
                forced_regime=forced_regime,
                stale=False,
            )
            _cache_set(regime_cache, payload.model_dump())
            return payload
        except Exception as exc:
            runtime_logger.warning("Regime status fallback engaged", error=str(exc))

            cached_payload = regime_cache.get_payload(allow_expired=True)
            error = str(exc) or type(exc).__name__
            if isinstance(cached_payload, dict):
                return _build_payload(
                    dict(cached_payload),
                    forced_regime=forced_regime,
                    stale=True,
                    error=error,
                )

            return _build_payload(
                {},
                forced_regime=forced_regime,
                stale=True,
                error=error,
            )


@router.post("/api/admin/force_regime")
async def force_regime(regime: str | None = None):
    """Admin override for market regime using labels or AUTO reset."""
    normalized = _parse_forced_regime(regime)

    if normalized is None:
        config.FORCED_REGIME = None
        runtime_logger.info("Regime override cleared; resuming auto mode")
        reported_regime = "AUTO"
    else:
        config.FORCED_REGIME = normalized
        runtime_logger.info("Regime forced by administrator", regime=normalized)
        reported_regime = normalized

    _cache_invalidate(regime_cache)
    return {"status": "success", "regime": reported_regime}
