from __future__ import annotations
import asyncio
import ipaddress
import time
import logging
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from fastapi import APIRouter, Request, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from ..config import settings
from ..forecast_utils import forecast_entry_time, forecast_entry_value
from ..decision_trace_store import TICKET_SECONDS, TraceDownload
from ..models import Decision, HVACObservedValue, SolarState
from ..settings_persistence import write_settings_atomically
from ..storage_worker import StorageUnavailable

if TYPE_CHECKING:
    from ..optimizer import _DirectESSSelection

logger = logging.getLogger(__name__)
router = APIRouter()

_POWER_LIMIT_MAX_KW: float = 100.0  # absolute hard cap for ESS/PV limits
_MASKED_KEYS: set[str] = {"ha_token", "ui_api_key"}
_HAOS_MANAGED_SETTING_ERROR = (
    "Managed by Home Assistant. Edit this setting in the add-on configuration, or "
    "remove its extra_env override and restart the add-on to edit it here."
)
_CHART_RESAMPLE_MS = 300000
_THRESHOLD_PRESET_KEYS: tuple[str, ...] = (
    "export_threshold_low",
    "export_threshold_medium",
    "export_threshold_high",
    "export_limit_low",
    "export_limit_medium",
    "export_limit_high",
    "import_threshold_low",
    "import_threshold_medium",
    "import_threshold_high",
    "import_limit_low",
    "import_limit_medium",
    "import_limit_high",
)
_TIME_KEYS: set[str] = {
    "daily_summary_time",
    "morning_summary_time",
    "standby_holdoff_end_time",
    "morning_slow_charge_until",
}
_SOLAR_SURPLUS_START_PV_MARGIN_KEY = "solar_surplus_min_pv_margin"
_SOLAR_SURPLUS_STOP_PV_MARGIN_KEY = "solar_surplus_stop_pv_margin"
_SOLAR_SURPLUS_FORECAST_SAFETY_FACTOR_KEY = "solar_surplus_forecast_safety_factor"
_SOLAR_SURPLUS_FILL_DEADLINE_MARGIN_KEY = "solar_surplus_fill_deadline_margin_minutes"
_EVENING_BOOST_MIN_FEEDIN_PRICE_KEY = "evening_boost_min_feedin_price"
_MORNING_MIN_DAILY_PV_FORECAST_KEY = "morning_min_daily_pv_forecast_kwh"
_BATTERY_EXPORT_SOC_KEYS = {
    f"battery_export_min_soc_{tier}" for tier in ("low", "medium", "high", "spike")
}
_GRID_CONNECTION_EXPORT_LIMIT_KEY = "grid_connection_export_limit_kw"
_MORNING_SLOW_PHYSICAL_EXPORT_HEADROOM_KEY = (
    "morning_slow_physical_export_headroom_kw"
)
_MORNING_SLOW_PHYSICAL_EXPORT_CONFIG_KEYS = {
    _GRID_CONNECTION_EXPORT_LIMIT_KEY,
    _MORNING_SLOW_PHYSICAL_EXPORT_HEADROOM_KEY,
}


def _opt(request: Request):
    return request.app.state.optimizer


def _ha(request: Request):
    return request.app.state.ha


def _storage_error(exc: StorageUnavailable) -> HTTPException:
    return HTTPException(status_code=503, detail={
        "message": "Storage unavailable; retry later",
        "outcome": "UNCONFIRMED" if exc.unconfirmed else "NOT_ACCEPTED",
    })


async def _storage_call(request: Request, operation: str, fallback: str, *args, **kwargs):
    opt = _opt(request)
    try:
        if hasattr(opt, "storage_call"):
            return await opt.storage_call(operation, *args, **kwargs)
        return getattr(opt, fallback)(*args, **kwargs)
    except StorageUnavailable as exc:
        raise _storage_error(exc) from exc


def _actor_from_request(request: Request) -> str:
    if _is_ha_ingress_request(request):
        return "ha_ingress_ui"
    if _is_loopback_client(request) and not _has_forwarded_client_headers(request):
        return "local_loopback"
    forwarded = request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip")
    if forwarded:
        return f"remote:{str(forwarded).split(',')[0].strip()}"
    host = request.client.host if request.client else "unknown"
    return f"remote:{host}"


def _source_from_request(request: Request) -> str:
    if _is_ha_ingress_request(request):
        return "ui_manual"
    if _is_loopback_client(request) and not _has_forwarded_client_headers(request):
        return "local_api"
    return "api_client"


def _record_audit(
    request: Request,
    *,
    action: str,
    result: str,
    target_key: str | None = None,
    old_value: Any = None,
    new_value: Any = None,
    details: Any = None,
) -> None:
    try:
        _opt(request).record_audit_event(
            action=action,
            source=_source_from_request(request),
            actor=_actor_from_request(request),
            result=result,
            target_key=target_key,
            old_value=old_value,
            new_value=new_value,
            details=details,
        )
    except Exception:
        logger.exception("Failed to record audit event for action %s", action)


def _validation_exception(field_errors: list[dict[str, str]]) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={
            "message": "Validation failed",
            "field_errors": field_errors,
        },
    )


def _is_valid_time(value: str) -> bool:
    try:
        parts = str(value).split(":")
        if len(parts) not in (2, 3):
            return False
        h, m = int(parts[0]), int(parts[1])
        s = int(parts[2]) if len(parts) == 3 else 0
        return 0 <= h <= 23 and 0 <= m <= 59 and 0 <= s <= 59
    except (ValueError, TypeError):
        return False


def _validate_config_value(cfg: Any, key: str, value: Any) -> str | None:
    if key in _BATTERY_EXPORT_SOC_KEYS:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return "must be numeric"
        if not math.isfinite(value):
            return "must be a finite number"
        if not 0.0 <= value <= 100.0:
            return "must be between 0 and 100"
    if key in _MASKED_KEYS and value == "****":
        return "masked placeholder is not a valid value"
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return "must be a finite number"
    if key == "hvac_solar_forecast_max_age_seconds" and float(value) <= 0.0:
        return "must be greater than zero"
    if (
        key == _SOLAR_SURPLUS_FORECAST_SAFETY_FACTOR_KEY
        and isinstance(value, (int, float))
        and float(value) < 1.0
    ):
        return "must be greater than or equal to 1.0"
    if key in {_SOLAR_SURPLUS_FILL_DEADLINE_MARGIN_KEY, _MORNING_MIN_DAILY_PV_FORECAST_KEY} and float(value) < 0.0:
        return "must be non-negative"
    if (
        key == _EVENING_BOOST_MIN_FEEDIN_PRICE_KEY
        and isinstance(value, (int, float))
        and float(value) < 0.01
    ):
        return "must be greater than or equal to 0.01"
    if key in _TIME_KEYS and not _is_valid_time(str(value)):
        return "must be HH:MM or HH:MM:SS"
    if key.endswith("_limit") or key.endswith("_limit_low") or key.endswith("_limit_medium") or key.endswith("_limit_high"):
        if isinstance(value, (int, float)) and not (0 <= float(value) <= _POWER_LIMIT_MAX_KW):
            return f"must be between 0 and {_POWER_LIMIT_MAX_KW}"
    if key.endswith("_threshold") or "threshold" in key:
        if isinstance(value, (int, float)) and not (-10 <= float(value) <= 10):
            return "threshold appears out of expected range"
    if key == "morning_dump_min_soc":
        if isinstance(value, (int, float)) and not (0.0 <= float(value) <= 100.0):
            return "must be between 0 and 100"
    if key in _MORNING_SLOW_PHYSICAL_EXPORT_CONFIG_KEYS:
        if isinstance(value, (int, float)) and float(value) < 0.0:
            return "must be non-negative"
    return None


def _validate_solar_surplus_margin_pair(
    cfg: Any,
    proposed_updates: dict[str, Any],
) -> list[dict[str, str]]:
    margin_keys = {
        _SOLAR_SURPLUS_START_PV_MARGIN_KEY,
        _SOLAR_SURPLUS_STOP_PV_MARGIN_KEY,
    }
    if not margin_keys.intersection(proposed_updates):
        return []

    start_margin = float(
        proposed_updates.get(
            _SOLAR_SURPLUS_START_PV_MARGIN_KEY,
            getattr(cfg, _SOLAR_SURPLUS_START_PV_MARGIN_KEY),
        )
    )
    stop_margin = float(
        proposed_updates.get(
            _SOLAR_SURPLUS_STOP_PV_MARGIN_KEY,
            getattr(cfg, _SOLAR_SURPLUS_STOP_PV_MARGIN_KEY),
        )
    )
    errors: list[dict[str, str]] = []
    if not math.isfinite(start_margin):
        errors.append(
            {
                "key": _SOLAR_SURPLUS_START_PV_MARGIN_KEY,
                "error": "must be a finite number",
            }
        )
    elif start_margin < 0.0:
        errors.append(
            {
                "key": _SOLAR_SURPLUS_START_PV_MARGIN_KEY,
                "error": "must be non-negative",
            }
        )
    if not math.isfinite(stop_margin):
        errors.append(
            {
                "key": _SOLAR_SURPLUS_STOP_PV_MARGIN_KEY,
                "error": "must be a finite number",
            }
        )
    elif stop_margin < 0.0:
        errors.append(
            {
                "key": _SOLAR_SURPLUS_STOP_PV_MARGIN_KEY,
                "error": "must be non-negative",
            }
        )
    if errors:
        return errors
    if stop_margin <= start_margin:
        return []

    if _SOLAR_SURPLUS_STOP_PV_MARGIN_KEY in proposed_updates:
        return [
            {
                "key": _SOLAR_SURPLUS_STOP_PV_MARGIN_KEY,
                "error": (
                    "must not exceed solar_surplus_min_pv_margin "
                    f"({start_margin:g})"
                ),
            }
        ]
    return [
        {
            "key": _SOLAR_SURPLUS_START_PV_MARGIN_KEY,
            "error": (
                "must not be lower than solar_surplus_stop_pv_margin "
                f"({stop_margin:g})"
            ),
        }
    ]


def _validate_morning_slow_physical_export_pair(
    cfg: Any,
    proposed_updates: dict[str, Any],
) -> list[dict[str, str]]:
    if not _MORNING_SLOW_PHYSICAL_EXPORT_CONFIG_KEYS.intersection(
        proposed_updates
    ):
        return []

    physical_limit_kw = float(
        proposed_updates.get(
            _GRID_CONNECTION_EXPORT_LIMIT_KEY,
            getattr(cfg, _GRID_CONNECTION_EXPORT_LIMIT_KEY),
        )
    )
    headroom_kw = float(
        proposed_updates.get(
            _MORNING_SLOW_PHYSICAL_EXPORT_HEADROOM_KEY,
            getattr(cfg, _MORNING_SLOW_PHYSICAL_EXPORT_HEADROOM_KEY),
        )
    )
    if physical_limit_kw <= 0.0 or headroom_kw <= 0.0:
        return []
    if headroom_kw < physical_limit_kw:
        return []

    error_key = (
        _MORNING_SLOW_PHYSICAL_EXPORT_HEADROOM_KEY
        if _MORNING_SLOW_PHYSICAL_EXPORT_HEADROOM_KEY in proposed_updates
        else _GRID_CONNECTION_EXPORT_LIMIT_KEY
    )
    return [
        {
            "key": error_key,
            "error": (
                "morning_slow_physical_export_headroom_kw must be strictly less "
                "than grid_connection_export_limit_kw when both are positive"
            ),
        }
    ]


