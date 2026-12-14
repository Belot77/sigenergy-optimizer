from __future__ import annotations

from datetime import datetime, tzinfo
import math
from typing import Any


UNAVAILABLE_STATES = {"unknown", "unavailable", "none", ""}


def forecast_attr_candidates(preferred_attr: str | None = None) -> list[str]:
    candidates: list[str] = []
    for attr in (preferred_attr, "detailedForecast", "forecasts", "forecast", "detailedHourly"):
        if attr and attr not in candidates:
            candidates.append(attr)
    return candidates


def forecast_time_candidates(preferred_key: str | None = None) -> list[str]:
    candidates: list[str] = []
    for key in (preferred_key, "start_time", "time", "nem_time", "period_start"):
        if key and key not in candidates:
            candidates.append(key)
    return candidates


def forecast_value_candidates(preferred_key: str | None = None) -> list[str]:
    candidates: list[str] = []
    for key in (preferred_key, "per_kwh", "value"):
        if key and key not in candidates:
            candidates.append(key)
    return candidates


def forecast_entry_time(entry: Any, preferred_key: str | None = None) -> Any:
    if not isinstance(entry, dict):
        return None
    for key in forecast_time_candidates(preferred_key):
        value = entry.get(key)
        if value not in (None, ""):
            return value
    return None


def forecast_entry_value(entry: Any, preferred_key: str | None = None) -> float | None:
    if not isinstance(entry, dict):
        return None
    for key in forecast_value_candidates(preferred_key):
        try:
            value = entry.get(key)
            if value in (None, ""):
                continue
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def primary_entity_from_detailed(entity_id: str | None) -> str | None:
    if not entity_id:
        return None
    suffix = "_detailed"
    if entity_id.endswith(suffix):
        return entity_id[: -len(suffix)]
    return None


def forecast_entity_candidates(primary_entity: str | None, explicit_entity: str | None) -> list[str]:
    candidates: list[str] = []
    if primary_entity:
        candidates.append(f"{primary_entity}_detailed")
    if explicit_entity:
        candidates.append(explicit_entity)
    derived_primary = primary_entity_from_detailed(explicit_entity)
    if derived_primary:
        candidates.append(derived_primary)
    if primary_entity:
        candidates.append(primary_entity)

    seen: set[str] = set()
    unique: list[str] = []
    for entity_id in candidates:
        if entity_id and entity_id not in seen:
            seen.add(entity_id)
            unique.append(entity_id)
    return unique


def _has_forecast_attribute(attrs: dict[str, Any], attr_candidates: list[str]) -> bool:
    for attr_name in attr_candidates:
        entries = attrs.get(attr_name)
        if isinstance(entries, list) and entries:
            return True
    return False


def extract_forecast_entries(
    bulk: dict[str, Any],
    *,
    primary_entity: str,
    explicit_entity: str,
    preferred_attr: str,
    preferred_time_key: str,
    preferred_value_key: str,
    diagnostics: dict[str, Any] | None = None,
) -> list[Any]:
    entity_candidates = forecast_entity_candidates(primary_entity, explicit_entity)
    attr_candidates = forecast_attr_candidates(preferred_attr)
    time_candidates = forecast_time_candidates(preferred_time_key)
    value_candidates = forecast_value_candidates(preferred_value_key)

    if diagnostics is not None:
        diagnostics.clear()
        diagnostics.update({
            "entities_tried": list(entity_candidates),
            "attributes_tried": list(attr_candidates),
            "time_keys_tried": list(time_candidates),
            "value_keys_tried": list(value_candidates),
            "missing_entities": [],
            "unavailable_entities": [],
            "attempts": [],
            "selected_entity": None,
            "selected_attribute": None,
            "valid_points": 0,
            "failure_reason": "",
        })

    best_entries: list[Any] = []
    best_score = -1

    for entity_id in entity_candidates:
        obj = bulk.get(entity_id)
        if not obj:
            if diagnostics is not None:
                diagnostics["missing_entities"].append(entity_id)
            continue
        attrs = obj.get("attributes", {}) or {}
        state = str(obj.get("state", "")).lower()
        if state in UNAVAILABLE_STATES and not _has_forecast_attribute(attrs, attr_candidates):
            if diagnostics is not None:
                diagnostics["unavailable_entities"].append(entity_id)
            continue
        for attr_name in attr_candidates:
            entries = attrs.get(attr_name)
            if not isinstance(entries, list) or not entries:
                if diagnostics is not None:
                    diagnostics["attempts"].append({
                        "entity": entity_id,
                        "attribute": attr_name,
                        "entries": 0,
                        "valid_points": 0,
                    })
                continue
            score = 0
            if entity_id.endswith("_detailed"):
                score += 1000
            if entity_id == explicit_entity:
                score += 100
            if attr_name == preferred_attr:
                score += 10
            valid_points = 0
            for entry in entries:
                if forecast_entry_time(entry, preferred_time_key) is None:
                    continue
                if forecast_entry_value(entry, preferred_value_key) is None:
                    continue
                valid_points += 1
            if diagnostics is not None:
                diagnostics["attempts"].append({
                    "entity": entity_id,
                    "attribute": attr_name,
                    "entries": len(entries),
                    "valid_points": valid_points,
                })
            score += valid_points
            if valid_points and score > best_score:
                best_entries = entries
                best_score = score
                if diagnostics is not None:
                    diagnostics["selected_entity"] = entity_id
                    diagnostics["selected_attribute"] = attr_name
                    diagnostics["valid_points"] = valid_points

    if diagnostics is not None and not best_entries:
        diagnostics["failure_reason"] = "no forecast entries contained both a supported time key and value key"
    return best_entries