def _sanitize_preset_payload(payload: dict[str, Any]) -> dict[str, float]:
    clean: dict[str, float] = {}
    for key in _THRESHOLD_PRESET_KEYS:
        if key not in payload:
            continue
        value = payload.get(key)
        if value is None:
            continue
        num = float(value)
        if math.isnan(num) or math.isinf(num):
            raise ValueError(f"Invalid numeric value for {key}")
        clean[key] = num
    if not clean:
        raise ValueError("Preset payload must include at least one threshold field")
    return clean


def _is_loopback_client(request: Request) -> bool:
    host = request.client.host if request.client else ""
    return host in {"127.0.0.1", "::1", "localhost"}


def _has_forwarded_client_headers(request: Request) -> bool:
    return any(
        request.headers.get(h)
        for h in ("forwarded", "x-forwarded-for", "x-real-ip")
    )


def _is_ha_ingress_request(request: Request) -> bool:
    # HA authenticates ingress before Supervisor forwards it from this peer.
    # Supported Uvicorn launchers disable proxy headers so request.client is the
    # transport peer, never a client-supplied X-Forwarded-For/X-Real-IP value.
    if not request.client or not request.headers.get("x-ingress-path"):
        return False
    host = request.client.host
    if not isinstance(host, str):
        return False
    try:
        peer = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(peer, ipaddress.IPv6Address):
        peer = peer.ipv4_mapped
    return peer == ipaddress.IPv4Address("172.30.32.2")


def _require_mutation_auth(request: Request) -> None:
    # Preserve zero-config local UX while requiring a key for remote clients.
    allow_loopback = (
        settings.allow_loopback_without_api_key
        and not settings.require_api_key_for_all_mutations
    )
    if (
        allow_loopback
        and (
            (_is_loopback_client(request) and not _has_forwarded_client_headers(request))
            or _is_ha_ingress_request(request)
        )
    ):
        return

    api_key = settings.ui_api_key.strip()
    if not api_key:
        raise HTTPException(status_code=403, detail="Remote control disabled (set UI_API_KEY to enable)")

    provided = request.headers.get("x-api-key", "").strip()
    if provided != api_key:
        raise HTTPException(status_code=401, detail="Invalid API key")


def _require_config_read_auth(request: Request) -> None:
    if _is_loopback_client(request):
        return
    if settings.require_api_key_for_config_read:
        _require_mutation_auth(request)


def _allowed_manual_modes(cfg: Any) -> set[str]:
    return {
        str(getattr(cfg, "automated_option", "Automated")),
        str(getattr(cfg, "full_export_option", "Force Full Export")),
        str(getattr(cfg, "full_import_option", "Force Full Import")),
        str(getattr(cfg, "full_import_pv_option", "Force Full Import + PV")),
        str(getattr(cfg, "block_flow_option", "Prevent Import & Export")),
        str(getattr(cfg, "manual_option", "Manual")),
    }


def _state_power_caps_kw(opt: Any) -> tuple[float, float]:
    if hasattr(opt, "get_power_caps_kw"):
        try:
            return opt.get_power_caps_kw()
        except Exception:
            pass

    s = opt.last_state

    def _valid_cap(v: Any) -> bool:
        return isinstance(v, (int, float)) and 0 < float(v) < 999

    fallback = float(settings.ess_limit_fallback_kw)
    if not (0 < fallback <= _POWER_LIMIT_MAX_KW):
        fallback = min(max(fallback, 1.0), _POWER_LIMIT_MAX_KW)

    charge_cap = fallback
    discharge_cap = fallback
    if s:
        if _valid_cap(getattr(s, "ess_max_charge_kw", None)):
            charge_cap = float(s.ess_max_charge_kw)
        if _valid_cap(getattr(s, "ess_max_discharge_kw", None)):
            discharge_cap = float(s.ess_max_discharge_kw)
    return charge_cap, discharge_cap


def _effective_mode_label(opt: Any, s: Any, cfg: Any) -> str:
    override = str(getattr(opt, "_manual_mode_override", "") or "")
    if override:
        return override
    if s:
        return str(getattr(s, "sigenergy_mode", "") or "")
    return str(getattr(cfg, "automated_option", "Automated"))


def _manual_display_targets(opt: Any, s: Any, mode: str, cfg: Any) -> dict[str, Any] | None:
    if mode in {str(getattr(cfg, "automated_option", "Automated")), str(getattr(cfg, "manual_option", "Manual")), ""}:
        return None
    target_builder = getattr(opt, "_manual_mode_display_targets", None)
    if not callable(target_builder):
        target_builder = getattr(opt, "_manual_mode_targets", None)
    if callable(target_builder):
        try:
            return target_builder(
                mode,
                s,
                include_block_flow_ess_limits=(mode == str(getattr(cfg, "block_flow_option", "Prevent Import & Export"))),
            )
        except Exception:
            return None
    return None


def _live_battery_power_kw(s: Any, d: Any, manual_targets: dict[str, Any] | None = None) -> float | None:
    if not s:
        return d.battery_power_kw if d else None

    direct = getattr(s, "battery_power_sensor_kw", None)
    grid_import = getattr(s, "grid_import_power_kw", None)
    grid_export = getattr(s, "grid_export_power_kw", None)

    pv_kw = float(getattr(s, "pv_kw", 0.0) or 0.0)
    load_kw = float(getattr(s, "load_kw", 0.0) or 0.0)
    current_import_limit = float(getattr(s, "current_import_limit", 0.0) or 0.0)
    current_export_limit = float(getattr(s, "current_export_limit", 0.0) or 0.0)
    if manual_targets:
        current_import_limit = float(manual_targets.get("grid_import_limit", current_import_limit) or 0.0)
        current_export_limit = float(manual_targets.get("grid_export_limit", current_export_limit) or 0.0)

    if grid_import is not None and grid_export is not None:
        measured_balance = max(float(getattr(s, "pv_kw", 0.0) or 0.0), 0.0)
        measured_balance += max(float(grid_import or 0.0), 0.0)
        measured_balance -= max(float(grid_export or 0.0), 0.0)
        measured_balance -= max(load_kw, 0.0)

        if direct is not None:
            direct_val = float(direct)
            if abs(measured_balance - direct_val) > 1.5:
                return measured_balance
            return direct_val
        return measured_balance

    # When grid power telemetry is unavailable, approximate battery flow from
    # local power balance only in near-blocked grid mode to avoid large drift.
    if current_import_limit <= 0.11 and current_export_limit <= 0.11:
        fallback_balance = pv_kw - load_kw
        if direct is not None:
            direct_val = float(direct)
            if abs(fallback_balance - direct_val) > 1.5:
                return fallback_balance
            return direct_val
        return fallback_balance

    if direct is not None:
        return float(direct)

    return d.battery_power_kw if d else None


def _live_outcome_reason(mode: str, d: Decision | None, opt: Any) -> str | None:
    if mode and mode not in {str(getattr(opt.cfg, "automated_option", "Automated")), ""}:
        return f"Manual mode active ({mode}); optimizer writes paused"
    # Pending application keeps the previous applied decision for control.
    pending = getattr(opt, "msc_export_pending_reason", None)
    return pending if pending else (d.outcome_reason if d else None)


def _dashboard_power_status(
    state: SolarState | None,
    decision: Decision | None,
    cfg: Any,
    effective_mode: str,
    preset_targets: dict[str, Any] | None,
) -> dict[str, Any]:
    """Separate historical targets from HA reports in the retained snapshot."""
    now = datetime.now(timezone.utc).timestamp()
    snapshot_age = now - state.timestamp.timestamp() if state else None
    automated_target = (
        state is not None
        and state.sigenergy_mode_observed
        and effective_mode == getattr(cfg, "automated_option", "Automated")
        and state.hvac_solar_inputs.control_mode.value == effective_mode
        and decision is not None
        and decision.trace_gates.get("observed_automated_control_mode") is True
    )
    inputs = state.hvac_solar_inputs if state else None

    def finite_number(value: Any, *, signed: bool = False) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (float, int)):
            return None
        if not math.isfinite(value) or (not signed and value < 0.0):
            return None
        return value

    def reported(
        observation: HVACObservedValue | None, *, signed: bool = False,
    ) -> tuple[float | None, str]:
        if observation is None or not observation.available:
            return None, "unavailable"
        value = finite_number(observation.value, signed=signed)
        report_ts = finite_number(observation.observed_at_ts)
        if value is None or report_ts is None or snapshot_age is None or snapshot_age < 0:
            return None, "unverified"
        report_age = now - report_ts
        if report_age < -5.0:
            return None, "unverified"
        snapshot_max_age = max(45, int(settings.poll_interval_seconds) * 2)
        report_max_age = getattr(cfg, "hvac_solar_data_max_age_seconds", settings.hvac_solar_data_max_age_seconds)
        if snapshot_age > snapshot_max_age or report_age > report_max_age:
            return None, "stale"
        if not observation.fresh:
            return None, "unverified"
        return value, "reported"

    def row(
        preset_key: str,
        decision_key: str,
        limit: HVACObservedValue | None,
        power: HVACObservedValue | None,
        *,
        signed_power: bool = False,
    ) -> dict[str, Any]:
        target, source = None, None
        if preset_targets is not None:
            target, source = finite_number(preset_targets.get(preset_key)), "preset"
        elif automated_target:
            target, source = finite_number(getattr(decision, decision_key)), "optimizer"
        limit_kw, limit_status = reported(limit)
        power_kw, power_status = reported(power, signed=signed_power)
        return {
            "target_kw": target,
            "target_source": source if target is not None else None,
            "ha_limit_kw": limit_kw,
            "ha_limit_status": limit_status,
            "measured_power_kw": power_kw,
            "measured_power_status": power_status,
        }

    return {
        "snapshot_age_seconds": snapshot_age if snapshot_age is not None and snapshot_age >= 0 else None,
        "grid_export": row(
            "grid_export_limit", "export_limit",
            inputs.observed_export_limit if inputs else None,
            inputs.grid_export_power if inputs else None,
        ),
        "grid_import": row(
            "grid_import_limit", "import_limit",
            state.current_import_limit_observation if state else None,
            inputs.grid_import_power if inputs else None,
        ),
        "ess_charge": row(
            "ess_charge_limit", "ess_charge_limit",
            state.current_ess_charge_limit_observation if state else None,
            inputs.battery_power if inputs else None,
            signed_power=True,
        ),
    }