def normalize_solcast_detailed_forecast(
    forecasts: object, *, period_hours: float,
) -> list[tuple[float, float]] | None:
    """Validate ordered Solcast periods and return ``(start_ts, pv_kw)``."""
    if not isinstance(forecasts, list) or not forecasts:
        return None
    try:
        period_seconds = float(period_hours) * 3600.0
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(period_seconds) or period_seconds <= 0.0:
        return None

    normalized: list[tuple[float, float]] = []
    previous_start_ts: float | None = None
    for forecast in forecasts:
        if not isinstance(forecast, dict):
            return None
        raw_start = forecast.get("period_start")
        raw_pv = forecast.get("pv_estimate")
        if not isinstance(raw_start, str) or not raw_start.strip():
            return None
        if isinstance(raw_pv, bool):
            return None
        try:
            period_start = datetime.fromisoformat(
                raw_start.replace("Z", "+00:00")
            )
            if period_start.tzinfo is None or period_start.utcoffset() is None:
                return None
            start_ts = period_start.timestamp()
            pv_kw = float(raw_pv)
        except (TypeError, ValueError, OverflowError):
            return None
        if (
            not math.isfinite(start_ts)
            or not math.isfinite(pv_kw)
            or pv_kw < 0.0
        ):
            return None
        if previous_start_ts is not None and not math.isclose(
            start_ts - previous_start_ts,
            period_seconds,
            rel_tol=0.0,
            abs_tol=1.0,
        ):
            return None
        normalized.append((start_ts, pv_kw))
        previous_start_ts = start_ts
    return normalized


def solcast_detailed_forecast_covers(
    forecasts: list[tuple[float, float]] | None,
    start_ts: float,
    end_ts: float,
    *,
    period_hours: float,
    tz: tzinfo,
) -> bool:
    """Return whether continuous normalized periods cover one local-day window."""
    if not forecasts:
        return False
    try:
        period_seconds = float(period_hours) * 3600.0
        start_ts = float(start_ts)
        end_ts = float(end_ts)
    except (TypeError, ValueError, OverflowError):
        return False
    if (
        not math.isfinite(period_seconds)
        or period_seconds <= 0.0
        or not math.isfinite(start_ts)
        or not math.isfinite(end_ts)
        or end_ts <= start_ts
    ):
        return False
    try:
        start_day = datetime.fromtimestamp(start_ts, tz=tz).date()
        end_day = datetime.fromtimestamp(
            end_ts - min(1.0, period_seconds / 2.0),
            tz=tz,
        ).date()
    except (OSError, OverflowError, ValueError):
        return False
    if start_day != end_day:
        return False

    tolerance_seconds = 1.0
    coverage_start = forecasts[0][0]
    coverage_end = forecasts[-1][0] + period_seconds
    return bool(
        coverage_start <= start_ts + tolerance_seconds
        and coverage_end >= end_ts - tolerance_seconds
    )


def solcast_detailed_forecast_energy_for_window(
    forecasts: object,
    start_ts: float,
    end_ts: float,
    *,
    period_hours: float,
    tz: tzinfo,
) -> float | None:
    """Return forecast energy only for a complete, continuous local-day window."""
    normalized = normalize_solcast_detailed_forecast(forecasts, period_hours=period_hours)
    if normalized is None or not solcast_detailed_forecast_covers(
        normalized, start_ts, end_ts, period_hours=period_hours, tz=tz,
    ):
        return None
    period_hours = float(period_hours)
    total_kwh = sum(
        pv_kw * period_hours
        for period_start_ts, pv_kw in normalized
        if start_ts <= period_start_ts < end_ts
    )
    return total_kwh if math.isfinite(total_kwh) and total_kwh >= 0.0 else None