def _morning_pv_cutoff_status(
    decision: Decision | None, *, manual_active: bool, poll_interval_seconds: int,
) -> dict[str, Any]:
    """Expose the last decision's forecast check without evaluating eligibility."""
    empty = {
        "status": "waiting", "minimum_kwh": None, "dump": None, "slow": None,
        "expires_in_ms": None,
    }
    if manual_active:
        return {**empty, "status": "manual"}
    if decision is None:
        return empty
    try:
        age = datetime.now(timezone.utc).timestamp() - decision.timestamp.timestamp()
    except (AttributeError, TypeError, OSError, OverflowError, ValueError):
        return empty
    if not math.isfinite(age) or age < 0:
        return empty
    max_age = max(45, poll_interval_seconds * 2)
    if age > max_age:
        return {**empty, "status": "stale"}

    values = decision.trace_values if isinstance(decision.trace_values, dict) else {}
    gates = decision.trace_gates if isinstance(decision.trace_gates, dict) else {}

    def finite_kwh(value: Any) -> float | None:
        return value if type(value) in (int, float) and 0 <= value < math.inf else None

    minimum = finite_kwh(values.get("morning_min_daily_pv_forecast_kwh"))
    if minimum is None:
        return empty
    expires_in_ms = int((max_age - age) * 1000)
    if minimum == 0:
        return {**empty, "status": "off", "minimum_kwh": minimum, "expires_in_ms": expires_in_ms}

    def policy(name: str, *, owns_run: bool) -> dict[str, Any]:
        target_day = values.get(f"morning_{name}_pv_forecast_target_day")
        forecast = finite_kwh(values.get(f"morning_{name}_daily_pv_forecast_kwh"))
        passed = gates.get(f"morning_{name}_pv_forecast_floor_passed")
        continuing = gates.get(f"morning_{name}_pv_forecast_floor_continuing") is True
        if not isinstance(target_day, str) or not target_day:
            target_day = None
            forecast = None
            verdict = "waiting_for_day"
        elif passed is False and continuing and owns_run:
            verdict = "continuing"
        elif forecast is None or not isinstance(passed, bool):
            forecast = None
            verdict = "forecast_unavailable"
        else:
            verdict = "minimum_met" if passed else "new_starts_blocked"
        return {"target_day": target_day, "forecast_kwh": forecast, "verdict": verdict}

    return {
        "status": "ready",
        "minimum_kwh": minimum,
        "expires_in_ms": expires_in_ms,
        "dump": policy("dump", owns_run=values.get("battery_export_final_owner") == "morning_dump"),
        "slow": policy(
            "slow",
            owns_run=(
                values.get("ess_charge_limit_owner") == "morning_slow"
                and gates.get("morning_slow_genuinely_owns_charging") is True
            ),
        ),
    }


def _solar_surplus_status(d: Any, *, manual_active: bool) -> dict[str, Any]:
    """Present the optimizer's Solar Surplus evidence without recalculating it."""
    trace_gates = d.trace_gates if d and isinstance(d.trace_gates, dict) else {}
    trace_values = d.trace_values if d and isinstance(d.trace_values, dict) else {}

    def gate(key: str) -> bool | None:
        if key not in trace_gates:
            return None
        return bool(trace_gates[key])

    policy_active = bool(
        d
        and not manual_active
        and getattr(d, "solar_surplus_policy_active", False)
    )
    return {
        "solar_surplus_policy_active": policy_active,
        "solar_surplus_diagnostics": {
            "policy_active": policy_active,
            "enabled": gate("solar_surplus_enabled"),
            "fail_reason": trace_values.get("solar_surplus_fail_reason"),
            "fit_at_least_one_cent": gate("solar_fit_at_least_one_cent"),
            "measured_pv_surplus_kw": trace_values.get(
                "solar_measured_pv_surplus_kw"
            ),
            "required_surplus_threshold_kw": trace_values.get(
                "solar_surplus_threshold_kw"
            ),
            "remaining_forecast_kwh": trace_values.get(
                "solar_remaining_forecast_kwh"
            ),
            "expected_remaining_load_kwh": trace_values.get(
                "solar_expected_remaining_load_kwh"
            ),
            "battery_fill_need_kwh": trace_values.get(
                "solar_fill_need_to_full_kwh"
            ),
            "forecast_safety_factor": trace_values.get(
                "solar_forecast_safety_factor"
            ),
            "protected_requirement_kwh": trace_values.get(
                "solar_protected_required_energy_kwh"
            ),
            "raw_exportable_energy_kwh": trace_values.get(
                "solar_raw_exportable_energy_kwh"
            ),
            "exportable_energy_kwh": trace_values.get(
                "solar_exportable_energy_kwh"
            ),
            "energy_budget_passed": gate("solar_energy_budget_passed"),
            "detailed_timing_required": gate("solar_detailed_timing_required"),
            "detailed_forecast_trusted": gate(
                "solcast_detailed_source_trusted"
            ),
            "detailed_forecast_coverage": gate(
                "solar_detailed_forecast_coverage"
            ),
            "timed_charge_opportunity_kwh": trace_values.get(
                "solar_timed_charge_opportunity_kwh"
            ),
            "safe_timed_charge_opportunity_kwh": trace_values.get(
                "solar_safe_timed_charge_opportunity_kwh"
            ),
            "timing_passed": gate("solar_timing_passed"),
            "previous_final_policy_active": gate(
                "previous_cycle_solar_surplus_policy_owned"
            ),
            "pv_load_observations_coherent": gate(
                "solar_pv_load_observations_coherent"
            ),
            "pv_load_observation_span_seconds": trace_values.get(
                "pv_load_observation_span_seconds"
            ),
            **{
                key: trace_values.get(key)
                for key in (
                    "solar_charge_ceiling_baseline_kw",
                    "solar_charge_ceiling_fill_deadline_ts",
                    "solar_charge_ceiling_fill_deadline_margin_minutes",
                    "solar_charge_ceiling_requested_kw",
                    "solar_physical_relief_kw",
                    "solar_physical_relief_reason",
                    "solar_physical_relief_export_kw",
                    "solar_physical_relief_limit_kw",
                    "solar_physical_relief_confirmations",
                )
            },
            "solar_physical_relief_active": (
                gate("solar_physical_relief_active") if policy_active else (
                    False if "solar_physical_relief_active" in trace_gates else None
                )
            ),
            "solar_physical_relief_flow_trusted": gate(
                "solar_physical_relief_flow_trusted"
            ),
        },
    }


def _coerce_config_value(cfg: Any, key: str, raw: Any) -> Any:
    current = getattr(cfg, key)
    current_type = type(current)
    if key in _BATTERY_EXPORT_SOC_KEYS and isinstance(raw, bool):
        raise ValueError("must be numeric")

    if key in {
        _SOLAR_SURPLUS_FORECAST_SAFETY_FACTOR_KEY,
        _SOLAR_SURPLUS_FILL_DEADLINE_MARGIN_KEY,
        _MORNING_MIN_DAILY_PV_FORECAST_KEY,
    } and isinstance(raw, bool):
        raise ValueError("must be numeric")
    if key in _MORNING_SLOW_PHYSICAL_EXPORT_CONFIG_KEYS and isinstance(raw, bool):
        raise ValueError("must be numeric")

    if current_type is bool:
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return raw != 0
        if isinstance(raw, str):
            v = raw.strip().lower()
            if v in {"true", "1", "yes", "on"}:
                return True
            if v in {"false", "0", "no", "off", ""}:
                return False
        raise ValueError(f"Invalid boolean value for {key}: {raw!r}")

    return current_type(raw)


def _config_key_to_env_var(key: str) -> str:
    return key.upper()


def _haos_managed_env_keys() -> set[str]:
    snapshot = os.environ.get("SIGENERGY_HAOS_MANAGED_SETTINGS", "")
    return {key for key in snapshot.split(",") if key}


def _to_env_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


def _persist_config_keys_to_env(
    cfg: Any,
    keys: list[str],
    proposed_values: dict[str, Any] | None = None,
) -> list[str]:
    env_path = Path(".env")
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []

    updates: dict[str, str] = {}
    for key in keys:
        if not hasattr(cfg, key):
            raise ValueError(f"Unknown config key: {key}")
        value = (
            proposed_values[key]
            if proposed_values is not None and key in proposed_values
            else getattr(cfg, key)
        )
        if key in _MASKED_KEYS and value == "****":
            raise ValueError(f"Refusing to persist masked value for {key}")
        updates[_config_key_to_env_var(key)] = _to_env_literal(value)

    if not updates:
        return []

    remaining = set(updates.keys())
    out: list[str] = []
    for line in lines:
        replaced = False
        for env_key, env_val in updates.items():
            if re.match(rf"^\s*{re.escape(env_key)}\s*=", line):
                out.append(f"{env_key}={env_val}")
                remaining.discard(env_key)
                replaced = True
                break
        if not replaced:
            out.append(line)

    for env_key in sorted(remaining):
        out.append(f"{env_key}={updates[env_key]}")

    write_settings_atomically(env_path, "\n".join(out).rstrip() + "\n")
    return sorted(updates.keys())


def _serialize_forecast_curve(entries: Any, time_key: str, value_key: str) -> list[dict[str, Any]]:
    curve: list[dict[str, Any]] = []
    if not isinstance(entries, list):
        return curve

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ts = forecast_entry_time(entry, time_key)
        if not ts:
            continue
        value = forecast_entry_value(entry, value_key)
        if value is None:
            continue
        curve.append({"t": ts, "value": value})

    return curve


def _today_bounds_local() -> tuple[datetime, datetime]:
    now = datetime.now().astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1)


def _parse_history_groups(groups: Any) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(groups, list):
        return out
    for group in groups:
        if not isinstance(group, list) or not group:
            continue
        entity_id = None
        items: list[dict[str, Any]] = []
        for item in group:
            if not isinstance(item, dict):
                continue
            entity_id = entity_id or item.get("entity_id")
            items.append(item)
        if entity_id:
            out[entity_id] = items
    return out


def _history_ts_ms(item: dict[str, Any]) -> int | None:
    raw = item.get("last_changed") or item.get("last_updated")
    if not raw:
        return None
    try:
        return int(datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return None


def _history_float(item: dict[str, Any]) -> float | None:
    raw = item.get("state")
    try:
        return float(raw)
    except Exception:
        return None


def _history_kw(item: dict[str, Any], *, solar_now: bool = False) -> float | None:
    value = _history_float(item)
    if value is None:
        return None
    unit = str(item.get("attributes", {}).get("unit_of_measurement", "")).lower()
    if unit == "w":
        return value / 1000
    if unit == "kw":
        return value
    if solar_now:
        return value / 1000 if value > 100 else value
    return value / 1000 if value > 100 else value


def _build_series(points: list[dict[str, Any]], value_fn) -> list[dict[str, Any]]:
    series: list[dict[str, Any]] = []
    for item in points:
        ts = _history_ts_ms(item)
        value = value_fn(item)
        if ts is None or value is None:
            continue
        series.append({"t": ts, "value": value})
    return series


def _merge_points(*series_lists: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[int, dict[str, Any]] = {}
    for series in series_lists:
        for item in series:
            ts = item.get("t")
            if isinstance(ts, int):
                merged[ts] = item
    return [merged[ts] for ts in sorted(merged.keys())]


def _to_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _resample_combined_rows(
    rows: list[dict[str, Any]],
    keys: list[str],
    start_ms: int,
    end_ms: int,
    step_ms: int = _CHART_RESAMPLE_MS,
) -> list[dict[str, Any]]:
    if not rows:
        return []

    sorted_rows = sorted(
        [row for row in rows if isinstance(row.get("t"), int)],
        key=lambda row: row["t"],
    )
    if not sorted_rows:
        return []

    idx = 0
    latest: dict[str, Any] = {key: None for key in keys}
    out: list[dict[str, Any]] = []

    for ts in range(start_ms, end_ms + 1, step_ms):
        while idx < len(sorted_rows) and sorted_rows[idx]["t"] <= ts:
            row = sorted_rows[idx]
            for key in keys:
                value = row.get(key)
                if value is not None:
                    latest[key] = value
            idx += 1
        out.append({"t": ts, **latest})

    return out


async def _history_backfill(request: Request) -> dict[str, Any]:
    opt = _opt(request)
    ha = _ha(request)
    cfg = opt.cfg
    start, end = _today_bounds_local()
    start_ms = _to_ms(start)
    end_ms = _to_ms(end)
    entity_ids = [
        cfg.battery_soc_sensor,
        cfg.min_soc_to_sunrise_helper,
        cfg.pv_power_sensor,
        cfg.solar_power_now_sensor,
        cfg.consumed_power_sensor,
        cfg.price_sensor,
        cfg.feedin_sensor,
    ]
    if cfg.grid_import_power_sensor:
        entity_ids.append(cfg.grid_import_power_sensor)
    if cfg.grid_export_power_sensor:
        entity_ids.append(cfg.grid_export_power_sensor)
    history = await ha.get_history_period(start_time=start, end_time=end, entity_ids=entity_ids)
    by_entity = _parse_history_groups(history)

    battery_series = _build_series(by_entity.get(cfg.battery_soc_sensor, []), _history_float)
    min_soc_series = _build_series(by_entity.get(cfg.min_soc_to_sunrise_helper, []), _history_float)
    pv_series = _build_series(by_entity.get(cfg.pv_power_sensor, []), _history_kw)
    pv_forecast_series = _build_series(by_entity.get(cfg.solar_power_now_sensor, []), lambda item: _history_kw(item, solar_now=True))
    grid_import_series = _build_series(by_entity.get(cfg.grid_import_power_sensor, []), _history_kw) if cfg.grid_import_power_sensor else []
    grid_export_series = _build_series(by_entity.get(cfg.grid_export_power_sensor, []), _history_kw) if cfg.grid_export_power_sensor else []
    load_series = _build_series(by_entity.get(cfg.consumed_power_sensor, []), _history_kw)
    import_price_series = _build_series(by_entity.get(cfg.price_sensor, []), _history_float)
    feedin_price_series = _build_series(by_entity.get(cfg.feedin_sensor, []), _history_float)

    power_timestamps = sorted({
        item["t"]
        for series in (battery_series, min_soc_series, pv_series, pv_forecast_series, grid_import_series, grid_export_series, load_series)
        for item in series
    })
    power_lookup = {
        "battery": {item["t"]: item["value"] for item in battery_series},
        "minSoc": {item["t"]: item["value"] for item in min_soc_series},
        "pv": {item["t"]: item["value"] for item in pv_series},
        "pvForecast": {item["t"]: item["value"] for item in pv_forecast_series},
        "imp": {item["t"]: item["value"] for item in grid_import_series},
        "exp": {item["t"]: item["value"] for item in grid_export_series},
        "load": {item["t"]: item["value"] for item in load_series},
    }
    power = [
        {
            "t": ts,
            "battery": power_lookup["battery"].get(ts),
            "minSoc": power_lookup["minSoc"].get(ts),
            "pv": power_lookup["pv"].get(ts),
            "pvForecast": power_lookup["pvForecast"].get(ts),
            "imp": power_lookup["imp"].get(ts),
            "exp": power_lookup["exp"].get(ts),
            "load": power_lookup["load"].get(ts),
        }
        for ts in power_timestamps
    ]

    price = [
        {
            "t": ts,
            "imp": imp.get("value"),
            "fit": fit.get("value"),
        }
        for ts, imp, fit in [
            (
                item["t"],
                item,
                next((x for x in feedin_price_series if x["t"] == item["t"]), {"value": None}),
            )
            for item in import_price_series
        ]
    ]
    feedin_only = [
        {"t": item["t"], "imp": None, "fit": item["value"]}
        for item in feedin_price_series
        if not any(existing["t"] == item["t"] for existing in price)
    ]
    price = _merge_points(price, feedin_only)

    memory_power = getattr(opt, "_chart_history_power", [])
    memory_price = getattr(opt, "_chart_history_price", [])
    merged_power = _merge_points(power, memory_power)
    merged_price = _merge_points(price, memory_price)
    return {
        "power": _resample_combined_rows(
            merged_power,
            ["battery", "minSoc", "pv", "pvForecast", "imp", "exp", "load"],
            start_ms,
            end_ms,
        ),
        "price": _resample_combined_rows(
            merged_price,
            ["imp", "fit"],
            start_ms,
            end_ms,
        ),
    }


@router.get("/status")
async def get_status(request: Request) -> dict[str, Any]:
    opt = _opt(request)
    ha = _ha(request)
    cfg = opt.cfg
    connected = await ha.ping()
    s = opt.last_state
    d = opt.last_decision
    data_age_seconds: float | None = None
    stale_data = True
    if s:
        data_age_seconds = (datetime.now(timezone.utc) - s.timestamp.astimezone(timezone.utc)).total_seconds()
        stale_data = data_age_seconds > max(45, int(settings.poll_interval_seconds) * 2)
    effective_mode = _effective_mode_label(opt, s, cfg)
    manual_active = effective_mode not in {str(getattr(cfg, "automated_option", "Automated")), ""}
    manual_targets = _manual_display_targets(opt, s, effective_mode, cfg) if manual_active else None
    battery_power_kw = _live_battery_power_kw(s, d, manual_targets)
    outcome_reason = _live_outcome_reason(effective_mode, d, opt)
    def _manual_float(key: str, fallback: Any) -> Any:
        if not manual_targets:
            return fallback
        raw = manual_targets.get(key)
        if raw is None:
            return fallback
        try:
            return float(raw)
        except (TypeError, ValueError):
            return fallback

    display_ems_mode = manual_targets.get("ems_mode") if manual_targets else (s.current_ems_mode if s else (d.ems_mode if d else None))
    display_export_limit = _manual_float("grid_export_limit", s.current_export_limit if s else (d.export_limit if d else None))
    display_import_limit = _manual_float("grid_import_limit", s.current_import_limit if s else (d.import_limit if d else None))
    display_pv_max = _manual_float("pv_max_power_limit", s.current_pv_max_power_limit if s else (d.pv_max_power_limit if d else None))
    display_ess_charge = _manual_float("ess_charge_limit", s.current_ess_charge_limit if s else (d.ess_charge_limit if d else None))
    display_ess_discharge = _manual_float("ess_discharge_limit", s.current_ess_discharge_limit if s else (d.ess_discharge_limit if d else None))
    trace_gates = d.trace_gates if d and isinstance(d.trace_gates, dict) else {}
    trace_values = d.trace_values if d and isinstance(d.trace_values, dict) else {}
    solar_surplus_status = _solar_surplus_status(d, manual_active=manual_active)
    return {
        "runtime_signature": getattr(opt, "runtime_signature", "unknown"),
        "morning_slow_charge_runtime_disabled": bool(
            getattr(opt, "_morning_slow_charge_runtime_disabled", False)
        ),
        "connected": connected,
        "ws_connected": opt.ws_connected,
        "stale_data": stale_data,
        "data_age_seconds": data_age_seconds,
        "power_status": _dashboard_power_status(s, d, cfg, effective_mode, manual_targets),
        "config_time_warnings": getattr(opt, "config_time_warnings", []),
        "last_update": s.timestamp.isoformat() if s else None,
        "battery_soc": s.battery_soc if s else None,
        "available_discharge_energy_kwh": s.available_discharge_energy_kwh if s else None,
        "pv_kw": s.pv_kw if s else None,
        "load_kw": s.load_kw if s else None,
        "grid_import_power_kw": s.grid_import_power_kw if s else None,
        "grid_export_power_kw": s.grid_export_power_kw if s else None,
        "battery_power_sensor_kw": s.battery_power_sensor_kw if s else None,
        "feedin_price": s.feedin_price if s else None,
        "current_price": s.current_price if s else None,
        "feedin_price_cents": s.feedin_price_cents if s else None,
        "current_price_cents": s.current_price_cents if s else None,
        "solar_power_now_kw": s.solar_power_now_kw if s else None,
        "ems_mode": display_ems_mode,
        "export_limit": display_export_limit,
        "import_limit": display_import_limit,
        "effective_export_setpoint": (
            0.01 if display_export_limit is not None and float(display_export_limit) <= 0 else display_export_limit
        ),
        "effective_import_setpoint": (
            0.01 if display_import_limit is not None and float(display_import_limit) <= 0 else display_import_limit
        ),
        "pv_max_power_limit": display_pv_max,
        "ess_charge_limit": display_ess_charge,
        "ess_discharge_limit": display_ess_discharge,
        "battery_eta": d.battery_eta_formatted if d else None,
        "battery_power_kw": battery_power_kw,
        "outcome_reason": outcome_reason,
        "is_evening_or_night": (d.is_evening_or_night if d else None) if not manual_active else False,
        "morning_dump_active": (d.morning_dump_active if d else None) if not manual_active else False,
        "standby_holdoff_active": (d.standby_holdoff_active if d else None) if not manual_active else False,
        "morning_slow_charge_active": (d.morning_slow_charge_active if d else None) if not manual_active else False,
        "morning_pv_cutoff": _morning_pv_cutoff_status(
            d, manual_active=manual_active,
            poll_interval_seconds=getattr(cfg, "poll_interval_seconds", 0),
        ),
        "evening_export_boost_active": d.evening_export_boost_active if d else None,
        "solar_surplus_bypass": d.solar_surplus_bypass if d else None,
        **solar_surplus_status,
        "pv_safeguard_active": d.pv_safeguard_active if d else None,
        "battery_full_safeguard": d.battery_full_safeguard if d else None,
        "export_spike_active": d.export_spike_active if d else None,
        "sunrise_soc_target": d.sunrise_soc_target if d else None,
        "min_soc_to_sunrise": d.min_soc_to_sunrise if d else None,
        "forecast_remaining": s.forecast_remaining_kwh if s else None,
        "forecast_today": s.forecast_today_kwh if s else None,
        "forecast_tomorrow": s.forecast_tomorrow_kwh if s else None,
        "price_forecast_curve": _serialize_forecast_curve(
            s.price_forecast_entries if s else [],
            cfg.price_forecast_time_key,
            cfg.price_forecast_value_key,
        ),
        "feedin_forecast_curve": _serialize_forecast_curve(
            s.feedin_forecast_entries if s else [],
            cfg.price_forecast_time_key,
            cfg.feedin_forecast_value_key,
        ),
        "solar_forecast_curve": _serialize_forecast_curve(
            s.solcast_detailed if s else [],
            "period_start",
            "pv_estimate",
        ),
        "demand_window": s.demand_window_active if s else None,
        "price_spike": s.price_spike_active if s else None,
        "ha_control_enabled": s.ha_control_enabled if s else None,
        "price_is_estimated": s.price_is_estimated if s else None,
        "daily_export_kwh": s.daily_export_kwh if s else None,
        "daily_import_kwh": s.daily_import_kwh if s else None,
        "daily_pv_kwh": s.daily_pv_kwh if s else None,
        "daily_load_kwh": s.daily_load_kwh if s else None,
        "daily_battery_charge_kwh": s.daily_battery_charge_kwh if s else None,
        "daily_battery_discharge_kwh": s.daily_battery_discharge_kwh if s else None,
        "sigenergy_mode": effective_mode,
        "next_sunrise_ts": datetime.fromtimestamp(s.next_sunrise_ts, tz=timezone.utc).isoformat() if s and s.next_sunrise_ts else None,
        "next_sunset_ts": datetime.fromtimestamp(s.next_sunset_ts, tz=timezone.utc).isoformat() if s and s.next_sunset_ts else None,
        "export_reason": (
            (getattr(opt, "msc_export_pending_reason", None) if not manual_active else None)
            or (d.export_reason if d else None)
        ),
        "import_reason": d.import_reason if d else None,
        "battery_capacity_kwh": s.battery_capacity_kwh if s else None,
        "ess_max_charge_kw": s.ess_max_charge_kw if s else None,
        "ess_max_discharge_kw": s.ess_max_discharge_kw if s else None,
        "sun_elevation": s.sun_elevation if s else None,
        "hours_to_sunrise": d.hours_to_sunrise if d else None,
        "hours_to_sunset": s.hours_to_sunset if s else None,
        "protected_reserve_soc": d.protected_reserve_soc if d else None,
        "export_surplus_soc": d.export_surplus_soc if d else None,
        "stored_energy_value_floor": d.stored_energy_value_floor if d else None,
        "export_value_gate_would_allow": d.export_value_gate_would_allow if d else None,
        "export_value_gate_would_block": d.export_value_gate_would_block if d else None,
        "export_value_gate_reason": d.export_value_gate_reason if d else None,
        "export_value_gate_mode": trace_values.get("export_value_gate_mode") if d else None,
        "export_value_gate_block_reason": trace_values.get("export_value_gate_block_reason") if d else None,
        "export_value_gate_fit_cents": trace_values.get("export_value_gate_fit_cents") if d else None,
        "export_value_gate_floor_cents": trace_values.get("export_value_gate_floor_cents") if d else None,
        "export_value_gate_difference_cents": trace_values.get("export_value_gate_difference_cents") if d else None,
        "export_value_gate_export_type": trace_values.get("export_value_gate_export_type") if d else None,
        "pv_surplus_initiation_source": trace_values.get("pv_surplus_initiation_source") if d else None,
        "pv_surplus_estimated_init_reason": trace_values.get("pv_surplus_estimated_init_reason") if d else None,
        "pv_surplus_probe_export_cap_kw": trace_values.get("pv_surplus_probe_export_cap_kw") if d else None,
        "export_value_gate_pv_surplus_kw": trace_values.get("export_value_gate_pv_surplus_kw") if d else None,
        "today_import_topup_kwh": trace_values.get("today_import_topup_kwh") if d else None,
        "today_highest_actual_import_price": trace_values.get("today_highest_actual_import_price") if d else None,
        "import_cost_export_floor": trace_values.get("import_cost_export_floor") if d else None,
        "effective_battery_export_floor": trace_values.get("effective_battery_export_floor") if d else None,
        "battery_export_policy": {
            key: trace_values.get(key) for key in (
                "battery_export_tier", "battery_export_selected_soc_floor",
                "battery_export_protected_soc_floor", "battery_export_control_soc_floor",
                "battery_export_candidate_eligible", "battery_export_rejection",
                "battery_export_binding_protection", "battery_export_calculated_power_kw",
                "battery_export_final_owner", "morning_preemption_requested",
                "morning_preempted", "morning_preemption_reason",
            )
        },
        "actual_import_cost_guard_reason": trace_values.get("actual_import_cost_guard_reason") if d else None,
        "topoff_target_soc": trace_values.get("topoff_target_soc") if d else None,
        "battery_discharge_kw_for_pv_only": trace_values.get("battery_discharge_kw_for_pv_only") if d else None,
        "battery_flow_source_for_pv_only": trace_values.get("battery_flow_source_for_pv_only") if d else None,
        "solar_potential_kw": trace_values.get("solar_potential_kw") if d else None,
        "export_value_gate_enforcement_active": trace_gates.get("export_value_gate_enforcement_active") if d else None,
        "export_value_gate_veto_active": trace_gates.get("export_value_gate_veto_active") if d else None,
        "export_value_gate_pv_surplus_initiated_active": trace_gates.get("export_value_gate_pv_surplus_initiated_active") if d else None,
        "export_value_gate_pv_surplus_carveout_active": trace_gates.get("export_value_gate_pv_surplus_carveout_active") if d else None,
        "pv_surplus_export_allowed_below_import_floor": trace_gates.get("pv_surplus_export_allowed_below_import_floor") if d else None,
        "pv_surplus_only_proven": trace_gates.get("pv_surplus_only_proven") if d else None,
        "pv_surplus_estimated_init_enabled": trace_gates.get("pv_surplus_estimated_init_enabled") if d else None,
        "pv_surplus_estimated_init_active": trace_gates.get("pv_surplus_estimated_init_active") if d else None,
        "pv_surplus_topoff_block_active": trace_gates.get("pv_surplus_topoff_block_active") if d else None,
        "topoff_target_met": trace_gates.get("topoff_target_met") if d else None,
        "import_cost_floor_trusted": trace_gates.get("import_cost_floor_trusted") if d else None,
        "import_cost_floor_unknown": trace_gates.get("import_cost_floor_unknown") if d else None,
        "import_cost_floor_block_active": trace_gates.get("import_cost_floor_block_active") if d else None,
        "actual_import_cost_guard_active": trace_gates.get("actual_import_cost_guard_active") if d else None,
        "actual_import_cost_guard_blocking": trace_gates.get("actual_import_cost_guard_blocking") if d else None,
        "automatic_export_blocked_below_actual_import_cost": trace_gates.get("automatic_export_blocked_below_actual_import_cost") if d else None,
        "pv_only_discharge_ok": trace_gates.get("pv_only_discharge_ok") if d else None,
        "pv_only_ems_safe": trace_gates.get("pv_only_ems_safe") if d else None,
        "pv_cap_active": trace_gates.get("pv_cap_active") if d else None,
        "pv_cap_reason": trace_values.get("pv_cap_reason") if d else None,
        "current_pv_max_limit_kw": trace_values.get("current_pv_max_limit_kw") if d else None,
        "desired_pv_max_limit_kw": trace_values.get("desired_pv_max_limit_kw") if d else None,
        "normal_pv_max_limit_kw": trace_values.get("normal_pv_max_limit_kw") if d else None,
        "measured_pv_surplus_kw": trace_values.get("measured_pv_surplus_kw") if d else None,
        "estimated_pv_surplus_kw": trace_values.get("estimated_pv_surplus_kw") if d else None,
        "hidden_pv_surplus_kw": trace_values.get("hidden_pv_surplus_kw") if d else None,
        "hidden_pv_possible": trace_gates.get("hidden_pv_possible") if d else None,
        "pv_surplus_trusted_for_export": trace_gates.get("pv_surplus_trusted_for_export") if d else None,
        "curtailment_diagnostic_reason": trace_values.get("curtailment_diagnostic_reason") if d else None,
        "last_cycle_started": opt.last_cycle_started.isoformat() if getattr(opt, "last_cycle_started", None) else None,
        "last_cycle_completed": opt.last_cycle_completed.isoformat() if getattr(opt, "last_cycle_completed", None) else None,
        "last_cycle_error": getattr(opt, "last_cycle_error", ""),
    }


@router.get("/health")
async def health(request: Request) -> JSONResponse:
    opt = _opt(request)
    completed = getattr(opt, "last_cycle_completed", None)
    err = getattr(opt, "last_cycle_error", "")
    stale = True
    if completed:
        age = (datetime.now(timezone.utc) - completed).total_seconds()
        stale = age > max(60, int(settings.poll_interval_seconds) * 4)
    status = "healthy"
    if err or stale:
        status = "degraded"
    payload = {
        "status": status,
        "ws_connected": opt.ws_connected,
        "stale": stale,
        "last_cycle_completed": completed.isoformat() if completed else None,
        "last_error": err,
    }
    return JSONResponse(payload, status_code=200 if status == "healthy" else 503)


@router.get("/price_tracking")
async def price_tracking(request: Request, date: Optional[str] = None, limit: int = 2000) -> dict[str, Any]:
    _require_config_read_auth(request)
    limit = max(1, min(limit, 20000))
    rows = await _storage_call(request, "get_price_events", "price_tracking_events", date=date, limit=limit)
    return {"rows": rows}


@router.get("/daily_earnings")
async def daily_earnings(request: Request, date: Optional[str] = None) -> dict[str, Any]:
    _require_config_read_auth(request)
    try:
        return await _opt(request).daily_earnings_summary(date=date)
    except StorageUnavailable as exc:
        raise _storage_error(exc) from exc


@router.get("/earnings_history")
async def earnings_history(request: Request, days: int = 7) -> dict[str, Any]:
    _require_config_read_auth(request)
    try:
        return await _opt(request).earnings_history(days=days)
    except StorageUnavailable as exc:
        raise _storage_error(exc) from exc


@router.post("/run_cycle")
async def run_cycle(request: Request) -> dict[str, Any]:
    _require_mutation_auth(request)
    opt = _opt(request)
    d = await opt.run_once()
    _record_audit(
        request,
        action="run_cycle",
        result="ok",
        new_value={
            "ems_mode": d.ems_mode,
            "export_limit": d.export_limit,
            "import_limit": d.import_limit,
        },
    )
    return {
        "ok": True,
        "ems_mode": d.ems_mode,
        "export_limit": d.export_limit,
        "import_limit": d.import_limit,
        "outcome_reason": d.outcome_reason,
    }


class ModeRequest(BaseModel):
    mode: str


@router.post("/set_mode")
async def set_mode(request: Request, body: ModeRequest) -> dict[str, Any]:
    _require_mutation_auth(request)
    opt = _opt(request)
    cfg = opt.cfg
    if body.mode not in _allowed_manual_modes(cfg):
        raise HTTPException(status_code=400, detail=f"Unsupported mode: {body.mode}")
    old_mode = opt.last_state.sigenergy_mode if opt.last_state else None
    try:
        await opt.apply_manual_mode(
            body.mode, authorize_before_apply=lambda: _require_mutation_auth(request),
        )
        _record_audit(
            request,
            action="set_mode",
            result="ok",
            target_key="sigenergy_mode",
            old_value=old_mode,
            new_value=body.mode,
        )
        return {"ok": True, "mode": body.mode}
    except HTTPException:
        raise
    except Exception as exc:
        _record_audit(
            request,
            action="set_mode",
            result="error",
            target_key="sigenergy_mode",
            old_value=old_mode,
            new_value=body.mode,
            details={"error": str(exc)},
        )
        raise HTTPException(status_code=500, detail=str(exc))


class ESSRequest(BaseModel):
    ems_mode: str
    grid_export_limit: float
    grid_import_limit: float
    pv_max_power_limit: float
    ha_control: Optional[bool] = None
    ess_charge_limit: Optional[float] = None
    ess_discharge_limit: Optional[float] = None


class ESSFieldsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ems_mode: str | None = None
    grid_export_limit: float | None = None
    grid_import_limit: float | None = None
    pv_max_power_limit: float | None = None
    ess_charge_limit: float | None = None
    ess_discharge_limit: float | None = None
    ha_control: bool | None = None


_ESS_COMMANDS = (
    ("ems_mode", "ems_mode_select", "select_option", "set EMS mode"),
    ("grid_export_limit", "grid_export_limit", "set_number", "set grid export limit"),
    ("grid_import_limit", "grid_import_limit", "set_number", "set grid import limit"),
    ("pv_max_power_limit", "pv_max_power_limit", "set_number", "set PV max power limit"),
    ("ess_charge_limit", "ess_max_charging_limit", "set_number", "set ESS charge limit"),
    ("ess_discharge_limit", "ess_max_discharging_limit", "set_number", "set ESS discharge limit"),
    ("ha_control", "ha_control_switch", None, "HA control"),
)


def _require_ha_service_success(success: bool, operation: str) -> None:
    if not success:
        raise RuntimeError(f"Home Assistant service call failed: {operation}")


class _DirectESSModeConflict(RuntimeError):
    pass


async def _require_direct_ess_selection(
    opt: Any, previous: _DirectESSSelection | None,
) -> _DirectESSSelection:
    current = await opt._read_direct_ess_control_selection()
    if current is None or (previous is not None and current.regressed_since(previous)):
        raise _DirectESSModeConflict("Current SigEnergy Mode could not be verified")
    if previous is not None and not current.matches(previous):
        raise _DirectESSModeConflict("SigEnergy Mode changed during the direct ESS request")
    return current


@router.post("/set_ess")
async def set_ess(request: Request, body: ESSRequest) -> dict[str, Any]:
    _require_mutation_auth(request)
    async with _opt(request)._control_lock:
        _require_mutation_auth(request)
        return await _set_ess_locked(request, body)


@router.post("/set_ess_fields")
async def set_ess_fields(request: Request, body: ESSFieldsRequest) -> dict[str, Any]:
    _require_mutation_auth(request)
    async with _opt(request)._control_lock:
        _require_mutation_auth(request)
        return await _set_ess_locked(request, body)


async def _set_ess_locked(request: Request, body: ESSRequest | ESSFieldsRequest) -> dict[str, Any]:
    opt = _opt(request)
    ha = _ha(request)
    cfg = opt.cfg
    edited_fields_only = isinstance(body, ESSFieldsRequest)
    submitted = body.model_dump(exclude_unset=edited_fields_only)
    charge_cap_kw, discharge_cap_kw = _state_power_caps_kw(opt)
    field_errors: list[dict[str, str]] = []
    if edited_fields_only:
        if not submitted:
            field_errors.append({"key": "fields", "error": "at least one edited field is required"})
        for name, value in submitted.items():
            if value is None:
                field_errors.append({"key": name, "error": "an explicit value is required"})
        if body.ems_mode is not None and body.ems_mode.strip().lower() in {"", "---", "unknown", "unavailable"}:
            field_errors.append({"key": "ems_mode", "error": "an available EMS mode is required"})
    caps = {
        "grid_export_limit": discharge_cap_kw,
        "grid_import_limit": charge_cap_kw,
        "pv_max_power_limit": max(charge_cap_kw, discharge_cap_kw),
        "ess_charge_limit": charge_cap_kw,
        "ess_discharge_limit": discharge_cap_kw,
    }
    for name, cap in caps.items():
        number = submitted.get(name)
        if number is not None and not (0.0 <= number <= cap):
            field_errors.append(
                {
                    "key": name,
                    "error": f"value {number} kW is outside allowed range 0-{cap:.2f} kW",
                }
            )
    if field_errors:
        _record_audit(
            request,
            action="set_ess",
            result="validation_error",
            details={"field_errors": field_errors},
        )
        raise _validation_exception(field_errors)

    old_values = {
        "ems_mode": opt.last_decision.ems_mode if opt.last_decision else None,
        "grid_export_limit": opt.last_decision.export_limit if opt.last_decision else None,
        "grid_import_limit": opt.last_decision.import_limit if opt.last_decision else None,
        "pv_max_power_limit": opt.last_decision.pv_max_power_limit if opt.last_decision else None,
    }
    accepted_fields: list[str] = []
    failed_field: str | None = None
    failure: Exception | None = None
    selection: _DirectESSSelection | None = None
    commands = [
        (name, getattr(cfg, binding), method, operation, submitted[name])
        for name, binding, method, operation in _ESS_COMMANDS
        if submitted.get(name) is not None
    ]
    selector = str(cfg.sigenergy_mode_select).strip().lower()
    try:
        aliased_field = next(
            (name for name, entity_id, *_ in commands if str(entity_id).strip().lower() == selector),
            None,
        )
        if aliased_field is not None:
            failed_field = aliased_field
            raise _DirectESSModeConflict(
                f"Direct ESS field {aliased_field} is bound to the SigEnergy Mode selector"
            )

        for name, entity_id, method, operation, value in commands:
            failed_field = name
            current = await _require_direct_ess_selection(opt, selection)
            if selection is None:
                # The first authorized write may change import between optimizer samples.
                invalidate_accounting = getattr(opt, "invalidate_import_accounting", None)
                if callable(invalidate_accounting):
                    invalidate_accounting("direct_ess_import_boundary")
            selection = current
            if method is not None:
                _require_ha_service_success(await getattr(ha, method)(entity_id, value), operation)
            elif value:
                _require_ha_service_success(await ha.turn_on(entity_id), "enable HA control")
            else:
                _require_ha_service_success(await ha.turn_off(entity_id), "disable HA control")
            accepted_fields.append(name)
            failed_field = None
    except Exception as exc:
        failure = exc

    charge_kw = body.ess_charge_limit if "ess_charge_limit" in accepted_fields else None
    discharge_kw = body.ess_discharge_limit if "ess_discharge_limit" in accepted_fields else None
    if (
        (charge_kw is not None or discharge_kw is not None)
        and selection is not None
        and selection.mode == cfg.block_flow_option
        and (failure is None or (edited_fields_only and not isinstance(failure, _DirectESSModeConflict)))
    ):
        try:
            verified_selection = await _require_direct_ess_selection(opt, selection)
            set_overrides = getattr(opt, "set_direct_ess_overrides", None)
            if callable(set_overrides):
                set_overrides(verified_selection, charge_kw=charge_kw, discharge_kw=discharge_kw)
        except Exception as exc:
            if failure is None:
                failure = exc
            else:
                logger.warning("Could not retain accepted direct ESS charge or discharge overrides", exc_info=True)

    if failure is None:
        _record_audit(
            request,
            action="set_ess",
            result="ok",
            old_value=old_values,
            new_value=submitted,
        )
        return {"ok": True, "accepted_fields": accepted_fields} if edited_fields_only else {"ok": True}

    detail = {
        "message": str(failure),
        "accepted_fields": accepted_fields,
        "failed_field": failed_field,
    }
    interrupted = isinstance(failure, _DirectESSModeConflict)
    legacy_error = str(failure)
    if interrupted and accepted_fields:
        legacy_error += f". Home Assistant accepted {', '.join(accepted_fields)} before the request stopped."
    _record_audit(
        request,
        action="set_ess",
        result="error",
        old_value=old_values,
        new_value=submitted,
        details=detail if edited_fields_only or interrupted else {"error": legacy_error},
    )
    raise HTTPException(
        status_code=409 if interrupted else 500,
        detail=detail if edited_fields_only else legacy_error,
    ) from failure


@router.get("/config")
async def get_config(request: Request) -> dict[str, Any]:
    _require_config_read_auth(request)
    cfg = _opt(request).cfg
    data = cfg.dict()
    for key in _MASKED_KEYS:
        if key in data:
            data[key] = "****"
    managed_env_keys = _haos_managed_env_keys()
    data["_haos_managed_fields"] = sorted(
        key for key in data if _config_key_to_env_var(key) in managed_env_keys
    )
    return data


@router.get("/entities/search")
async def search_entities(request: Request, q: str = "", limit: int = 200, domains: str = "") -> dict[str, Any]:
    _require_config_read_auth(request)
    domain_list = [d.strip().lower() for d in domains.split(",") if d.strip()] if domains else []
    rows = await _ha(request).search_entities(query=q, limit=limit, domains=domain_list)
    return {"rows": rows}


@router.websocket("/ws")
async def ws_status(websocket: WebSocket) -> None:
    await websocket.accept()
    try:
        while True:
            opt = websocket.app.state.optimizer
            s = opt.last_state
            d = opt.last_decision
            effective_mode = _effective_mode_label(opt, s, opt.cfg)
            manual_active = effective_mode not in {str(getattr(opt.cfg, "automated_option", "Automated")), ""}
            manual_targets = _manual_display_targets(opt, s, effective_mode, opt.cfg) if manual_active else None
            battery_power_kw = _live_battery_power_kw(s, d, manual_targets)
            outcome_reason = _live_outcome_reason(effective_mode, d, opt)

            def _manual_float(key: str, fallback: Any) -> Any:
                if not manual_targets:
                    return fallback
                raw = manual_targets.get(key)
                if raw is None:
                    return fallback
                try:
                    return float(raw)
                except (TypeError, ValueError):
                    return fallback

            display_ems_mode = manual_targets.get("ems_mode") if manual_targets else (s.current_ems_mode if s else (d.ems_mode if d else None))
            display_export_limit = _manual_float("grid_export_limit", s.current_export_limit if s else (d.export_limit if d else None))
            display_import_limit = _manual_float("grid_import_limit", s.current_import_limit if s else (d.import_limit if d else None))
            display_pv_max = _manual_float("pv_max_power_limit", s.current_pv_max_power_limit if s else (d.pv_max_power_limit if d else None))
            display_ess_charge = _manual_float("ess_charge_limit", s.current_ess_charge_limit if s else (d.ess_charge_limit if d else None))
            display_ess_discharge = _manual_float("ess_discharge_limit", s.current_ess_discharge_limit if s else (d.ess_discharge_limit if d else None))
            solar_surplus_status = _solar_surplus_status(
                d,
                manual_active=manual_active,
            )
            await websocket.send_json(
                {
                    "ws_connected": opt.ws_connected,
                    "last_update": s.timestamp.isoformat() if s else None,
                    "power_status": _dashboard_power_status(s, d, opt.cfg, effective_mode, manual_targets),
                    "battery_soc": s.battery_soc if s else None,
                    "available_discharge_energy_kwh": s.available_discharge_energy_kwh if s else None,
                    "pv_kw": s.pv_kw if s else None,
                    "load_kw": s.load_kw if s else None,
                    "grid_import_power_kw": s.grid_import_power_kw if s else None,
                    "grid_export_power_kw": s.grid_export_power_kw if s else None,
                    "battery_power_sensor_kw": s.battery_power_sensor_kw if s else None,
                    "solar_power_now_kw": s.solar_power_now_kw if s else None,
                    "forecast_remaining": s.forecast_remaining_kwh if s else None,
                    "current_price": s.current_price if s else None,
                    "feedin_price": s.feedin_price if s else None,
                    "forecast_today": s.forecast_today_kwh if s else None,
                    "daily_export_kwh": s.daily_export_kwh if s else None,
                    "daily_import_kwh": s.daily_import_kwh if s else None,
                    "daily_pv_kwh": s.daily_pv_kwh if s else None,
                    "daily_load_kwh": s.daily_load_kwh if s else None,
                    "daily_battery_charge_kwh": s.daily_battery_charge_kwh if s else None,
                    "daily_battery_discharge_kwh": s.daily_battery_discharge_kwh if s else None,
                    "next_sunrise_ts": datetime.fromtimestamp(s.next_sunrise_ts, tz=timezone.utc).isoformat() if s and s.next_sunrise_ts else None,
                    "next_sunset_ts": datetime.fromtimestamp(s.next_sunset_ts, tz=timezone.utc).isoformat() if s and s.next_sunset_ts else None,
                    "sigenergy_mode": effective_mode,
                    "ha_control_enabled": s.ha_control_enabled if s else None,
                    "ems_mode": display_ems_mode,
                    "export_limit": display_export_limit,
                    "import_limit": display_import_limit,
                    "pv_max_power_limit": display_pv_max,
                    "ess_charge_limit": display_ess_charge,
                    "ess_discharge_limit": display_ess_discharge,
                    "ess_max_charge_kw": s.ess_max_charge_kw if s else None,
                    "ess_max_discharge_kw": s.ess_max_discharge_kw if s else None,
                    "battery_power_kw": battery_power_kw,
                    "sunrise_soc_target": (d.sunrise_soc_target if d else None) if not manual_active else None,
                    "morning_slow_charge_active": (d.morning_slow_charge_active if d else None) if not manual_active else False,
                    "morning_pv_cutoff": _morning_pv_cutoff_status(
                        d, manual_active=manual_active,
                        poll_interval_seconds=getattr(opt.cfg, "poll_interval_seconds", 0),
                    ),
                    "solar_surplus_bypass": d.solar_surplus_bypass if d else None,
                    **solar_surplus_status,
                    "outcome_reason": outcome_reason,
                    "last_cycle_started": opt.last_cycle_started.isoformat() if getattr(opt, "last_cycle_started", None) else None,
                    "last_cycle_completed": opt.last_cycle_completed.isoformat() if getattr(opt, "last_cycle_completed", None) else None,
                    "last_cycle_error": getattr(opt, "last_cycle_error", ""),
                }
            )
            await asyncio.sleep(2)
    except WebSocketDisconnect:
        return


class ConfigUpdateRequest(BaseModel):
    key: str
    value: Any
    persist: bool = False


class ConfigBatchUpdateRequest(BaseModel):
    updates: list[ConfigUpdateRequest]
    persist: bool = False


@router.post("/config")
async def update_config(request: Request, body: ConfigUpdateRequest) -> dict[str, Any]:
    _require_mutation_auth(request)
    async with _opt(request).configuration_transaction():
        # Queued requests must still be authorized after a possible key change.
        _require_mutation_auth(request)
        return _update_config_locked(request, body)


def _update_config_locked(request: Request, body: ConfigUpdateRequest) -> dict[str, Any]:
    cfg = _opt(request).cfg
    if not hasattr(cfg, body.key):
        raise HTTPException(status_code=400, detail=f"Unknown config key: {body.key}")
    old_value = getattr(cfg, body.key)
    try:
        if _config_key_to_env_var(body.key) in _haos_managed_env_keys():
            field_errors = [{"key": body.key, "error": _HAOS_MANAGED_SETTING_ERROR}]
        else:
            coerced = _coerce_config_value(cfg, body.key, body.value)
            err = _validate_config_value(cfg, body.key, coerced)
            field_errors = [{"key": body.key, "error": err}] if err else []
        if not field_errors:
            field_errors.extend(
                _validate_solar_surplus_margin_pair(
                    cfg,
                    {body.key: coerced},
                )
            )
            field_errors.extend(
                _validate_morning_slow_physical_export_pair(
                    cfg,
                    {body.key: coerced},
                )
            )
        if field_errors:
            _record_audit(
                request,
                action="config_update",
                result="validation_error",
                target_key=body.key,
                old_value="****" if body.key in _MASKED_KEYS else old_value,
                new_value="****" if body.key in _MASKED_KEYS else body.value,
                details={"field_errors": field_errors},
            )
            raise _validation_exception(field_errors)
        persisted_keys: list[str] = []
        if body.persist:
            persisted_keys = _persist_config_keys_to_env(
                cfg,
                [body.key],
                {body.key: coerced},
            )
        setattr(cfg, body.key, coerced)
        opt = _opt(request)
        if hasattr(opt, "refresh_config_time_warnings"):
            opt.refresh_config_time_warnings()
        safe_value = "****" if body.key in _MASKED_KEYS else getattr(cfg, body.key)
        _record_audit(
            request,
            action="config_update",
            result="ok",
            target_key=body.key,
            old_value="****" if body.key in _MASKED_KEYS else old_value,
            new_value=safe_value,
            details={"persisted": body.persist, "persisted_keys": persisted_keys},
        )
        return {
            "ok": True,
            "key": body.key,
            "value": safe_value,
            "persisted": body.persist,
            "persisted_keys": persisted_keys,
        }

    except (ValueError, TypeError) as exc:
        _record_audit(
            request,
            action="config_update",
            result="validation_error",
            target_key=body.key,
            old_value="****" if body.key in _MASKED_KEYS else old_value,
            new_value="****" if body.key in _MASKED_KEYS else body.value,
            details={"error": str(exc)},
        )
        raise HTTPException(status_code=400, detail=str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        _record_audit(
            request,
            action="config_update",
            result="error",
            target_key=body.key,
            old_value="****" if body.key in _MASKED_KEYS else old_value,
            new_value="****" if body.key in _MASKED_KEYS else body.value,
            details={"error": str(exc)},
        )
        raise HTTPException(status_code=500, detail=str(exc))


class ThresholdPresetRequest(BaseModel):
    name: str
    payload: dict[str, Any]


@router.get("/audit")
async def audit_events(request: Request, limit: int = 200) -> dict[str, Any]:
    _require_config_read_auth(request)
    rows = await _storage_call(request, "get_audit_events", "audit_events", limit=limit)
    return {"rows": rows}


@router.get("/presets")
async def list_presets(request: Request) -> dict[str, Any]:
    _require_config_read_auth(request)
    return {"presets": await _storage_call(request, "list_threshold_presets", "list_threshold_presets")}


@router.post("/presets")
async def save_preset(request: Request, body: ThresholdPresetRequest) -> dict[str, Any]:
    _require_mutation_auth(request)
    try:
        payload = _sanitize_preset_payload(body.payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await _storage_call(request, "save_threshold_preset", "save_threshold_preset", body.name, payload)
    _record_audit(
        request,
        action="save_preset",
        result="ok",
        target_key=body.name,
        new_value=payload,
    )
    return {"ok": True, "name": body.name.strip(), "payload": payload}


@router.get("/presets/{name}")
async def get_preset(request: Request, name: str) -> dict[str, Any]:
    _require_config_read_auth(request)
    preset = await _storage_call(request, "get_threshold_preset", "get_threshold_preset", name)
    if not preset:
        raise HTTPException(status_code=404, detail="Preset not found")
    return {"preset": preset}


@router.delete("/presets/{name}")
async def delete_preset(request: Request, name: str) -> dict[str, Any]:
    _require_mutation_auth(request)
    deleted = await _storage_call(request, "delete_threshold_preset", "delete_threshold_preset", name)
    _record_audit(
        request,
        action="delete_preset",
        result="ok" if deleted else "not_found",
        target_key=name,
    )
    return {"ok": True, "deleted": deleted}


@router.post("/config/batch")
async def update_config_batch(request: Request, body: ConfigBatchUpdateRequest) -> dict[str, Any]:
    _require_mutation_auth(request)
    async with _opt(request).configuration_transaction():
        _require_mutation_auth(request)
        return _update_config_batch_locked(request, body)


def _update_config_batch_locked(request: Request, body: ConfigBatchUpdateRequest) -> dict[str, Any]:
    cfg = _opt(request).cfg

    if not body.updates:
        return {"ok": True, "updated": {}}

    coerced_updates: dict[str, Any] = {}
    field_errors: list[dict[str, str]] = []
    managed_env_keys = _haos_managed_env_keys()
    for item in body.updates:
        if not hasattr(cfg, item.key):
            field_errors.append({"key": item.key, "error": "Unknown config key"})
            continue
        if _config_key_to_env_var(item.key) in managed_env_keys:
            field_errors.append({"key": item.key, "error": _HAOS_MANAGED_SETTING_ERROR})
            continue
        try:
            coerced = _coerce_config_value(cfg, item.key, item.value)
            err = _validate_config_value(cfg, item.key, coerced)
            if err:
                field_errors.append({"key": item.key, "error": err})
            else:
                coerced_updates[item.key] = coerced
        except Exception as exc:
            field_errors.append({"key": item.key, "error": str(exc)})

    if not field_errors:
        field_errors.extend(
            _validate_solar_surplus_margin_pair(cfg, coerced_updates)
        )
        field_errors.extend(
            _validate_morning_slow_physical_export_pair(cfg, coerced_updates)
        )

    if field_errors:
        _record_audit(
            request,
            action="config_batch_update",
            result="validation_error",
            details={"field_errors": field_errors},
        )
        raise _validation_exception(field_errors)

    old_values = {
        k: ("****" if k in _MASKED_KEYS else getattr(cfg, k))
        for k in coerced_updates.keys()
    }

    persisted_keys: list[str] = []
    try:
        if body.persist:
            persisted_keys = _persist_config_keys_to_env(
                cfg,
                list(coerced_updates.keys()),
                coerced_updates,
            )
    except Exception as exc:
        safe_updated = {
            k: ("****" if k in _MASKED_KEYS else v)
            for k, v in coerced_updates.items()
        }
        _record_audit(
            request,
            action="config_batch_update",
            result="error",
            old_value=old_values,
            new_value=safe_updated,
            details={"error": str(exc)},
        )
        raise HTTPException(status_code=500, detail=str(exc))

    for key, value in coerced_updates.items():
        setattr(cfg, key, value)

    opt = _opt(request)
    if hasattr(opt, "refresh_config_time_warnings"):
        opt.refresh_config_time_warnings()

    safe_updated = {k: ("****" if k in _MASKED_KEYS else v) for k, v in coerced_updates.items()}
    _record_audit(
        request,
        action="config_batch_update",
        result="ok",
        old_value=old_values,
        new_value=safe_updated,
        details={"persisted": body.persist, "persisted_keys": persisted_keys},
    )
    return {
        "ok": True,
        "updated": safe_updated,
        "persisted": body.persist,
        "persisted_keys": persisted_keys,
    }


# ── In-process log ring buffer ────────────────────────────────────────────────
import logging as _logging
import collections as _collections
import csv as _csv
import io as _io
from fastapi.responses import StreamingResponse, PlainTextResponse

_LOG_BUFFER: _collections.deque = _collections.deque(maxlen=500)


class _UILogHTTPFilter(_logging.Filter):
    """Keep routine successful HTTP polls out of this handler's bounded ring."""

    _successful_response = re.compile(
        r'HTTP Request: [A-Z]+ \S+ "HTTP/[0-9]+(?:\.[0-9]+)? '
        r'2[0-9]{2}(?: [^"\r\n]*)?"'
    )

    def filter(self, record: _logging.LogRecord) -> bool:
        if record.name != "httpx" or record.levelno != _logging.INFO:
            return True
        try:
            return self._successful_response.fullmatch(record.getMessage()) is None
        except Exception:
            # Unknown formats stay visible; diagnostic filtering must not raise.
            return True


class _UILogHandler(_logging.Handler):
    def emit(self, record):
        try:
            _LOG_BUFFER.appendleft(self.format(record))
        except Exception:
            pass

# Filter only the UI handler; console and other handlers retain full HTTP logs.
_handler = _UILogHandler()
_handler.addFilter(_UILogHTTPFilter())
_handler.setFormatter(_logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s", datefmt="%Y-%m-%dT%H:%M:%S"))
_handler._sigenergy_ui_log_handler = True
_root_logger = _logging.getLogger()
if not any(getattr(h, "_sigenergy_ui_log_handler", False) for h in _root_logger.handlers):
    _root_logger.addHandler(_handler)
if _root_logger.level == _logging.NOTSET or _root_logger.level > _logging.INFO:
    _root_logger.setLevel(_logging.INFO)


@router.get("/logs")
async def get_logs(request: Request, n: int = 200) -> PlainTextResponse:
    lines = list(_LOG_BUFFER)[:n]
    return PlainTextResponse("\n".join(lines))


@router.get("/logs/download")
async def download_logs(request: Request, n: int = 500) -> PlainTextResponse:
    lines = list(_LOG_BUFFER)[: max(1, min(int(n), 5000))]
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return PlainTextResponse(
        "\n".join(lines),
        headers={"Content-Disposition": f"attachment; filename=sigenergy_logs_{ts}.log"},
    )


def _decision_trace_preview_row(row: dict[str, Any]) -> dict[str, str | float | None]:
    def section(key: str) -> dict[str, Any]:
        value = row.get(key)
        return value if isinstance(value, dict) else {}

    def short_text(value: Any, limit: int = 80) -> str | None:
        return value[:limit] if isinstance(value, str) else None

    def number(value: Any) -> float | None:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        try:
            parsed = float(value)
        except OverflowError:
            return None
        return parsed if math.isfinite(parsed) else None

    summary = section("summary")
    application = section("application")
    values = section("values")
    return {
        "ts": short_text(row.get("ts")),
        "ems_mode": short_text(summary.get("ems_mode")),
        "outcome_reason": short_text(summary.get("outcome_reason"), limit=240),
        "export_limit_kw": number(summary.get("export_limit_kw")),
        "ess_charge_limit_kw": number(summary.get("ess_charge_limit_kw")),
        "application_status": short_text(application.get("status")),
        "solar_provider_state": short_text(values.get("solar_provider_state")),
        "solar_provider_reason": short_text(values.get("solar_provider_reason")),
        "solar_provider_verified_polled": short_text(values.get("solar_provider_verified_polled")),
        "solar_provider_deadline": short_text(values.get("solar_provider_deadline")),
    }


@router.get("/decision_trace/preview")
async def get_decision_trace_preview(request: Request) -> dict[str, list[dict[str, str | float | None]]]:
    _require_config_read_auth(request)
    rows = _opt(request).decision_trace(limit=20)
    return {"rows": [_decision_trace_preview_row(row) for row in rows]}


@router.get("/decision_trace")
async def get_decision_trace(
    request: Request, limit: int = 200, as_array: bool = False,
) -> dict[str, Any] | list[dict[str, Any]]:
    _require_config_read_auth(request)
    rows = _opt(request).decision_trace(limit=max(1, min(int(limit), 2000)))
    return rows if as_array else {"rows": rows}


class _TraceDownloadResponse(StreamingResponse):
    def __init__(self, download: TraceDownload, **kwargs: Any) -> None:
        self.download = download
        super().__init__(download.async_chunks(), **kwargs)

    async def __call__(self, scope, receive, send) -> None:
        try:
            # Total lifetime includes worker opening and slow/stalled sends.
            async with asyncio.timeout(max(0, self.download.deadline - time.monotonic())):
                await super().__call__(scope, receive, send)
        finally:
            # Also closes handles if disconnected before iteration starts, or
            # if StreamingResponse exits through a send/read error.
            await self.download.async_close()


def _trace_store(request: Request):
    store = getattr(request.app.state, "decision_trace_store", None)
    if store is None or not store.ready:
        raise HTTPException(status_code=503, detail="24-hour trace storage unavailable", headers={"Cache-Control": "no-store"})
    return store


@router.post("/decision_trace/24h/download-ticket")
async def decision_trace_download_ticket(request: Request) -> JSONResponse:
    _require_config_read_auth(request)
    store = _trace_store(request)
    try:
        ticket = store.issue_ticket()
    except ValueError as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Cache-Control": "no-store"}) from exc
    return JSONResponse(
        {"url": f"api/decision_trace/24h/download?ticket={ticket}", "expires_in": TICKET_SECONDS},
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/decision_trace/24h/download")
async def download_decision_trace_24h(request: Request, ticket: str | None = None) -> StreamingResponse:
    if ticket is None:
        _require_config_read_auth(request)
    else:
        # Invalid tickets never fall back to otherwise permissive read auth.
        store = _trace_store(request)
        if not store.consume_ticket(ticket):
            raise HTTPException(status_code=401, detail="Invalid or expired trace download ticket", headers={"Cache-Control": "no-store"})
    store = _trace_store(request)
    now = datetime.now(timezone.utc)
    try:
        deadline = store.reserve_download()
    except ValueError as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Cache-Control": "no-store"}) from exc

    def open_reserved():
        try:
            return store.open_download(now, True, deadline)
        except Exception:
            store.release_download()
            raise

    try:
        opening = asyncio.wrap_future(store.submit_work(open_reserved))
    except Exception as exc:
        store.release_download()
        raise HTTPException(status_code=503, detail="24-hour trace workers unavailable", headers={"Cache-Control": "no-store"}) from exc
    try:
        download = await asyncio.wait_for(asyncio.shield(opening), max(0, deadline - time.monotonic()))
    except (asyncio.CancelledError, TimeoutError) as exc:
        # Disconnect during worker-side opening must not abandon pinned handles.
        def discard(completed):
            try:
                abandoned = completed.result()
            except Exception:
                logger.exception("Cancelled decision trace download could not open storage")
            else:
                store.submit_work(abandoned.close)
        opening.add_done_callback(discard)
        if isinstance(exc, TimeoutError):
            raise HTTPException(status_code=504, detail="24-hour trace download timed out", headers={"Cache-Control": "no-store"}) from exc
        raise
    except Exception as exc:
        logger.exception("Unable to open decision trace download")
        raise HTTPException(status_code=503, detail="24-hour trace storage unavailable", headers={"Cache-Control": "no-store"}) from exc
    return _TraceDownloadResponse(
        download,
        media_type="application/x-ndjson",
        headers={
            "Content-Disposition": f'attachment; filename="sigenergy_decision_trace_24h_{now:%Y%m%dT%H%M%SZ}.jsonl"',
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Trace-Possible-Gaps": str(download.possible_gaps).lower(),
        },
    )


@router.get("/history")
async def get_history(request: Request) -> dict[str, Any]:
    """Return chart history backfilled from Home Assistant recorder plus runtime memory."""
    try:
        return await _history_backfill(request)
    except Exception as exc:
        logger.warning("History backfill failed, falling back to in-memory history: %s", exc)
        opt = _opt(request)
        return {
            "power": getattr(opt, "_chart_history_power", []),
            "price": getattr(opt, "_chart_history_price", []),
        }


@router.get("/export_csv")
async def export_csv(request: Request) -> StreamingResponse:
    """Download current entities as CSV."""
    opt = _opt(request)
    cfg = opt.cfg
    s = opt.last_state
    d = opt.last_decision
    if not s:
        raise HTTPException(status_code=503, detail="No data yet")

    rows = [
        ["key", "entity", "value", "unit"],
        ["battery_soc", cfg.battery_soc_sensor, s.battery_soc, "%"],
        ["pv_power", cfg.pv_power_sensor, s.pv_kw, "kW"],
        ["load_power", cfg.consumed_power_sensor, s.load_kw, "kW"],
        ["price", cfg.price_sensor, s.current_price, "$/kWh"],
        ["feedin", cfg.feedin_sensor, s.feedin_price, "$/kWh"],
        ["mode", cfg.ems_mode_select, s.current_ems_mode, ""],
        ["grid_export_limit", cfg.grid_export_limit, s.current_export_limit, "kW"],
        ["grid_import_limit", cfg.grid_import_limit, s.current_import_limit, "kW"],
        ["pv_max_power_limit", cfg.pv_max_power_limit, s.current_pv_max_power_limit, "kW"],
        ["forecast_today", cfg.forecast_today_sensor, s.forecast_today_kwh, "kWh"],
        ["forecast_tomorrow", cfg.forecast_tomorrow_sensor, s.forecast_tomorrow_kwh, "kWh"],
        ["forecast_remaining", cfg.forecast_remaining_sensor, s.forecast_remaining_kwh, "kWh"],
        ["daily_export", cfg.daily_export_energy, s.daily_export_kwh, "kWh"],
        ["daily_import", cfg.daily_import_energy, s.daily_import_kwh, "kWh"],
        ["daily_pv", cfg.daily_pv_energy, s.daily_pv_kwh, "kWh"],
        ["daily_load", cfg.daily_load_energy, s.daily_load_kwh, "kWh"],
        ["sunrise_soc_target", "calculated", d.sunrise_soc_target if d else "", "%"],
        ["min_soc_to_sunrise", "calculated", d.min_soc_to_sunrise if d else "", "%"],
        ["outcome_reason", "calculated", d.outcome_reason if d else "", ""],
    ]

    buf = _io.StringIO()
    writer = _csv.writer(buf)
    writer.writerows(rows)
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=sigenergy_entities.csv"},
    )
