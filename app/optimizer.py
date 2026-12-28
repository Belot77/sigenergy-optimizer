"""
SigEnergy Optimizer — core decision engine.

This module is a faithful Python translation of the ~3400-line YAML blueprint
automation (sigenergy_optimiser.yaml).  Every decision variable from the
original Jinja2 template block is now a typed Python method or property.

Architecture:
  - SigEnergyOptimizer.run_forever()  — polling loop
  - SigEnergyOptimizer._read_state()  — bulk-read all HA entities
  - SigEnergyOptimizer._decide()      — pure decision logic, no side effects
  - SigEnergyOptimizer._apply()       — push decisions to HA via REST
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_FLOOR
import logging
import math
import os
from time import monotonic
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, AsyncIterator, Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import Settings
from .control_status import format_battery_eta, format_export_reason, format_import_reason
from .discharge_confirmation import DischargeConfirmation
from .earnings import EarningsService
from .forecast_utils import (
    extract_forecast_entries,
    forecast_entity_candidates,
    forecast_entry_time,
    forecast_entry_value,
    normalize_solcast_detailed_forecast,
    solcast_detailed_forecast_covers,
    solcast_detailed_forecast_energy_for_window,
)
from .ha_client import HAClient
from .import_topup_ledger import ImportTopupLedger
from .morning_dump_recovery import DumpAnchor, DumpRecovery
from .msc_settlement_evidence import MscSettlementEvidence
from .models import (
    BATTERY_EXPORT,
    Decision,
    EXPORT_BLOCKED,
    HVACObservedValue,
    HVACSolarInputContext,
    HVACSolarPermissionResult,
    MSC_SURPLUS_CEILING,
    SolarState,
)
from .state_store import StateStore
from .storage_worker import StorageWorker, StorageUnavailable
from .pv_curtailment_diagnostics import diagnose_pv_curtailment
from .solar_charge_planning import plan_solar_charge
from .solar_provider_handoff import SolarProviderHandoff, evidence_digest
from .solar_reentry import SOLAR_REENTRY_MAX_REPORT_GAP_SECONDS, SolarReentryGuard
from .solar_surplus_budget import (
    _piecewise_refill_timing_budget,
    _solar_surplus_energy_budget,
    _solar_surplus_finite_number,
    _solar_surplus_timing_budget,
)

logger = logging.getLogger(__name__)

# EMS mode string constants
MODE_MAX_SELF = "Maximum Self Consumption"
MODE_CMD_DISCHARGE_PV = "Command Discharging (PV First)"
MODE_CMD_DISCHARGE_ESS = "Command Discharging (ESS First)"
MODE_CMD_CHARGE_PV = "Command Charging (PV First)"
MODE_CMD_CHARGE_GRID = "Command Charging (Grid First)"

DISCHARGE_MODES = {MODE_CMD_DISCHARGE_PV, MODE_CMD_DISCHARGE_ESS}
CHARGE_MODES = {MODE_CMD_CHARGE_PV, MODE_CMD_CHARGE_GRID}

# Manual mode labels for the mode select entity
AUTOMATED_MODES = {"Automated"}

# Maximum time between full cycles even when WebSocket is quiet (safety net)
_HEARTBEAT_INTERVAL = 60  # seconds

# Fixed window for coalescing rapid event bursts before a decision cycle.
_DEBOUNCE_SECONDS = 3.0
_HANDOVER_COALESCE_SECONDS = 0.10
_HANDOVER_PROBE_TIMEOUT_SECONDS = 0.25

# Five event-coalescing windows to bridge a brief measured-surplus dip. Only
# newly reported strong measured surplus may renew this process-local proof.
_SOLAR_SURPLUS_DIP_HOLD_SECONDS = 15.0

# Boost acquisition requires two minutes of sampled eligibility. These are
# independent of event debounce and telemetry freshness, and never delay exit.
_EVENING_BOOST_REENTRY_SECONDS = 120.0
_EVENING_BOOST_MAX_REPORT_GAP_SECONDS = 60.0
_EVENING_BOOST_SPLIT_SUNSET_REASON = "verified_split_sunset_qualification_continues"
_O4_SUNSET_TRACE_WINDOW_SECONDS = 300.0

# Remote EMS switch service-call protection. State is still checked every cycle,
# but unavailable targets are never called and valid-off retries are bounded.
_HA_CONTROL_ENABLE_RETRY_SECONDS = 60.0
_HA_CONTROL_WARNING_INTERVAL_SECONDS = 300.0

# Amber Express reports unchanged Demand Window state on an approximately
# five-minute coordinator heartbeat. Allow normal scheduling/network jitter
# without weakening the separate 120-second inverter-telemetry boundary.
_DEMAND_WINDOW_MAX_AGE_SECONDS = 360.0

_IMPORT_COST_HISTORY_WARNING = (
    " Warning: import-cost history is incomplete; unpriced energy may be "
    "exported at a loss. Available recorded prices still limit applicable "
    "automatic battery exports."
)

# Config attribute names whose entity IDs should trigger event-driven cycles
_TRIGGER_ENTITY_ATTRS = [
    "pv_power_sensor",
    "consumed_power_sensor",
    "battery_power_sensor",
    "grid_import_power_sensor",
    "grid_export_power_sensor",
    "solar_power_now_sensor",
    "rated_capacity_sensor",
    "available_discharge_sensor",
    "ess_rated_discharge_power_sensor",
    "ess_rated_charge_power_sensor",
    "forecast_remaining_sensor",
    "forecast_today_sensor",
    "solcast_api_last_polled_sensor",
    "forecast_tomorrow_sensor",
    "price_forecast_sensor",
    "feedin_forecast_sensor",
    "sun_entity",
    "ems_mode_select",
    "grid_export_limit",
    "grid_import_limit",
    "pv_max_power_limit",
    "ess_max_charging_limit",
    "ess_max_discharging_limit",
    "ha_control_switch",
    "battery_soc_sensor",
    "price_sensor",
    "feedin_sensor",
    "demand_window_sensor",
    "price_spike_sensor",
    "sigenergy_mode_select",
]

# Identity-bearing settings whose old reports/request proof cannot cross activation.
_CONFIG_OWNER_IDENTITY_ATTRS = (
    "sigenergy_mode_select", "automated_option", "manual_option",
    "full_export_option", "full_import_option", "full_import_pv_option",
    "block_flow_option",
)
_CONFIG_IMPORT_ACCOUNTING_ATTRS = (
    *_CONFIG_OWNER_IDENTITY_ATTRS, "daily_import_energy", "grid_import_power_sensor",
    "price_sensor", "ha_control_switch", "ems_mode_select", "grid_import_limit",
    "ha_url", "ha_token",
)
_CONFIG_EVIDENCE_IDENTITY_ATTRS = (
    *_TRIGGER_ENTITY_ATTRS, *_CONFIG_IMPORT_ACCOUNTING_ATTRS,
    "battery_power_sensor_invert",
)

_POWER_LIMIT_MAX_KW = 100.0
# The four values used to derive instantaneous battery flow must describe the
# same physical moment.  The live reader already accepts up to five seconds of
# timestamp jitter; keep derived-flow coherence equally narrow and independent
# of the much wider per-sensor freshness window.
_DERIVED_POWER_FLOW_MAX_SKEW_SECONDS = 5.0
_RUNTIME_SIGNATURE = "2.3.117-haos128"
_SOLAR_HANDOFF_HA_TIMEOUT_SECONDS = 3.0
_MSC_EXPORT_PENDING_REASON = (
    "Waiting for confirmation of export closure and Maximum Self Consumption."
)


@dataclass
class _SolarPhysicalReliefState:
    """Process-local charge feedback; never shared with Morning Slow."""

    relief_kw: float = 0.0
    confirmations: int = 0
    retry: bool = False
    limit_kw: Optional[float] = None
    command_kw: Optional[float] = None
    command_ts: Optional[float] = None
    feedback_ts: Optional[tuple[float, ...]] = None
    target_kw: Optional[float] = None
    baseline_kw: Optional[float] = None
    normal_kw: Optional[float] = None
    trajectory_context: Optional[tuple] = None
    completed_total_kw: Optional[float] = None
    completed_context: Optional[tuple] = None
    completed_command_ts: Optional[float] = None


@dataclass
class _MorningSlowPhysicalReliefState:
    """Process-local Morning charge feedback, independent of Solar relief."""

    relief_kw: float = 0.0
    proposed_relief_kw: Optional[float] = None
    confirmations: int = 0
    retry: bool = False
    context: Optional[tuple] = None
    command_kw: Optional[float] = None
    previous_command_kw: Optional[float] = None
    command_ts: Optional[float] = None
    command_step_kw: float = 0.0
    first_readback_ts: Optional[float] = None
    readback_high_water_ts: Optional[float] = None
    feedback_ts: Optional[tuple[float, ...]] = None
    target_kw: Optional[float] = None


class _DesiredExportLimit(float):
    """Numeric export limit carrying the exact policy branch that produced it."""

    source: str

    def __new__(cls, value: float, source: str) -> "_DesiredExportLimit":
        result = float.__new__(cls, value)
        result.source = source
        return result


@dataclass(frozen=True)
class _ActuatorApplicationResult:
    """Outcome of applying one decision, including any fail-closed fallback."""

    succeeded: bool
    error: str = ""
    fallback_attempted: bool = False
    fallback_succeeded: Optional[bool] = None
    transition_pending: bool = False
    # Generic success also describes Manual/Remote-EMS pauses. Only the real
    # automatic application path may retain Boost qualification or admission.
    automatic_application_completed: bool = False
    automatic_transition_pending: bool = False
    restrictive_settlement_pending: bool = False
    restrictive_settlement_purpose: Optional[str] = None
    restrictive_settlement_cause: Optional[str] = None
    restrictive_settlement_deadline_monotonic: Optional[float] = None
    restrictive_settlement_expired: bool = False
    discharge_pending: DischargeConfirmation | None = None


@dataclass(frozen=True)
class _EveningBoostContext:
    local_day: date
    next_sunrise_ts: Optional[float]
    next_sunset_ts: Optional[float]
    sun_above_horizon: bool
    battery_capacity_kwh: float
    policy: tuple


@dataclass(frozen=True)
class _EveningBoostSunObservation:
    context: _EveningBoostContext
    changed_at_ts: float
    reported_at_ts: float
    evaluated_at_ts: float


@dataclass
class _EveningBoostReentry:
    """Process-local admission evidence, never a claim of physical activation."""

    phase: str = "closed"
    reason: str = "startup_requires_qualification"
    generation: int = 0
    first_report_ts: Optional[float] = None
    last_report_ts: Optional[float] = None
    started_monotonic: Optional[float] = None
    last_report_monotonic: Optional[float] = None
    last_evaluated_monotonic: Optional[float] = None
    last_wall_ts: Optional[float] = None
    context: Optional[_EveningBoostContext] = None
    applied_sunset_proof: Optional[_EveningBoostSunObservation] = None
    qualifying_split_sunset_proof: Optional[_EveningBoostSunObservation] = None


class _DischargeSuperseded(Exception):
    """A newer operator or device owner has replaced the automatic request."""


class _MscTransitionPending(RuntimeError):
    """Intentional restrictive wait; never a completed application."""


class _AcceptedRestrictiveSettlementPending(_MscTransitionPending):
    """Accepted restrictive recovery remains uncommitted and grants no admission."""


class _AcceptedRestrictiveSettlementExpired(RuntimeError):
    """A visible failed attempt; only its cause may seed a fresh restrictive retry."""


@dataclass
class _MscTransition:
    """Unfinished export-close / MSC observation barriers; never persisted."""

    phase: str = "close"
    close_requested_at: Optional[float] = None
    close_request_state: Optional[SolarState] = None
    msc_requested_at: Optional[float] = None
    msc_request_state: Optional[SolarState] = None
    identity: Optional[tuple] = None
    close_accepted: bool = False
    close_value: Optional[float] = None
    msc_accepted: bool = False
    # Scheduling only. Never act on a WS event as actuator evidence.
    boost_origin: tuple | None = None
    demand_exit: bool = False
    wake_request: tuple | None = None
    wake_consumed: tuple | None = None


@dataclass(frozen=True)
class _AcceptedRestrictiveSettlement:
    """One nonextendable observation budget; never an actuator permission."""

    purpose: str
    cause: str
    reason: str
    identity: tuple
    close_request: tuple
    transition: Optional[_MscTransition]
    started_monotonic: float
    deadline_monotonic: float


@dataclass
class _MscMaintenanceEpoch:
    """Completed commands, not permission; later matching reports must qualify."""

    identity: tuple
    target_kw: float
    msc_requested_at: float
    export_requested_at: float
    export_exact: bool = False
    last_ems_reported_at: Optional[float] = None
    last_export_reported_at: Optional[float] = None
    last_checked_at: Optional[float] = None


@dataclass(frozen=True)
class _DirectESSSelection:
    entity_id: str
    mode: str
    changed_at: datetime
    updated_at: datetime
    reported_at: datetime

    def matches(self, previous: _DirectESSSelection) -> bool:
        return (
            self.entity_id == previous.entity_id
            and self.mode == previous.mode
            and self.changed_at == previous.changed_at
        )

    def regressed_since(self, previous: _DirectESSSelection) -> bool:
        return (
            self.changed_at < previous.changed_at
            or self.updated_at < previous.updated_at
            or self.reported_at < previous.reported_at
        )


@dataclass(frozen=True)
class _DirectESSOverride:
    selection: _DirectESSSelection
    kw: float | None


class SigEnergyOptimizer:
    def __init__(self, ha: HAClient, cfg: Settings, *, storage_worker: StorageWorker | None = None) -> None:
        self.ha = ha
        self.cfg = cfg
        self._last_state: Optional[SolarState] = None
        self._last_decision: Optional[Decision] = None
        self._morning_dump_applied_window: Optional[tuple[str, float, float]] = None
        self._morning_pv_floor_continuation: Optional[tuple[str, str]] = None
        self._morning_dump_retired_window_id: Optional[str] = None
        self._morning_dump_floor_retired_window_id: Optional[str] = None
        self._dump_anchor: DumpAnchor | None = None
        self._dump_recovery: DumpRecovery | None = None
        self._dump_recovery_used: str | None = None
        self._dump_generation = 0
        self._evening_boost_reentry = _EveningBoostReentry()
        self._evening_boost_report_high_water: Optional[float] = None
        self._evening_boost_last_clock: Optional[tuple[float, float]] = None
        self._last_daily_summary_date: Optional[datetime] = None
        self._last_morning_summary_date: Optional[datetime] = None
        self._running = False
        self._ws_connected = False
        self._prev_demand_window: bool = False
        self._config_time_warnings: list[str] = self._validate_time_config()
        self._sensor_parse_warning_cache: dict[tuple[str, str], float] = {}
        self._forecast_parse_warning_cache: dict[tuple[str, str, str, str, str], float] = {}
        self._last_ha_control_enable_attempt_at: Optional[float] = None
        self._last_ha_control_switch_warning_at: Optional[float] = None
        self._last_ha_control_switch_warning_key: Optional[tuple[str, str]] = None
        self._holdoff_entry_floor: Optional[float] = None  # Stable SoC floor for holdoff window
        self._last_hw_charge_cap_kw: Optional[float] = None
        self._last_hw_discharge_cap_kw: Optional[float] = None
        self._last_legacy_manual_charge_cap_kw: Optional[float] = None
        self._last_legacy_manual_discharge_cap_kw: Optional[float] = None
        self._last_cycle_started: Optional[datetime] = None
        self._last_cycle_completed: Optional[datetime] = None
        self._last_cycle_error: str = ""
        self._pending_msc_status: _MscTransition | None = None
        self._last_published_hvac_solar_permission_result: Optional[
            HVACSolarPermissionResult
        ] = None
        self._notif_export_active: Optional[bool] = None
        self._last_export_start_notice_at: Optional[datetime] = None
        self._battery_full_alert_armed: bool = True
        self._battery_empty_alert_armed: bool = True
        self._last_battery_full_notice_at: Optional[datetime] = None
        self._last_battery_empty_notice_at: Optional[datetime] = None
        self._manual_mode_override: Optional[str] = None
        self._manual_mode_requested_at: Optional[float] = None
        self._last_observed_control_mode: Optional[str] = None
        self._control_identity_activated_at: Optional[float] = None
        self._configuration_holdoff_continuity = False
        # Recorded immediately before dispatch, after authority refresh. These
        # process-local boundaries are never substitutes for later HA reports.
        self._number_settlement_requests: dict[str, tuple[float, float, bool]] = {}
        self._manual_ess_charge_override_kw: Optional[float] = None
        self._manual_ess_discharge_override_kw: Optional[float] = None
        self._direct_ess_overrides: dict[str, _DirectESSOverride] = {}
        self._direct_ess_display_selection: _DirectESSSelection | None = None
        self._morning_slow_charge_runtime_disabled: bool = False
        self._morning_slow_disable_logged: bool = False
        logger.warning(
            "Runtime signature=%s morning_slow_charge_runtime_disabled=%s",
            _RUNTIME_SIGNATURE,
            self._morning_slow_charge_runtime_disabled,
        )
        tz_name = os.environ.get("TZ", "Australia/Adelaide")
        try:
            self._tz = ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            logger.warning("Timezone '%s' not found; falling back to UTC", tz_name)
            self._tz = timezone.utc
        self._last_tracked_block: Optional[int] = None
        self._last_tracked_import_kw: float = -999.0
        self._last_tracked_export_kw: float = -999.0
        self._last_tracked_import_price: Optional[float] = None
        self._last_tracked_feedin_price: Optional[float] = None
        db_path = os.environ.get("STATE_DB_PATH", "/data/optimizer_state.db")
        self._storage_worker = storage_worker
        self._ledger_job = None
        self._price_job = None
        self._state_store = StateStore(db_path) if storage_worker is None else None
        self._import_topup_ledger = ImportTopupLedger(
            self._state_store, started_at=datetime.now(self._tz), source=self._import_topup_source(),
            deferred=storage_worker is not None,
        )
        self._earnings = EarningsService(self.ha, self.cfg, storage_worker or self._state_store, self._tz)
        self._decision_trace: deque[dict[str, Any]] = deque(maxlen=1000)
        # Serialize cycle apply and manual mode writes to avoid race-driven reverts.
        self._control_lock = asyncio.Lock()
        self._cycle_lock = asyncio.Lock()
        self._operator_epoch = 0
        self._discharge_watch: DischargeConfirmation | None = None
        self._discharge_resume: DischargeConfirmation | None = None
        self._confirmation_read: asyncio.Task | None = None

        # Shared queue — HAWebSocketClient puts entity_ids here; we consume them
        self.trigger_queue: asyncio.Queue = asyncio.Queue(maxsize=64)
        self._watch_entities: set[str] = set()
        self._solar_provider_epoch = 0
        self._solar_provider_source = self._configured_solar_provider_source()
        self._solar_provider_state = "UNVERIFIED"
        self._solar_provider_reason = "startup_requires_provider_advance"
        self._solar_provider_high_water: Optional[float] = None
        self._solar_provider_ws_high_water: Optional[float] = None
        self._solar_provider_verified: Optional[float] = None
        self._solar_provider_verified_evidence: Optional[tuple] = None
        self._solar_provider_deadline: Optional[float] = None
        self._solar_provider_advertised: Optional[float] = None
        self._solar_provider_day = None
        self._solar_provider_baselined = False
        self._solar_provider_urgent = False
        self._solar_provider_boot_id: str | None = None
        self._solar_provider_handoff: SolarProviderHandoff | None = None
        self._solar_provider_handoff_clock: SolarProviderHandoff | None = None
        self._solar_provider_connected_once = False
        self._solar_provider_revision = 0
        self._solar_relief = _SolarPhysicalReliefState()
        self._solar_completion_msc_high_water: Optional[float] = None
        self._morning_slow_relief = _MorningSlowPhysicalReliefState()
        self._solar_dip_proof: Optional[tuple[float, float]] = None
        self._solar_dip_high_water: Optional[tuple[float, float]] = None
        self._solar_dip_last_clock: Optional[float] = None
        self._solar_dip_recheck_at: Optional[float] = None
        self._solar_budget_reentry = SolarReentryGuard()
        self._solar_charge_reentry = SolarReentryGuard()
        self._msc_maintenance_generation = 0
        self._msc_settlement_evidence = MscSettlementEvidence()
        self._msc_diagnostic_phase = "primary"
        self._msc_diagnostic_context: dict[str, Any] = {}
        self._msc_last_number_observation: dict[str, Any] = {}
        self._msc_transition: Optional[_MscTransition] = None
        self._accepted_restrictive_settlement: Optional[_AcceptedRestrictiveSettlement] = None
        self._accepted_restrictive_last_monotonic: Optional[float] = None
        self._accepted_restrictive_recheck_at: Optional[float] = None
        self._accepted_restrictive_phase_request: Optional[tuple] = None
        self._accepted_restrictive_retry: Optional[tuple] = None
        self._msc_baseline_established = False
        self._msc_maintenance_epoch = None

    # ------------------------------------------------------------------
    # Public accessors for the web UI
    # ------------------------------------------------------------------

    @property
    def last_state(self) -> Optional[SolarState]:
        return self._last_state

    @property
    def last_decision(self) -> Optional[Decision]:
        return self._last_decision

    @property
    def msc_export_pending_reason(self) -> str | None:
        # Discharge can reserve a transition for the next return to MSC.
        # Report a wait only after that same transition returns pending.
        if self._pending_msc_status is not None and self._pending_msc_status is self._msc_transition:
            return _MSC_EXPORT_PENDING_REASON
        # Accepted fallback has its own pending lifecycle and does not set
        # _pending_msc_status. The current transition still owns its readback.
        attempt = getattr(self, "_accepted_restrictive_settlement", None)
        if (
            attempt is not None and attempt.purpose == "fallback"
            and attempt.transition is not None and attempt.transition is self._msc_transition
        ):
            return _MSC_EXPORT_PENDING_REASON
        return None

    @property
    def ws_connected(self) -> bool:
        return self._ws_connected

    @property
    def last_cycle_started(self) -> Optional[datetime]:
        return self._last_cycle_started

    @property
    def last_cycle_completed(self) -> Optional[datetime]:
        return self._last_cycle_completed

    @property
    def last_cycle_error(self) -> str:
        return self._last_cycle_error

    @property
    def config_time_warnings(self) -> list[str]:
        return self._config_time_warnings

    @property
    def runtime_signature(self) -> str:
        return _RUNTIME_SIGNATURE

    def refresh_config_time_warnings(self) -> None:
        self._config_time_warnings = self._validate_time_config()
        self._refresh_solar_provider_source()

    @asynccontextmanager
    async def configuration_transaction(self) -> AsyncIterator[None]:
        """Activate settings only between complete automatic/manual transactions."""
        async with self._cycle_lock, self._control_lock:
            before = {
                name: getattr(self.cfg, name)
                for name in _CONFIG_EVIDENCE_IDENTITY_ATTRS
            }
            try:
                yield
            finally:
                changed = {
                    name for name, value in before.items()
                    if getattr(self.cfg, name) != value
                }
                if changed:
                    self._invalidate_configuration_evidence(changed)

    def invalidate_import_accounting(self, reason: str) -> None:
        """Retire accounting proof at a control/source boundary, never control intent."""
        self._operator_epoch += 1
        self._import_topup_ledger.invalidate(
            datetime.now(self._tz), reason, permission_unknown=True,
        )

    def _invalidate_configuration_evidence(self, changed: set[str]) -> None:
        """Retire identity-bound proof without discarding operator/safety intent."""
        if changed.intersection(_CONFIG_IMPORT_ACCOUNTING_ATTRS):
            self.invalidate_import_accounting("configuration_import_identity_changed")
        if changed.intersection(_CONFIG_OWNER_IDENTITY_ATTRS):
            self._control_identity_activated_at = datetime.now(timezone.utc).timestamp()
        self._msc_maintenance_generation += 1
        self._retire_accepted_restrictive_settlement(require_close=True)
        self._accepted_restrictive_retry = None
        self._number_settlement_requests.clear()
        self._msc_baseline_established = False
        self._msc_maintenance_epoch = None
        if self._msc_transition is not None:
            # Keep the pending close/MSC barrier; its old request proof is invalid.
            self._msc_transition = _MscTransition()
        self._last_observed_control_mode = None
        self._morning_pv_floor_continuation = None
        if self._last_decision is not None:
            self._configuration_holdoff_continuity = bool(
                self._last_decision.standby_holdoff_active
            )
        # A later manual request must not inherit old entity bounds or telemetry.
        self._last_state = None
        self._last_decision = None
        self._last_published_hvac_solar_permission_result = None
        self._clear_solar_physical_relief()
        self._clear_morning_slow_physical_relief()
        self._solar_dip_proof = None
        self._solar_dip_high_water = None
        self._solar_dip_last_clock = None
        self._solar_dip_recheck_at = None
        self._reset_solar_reentry("configuration_identity_changed")
        self._reset_evening_boost_reentry("configuration_identity_changed")
        if "consumed_power_sensor" in changed:
            self._evening_boost_report_high_water = None
            self._evening_boost_last_clock = None
        if "ess_rated_charge_power_sensor" in changed:
            self._last_hw_charge_cap_kw = None
        if "ess_rated_discharge_power_sensor" in changed:
            self._last_hw_discharge_cap_kw = None
        if changed.intersection({"ess_rated_charge_power_sensor", "ess_max_charging_limit"}):
            self._last_legacy_manual_charge_cap_kw = None
        if changed.intersection({"ess_rated_discharge_power_sensor", "ess_max_discharging_limit"}):
            self._last_legacy_manual_discharge_cap_kw = None
        if "ha_control_switch" in changed:
            self._last_ha_control_enable_attempt_at = None
            self._last_ha_control_switch_warning_at = None
            self._last_ha_control_switch_warning_key = None
        # Keep this set object shared with the existing WebSocket client.
        self._watch_entities.clear()
        self.get_watch_entities()
        try:
            self.trigger_queue.put_nowait("__configuration_identity__")
        except asyncio.QueueFull:
            pass  # Existing queued work will read the newly activated settings.

    def _configured_solar_provider_source(self) -> tuple[str, str]:
        return (self.cfg.forecast_today_sensor, self.cfg.solcast_api_last_polled_sensor)

    def _refresh_solar_provider_source(self) -> None:
        source = self._configured_solar_provider_source()
        if source != self._solar_provider_source:
            self._solar_provider_source = source
            self._invalidate_solar_provider("provider_source_reassigned")
            # Keep the set object shared with the WebSocket client.
            self._watch_entities.clear()
            self.get_watch_entities()

    def _invalidate_solar_provider(
        self, reason: str, *, wake: bool = True, keep_startup_handoff: bool = False,
    ) -> None:
        self._solar_provider_epoch += 1
        if not keep_startup_handoff:
            if getattr(self, "_solar_provider_handoff", None) is not None:
                logger.info("Solar restart handoff restore: discarded_before_probe")
            self._solar_provider_handoff = None
        self._solar_provider_handoff_clock = None
        self._solar_provider_state = "UNVERIFIED"
        self._solar_provider_reason = reason
        self._solar_provider_high_water = None
        self._solar_provider_ws_high_water = None
        self._solar_provider_verified = None
        self._solar_provider_verified_evidence = None
        self._solar_provider_deadline = None
        self._solar_provider_advertised = None
        self._solar_provider_day = None
        self._solar_provider_baselined = False
        if wake:
            self._solar_provider_urgent = True
            try:
                self.trigger_queue.put_nowait("__solar_provider__")
            except asyncio.QueueFull:
                pass  # The epoch/urgent flag remains sticky even when the queue is full.

    @staticmethod
    def _solar_provider_instant(raw: object) -> Optional[float]:
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
            instant = parsed.timestamp()
            return instant if math.isfinite(instant) else None
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    def on_provider_state_observation(self, entity_id: str, old: object, new: object) -> None:
        """Capture discontinuity synchronously, before WS queue coalescing/drop."""
        if entity_id in (self.cfg.grid_export_limit, self.cfg.ems_mode_select):
            self._observe_handover_change(entity_id, old, new)
        self._refresh_solar_provider_source()
        if entity_id not in self._solar_provider_source:
            return
        self._solar_provider_revision += 1
        unavailable = {"", "none", "unknown", "unavailable"}
        if any(
            not isinstance(obj, dict)
            or str(obj.get("state", "")).strip().lower() in unavailable
            for obj in (old, new)
        ):
            self._invalidate_solar_provider("provider_source_unavailable_or_reloaded")
            return
        if entity_id == self.cfg.forecast_today_sensor:
            attrs = new.get("attributes", {})
            detail = attrs.get("detailedForecast") if isinstance(attrs, dict) else None
            if not self._solar_provider_periods_strict(self._normalize_detailed_forecast(detail)):
                self._invalidate_solar_provider("provider_payload_discontinuity")
            return
        polled = self._solar_provider_instant(new.get("state"))
        previous = self._solar_provider_instant(old.get("state"))
        now_ts = datetime.now(timezone.utc).timestamp()
        watermarks = [p for p in (
            previous, self._solar_provider_high_water, self._solar_provider_ws_high_water,
        ) if p is not None]
        if polled is None or previous is None or polled > now_ts + 5.0:
            self._invalidate_solar_provider("provider_timestamp_invalid")
        elif watermarks and polled < max(watermarks):
            self._invalidate_solar_provider("provider_timestamp_regressed")
        else:
            # Pending WS advances still need coherent REST payload validation.
            # Retain them so a dropped/coalesced regression cannot look new.
            self._solar_provider_ws_high_water = polled
            attrs = new.get("attributes", {})
            advertised = self._solar_provider_instant(
                attrs.get("next_auto_update") if isinstance(attrs, dict) else None,
            )
            self._solar_provider_advertised = advertised
            if advertised is None:
                self._invalidate_solar_provider("provider_next_update_unusable")
            elif self._solar_provider_deadline is not None and advertised < self._solar_provider_deadline:
                self._solar_provider_deadline = advertised
                # A shortened deadline must wake a loop already waiting on the
                # older deadline, even if this entity's queue item is dropped.
                self._solar_provider_urgent = True
                try:
                    self.trigger_queue.put_nowait("__solar_provider__")
                except asyncio.QueueFull:
                    pass

    def _solar_provider_periods_strict(self, periods: object) -> bool:
        if not periods:
            return False
        seconds = Decimal(str(self.cfg.solcast_forecast_period_hours)) * 3600
        return all(
            Decimal(str(periods[i][0])) - Decimal(str(periods[i - 1][0])) == seconds
            for i in range(1, len(periods))
        )

    def _solar_provider_payload_valid(self, s: SolarState, now_ts: float) -> bool:
        # A coherent provider generation can qualify before sunrise. Daylight
        # remains a separate Solar policy and charge-ownership requirement.
        periods = self._normalize_detailed_forecast(s.solcast_detailed)
        if not (
            s.solcast_detailed_source_trusted is True
            and s.sunset_observation_trusted is True
            and s.sun_state_observation_trusted is True
            and self._solar_provider_periods_strict(periods)
            and self._detailed_forecast_covers(periods, now_ts, s.next_sunset_ts)
        ):
            return False
        sunset = s.next_sunset_ts
        period_seconds = float(self.cfg.solcast_forecast_period_hours) * 3600.0
        # Charge authority retains exact coverage (no gap/overlap tolerance).
        return bool(
            datetime.fromtimestamp(sunset, self._tz).date()
            == datetime.fromtimestamp(now_ts, self._tz).date()
            and any(start <= now_ts < start + period_seconds for start, _ in periods)
            and periods[-1][0] + period_seconds >= sunset
        )

    def _solar_provider_payload_evidence(self, s: SolarState) -> tuple:
        # Retain immutable, normalized evidence; a cached poll cannot authorize
        # a different forecast or sunset. Daylight itself is not provider proof.
        periods = self._normalize_detailed_forecast(s.solcast_detailed)
        return (
            s.solcast_provider_source, s.solcast_provider_epoch,
            self._solar_provider_instant(s.solcast_provider_polled),
            self.cfg.solcast_forecast_period_hours, tuple(periods or ()),
            s.next_sunset_ts,
        )

    @staticmethod
    def _solar_handoff_forecast_digest(evidence: tuple) -> str:
        # The new process must bind the matching forecast to its own live epoch.
        return evidence_digest((evidence[0], *evidence[2:]))

    async def load_solar_provider_handoff(self) -> None:
        """Consume the checkpoint before either control or WebSocket startup."""
        if self._storage_worker is None:
            logger.info("Solar restart handoff load: storage_unavailable")
            return
        operation = "checkpoint_read"
        try:
            raw = await self._storage_worker.call("take_solar_provider_handoff")
            operation = "boot_identity_read"
            self._solar_provider_boot_id = await self._storage_worker.call("solar_provider_host_boot_id")
        except StorageUnavailable as exc:
            logger.info("Solar restart handoff load: %s_%s", operation,
                        "unconfirmed" if exc.unconfirmed else "unavailable")
            return
        receipt = SolarProviderHandoff.from_json(raw)
        if receipt is None:
            logger.info("Solar restart handoff load: %s", "checkpoint_missing" if raw is None else "checkpoint_invalid")
        elif receipt.source != self._solar_provider_source:
            logger.info("Solar restart handoff load: source_changed")
        elif receipt.clock_is_current(
            self._solar_provider_boot_id, datetime.now(timezone.utc).timestamp(), monotonic(),
        ):
            self._solar_provider_handoff = receipt
            logger.info("Solar restart handoff load: loaded")
        elif self._solar_provider_boot_id is None:
            logger.info("Solar restart handoff load: boot_identity_unavailable")
        elif receipt.boot_id != self._solar_provider_boot_id:
            logger.info("Solar restart handoff load: host_boot_changed")
        else:
            logger.info("Solar restart handoff load: clock_or_expiry_rejected")

    async def save_solar_provider_handoff(self) -> None:
        """Record a verified current generation after control stops and before WS stops."""
        storage = self._storage_worker
        boot_id = self._solar_provider_boot_id
        if storage is None:
            logger.info("Solar restart handoff save: storage_unavailable")
            return
        if boot_id is None:
            logger.info("Solar restart handoff save: boot_identity_unavailable")
            return
        if not self._ws_connected:
            logger.info("Solar restart handoff save: websocket_disconnected")
            return
        if self._solar_provider_state != "VALID":
            logger.info("Solar restart handoff save: provider_not_valid")
            return
        try:
            async with asyncio.timeout(_SOLAR_HANDOFF_HA_TIMEOUT_SECONDS):
                state = await self._read_state(capture_solar_handoff=True)
            wall = datetime.now(timezone.utc).timestamp()
            elapsed = monotonic()
            if not self._solar_handoff_snapshot_current(state):
                logger.info("Solar restart handoff save: %s",
                            "native_witness_unavailable" if state.solcast_handoff_witness_digest is None
                            else "snapshot_changed")
                return
            if not self._solar_provider_authority_current(state, wall):
                logger.info("Solar restart handoff save: provider_authority_lost")
                return
            evidence = self._solar_provider_verified_evidence
            polled = self._solar_provider_verified
            deadline = self._solar_provider_deadline
            digest = state.solcast_handoff_witness_digest
            if evidence is None or polled is None or deadline is None or digest is None:
                logger.info("Solar restart handoff save: verified_evidence_missing")
                return
            periods = evidence[4]
            if self.cfg.solcast_forecast_period_hours != 0.5 or not periods:
                logger.info("Solar restart handoff save: unsupported_forecast_period")
                return
            day = datetime.fromtimestamp(wall, self._tz).date().isoformat()
            inherited_clock = self._solar_provider_handoff_clock
            if inherited_clock is not None:
                # Re-anchor only forwards. A small backward wall-clock step
                # must not add time to the deadline over repeated clean restarts.
                wall = max(wall, inherited_clock.saved_wall + (elapsed - inherited_clock.saved_monotonic))
            receipt = SolarProviderHandoff(
                boot_id=boot_id, source=self._solar_provider_source,
                day=day,
                poll=polled, deadline=deadline,
                forecast_start=periods[0][0], forecast_end=periods[-1][0] + 1800,
                forecast_digest=self._solar_handoff_forecast_digest(evidence), witness_digest=digest,
                saved_wall=wall, saved_monotonic=elapsed,
            )
            await storage.call("save_solar_provider_handoff", receipt.to_json())
        except StorageUnavailable as exc:
            logger.info("Solar restart handoff save: %s",
                        "storage_write_unconfirmed" if exc.unconfirmed else "storage_unavailable")
        except TimeoutError:
            logger.info("Solar restart handoff save: snapshot_timeout")
        except ValueError:
            logger.info("Solar restart handoff save: invalid_snapshot_or_checkpoint")
        else:
            logger.info("Solar restart handoff save: saved")

    @staticmethod
    def _solar_handoff_witness_digest(witness: dict[str, dict[str, Any]]) -> str:
        # Reporting time can change independently of the native State revision.
        return evidence_digest({
            entity: {key: value for key, value in row.items() if key != "last_reported"}
            for entity, row in witness.items()
        })

    async def _read_solar_handoff_witness(
        self, source: tuple[str, str], receipt: SolarProviderHandoff | None,
    ) -> tuple[dict[str, dict[str, Any]], list[tuple[float, float]] | None]:
        """Bind the restored forecast to the loaded Solcast integration's cache."""
        try:
            async with asyncio.timeout(_SOLAR_HANDOFF_HA_TIMEOUT_SECONDS):
                before = await self.ha.get_solar_provider_handoff_witness(source)
                if receipt is None:
                    return before, None
                if not before:
                    logger.info("Solar restart handoff restore: witness_unavailable_before_query")
                    return {}, None
                if self._solar_handoff_witness_digest(before) != receipt.witness_digest:
                    logger.info("Solar restart handoff restore: native_revision_changed_before_query")
                    return {}, None
                entry_id = before[source[0]]["entry_id"]
                if await self.ha.get_loaded_solcast_entry_id() != entry_id:
                    logger.info("Solar restart handoff restore: cache_entry_unverified_before_query")
                    return {}, None
                # The query uses half-hour periods and an exclusive UTC end.
                start = datetime.fromtimestamp(receipt.forecast_start, timezone.utc)
                end = datetime.fromtimestamp(receipt.forecast_end, timezone.utc)
                last = end - timedelta(minutes=30)
                local_day = date.fromisoformat(receipt.day)
                if (
                    self.cfg.solcast_forecast_period_hours != 0.5
                    or start.astimezone(self._tz).date() != local_day
                    or last.astimezone(self._tz).date() != local_day
                ):
                    logger.info("Solar restart handoff restore: cache_forecast_unverified")
                    return {}, None
                raw_forecast = await self.ha.query_solcast_cached_forecast(start, end)
                periods = self._normalize_detailed_forecast(raw_forecast)
                if (
                    not periods or not self._solar_provider_periods_strict(periods)
                    or periods[0][0] != receipt.forecast_start
                    or periods[-1][0] != last.timestamp()
                ):
                    logger.info("Solar restart handoff restore: cache_forecast_unverified")
                    return {}, None
                if await self.ha.get_loaded_solcast_entry_id() != entry_id:
                    logger.info("Solar restart handoff restore: cache_entry_unverified_after_query")
                    return {}, None
                after = await self.ha.get_solar_provider_handoff_witness(source)
                if not after:
                    logger.info("Solar restart handoff restore: witness_unavailable_after_query")
                    return {}, None
                if self._solar_handoff_witness_digest(after) != receipt.witness_digest:
                    logger.info("Solar restart handoff restore: native_revision_changed_after_query")
                    return {}, None
                now = datetime.now(timezone.utc).timestamp()
                for entity in source:
                    earlier = self._solar_provider_instant(before[entity]["last_reported"])
                    later = self._solar_provider_instant(after[entity]["last_reported"])
                    if earlier is None or later is None or not earlier <= later <= now + 5.0:
                        logger.info("Solar restart handoff restore: reports_unverified_after_query")
                        return {}, None
                return after, periods
        except TimeoutError:
            logger.info("Solar restart handoff witness: timed_out")
        except (ValueError, OverflowError, OSError):
            logger.info("Solar restart handoff restore: cache_forecast_unverified")
        return {}, None

    def _solar_handoff_matches_rest(
        self, witness: dict[str, dict[str, Any]], bulk: dict[str, dict[str, Any]],
    ) -> bool:
        for entity, revision in witness.items():
            obj = bulk.get(entity, {})
            context = obj.get("context")
            if (
                not isinstance(context, dict) or context.get("id") != revision["context_id"]
                or obj.get("state") != revision["state"]
                or any(
                    self._solar_provider_instant(obj.get(key)) != self._solar_provider_instant(revision[key])
                    for key in ("last_changed", "last_updated")
                )
            ):
                return False
        return bool(witness)

    def _solar_handoff_snapshot_current(self, s: SolarState) -> bool:
        return bool(
            self._ws_connected and s.solcast_provider_continuity
            and s.solcast_provider_epoch == self._solar_provider_epoch
            and s.solcast_provider_source == self._solar_provider_source
            and s.solcast_handoff_revision == self._solar_provider_revision
        )

    def _restore_solar_provider_handoff(
        self, s: SolarState, evidence: tuple, now_ts: float, polled: float, advertised: float, day: date,
    ) -> bool:
        receipt = s.solcast_handoff_receipt
        if receipt is None:
            return False
        if not self._solar_handoff_snapshot_current(s):
            logger.info("Solar restart handoff restore: snapshot_changed")
            return False
        if not (
            receipt.source == s.solcast_provider_source
            and receipt.day == day.isoformat() and receipt.poll == polled
        ):
            logger.info("Solar restart handoff restore: source_day_or_poll_changed")
            return False
        if receipt.witness_digest != s.solcast_handoff_witness_digest:
            logger.info("Solar restart handoff restore: witness_changed")
            return False
        if receipt.forecast_digest != self._solar_handoff_forecast_digest(evidence):
            logger.info("Solar restart handoff restore: forecast_changed")
            return False
        deadline = min(receipt.deadline, advertised)
        if deadline <= receipt.saved_wall:
            logger.info("Solar restart handoff restore: invalid_deadline")
            return False
        receipt = replace(receipt, deadline=deadline)
        if not receipt.clock_is_current(self._solar_provider_boot_id, now_ts, monotonic()):
            logger.info("Solar restart handoff restore: clock_or_expiry_rejected")
            return False
        self._solar_provider_deadline = receipt.deadline
        self._solar_provider_verified = polled
        self._solar_provider_verified_evidence = evidence
        self._solar_provider_handoff_clock = receipt
        self._solar_provider_state = "VALID"
        self._solar_provider_reason = "provider_clean_restart_revalidated"
        return True

    def _solar_handoff_remaining_seconds(self, now_ts: float) -> float | None:
        receipt = self._solar_provider_handoff_clock
        if receipt is None or self._solar_provider_deadline is None:
            return None
        clock = monotonic()
        deadline = min(receipt.deadline, self._solar_provider_deadline)
        if deadline <= receipt.saved_wall:
            return 0.0
        receipt = replace(receipt, deadline=deadline)
        if not receipt.clock_is_current(self._solar_provider_boot_id, now_ts, clock):
            return 0.0
        return receipt.deadline - receipt.saved_wall + receipt.saved_monotonic - clock

    def _solar_provider_metadata_loss_only(self, s: SolarState, evidence: tuple) -> bool:
        verified = self._solar_provider_verified_evidence
        return bool(
            verified is not None
            and s.solcast_detailed_source_trusted is True
            and (s.sun_state_observation_trusted is not True
                 or s.sunset_observation_trusted is not True)
            and evidence[:-1] == verified[:-1]
            # Untrusted sunset values may be absent. Restoration must still
            # revalidate the original sunset once its metadata is trusted.
            and (s.sunset_observation_trusted is not True or evidence[-1] == verified[-1])
        )

    def _update_solar_provider(self, s: SolarState, now_ts: float) -> bool:
        self._refresh_solar_provider_source()
        day = datetime.fromtimestamp(now_ts, self._tz).date()
        if self._solar_provider_day is not None and day != self._solar_provider_day:
            self._invalidate_solar_provider("forecast_today_local_day_changed", wake=False)
        if (
            s.solcast_provider_epoch != self._solar_provider_epoch
            or s.solcast_provider_source != self._solar_provider_source
            or not s.solcast_provider_continuity
        ):
            if s.solcast_handoff_receipt is not None:
                logger.info("Solar restart handoff restore: observation_continuity_untrusted")
            if s.solcast_provider_epoch == self._solar_provider_epoch:
                self._invalidate_solar_provider(
                    "provider_observation_continuity_untrusted", wake=False,
                    keep_startup_handoff=not self._solar_provider_connected_once,
                )
            self._solar_provider_state = "UNVERIFIED"
            self._solar_provider_reason = "provider_observation_continuity_untrusted"
            return False
        polled = self._solar_provider_instant(s.solcast_provider_polled)
        advertised = self._solar_provider_instant(s.solcast_provider_next_update)
        self._solar_provider_advertised = advertised
        if polled is None or polled > now_ts + 5.0:
            if s.solcast_handoff_receipt is not None:
                logger.info("Solar restart handoff restore: provider_timestamp_invalid")
            self._invalidate_solar_provider("provider_timestamp_invalid", wake=False)
            return False
        if s.solcast_detailed_source_trusted is not True:
            if s.solcast_handoff_receipt is not None:
                logger.info("Solar restart handoff restore: forecast_source_unavailable")
            self._invalidate_solar_provider("forecast_today_source_unavailable", wake=False)
            return False
        observed = [p for p in (
            self._solar_provider_high_water, self._solar_provider_ws_high_water,
        ) if p is not None]
        if observed and polled < max(observed):
            if s.solcast_handoff_receipt is not None:
                logger.info("Solar restart handoff restore: provider_timestamp_regressed")
            self._invalidate_solar_provider("provider_timestamp_regressed", wake=False)
            return False
        previous = self._solar_provider_high_water
        advanced = previous is not None and polled > previous
        self._solar_provider_high_water = polled  # Consume even rejected generations.
        retained = self._solar_provider_deadline
        if advertised is not None and retained is not None:
            retained = min(retained, advertised)
            self._solar_provider_deadline = retained
        handoff_expired = self._solar_handoff_remaining_seconds(now_ts) == 0.0
        expired = retained is not None and (now_ts >= retained or handoff_expired)
        if handoff_expired:
            self._solar_provider_verified_evidence = None
        payload_valid = self._solar_provider_payload_valid(s, now_ts)
        evidence = self._solar_provider_payload_evidence(s)
        unchanged_verified = evidence == self._solar_provider_verified_evidence
        metadata_loss_only = self._solar_provider_metadata_loss_only(s, evidence)
        rejection = (
            "provider_next_update_unusable" if advertised is None
            else "provider_deadline_due" if advertised <= now_ts
            else "provider_detailed_payload_invalid" if not payload_valid
            else "provider_verified_payload_changed" if (
                not advanced and self._solar_provider_verified_evidence is not None
                and not unchanged_verified
            )
            else None
        )
        if advanced:
            # A new rejected generation consumes the high-water mark and must
            # never inherit recovery permission from the previous generation.
            self._solar_provider_verified_evidence = None
        if rejection:
            if s.solcast_handoff_receipt is not None:
                logger.info("Solar restart handoff restore: %s", rejection)
            if not (metadata_loss_only and advertised is not None
                    and advertised > now_ts and not expired):
                self._solar_provider_verified_evidence = None
            self._solar_provider_state = "EXPIRED" if expired else "UNVERIFIED"
            self._solar_provider_reason = rejection
            return False
        if not self._solar_provider_baselined:
            self._solar_provider_baselined = True
            self._solar_provider_day = day
            if self._restore_solar_provider_handoff(s, evidence, now_ts, polled, advertised, day):
                authority_current = self._solar_provider_authority_current(s, now_ts)
                logger.info(
                    "Solar restart handoff restore: %s",
                    "revalidated" if authority_current else "final_authority_unverified",
                )
                return authority_current
            self._solar_provider_deadline = advertised if retained is None else retained
            self._solar_provider_state = "UNVERIFIED"
            self._solar_provider_reason = "baseline_requires_provider_advance"
            return False
        if advanced:
            if datetime.fromtimestamp(polled, self._tz).date() != day:
                self._solar_provider_state = "UNVERIFIED"
                self._solar_provider_reason = "provider_generation_wrong_local_day"
                return False
            # An early success must NOT discharge a still-outstanding obligation.
            if retained is None or (now_ts >= retained and polled >= retained):
                self._solar_provider_deadline = advertised
                self._solar_provider_handoff_clock = None
            self._solar_provider_verified = polled
            self._solar_provider_verified_evidence = evidence
            self._solar_provider_state = "VALID"
            self._solar_provider_reason = "provider_success_verified"
        elif unchanged_verified and not expired and self._solar_provider_state != "VALID":
            # This is revalidation of previously accepted evidence, not a new
            # provider success: neither the poll nor its deadline is renewed.
            self._solar_provider_state = "VALID"
            self._solar_provider_reason = "provider_verified_evidence_revalidated"
        return self._solar_provider_authority_current(s, now_ts)

    def _solar_provider_authority_current(self, s: SolarState, now_ts: float) -> bool:
        self._refresh_solar_provider_source()
        if self._solar_provider_day is not None and (
            datetime.fromtimestamp(now_ts, self._tz).date() != self._solar_provider_day
        ):
            self._invalidate_solar_provider("forecast_today_local_day_changed")
        if (
            s.solcast_provider_epoch != self._solar_provider_epoch
            or s.solcast_provider_source != self._solar_provider_source
            or not s.solcast_provider_continuity
        ):
            # Reject stale in-flight snapshots without retiring a newer epoch.
            if s.solcast_provider_epoch == self._solar_provider_epoch:
                self._invalidate_solar_provider(
                    "provider_observation_continuity_untrusted",
                    keep_startup_handoff=not self._solar_provider_connected_once,
                )
            return False
        if s.solcast_handoff_receipt is not None and not self._solar_handoff_snapshot_current(s):
            return False
        polled = self._solar_provider_instant(s.solcast_provider_polled)
        if (polled is not None and self._solar_provider_verified is not None
                and polled < self._solar_provider_verified):
            # A pending application may still hold an older generation from
            # this same epoch. It cannot retire or change the newer proof.
            return False
        advertised = self._solar_provider_instant(s.solcast_provider_next_update)
        if advertised is not None and self._solar_provider_deadline is not None:
            self._solar_provider_deadline = min(self._solar_provider_deadline, advertised)
        if self._solar_provider_deadline is not None and now_ts >= self._solar_provider_deadline:
            self._solar_provider_state = "EXPIRED"
            self._solar_provider_reason = "retained_provider_deadline_reached"
        if self._solar_handoff_remaining_seconds(now_ts) == 0.0:
            self._solar_provider_state = "EXPIRED"
            self._solar_provider_verified_evidence = None
            self._solar_provider_reason = "provider_restart_clock_or_deadline_lost"
        if self._solar_provider_state == "VALID":
            evidence = self._solar_provider_payload_evidence(s)
            if not (
                evidence == self._solar_provider_verified_evidence
                and self._solar_provider_payload_valid(s, now_ts)
                and advertised is not None and advertised > now_ts
            ):
                if not (self._solar_provider_metadata_loss_only(s, evidence)
                        and advertised is not None and advertised > now_ts):
                    self._solar_provider_verified_evidence = None
                self._solar_provider_state = "UNVERIFIED"
                self._solar_provider_reason = "provider_current_evidence_untrusted"
        return bool(
            self._solar_provider_state == "VALID"
            and s.solcast_provider_epoch == self._solar_provider_epoch
            and s.solcast_provider_source == self._solar_provider_source
            and s.solcast_provider_continuity
        )

    def _solar_provider_trace(self, s: SolarState, now_ts: float) -> tuple[dict, dict]:
        authority = self._solar_provider_authority_current(s, now_ts)
        def iso(instant):
            return datetime.fromtimestamp(instant, timezone.utc).isoformat() if instant is not None else None
        observed = [p for p in (self._solar_provider_high_water, self._solar_provider_ws_high_water) if p is not None]
        return ({
            "solar_provider_source_continuity_trusted": bool(
                s.solcast_provider_continuity
                and s.solcast_provider_epoch == self._solar_provider_epoch
                and s.solcast_provider_source == self._solar_provider_source
            ),
            "solar_provider_authority_trusted": authority,
        }, {
            "solar_provider_state": self._solar_provider_state,
            "solar_provider_observed_polled": s.solcast_provider_polled,
            "solar_provider_high_water": iso(max(observed) if observed else None),
            "solar_provider_verified_polled": iso(self._solar_provider_verified),
            "solar_provider_deadline": iso(self._solar_provider_deadline),
            "solar_provider_advertised_next_update": iso(self._solar_provider_advertised),
            "solar_provider_source": list(self._solar_provider_source),
            "solar_provider_epoch": self._solar_provider_epoch,
            "solar_provider_reason": self._solar_provider_reason,
        })

    def _recheck_solar_charge_authority(self, s: SolarState, d: Decision, now_ts: float) -> None:
        if not d.trace_gates.get("solar_charge_ceiling_owned"):
            return
        trusted = self._solar_provider_authority_current(s, now_ts)
        gates, values = self._solar_provider_trace(s, now_ts)
        d.trace_gates.update(gates)
        d.trace_values.update(values)
        fill_deadline = d.trace_values.get("solar_charge_ceiling_fill_deadline_ts")
        fill_deadline_reached = bool(
            fill_deadline is not None and now_ts >= fill_deadline
            and s.battery_soc < 100.0
        )
        reentry_current = self._solar_reentry_dispatch_current(s, d, charge=True)
        if not trusted or fill_deadline_reached or not reentry_current:
            d.ess_charge_limit = d.trace_values["solar_charge_ceiling_normal_request_kw"]
            d.trace_values["ess_charge_limit"] = d.ess_charge_limit
            d.trace_gates["solar_charge_ceiling_owned"] = False
            d.trace_gates["solar_charge_ceiling_evidence_trusted"] = False
            d.trace_values["ess_charge_limit_owner"] = "normal"
            d.trace_values["solar_charge_ceiling_requested_kw"] = None
            d.trace_values["solar_charge_ceiling_reason"] = (
                "fill_deadline_reached_before_apply" if fill_deadline_reached
                else "morning_handoff_qualification_expired_before_apply" if not reentry_current
                else "provider_authority_lost_before_apply"
            )
            self._solar_charge_reentry.reset("charge_authority_lost_before_apply")
            self._clear_solar_physical_relief(d, "solar_charge_authority_lost")
        elif d.trace_gates.get("solar_physical_relief_active"):
            _, _, feedback = self._solar_physical_feedback(s, now_ts)
            if feedback is None or self.cfg.grid_connection_export_limit_kw != self._solar_relief.limit_kw:
                d.ess_charge_limit = d.trace_values["solar_charge_ceiling_baseline_kw"]
                d.trace_values["ess_charge_limit"] = d.ess_charge_limit
                d.trace_values["solar_charge_ceiling_requested_kw"] = d.ess_charge_limit
                d.trace_gates["solar_physical_relief_flow_trusted"] = feedback is not None
                self._clear_solar_physical_relief(d, "physical_evidence_lost_before_apply")

    def _clear_solar_physical_relief(self, decision: Optional[Decision] = None,
                                     reason: str = "solar_not_owner") -> None:
        self._solar_relief = _SolarPhysicalReliefState()
        if decision is not None:
            decision.trace_gates["solar_physical_relief_active"] = False
            decision.trace_values["solar_physical_relief_kw"] = 0.0
            decision.trace_values["solar_physical_relief_confirmations"] = 0
            decision.trace_values["solar_physical_relief_reason"] = reason

    def _record_solar_completion_msc_report(self, obj: dict[str, Any]) -> None:
        # Explicit control provenance, independent of diagnostic recording. The
        # caller has already accepted this real MSC observation under its guards.
        state = getattr(self, "_solar_relief", None)
        reported = self._state_metadata_timestamp(obj)
        if state is not None and state.trajectory_context is not None and reported is not None:
            stamp = reported.timestamp()
            previous = getattr(self, "_solar_completion_msc_high_water", None)
            self._solar_completion_msc_high_water = max(previous or stamp, stamp)

    def _retire_solar_physical_completion(self) -> None:
        state = getattr(self, "_solar_relief", None)
        if state is None:
            return
        state.completed_total_kw = None
        state.completed_context = None
        state.completed_command_ts = None

    def _solar_fill_progress_feedback_context(
        self, s: SolarState, fill_deadline: float, now_ts: float,
    ) -> tuple:
        # Process-local only: never serialize opaque control/config identities.
        # SoC, time and the resulting baseline deliberately do not bind identity.
        return (
            self._msc_maintenance_identity(),
            self._solar_reentry_context(s, now_ts, charge=True),
            self._solar_provider_verified, self._solar_provider_deadline,
            fill_deadline,
        )

    def _record_solar_physical_relief_command(self, *, applied_kw: float,
                                             command_ts: float) -> None:
        """Arm feedback after a successful charge write, never from a decision."""
        state = self._solar_relief
        if state.target_kw is None or not math.isclose(
            applied_kw, state.target_kw, rel_tol=0.0, abs_tol=1e-9,
        ):
            self._clear_solar_physical_relief()
            return
        # Reasserting the same ceiling each cycle must not erase the first of
        # two fresh observations. A changed target starts a new feedback epoch.
        if state.command_kw != state.target_kw or state.command_ts is None:
            self._retire_solar_physical_completion()
            state.command_kw = state.target_kw
            state.command_ts = command_ts
            state.confirmations = 0

    def _solar_physical_feedback(self, s: SolarState, now_ts: float):
        """Validate report provenance without consuming a feedback observation."""
        export_kw, charge_kw, source = self._coherent_physical_relief_flows(s)
        inputs = s.hvac_solar_inputs
        observations = (inputs.pv_power, inputs.load_power,
                        inputs.grid_import_power, inputs.grid_export_power)
        timestamps = tuple(observation.observed_at_ts for observation in observations)
        trusted = bool(
            inputs.live_snapshot and source == "coherent_measured_grid_flow"
            and all(
                isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
                and math.isfinite(stamp)
                and 0.0 <= now_ts - stamp <= self.cfg.hvac_solar_data_max_age_seconds
                for stamp in timestamps
            )
        )
        if trusted:
            trusted = bool(
                max(timestamps) - min(timestamps) <= _DERIVED_POWER_FLOW_MAX_SKEW_SECONDS
                and inputs.grid_import_power.value == 0.0
                and float(inputs.pv_power.value) - float(inputs.load_power.value)
                - float(inputs.grid_export_power.value) >= 0.0
            )
        return export_kw, charge_kw, timestamps if trusted else None

    def _solar_physical_export_relief(
        self, s: SolarState, *, now_ts: float, baseline_kw: float,
        normal_kw: float, owned: bool, ems_mode: str, battery_export_owner: str,
        trajectory_context: Optional[tuple] = None,
    ) -> tuple[float, dict[str, bool], dict[str, Any]]:
        """Probe only Solar's charge restriction using observed export feedback.

        The approved fixed policy uses a 0.2/0.5 kW entry/exit band, 0.4 kW
        increases after two observations, and 1.2 kW reductions. Following a
        reduction, three observations are required. Forecast/estimated PV and
        Morning Slow's binary relief/tuning have no authority here.
        """
        # Copy diagnostic context before any reset. These values never grant
        # feedback trust or authorize a charge request.
        feedback_command_kw = self._solar_relief.command_kw
        feedback_command_ts = self._solar_relief.command_ts
        export_kw, charge_kw, timestamps = self._solar_physical_feedback(s, now_ts)
        limit_kw = None
        flow_trusted = timestamps is not None

        def result(reason: str):
            state = self._solar_relief
            final_kw = float(min(Decimal(str(normal_kw)),
                                Decimal(str(baseline_kw)) + Decimal(str(state.relief_kw)))) if owned else baseline_kw
            state.target_kw = final_kw if state.limit_kw is not None else None
            return final_kw, {
                "solar_physical_relief_active": state.relief_kw > 0.0,
                "solar_physical_relief_flow_trusted": flow_trusted,
            }, {
                "solar_charge_ceiling_baseline_kw": baseline_kw if owned else None,
                "solar_physical_relief_kw": state.relief_kw,
                "solar_physical_relief_reason": reason,
                "solar_physical_relief_export_kw": export_kw,
                "solar_physical_relief_limit_kw": limit_kw,
                "solar_physical_relief_confirmations": state.confirmations,
                "solar_physical_relief_feedback_command_kw": feedback_command_kw,
                "solar_physical_relief_feedback_command_ts": feedback_command_ts,
            }

        try:
            limit_kw = _solar_surplus_finite_number(
                "grid_connection_export_limit_kw", self.cfg.grid_connection_export_limit_kw,
            )
        except ValueError:
            pass
        if limit_kw is None or limit_kw <= 0.0:
            self._clear_solar_physical_relief()
            return result("physical_limit_disabled_or_invalid")
        if not (
            owned and s.sigenergy_mode_observed is True
            and s.sigenergy_mode == self.cfg.automated_option
            and not self._manual_mode_override
            and s.ems_mode_observed is True and s.current_ems_mode == MODE_MAX_SELF
            and ems_mode == MODE_MAX_SELF and battery_export_owner == "none"
            and s.battery_soc < 100.0
        ):
            self._clear_solar_physical_relief()
            return result("solar_not_owner_or_msc_untrusted")

        if not flow_trusted:
            self._clear_solar_physical_relief()
            return result("physical_flow_untrusted")

        state = self._solar_relief
        if (state.limit_kw != limit_kw or state.normal_kw != normal_kw
                or state.trajectory_context != trajectory_context):
            retry = state.retry and state.limit_kw == limit_kw
            self._clear_solar_physical_relief()
            state = self._solar_relief
            state.limit_kw = limit_kw
            state.baseline_kw = baseline_kw
            state.normal_kw = normal_kw
            state.trajectory_context = trajectory_context
            state.retry = retry
        # Retire an old completed total before any baseline rebase can revive it.
        if trajectory_context is not None and export_kw < limit_kw - 0.5:
            self._retire_solar_physical_completion()
            state.retry = state.retry or state.relief_kw > 0.0
        regressed = state.feedback_ts is not None and any(
            stamp < old for stamp, old in zip(timestamps, state.feedback_ts)
        )
        if trajectory_context is not None and regressed:
            self._clear_solar_physical_relief()
            return result("physical_feedback_regressed")
        if state.baseline_kw != baseline_kw:
            completed = state.completed_total_kw
            can_rebase = bool(
                trajectory_context is not None
                and state.completed_context == trajectory_context
                and completed is not None and state.command_kw == completed
                and state.completed_command_ts == state.command_ts
                and state.command_ts is not None
                and export_kw >= limit_kw - 0.5 and not regressed
            )
            if can_rebase:
                # Preserve the completed total permission, never an old relief
                # offset or an uncompleted upward proposal. No cohort earns a rise.
                state.baseline_kw = baseline_kw
                state.relief_kw = float(max(
                    Decimal(0), min(Decimal(str(normal_kw)), Decimal(str(completed)))
                    - Decimal(str(baseline_kw)),
                ))
                state.confirmations = 0
                state.feedback_ts = timestamps
                if baseline_kw > completed:
                    self._retire_solar_physical_completion()
                return result("fill_progress_baseline_rebased")
            retry = state.retry and state.limit_kw == limit_kw
            self._clear_solar_physical_relief()
            state = self._solar_relief
            state.limit_kw = limit_kw
            state.baseline_kw = baseline_kw
            state.normal_kw = normal_kw
            state.trajectory_context = trajectory_context
            state.retry = retry
        # Changes in the trajectory/capability cannot carry surplus relief
        # above the normal request or create extra command headroom.
        state.relief_kw = min(state.relief_kw, max(0.0, normal_kw - baseline_kw))
        if export_kw < limit_kw - 1.0:
            retry = state.retry or state.relief_kw > 0.0
            self._clear_solar_physical_relief()
            state = self._solar_relief
            state.limit_kw = limit_kw
            state.baseline_kw = baseline_kw
            state.normal_kw = normal_kw
            state.trajectory_context = trajectory_context
            state.retry = retry
            state.feedback_ts = timestamps
            return result("export_below_hard_reset_threshold")

        # Invalid ordering revokes earned relief even when the regressed
        # observation predates the command and would otherwise just wait.
        if state.feedback_ts is not None and any(
            stamp < old for stamp, old in zip(timestamps, state.feedback_ts)
        ):
            self._clear_solar_physical_relief()
            return result("physical_feedback_regressed")
        if (export_kw >= limit_kw - 0.5 and state.command_ts is not None
                and min(timestamps) <= state.command_ts):
            return result("awaiting_post_command_feedback")
        if state.feedback_ts is not None:
            fresh_feedback = (
                timestamps[-1] > state.feedback_ts[-1] if export_kw < limit_kw - 0.5
                else all(stamp > old for stamp, old in zip(timestamps, state.feedback_ts))
            )
            if not fresh_feedback:
                return result("awaiting_fresh_coherent_feedback")
        state.feedback_ts = timestamps
        if export_kw < limit_kw - 0.5:
            if state.relief_kw > 0.0:
                state.relief_kw = max(0.0, round(state.relief_kw - 1.2, 10))
                state.retry = True
            state.confirmations = 0
            return result("export_fell_relief_reduced")
        if export_kw < limit_kw - 0.2:
            state.confirmations = 0
            return result("export_in_hysteresis_band")

        target_kw = float(min(Decimal(str(normal_kw)),
                              Decimal(str(baseline_kw)) + Decimal(str(state.relief_kw))))
        if (
            state.command_ts is None or state.command_kw != target_kw
            or min(timestamps) <= state.command_ts
        ):
            state.confirmations = 0
            return result("awaiting_post_command_feedback")
        if state.relief_kw > 0.0 and charge_kw <= baseline_kw:
            state.confirmations = 0
            return result("awaiting_charge_response")
        if target_kw >= normal_kw:
            state.confirmations = 0
            return result("normal_charge_bound_reached")
        state.confirmations += 1
        required = 3 if state.retry else 2
        if state.confirmations < required:
            return result("confirming_saturation_retry" if state.retry else "confirming_saturation")
        state.relief_kw = min(max(0.0, normal_kw - baseline_kw),
                              round(state.relief_kw + 0.4, 10))
        state.confirmations = 0
        state.retry = False
        return result("confirmed_saturation_increase")

    def _clear_morning_slow_physical_relief(self) -> None:
        self._morning_slow_relief = _MorningSlowPhysicalReliefState()

    def _record_morning_slow_physical_relief_command(
        self, *, applied_kw: float, command_ts: float,
    ) -> None:
        """A completed charge write starts feedback only when its target changed."""
        state = self._morning_slow_relief
        if state.target_kw is None or not math.isclose(
            applied_kw, state.target_kw, rel_tol=0.0, abs_tol=0.001,
        ):
            self._clear_morning_slow_physical_relief()
            return
        if state.command_kw is None or not math.isclose(
            state.command_kw, applied_kw, rel_tol=0.0, abs_tol=0.001,
        ):
            if state.proposed_relief_kw is not None:
                state.relief_kw = state.proposed_relief_kw
                state.proposed_relief_kw = None
            state.previous_command_kw = state.command_kw
            state.command_step_kw = (
                max(0.0, applied_kw - state.command_kw)
                if state.command_kw is not None else 0.0
            )
            state.command_kw = applied_kw
            state.command_ts = command_ts
            state.first_readback_ts = None
            state.readback_high_water_ts = None
            state.confirmations = 0

    def _morning_slow_physical_feedback(
        self, s: SolarState, now_ts: float,
    ) -> tuple[Optional[float], Optional[float], Optional[float], Optional[tuple[float, ...]]]:
        """Accept only live, fresh, coherent measured flows for Morning relief."""
        export_kw, charge_kw, source = self._coherent_physical_relief_flows(s)
        inputs = s.hvac_solar_inputs
        observations = (inputs.pv_power, inputs.load_power,
                        inputs.grid_import_power, inputs.grid_export_power)
        timestamps = tuple(observation.observed_at_ts for observation in observations)
        trusted = bool(
            inputs.live_snapshot and source == "coherent_measured_grid_flow"
            and all(
                observation.available and observation.fresh
                and isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
                and math.isfinite(stamp)
                and 0.0 <= now_ts - stamp <= self.cfg.hvac_solar_data_max_age_seconds
                for observation, stamp in zip(observations, timestamps)
            )
        )
        if trusted:
            discharge_kw, _ = self._battery_discharge_kw_for_pv_only_check(s)
            trusted = bool(
                max(timestamps) - min(timestamps) <= _DERIVED_POWER_FLOW_MAX_SKEW_SECONDS
                and float(inputs.pv_power.value) + float(inputs.grid_import_power.value)
                - float(inputs.grid_export_power.value) - float(inputs.load_power.value) >= 0.0
                and discharge_kw is not None and discharge_kw <= 0.1
            )
        return (
            export_kw, charge_kw, float(inputs.grid_import_power.value), timestamps
        ) if trusted else (None, None, None, None)

    def _morning_slow_physical_export_relief(
        self, s: SolarState, *, now_ts: float, slow_kw: float, normal_kw: float,
        limit_kw: float, headroom_kw: float, owned: bool,
    ) -> tuple[float, str, dict[str, Any]]:
        """Raise Morning's slow cap in provisional, measured-excess-bounded steps."""
        export_kw, charge_kw, import_kw, timestamps = self._morning_slow_physical_feedback(
            s, now_ts,
        )
        state = self._morning_slow_relief

        def result(reason: str) -> tuple[float, str, dict[str, Any]]:
            requested_relief_kw = (
                state.proposed_relief_kw
                if state.proposed_relief_kw is not None else state.relief_kw
            )
            target_kw = self._bound_ess_request_kw(
                min(normal_kw, slow_kw + requested_relief_kw), normal_kw,
            )
            state.target_kw = target_kw if state.context is not None else None
            return target_kw, reason, {
                "morning_slow_physical_relief_kw": state.relief_kw,
                "morning_slow_physical_relief_proposed_kw": state.proposed_relief_kw,
                "morning_slow_physical_relief_confirmations": state.confirmations,
                "morning_slow_physical_relief_feedback_command_kw": state.command_kw,
                "morning_slow_physical_relief_feedback_command_ts": state.command_ts,
                "morning_slow_physical_relief_first_readback_ts": state.first_readback_ts,
                "morning_slow_physical_relief_feedback_trusted": timestamps is not None,
                "morning_slow_physical_relief_measured_import_kw": import_kw,
                "morning_slow_physical_relief_measured_charge_kw": charge_kw,
            }

        if not owned or timestamps is None or normal_kw <= slow_kw:
            self._clear_morning_slow_physical_relief()
            state = self._morning_slow_relief
            return result(
                "morning_slow_not_owner" if not owned else
                "physical_export_flow_untrusted" if timestamps is None else
                "normal_charge_not_above_slow"
            )
        day = datetime.fromtimestamp(now_ts, self._tz).date()
        context = (day, limit_kw, headroom_kw, slow_kw, normal_kw)
        if state.context != context:
            self._clear_morning_slow_physical_relief()
            state = self._morning_slow_relief
            state.context = context
        state.relief_kw = min(state.relief_kw, normal_kw - slow_kw)
        threshold_kw = limit_kw - headroom_kw
        exit_gap_kw = min(headroom_kw / 2.0, 0.25)
        hard_gap_kw = min(headroom_kw, 0.5)
        if state.feedback_ts is not None and any(
            stamp < old for stamp, old in zip(timestamps, state.feedback_ts)
        ):
            self._clear_morning_slow_physical_relief()
            state = self._morning_slow_relief
            return result("physical_feedback_regressed")
        lagged_previous_readback = False
        if state.command_ts is not None:
            if state.first_readback_ts is None and not (
                0.0 <= now_ts - state.command_ts
                <= self.cfg.hvac_solar_data_max_age_seconds
            ):
                self._clear_morning_slow_physical_relief()
                state = self._morning_slow_relief
                return result("ess_charge_readback_timeout")
            readback = s.current_ess_charge_limit_observation
            readback_ts = readback.observed_at_ts
            if not (
                readback.available and readback.fresh
                and isinstance(readback_ts, (int, float)) and not isinstance(readback_ts, bool)
                and math.isfinite(readback_ts)
                and 0.0 <= now_ts - readback_ts <= self.cfg.hvac_solar_data_max_age_seconds
            ):
                self._clear_morning_slow_physical_relief()
                state = self._morning_slow_relief
                return result("ess_charge_readback_untrusted")
            if (
                state.readback_high_water_ts is not None
                and readback_ts < state.readback_high_water_ts
            ):
                self._clear_morning_slow_physical_relief()
                state = self._morning_slow_relief
                return result("ess_charge_readback_regressed")
            state.readback_high_water_ts = readback_ts
            if readback_ts > state.command_ts:
                try:
                    readback_kw = float(readback.value)
                except (TypeError, ValueError, OverflowError):
                    readback_kw = math.nan
                if not math.isfinite(readback_kw) or not math.isclose(
                    readback_kw, state.command_kw, rel_tol=0.0, abs_tol=0.001,
                ):
                    lagged_previous_readback = bool(
                        state.first_readback_ts is None
                        and state.previous_command_kw is not None
                        and math.isclose(
                            readback_kw, state.previous_command_kw,
                            rel_tol=0.0, abs_tol=0.001,
                        )
                    )
                    if not lagged_previous_readback:
                        self._clear_morning_slow_physical_relief()
                        state = self._morning_slow_relief
                        return result("ess_charge_readback_mismatch")
                elif state.first_readback_ts is None:
                    state.first_readback_ts = readback_ts
        if export_kw < threshold_kw - hard_gap_kw:
            state.proposed_relief_kw = None
            if state.relief_kw > 0.0:
                state.retry = True
            state.relief_kw = 0.0
            state.confirmations = 0
            state.feedback_ts = timestamps
            return result("export_below_hard_reset_threshold")
        if export_kw < threshold_kw - exit_gap_kw:
            state.proposed_relief_kw = None
            if state.feedback_ts is not None and timestamps[-1] <= state.feedback_ts[-1]:
                return result("awaiting_fresh_export_feedback")
            if state.relief_kw > 0.0:
                state.relief_kw = max(0.0, self._floor_power_command_kw(
                    state.relief_kw - min(state.relief_kw, threshold_kw - export_kw),
                ))
                state.retry = True
            state.confirmations = 0
            state.feedback_ts = timestamps
            return result("export_fell_relief_reduced")
        if lagged_previous_readback:
            state.confirmations = 0
            return result("awaiting_post_command_readback")
        if import_kw > 0.0:
            state.proposed_relief_kw = None
            state.confirmations = 0
            return result("measured_grid_import_pauses_increase")
        reserve_kw = min(0.05, headroom_kw / 2.0)
        if export_kw <= threshold_kw + reserve_kw:
            state.proposed_relief_kw = None
            state.confirmations = 0
            return result("export_in_hysteresis_band")
        if state.proposed_relief_kw is not None:
            return result("awaiting_partial_charge_application")
        if state.command_ts is None or state.command_kw is None:
            return result("awaiting_successful_charge_command")
        if state.first_readback_ts is None:
            return result("awaiting_post_command_readback")
        current_target_kw = self._bound_ess_request_kw(
            min(normal_kw, slow_kw + state.relief_kw), normal_kw,
        )
        if not math.isclose(state.command_kw, current_target_kw,
                            rel_tol=0.0, abs_tol=0.001):
            return result("awaiting_changed_charge_command")
        if min(timestamps) <= state.first_readback_ts:
            return result("awaiting_post_readback_flows")
        if state.feedback_ts is not None and not all(
            stamp > old for stamp, old in zip(timestamps, state.feedback_ts)
        ):
            return result("awaiting_advancing_coherent_flows")
        state.feedback_ts = timestamps
        response_tolerance_kw = min(
            0.05, state.command_step_kw / 4.0,
        ) if state.command_step_kw > 0.0 else 0.05
        if abs(charge_kw - state.command_kw) > response_tolerance_kw:
            state.confirmations = 0
            return result("awaiting_charge_response_to_current_cap")
        rise_kw = self._floor_power_command_kw(min(
            export_kw - threshold_kw - reserve_kw,
            headroom_kw, 0.4, normal_kw - current_target_kw,
        ))
        if rise_kw <= 0.0:
            state.confirmations = 0
            return result("no_measured_export_excess")
        state.confirmations += 1
        if state.confirmations < (3 if state.retry else 2):
            return result("confirming_saturation_retry" if state.retry else "confirming_saturation")
        state.proposed_relief_kw = min(
            normal_kw - slow_kw, round(state.relief_kw + rise_kw, 10),
        )
        state.confirmations = 0
        state.retry = False
        return result("confirmed_saturation_partial_increase")

    def _recheck_morning_slow_physical_authority(
        self, s: SolarState, d: Decision, now_ts: float,
    ) -> None:
        if not d.trace_gates.get("morning_slow_physical_export_relief"):
            return
        state = self._morning_slow_relief
        trusted_cap_kw = self._trusted_charge_capability_kw(s)
        slow_kw = self._bound_ess_request_kw(
            max(0.0, float(self.cfg.morning_slow_charge_rate_kw)),
            self.get_power_caps_kw(s)[0],
        )
        normal_kw = (
            self._bound_ess_request_kw(
                max(0.0, float(self.cfg.ess_charge_limit_value)), trusted_cap_kw,
            ) if trusted_cap_kw is not None else None
        )
        expected_context = (
            datetime.fromtimestamp(now_ts, self._tz).date(),
            self.cfg.grid_connection_export_limit_kw,
            self.cfg.morning_slow_physical_export_headroom_kw,
            slow_kw, normal_kw,
        )
        _, _, _, timestamps = self._morning_slow_physical_feedback(s, now_ts)
        if (
            timestamps is None or normal_kw is None
            or state.context != expected_context
        ):
            d.ess_charge_limit = slow_kw
            d.trace_values["ess_charge_limit"] = slow_kw
            d.trace_values["morning_slow_physical_export_reason"] = (
                "physical_evidence_or_context_lost_before_apply"
            )
            d.trace_values["morning_slow_physical_relief_kw"] = 0.0
            d.trace_gates["morning_slow_physical_export_relief"] = False
            d.trace_gates["morning_slow_charge_relief_active"] = False
            d.trace_gates["morning_slow_reentry_arm_candidate"] = False
            self._clear_morning_slow_physical_relief()

    def _solar_provider_wait_seconds(self, now_ts: float) -> Optional[float]:
        if getattr(self, "_solar_provider_state", None) != "VALID":
            return None
        day = datetime.fromtimestamp(now_ts, self._tz).date()
        midnight = datetime.combine(day + timedelta(days=1), time.min, self._tz).timestamp()
        remaining = max(0.0, min(self._solar_provider_deadline, midnight) - now_ts)
        handoff_remaining = self._solar_handoff_remaining_seconds(now_ts)
        if handoff_remaining is not None:
            remaining = min(remaining, handoff_remaining)
        if remaining == 0.0:
            # Consume the deadline wake once, including when the following HA
            # read fails. An unavailable source must not create a busy retry loop.
            self._solar_provider_state = "EXPIRED"
            self._solar_provider_reason = "retained_provider_deadline_reached"
            if handoff_remaining == 0.0:
                self._solar_provider_verified_evidence = None
        return remaining

    @staticmethod
    def _valid_hw_cap_kw(v: Any) -> bool:
        return bool(
            isinstance(v, (int, float))
            and not isinstance(v, bool)
            and math.isfinite(float(v))
            and 0 < float(v) <= _POWER_LIMIT_MAX_KW
        )

    @staticmethod
    def _valid_legacy_manual_cap_kw(v: Any) -> bool:
        return isinstance(v, (int, float)) and 0 < float(v) < 999

    @staticmethod
    def _valid_grid_export_cap_kw(v: Any) -> bool:
        return bool(
            isinstance(v, (int, float))
            and not isinstance(v, bool)
            and math.isfinite(float(v))
            and 0 <= float(v) <= _POWER_LIMIT_MAX_KW
        )

    @staticmethod
    def _floor_power_command_kw(value: float) -> float:
        return float(
            Decimal(str(max(float(value), 0.0))).quantize(
                Decimal("0.01"),
                rounding=ROUND_FLOOR,
            )
        )

    def _bound_grid_export_request_kw(
        self,
        state: Optional[SolarState],
        requested_kw: float,
    ) -> float:
        request = max(float(requested_kw), 0.0)
        if state and self._valid_grid_export_cap_kw(
            state.grid_export_limit_entity_max_kw
        ):
            request = min(request, float(state.grid_export_limit_entity_max_kw))
            return self._floor_power_command_kw(request)
        return request

    def _bound_ess_request_kw(self, requested_kw: float, capability_kw: float) -> float:
        return self._floor_power_command_kw(
            min(max(float(requested_kw), 0.0), float(capability_kw))
        )

    def get_power_caps_kw(self, s: Optional[SolarState] = None) -> tuple[float, float]:
        fallback = float(self.cfg.ess_limit_fallback_kw)
        if not (0 < fallback <= _POWER_LIMIT_MAX_KW):
            fallback = min(max(fallback, 1.0), _POWER_LIMIT_MAX_KW)

        state = s if s is not None else self._last_state

        charge_candidates: list[float] = []
        discharge_candidates: list[float] = []
        if state and self._valid_hw_cap_kw(state.ess_charge_limit_entity_max_kw):
            charge_candidates.append(float(state.ess_charge_limit_entity_max_kw))
        if state and self._valid_hw_cap_kw(state.ess_max_charge_kw):
            charge_candidates.append(float(state.ess_max_charge_kw))
        if state and self._valid_hw_cap_kw(state.ess_discharge_limit_entity_max_kw):
            discharge_candidates.append(float(state.ess_discharge_limit_entity_max_kw))
        if state and self._valid_hw_cap_kw(state.ess_max_discharge_kw):
            discharge_candidates.append(float(state.ess_max_discharge_kw))

        if charge_candidates:
            charge_cap = min(charge_candidates)
        elif self._valid_hw_cap_kw(self._last_hw_charge_cap_kw):
            charge_cap = float(self._last_hw_charge_cap_kw)
        else:
            charge_cap = fallback

        if discharge_candidates:
            discharge_cap = min(discharge_candidates)
        elif self._valid_hw_cap_kw(self._last_hw_discharge_cap_kw):
            discharge_cap = float(self._last_hw_discharge_cap_kw)
        else:
            discharge_cap = fallback

        return charge_cap, discharge_cap

    def _trusted_charge_capability_kw(
        self,
        s: Optional[SolarState] = None,
    ) -> Optional[float]:
        """Return Package-6A charge capability without its configured fallback."""
        state = s if s is not None else self._last_state
        candidates: list[float] = []
        if state and self._valid_hw_cap_kw(state.ess_charge_limit_entity_max_kw):
            candidates.append(float(state.ess_charge_limit_entity_max_kw))
        if state and self._valid_hw_cap_kw(state.ess_max_charge_kw):
            candidates.append(float(state.ess_max_charge_kw))
        if candidates:
            return min(candidates)
        if self._valid_hw_cap_kw(self._last_hw_charge_cap_kw):
            return float(self._last_hw_charge_cap_kw)
        return None

    def _validate_time_config(self) -> list[str]:
        warnings: list[str] = []
        for field in (
            "daily_summary_time",
            "morning_summary_time",
            "standby_holdoff_end_time",
            "morning_slow_charge_until",
        ):
            value = getattr(self.cfg, field, "")
            if not self._is_valid_time(value):
                warnings.append(f"{field}={value!r} is invalid (expected HH:MM or HH:MM:SS)")
        if warnings:
            for msg in warnings:
                logger.warning("Config time validation: %s", msg)
        return warnings

    @staticmethod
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

    def _warn_parse_issue(self, entity_id: str, raw_value: str, label: str) -> None:
        now_ts = datetime.now().timestamp()
        cache_key = (entity_id, raw_value)
        last_ts = self._sensor_parse_warning_cache.get(cache_key)
        # Rate-limit repeated malformed payload logs to keep signal useful.
        if last_ts is not None and now_ts - last_ts < 300:
            return

        # Prune stale entries and cap memory growth for long-lived processes.
        cutoff = now_ts - 1800  # keep last 30 minutes
        if len(self._sensor_parse_warning_cache) > 512:
            self._sensor_parse_warning_cache = {
                k: ts for k, ts in self._sensor_parse_warning_cache.items() if ts >= cutoff
            }

        if len(self._sensor_parse_warning_cache) > 512:
            newest = sorted(
                self._sensor_parse_warning_cache.items(),
                key=lambda item: item[1],
                reverse=True,
            )[:512]
            self._sensor_parse_warning_cache = dict(newest)

        self._sensor_parse_warning_cache[cache_key] = now_ts

        if len(self._sensor_parse_warning_cache) > 512:
            newest = sorted(
                self._sensor_parse_warning_cache.items(),
                key=lambda item: item[1],
                reverse=True,
            )[:512]
            self._sensor_parse_warning_cache = dict(newest)

        logger.warning("%s sensor %s returned non-numeric state %r; using safe defaults", label, entity_id, raw_value)

    def _warn_forecast_issue(self, label: str, diagnostics: dict[str, Any]) -> None:
        if not diagnostics or diagnostics.get("selected_entity"):
            return

        entities = [str(v) for v in diagnostics.get("entities_tried", []) if v]
        attributes = [str(v) for v in diagnostics.get("attributes_tried", []) if v]
        time_keys = [str(v) for v in diagnostics.get("time_keys_tried", []) if v]
        value_keys = [str(v) for v in diagnostics.get("value_keys_tried", []) if v]
        cache_key = (
            label,
            "|".join(entities),
            "|".join(attributes),
            "|".join(time_keys),
            "|".join(value_keys),
        )
        now_ts = datetime.now().timestamp()
        last_ts = self._forecast_parse_warning_cache.get(cache_key)
        if last_ts is not None and now_ts - last_ts < 900:
            return

        cutoff = now_ts - 3600
        if len(self._forecast_parse_warning_cache) > 128:
            self._forecast_parse_warning_cache = {
                k: ts for k, ts in self._forecast_parse_warning_cache.items() if ts >= cutoff
            }
        self._forecast_parse_warning_cache[cache_key] = now_ts

        logger.warning(
            "%s parsing failed; entities tried=%s; attributes tried=%s; time keys tried=%s; "
            "value keys tried=%s; missing entities=%s; unavailable entities=%s; reason=%s",
            label,
            entities,
            attributes,
            time_keys,
            value_keys,
            diagnostics.get("missing_entities", []),
            diagnostics.get("unavailable_entities", []),
            diagnostics.get("failure_reason", "no compatible forecast entries found"),
        )

    def get_watch_entities(self) -> set[str]:
        """Return the set of entity IDs the WS client should subscribe to."""
        if not self._watch_entities:
            self._watch_entities.update({
                getattr(self.cfg, attr)
                for attr in _TRIGGER_ENTITY_ATTRS
                if getattr(self.cfg, attr, "")
            })
        return self._watch_entities

    def on_ws_connect(self) -> None:
        self._msc_maintenance_generation += 1
        self._retire_accepted_restrictive_settlement(require_close=True)
        self._accepted_restrictive_retry = None
        self._msc_maintenance_epoch = None
        self._solar_dip_proof = None
        self._ws_connected = True
        self._invalidate_solar_provider(
            "ha_websocket_connected_new_epoch",
            keep_startup_handoff=not self._solar_provider_connected_once,
        )
        self._solar_provider_connected_once = True
        logger.info("WebSocket connected — event-driven mode active")

    def on_ws_disconnect(self) -> None:
        self._msc_maintenance_generation += 1
        self._retire_accepted_restrictive_settlement(require_close=True)
        self._accepted_restrictive_retry = None
        self._msc_maintenance_epoch = None
        self._solar_dip_proof = None
        self._ws_connected = False
        self._invalidate_solar_provider("ha_websocket_disconnected")
        logger.warning("WebSocket disconnected — heartbeat fallback active")

    # ------------------------------------------------------------------
    # Background loop (event-driven + heartbeat fallback)
    # ------------------------------------------------------------------

    async def run_forever(self) -> None:
        """
        Event-driven main loop.

        Waits on trigger_queue for entity_ids pushed by HAWebSocketClient.
        Rapid bursts are coalesced through a fixed pre-decision debounce window
        so sequential sensor updates produce one coherent decision cycle. A
        heartbeat fires every _HEARTBEAT_INTERVAL seconds regardless, so we
        always converge even if WS events are missed.

        Falls back gracefully to pure heartbeat polling when the WebSocket
        is disconnected — no separate code path needed.
        """
        self._morning_pv_floor_continuation = None
        self._reset_evening_boost_reentry("optimizer_start_requires_qualification")
        self._msc_maintenance_generation += 1
        self._retire_accepted_restrictive_settlement(require_close=True)
        self._accepted_restrictive_retry = None
        self._msc_maintenance_epoch = None
        self._running = True
        last_tick_ts = 0.0
        last_heartbeat_ts = 0.0

        logger.info(
            "Optimizer event loop started (debounce=%.0fs, heartbeat=%ds)",
            _DEBOUNCE_SECONDS,
            _HEARTBEAT_INTERVAL,
        )

        # One immediate startup tick
        try:
            await self._tick()
            last_tick_ts = datetime.now().timestamp()
            last_heartbeat_ts = last_tick_ts
        except _MscTransitionPending:
            logger.info("Startup awaiting later trusted MSC transition observation")
        except Exception as exc:
            logger.exception("Startup tick failed: %s", exc)

        while self._running:
            now = datetime.now().timestamp()
            time_since_heartbeat = now - last_heartbeat_ts
            wait_max = max(0.01, _HEARTBEAT_INTERVAL - time_since_heartbeat)
            settlement_wait = self._accepted_restrictive_wait_seconds()
            if settlement_wait is not None:
                wait_max = min(wait_max, settlement_wait)
            provider_wait = self._solar_provider_wait_seconds(now)
            if provider_wait is not None:
                wait_max = min(wait_max, provider_wait)
            dip_wait = self._solar_dip_wait_seconds(now)
            if dip_wait is not None:
                wait_max = min(wait_max, dip_wait)
            if getattr(self, "_solar_provider_urgent", False) or wait_max <= 0:
                self._solar_provider_urgent = False
                await self._safe_tick()
                last_tick_ts = last_heartbeat_ts = datetime.now().timestamp()
                continue

            try:
                entity_id = await asyncio.wait_for(
                    self.trigger_queue.get(),
                    timeout=wait_max,
                )
                self.trigger_queue.task_done()
                if entity_id == "__solar_provider__":
                    self._solar_provider_urgent = False
                    await self._safe_tick()
                    last_tick_ts = last_heartbeat_ts = datetime.now().timestamp()
                    continue

                # Minute tick from WS time_changed event
                if entity_id == "__time_changed__":
                    if datetime.now().timestamp() - last_tick_ts >= _HEARTBEAT_INTERVAL - 1:
                        logger.debug("Heartbeat tick (WS time_changed)")
                        await self._safe_tick()
                        last_tick_ts = last_heartbeat_ts = datetime.now().timestamp()
                    continue

                # Real entity state change — coalesce the bounded burst, then run.
                logger.debug("Event-driven tick triggered by: %s", entity_id)
                early = await self._drain_queue(_DEBOUNCE_SECONDS)
                await self._safe_tick()
                if early is not None:
                    phase, deadline = early
                    # The snapshot can still lag the event or the read-only probe.
                    # Don't strand the original check until the next heartbeat.
                    pending = self._pending_msc_status
                    still_waiting = (
                        pending is not None and pending is self._msc_transition
                        and not (phase == "close" and pending.phase == "msc")
                    )
                    if self._last_cycle_error or still_waiting:
                        await self._drain_queue(
                            max(0.0, deadline - asyncio.get_running_loop().time()), allow_handover=False,
                        )
                        await self._safe_tick()
                last_tick_ts = last_heartbeat_ts = datetime.now().timestamp()

            except asyncio.TimeoutError:
                # No WS events — heartbeat tick
                logger.debug("Heartbeat tick (timeout, ws=%s)", self._ws_connected)
                await self._safe_tick()
                last_tick_ts = last_heartbeat_ts = datetime.now().timestamp()

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Event loop error: %s", exc)
                await asyncio.sleep(5)

    def _observe_handover_change(self, entity: str, old: object, new: object) -> None:
        # A report can arrive before the service returns. Remember the dispatch
        # it belongs to, but only consume it after a successful pending cycle.
        t = getattr(self, "_msc_transition", None)
        if t is None or t.boost_origin is None or not isinstance(new, dict):
            return
        close = t.phase == "close"
        if entity != (self.cfg.grid_export_limit if close else self.cfg.ems_mode_select):
            return
        if not isinstance(old, dict) or old.get("state") == new.get("state"):
            return
        requested = t.close_requested_at if close else t.msc_requested_at
        report = self._state_metadata_timestamp(new)
        if (requested is None or report is None or report.timestamp() <= requested
                or report.timestamp() > datetime.now(timezone.utc).timestamp() + 5.0):
            return
        if self._handover_value_matches(new, close):
            t.wake_request = (t.phase, requested)
        else:
            t.wake_request = None

    @staticmethod
    def _handover_value_matches(row: dict, close: bool) -> bool:
        if not close:
            return row.get("state") == MODE_MAX_SELF
        try:
            return 0.0 <= float(row.get("state")) <= 0.011
        except (ValueError, TypeError, OverflowError):
            return False

    def _handover_wake_current(self, t: _MscTransition, *, probing: bool = False) -> bool:
        close = t.phase == "close"
        return bool(
            t.demand_exit and t is self._msc_transition and t is self._pending_msc_status
            and t.wake_request is not None and (probing or t.wake_request != t.wake_consumed)
            and t.wake_request == (t.phase, t.close_requested_at if close else t.msc_requested_at)
            and t.close_accepted and (close or t.msc_accepted)
            and self._number_settlement_requests.get(self.cfg.grid_export_limit)
            == (t.close_value, t.close_requested_at, False)
            and self._ws_connected and not self._manual_mode_override
            and self._accepted_restrictive_settlement is None and self._accepted_restrictive_retry is None
            and t.boost_origin == (t.identity, self._operator_epoch)
            and t.identity == self._msc_maintenance_identity()
        )

    async def _probe_handover(self, t: _MscTransition, remaining: float) -> bool:
        """One bounded read outside both locks. Only the normal tick can issue commands."""
        request = t.wake_request
        t.wake_consumed = request
        cfg = self.cfg
        entities = [cfg.demand_window_sensor, cfg.sigenergy_mode_select, cfg.ha_control_switch,
                    cfg.grid_export_limit, cfg.ems_mode_select]
        try:
            rows = await asyncio.wait_for(
                self.ha.get_state_report_metadata(entities),
                timeout=min(_HANDOVER_PROBE_TIMEOUT_SECONDS, remaining),
            )
        except Exception:
            return False
        if (
            not isinstance(rows, dict) or not all(isinstance(rows.get(e), dict) for e in entities)
            or t.wake_request != request or not self._handover_wake_current(t, probing=True)
            or rows[cfg.sigenergy_mode_select].get("state") != cfg.automated_option
            or rows[cfg.ha_control_switch].get("state") != "on"
            or rows[cfg.demand_window_sensor].get("state") != "on"
        ):
            return False
        now = datetime.now(timezone.utc).timestamp()
        demand = self._state_metadata_timestamp(rows[cfg.demand_window_sensor])
        if demand is None or not 0 <= now - demand.timestamp() <= _DEMAND_WINDOW_MAX_AGE_SECONDS:
            return False
        for close, entity, boundary in (
            (True, cfg.grid_export_limit, t.close_requested_at),
            (False, cfg.ems_mode_select, t.msc_requested_at),
        ):
            if not close and t.phase == "close":
                break
            report = self._state_metadata_timestamp(rows[entity])
            if (report is None or boundary is None or report.timestamp() <= boundary
                    or not 0 <= now - report.timestamp() <= cfg.hvac_solar_data_max_age_seconds
                    or not self._handover_value_matches(rows[entity], close)):
                return False
        return True

    async def _drain_queue(
        self, window: float, *, allow_handover: bool = True,
    ) -> tuple[str, float] | None:
        """Consume queued items until a fixed deadline to coalesce one bounded burst."""
        loop = asyncio.get_event_loop()
        deadline = loop.time() + window
        wake_at = None
        while True:
            remaining = deadline - loop.time()
            settlement_wait = self._accepted_restrictive_wait_seconds()
            if settlement_wait is not None:
                remaining = min(remaining, settlement_wait)
            if getattr(self, "_solar_provider_urgent", False):
                self._solar_provider_urgent = False
                break
            provider_wait = self._solar_provider_wait_seconds(datetime.now().timestamp())
            if provider_wait is not None:
                remaining = min(remaining, provider_wait)
            dip_wait = self._solar_dip_wait_seconds(datetime.now().timestamp())
            if dip_wait is not None:
                remaining = min(remaining, dip_wait)
            if remaining <= 0:
                break
            transition = getattr(self, "_pending_msc_status", None)
            if allow_handover and transition is not None and self._handover_wake_current(transition):
                if wake_at is None:
                    wake_at = loop.time() + _HANDOVER_COALESCE_SECONDS
                wait = wake_at - loop.time()
                if wait <= 0:
                    phase = transition.phase
                    if await self._probe_handover(transition, remaining):
                        return phase, deadline
                    continue
                shortened = wait < remaining
                remaining = min(remaining, wait)
            else:
                shortened = False
                wake_at = None
            try:
                entity_id = await asyncio.wait_for(self.trigger_queue.get(), timeout=remaining)
                self.trigger_queue.task_done()
                if entity_id == "__solar_provider__":
                    self._solar_provider_urgent = False
                    break
            except asyncio.TimeoutError:
                if not shortened:
                    break

    async def _safe_tick(self) -> None:
        self._last_cycle_started = datetime.now(timezone.utc)
        try:
            await self._tick()
            self._last_cycle_error = ""
            self._last_cycle_completed = datetime.now(timezone.utc)
        except asyncio.CancelledError:
            raise
        except _AcceptedRestrictiveSettlementPending:
            self._last_cycle_error = ""
            self._last_cycle_completed = datetime.now(timezone.utc)
            logger.info("Optimizer awaiting bounded accepted restrictive settlement")
        except _MscTransitionPending:
            self._last_cycle_error = ""
            self._last_cycle_completed = datetime.now(timezone.utc)
            logger.info("Optimizer awaiting later trusted MSC transition observation")
        except Exception as exc:
            self._last_cycle_error = str(exc)
            self._last_cycle_completed = datetime.now(timezone.utc)
            logger.exception("Optimizer tick failed: %s", exc)

    async def run_once(self) -> Decision:
        """Run a single optimisation cycle and return the decision (for manual trigger)."""
        await self._tick()
        if self._last_decision is None:
            raise RuntimeError("Cycle superseded before a decision was applied")
        return self._last_decision

    async def _tick(self) -> None:
        # Only automatic cycles and configuration changes queue behind this
        # transaction. Operator controls can take the device lock between phases.
        async with self._cycle_lock:
            pending = await self._tick_locked()
            if pending is None:
                return
            retry, state, decision = pending
            try:
                batch = await self._observe_discharge(retry)
                await self._tick_locked(pending, batch)
            except _DischargeSuperseded:
                self._reset_evening_boost_reentry("discharge_confirmation_superseded")
                decision.trace_values["discharge_confirmation"] = "superseded"
                self._record_application_trace(state, decision)
                logger.info("Discharge confirmation superseded by a control change")
                # Reassess promptly even if an attempted mode change failed.
                if not self.trigger_queue.full():
                    self.trigger_queue.put_nowait("__discharge_superseded__")
            except asyncio.CancelledError:
                self._reset_evening_boost_reentry("cycle_cancelled")
                self._reset_solar_reentry("cycle_cancelled")
                raise

    async def _decide_tick(self, state: SolarState) -> Decision:
        self._last_state = state
        # Price the measured interval under its prior applied permission
        # before this cycle can authorize a new battery-export decision.
        try:
            self._record_optimizer_import_topup(state, None, datetime.now(self._tz))
        except Exception:
            if not self._import_topup_ledger.snapshot_retained:
                self._import_topup_ledger.invalidate(datetime.now(self._tz), "observation_capture_failed")
            logger.warning("Import-cost interval pending; incomplete history remains unknown")
        await self._reconcile_import_storage()
        return self._decide(state)

    async def _tick_locked(
        self, pending: tuple[DischargeConfirmation, SolarState, Decision] | None = None,
        batch: tuple[dict, dict, dict] | None = None,
    ) -> tuple[DischargeConfirmation, SolarState, Decision] | None:
        async with self._control_lock:
            operator_epoch = self._operator_epoch
            application_committed = False
            application_attempted = False
            verified_evening_pending = False
            retry = pending[0] if pending else None
            if retry is not None:
                self._check_discharge_owner(retry)
            try:
                prev_decision = self._last_decision
                prev_state = self._last_state
                if retry is not None:
                    # Only restrictive fallback can use the old snapshot.
                    # A failed fresh calculation must never leave the accepted
                    # increase open simply because we could not revalidate it.
                    _, state, decision = pending
                    if batch is not None:
                        try:
                            fresh = await self._read_state(prefetched=batch)
                            decision = await self._decide_tick(fresh)
                            state = fresh
                        except Exception:
                            logger.exception("Discharge confirmation policy recheck failed")
                            retry.outcome = "rejected"
                    self._check_discharge_owner(retry)
                    decision.trace_values["discharge_confirmation"] = retry.outcome
                else:
                    if self._solar_provider_handoff is not None and self._ws_connected:
                        handoff = self._solar_provider_handoff
                        self._solar_provider_handoff = None
                        state = await self._read_state(solar_handoff=handoff)
                    else:
                        state = await self._read_state()
                    decision = await self._decide_tick(state)
                effective_mode = self._manual_mode_override or state.sigenergy_mode
                if effective_mode not in {self.cfg.automated_option, ""}:
                    self._freeze_decision_to_live_mode(state, decision, effective_mode)
                if decision.trace_gates.get("solar_surplus_dip_hold_active"):
                    self._solar_dip_recheck_at = decision.trace_values["solar_surplus_dip_hold_deadline_ts"]
                try:
                    application_attempted = True
                    self._discharge_resume = retry
                    application_result = await self._apply(state, decision)
                except _DischargeSuperseded:
                    raise
                except Exception:
                    self._record_application_trace(state, decision, application_raised=True)
                    raise
                finally:
                    self._discharge_resume = None
                if isinstance(application_result, _ActuatorApplicationResult) and application_result.discharge_pending:
                    # No policy commit, fallback, or lost import history while
                    # the accepted increase is awaiting its own report.
                    snapshot = replace(decision, trace_values=dict(decision.trace_values),
                                       trace_gates=dict(decision.trace_gates))
                    self._record_application_trace(state, snapshot, application_result)
                    self._last_state = prev_state
                    return application_result.discharge_pending, state, decision
                verified_evening_pending = self._finish_evening_boost_reentry_application(
                    state, decision, application_result,
                )
                self._finish_solar_reentry_application(state, decision, application_result)
                if not (
                    isinstance(application_result, _ActuatorApplicationResult)
                    and application_result.succeeded
                    and application_result.automatic_application_completed
                    and not application_result.transition_pending
                    and not application_result.fallback_attempted
                ):
                    self._clear_morning_slow_physical_relief()
                self._record_application_trace(state, decision, application_result)
                if (
                    isinstance(application_result, _ActuatorApplicationResult)
                    and not application_result.succeeded
                ):
                    error_type = (
                        _AcceptedRestrictiveSettlementExpired
                        if application_result.restrictive_settlement_expired else
                        _AcceptedRestrictiveSettlementPending
                        if application_result.restrictive_settlement_pending else
                        _MscTransitionPending
                        if (application_result.transition_pending
                            and application_result.automatic_transition_pending
                            and not application_result.fallback_attempted)
                        else RuntimeError
                    )
                    raise error_type(application_result.error or "Actuator application failed")
                self._pending_msc_status = None
                self._last_decision = decision
                if (
                    self._msc_transition is not None
                    and isinstance(application_result, _ActuatorApplicationResult)
                    and application_result.automatic_application_completed
                    and not application_result.fallback_attempted
                    and decision.export_intent == BATTERY_EXPORT
                    and decision.trace_values.get("battery_export_final_owner") == "evening_export_boost"
                ):
                    self._msc_transition.boost_origin = (getattr(state, "_msc_read_identity", None), operator_epoch)
                self._commit_solar_dip_proof(state, decision, application_result)
                if not decision.trace_gates.get("solar_surplus_dip_hold_active"):
                    self._solar_dip_recheck_at = None
                application_committed = True
                self._import_topup_ledger.begin_capture()
                try:
                    automatic_completed = bool(
                        isinstance(application_result, _ActuatorApplicationResult)
                        and application_result.automatic_application_completed
                        and not application_result.fallback_attempted
                    )
                    manual_observed = bool(
                        effective_mode in {
                            self.cfg.manual_option, self.cfg.full_export_option,
                            self.cfg.full_import_option, self.cfg.full_import_pv_option,
                            self.cfg.block_flow_option,
                        }
                        and state.sigenergy_mode_observed and state.sigenergy_mode == effective_mode
                        and self._observed_import_permission(state) is not None
                    )
                    if automatic_completed or manual_observed:
                        # Manual imports retain their existing cost accounting;
                        # this observes permission and never controls Manual.
                        active = (decision.import_limit > 0.011 if automatic_completed
                                  else bool(self._observed_import_permission(state)))
                        self._import_topup_ledger.set_permission(
                            now=datetime.now(self._tz), source=self._import_topup_source(),
                            import_active=active,
                        )
                    else:
                        # Generic success may only mean an OFF/authority pause.
                        self._import_topup_ledger.invalidate(datetime.now(self._tz), "application_not_confirmed")
                except Exception:
                    if not self._import_topup_ledger.snapshot_retained:
                        self._import_topup_ledger.invalidate(datetime.now(self._tz), "permission_accounting_unavailable")
                    logger.warning("Import permission checkpoint pending; incomplete history remains unknown")
                permission = self._evaluate_hvac_solar_permission(
                    state,
                    decision,
                    effective_mode=effective_mode,
                    previous_result=self._last_published_hvac_solar_permission_result,
                )
                await self._publish_hvac_solar_permission(permission)
                self._record_automation_audit(state, decision, prev_decision)
                await self._handle_notifications(state, decision, prev_decision, prev_state)
                await self._handle_daily_summaries(state, decision)
                self._accumulate_history(state, decision)
                self._record_price_tracking(state, decision)
            except _DischargeSuperseded:
                self._last_state = prev_state
                raise
            except asyncio.CancelledError:
                self._morning_pv_floor_continuation = None
                self._pending_msc_status = None
                self._retire_accepted_restrictive_settlement(require_close=True)
                self._accepted_restrictive_retry = None
                if not application_committed:
                    self._msc_maintenance_epoch = None
                if application_attempted and not application_committed:
                    self._import_topup_ledger.invalidate(datetime.now(self._tz), "application_not_confirmed")
                self._clear_solar_physical_relief()
                self._clear_morning_slow_physical_relief()
                self._solar_dip_proof = None
                self._reset_evening_boost_reentry("cycle_cancelled")
                self._reset_solar_reentry("cycle_cancelled")
                raise
            except Exception as exc:
                pending_msc = self._msc_transition if type(exc) is _MscTransitionPending else None
                if pending_msc is not None:
                    pending_msc.demand_exit = bool(
                        pending_msc.boost_origin is not None
                        and prev_decision is not None and prev_decision.export_intent == BATTERY_EXPORT
                        and prev_decision.trace_values.get("battery_export_final_owner") == "evening_export_boost"
                        and state.demand_window_observed and state.demand_window_active
                        and state.sigenergy_mode_observed and state.sigenergy_mode == self.cfg.automated_option
                        and state.ha_control_enabled and state.hvac_solar_inputs.live_snapshot
                        and decision.ems_mode == MODE_MAX_SELF and decision.export_intent == EXPORT_BLOCKED
                        and decision.export_limit <= 0.011 and decision.import_limit <= 0.011
                    )
                if not isinstance(exc, _AcceptedRestrictiveSettlementPending):
                    self._retire_accepted_restrictive_settlement(require_close=True)
                    if not isinstance(exc, _AcceptedRestrictiveSettlementExpired):
                        self._accepted_restrictive_retry = None
                if not application_committed:
                    self._morning_pv_floor_continuation = None
                    self._msc_maintenance_epoch = None
                    if application_attempted:
                        self._import_topup_ledger.invalidate(datetime.now(self._tz), "application_not_confirmed")
                    if not verified_evening_pending:
                        self._reset_evening_boost_reentry("application_or_cycle_failed")
                    self._reset_solar_reentry("application_or_cycle_failed")
                    self._clear_solar_physical_relief()
                    self._clear_morning_slow_physical_relief()
                    self._solar_dip_proof = None
                    if (
                        self._solar_dip_recheck_at is not None
                        and self._solar_dip_recheck_at <= datetime.now().timestamp()
                    ):
                        self._solar_dip_recheck_at = datetime.now().timestamp() + _DEBOUNCE_SECONDS
                    self._last_state = prev_state
                    self._last_decision = prev_decision
                self._pending_msc_status = pending_msc
                await self._publish_hvac_solar_permission(
                    self._hvac_solar_cycle_error_result()
                )
                raise

    def _evaluate_hvac_solar_permission(
        self,
        s: SolarState,
        d: Decision,
        *,
        effective_mode: str,
        previous_result: Optional[HVACSolarPermissionResult],
        evaluated_at: Optional[datetime] = None,
    ) -> HVACSolarPermissionResult:
        """Evaluate authoritative HVAC permission with no inverter-control effect."""
        cfg = self.cfg
        inputs = s.hvac_solar_inputs
        evaluated_at = evaluated_at or datetime.now(timezone.utc)
        if evaluated_at.tzinfo is None:
            evaluated_at = evaluated_at.replace(tzinfo=timezone.utc)
        else:
            evaluated_at = evaluated_at.astimezone(timezone.utc)
        expires_at = evaluated_at + timedelta(
            seconds=cfg.hvac_solar_data_max_age_seconds
        )
        previous = previous_result.state if previous_result is not None else "none"
        previous_expires_at = (
            previous_result.expires_at if previous_result is not None else None
        )
        if previous_expires_at is not None and previous_expires_at.tzinfo is None:
            previous_expires_at = previous_expires_at.replace(tzinfo=timezone.utc)
        previous_allows_continue = bool(
            previous in {"start", "continue"}
            and previous_expires_at is not None
            and previous_expires_at.astimezone(timezone.utc) > evaluated_at
        )
        normal_export_cap = max(0.0, float(cfg.export_limit_high))
        export_constraint_active = bool(
            normal_export_cap > 0.0
            and float(d.export_limit) < normal_export_cap - 0.011
        )
        observed_export_limit = (
            float(inputs.observed_export_limit.value)
            if inputs.observed_export_limit.available
            and inputs.observed_export_limit.fresh
            else None
        )

        control_mode = "unavailable"
        observed_ems_mode: Optional[str] = None
        measured_opportunity: Optional[float] = None
        estimated_opportunity: Optional[float] = None
        hidden_opportunity: Optional[float] = None
        battery_discharge: Optional[float] = None
        battery_flow_source = "unavailable"

        def _result(
            state: str,
            reason_code: str,
            *,
            source: str = "none",
            data_fresh: bool,
        ) -> HVACSolarPermissionResult:
            return HVACSolarPermissionResult(
                state=state,
                reason_code=reason_code,
                source=source,
                export_constraint_active=export_constraint_active,
                control_mode=control_mode,
                data_fresh=data_fresh,
                measured_opportunity_kw=measured_opportunity,
                estimated_opportunity_kw=estimated_opportunity,
                hidden_opportunity_kw=hidden_opportunity,
                start_threshold_kw=cfg.hvac_solar_start_kw,
                continue_threshold_kw=cfg.hvac_solar_continue_kw,
                battery_discharge_kw=battery_discharge,
                battery_flow_source=battery_flow_source,
                observed_ems_mode=observed_ems_mode,
                desired_ems_mode=str(d.ems_mode) if d.ems_mode else None,
                previous_permission=previous,
                desired_export_limit_kw=float(d.export_limit),
                observed_export_limit_kw=observed_export_limit,
                evaluated_at=evaluated_at,
                expires_at=expires_at,
            )

        configured_modes = {
            cfg.automated_option,
            cfg.full_export_option,
            cfg.full_import_option,
            cfg.full_import_pv_option,
            cfg.block_flow_option,
            cfg.manual_option,
        }
        if self._manual_mode_override:
            control_mode = str(self._manual_mode_override)
        else:
            if not inputs.control_mode.available:
                return _result(
                    "unavailable",
                    "control_mode_unavailable",
                    data_fresh=False,
                )
            if not inputs.control_mode.fresh:
                return _result(
                    "unavailable",
                    "required_data_stale",
                    data_fresh=False,
                )
            control_mode = str(inputs.control_mode.value)
        if control_mode not in configured_modes:
            return _result(
                "unavailable",
                "control_mode_unavailable",
                data_fresh=False,
            )
        if control_mode != cfg.automated_option or effective_mode != cfg.automated_option:
            return _result(
                "blocked",
                "control_mode_not_automated",
                data_fresh=True,
            )

        if not inputs.observed_ems_mode.available:
            return _result(
                "unavailable",
                "ems_mode_unavailable",
                data_fresh=False,
            )
        if not inputs.observed_ems_mode.fresh:
            return _result(
                "unavailable",
                "required_data_stale",
                data_fresh=False,
            )
        observed_ems_mode = str(inputs.observed_ems_mode.value)
        known_ems_modes = {MODE_MAX_SELF, *DISCHARGE_MODES, *CHARGE_MODES}
        if observed_ems_mode not in known_ems_modes:
            return _result(
                "unavailable",
                "ems_mode_unavailable",
                data_fresh=False,
            )
        if observed_ems_mode in DISCHARGE_MODES:
            return _result("blocked", "ems_discharging", data_fresh=True)
        if observed_ems_mode != MODE_MAX_SELF:
            return _result("blocked", "ems_mode_not_solar_safe", data_fresh=True)
        if d.ems_mode in DISCHARGE_MODES:
            return _result("blocked", "ems_discharge_requested", data_fresh=True)
        if d.ems_mode != MODE_MAX_SELF:
            return _result("blocked", "ems_mode_not_solar_safe", data_fresh=True)

        required_power = (inputs.pv_power, inputs.load_power)
        if any(not reading.available for reading in required_power):
            return _result(
                "unavailable",
                "required_data_unavailable",
                data_fresh=False,
            )
        if any(not reading.fresh for reading in required_power):
            return _result(
                "unavailable",
                "required_data_stale",
                data_fresh=False,
            )
        pv_kw = float(inputs.pv_power.value)
        load_kw = float(inputs.load_power.value)
        measured_opportunity = max(pv_kw - load_kw, 0.0)

        direct_battery_power_kw: Optional[float] = None
        if inputs.battery_power.available and inputs.battery_power.fresh:
            try:
                candidate = float(inputs.battery_power.value)
            except (TypeError, ValueError, OverflowError):
                candidate = math.nan
            if math.isfinite(candidate):
                direct_battery_power_kw = candidate

        if direct_battery_power_kw is not None:
            battery_discharge = max(0.0, -direct_battery_power_kw)
            battery_flow_source = "direct_battery_sensor"
        elif all(
            reading.available and reading.fresh
            for reading in (
                inputs.grid_import_power,
                inputs.grid_export_power,
            )
        ):
            if inputs.live_snapshot and s.derived_power_flow_coherent is not True:
                return _result(
                    "unavailable",
                    "battery_flow_incoherent",
                    data_fresh=False,
                )
            try:
                measured_import = float(inputs.grid_import_power.value)
                measured_export = float(inputs.grid_export_power.value)
            except (TypeError, ValueError, OverflowError):
                measured_import = math.nan
                measured_export = math.nan
            derived_values = (pv_kw, load_kw, measured_import, measured_export)
            if not all(
                math.isfinite(value) and value >= 0.0
                for value in derived_values
            ):
                return _result(
                    "unavailable",
                    "battery_flow_unavailable",
                    data_fresh=False,
                )
            battery_power_kw = pv_kw + measured_import - measured_export - load_kw
            battery_discharge = max(0.0, -battery_power_kw)
            battery_flow_source = "measured_grid_flow"
        else:
            battery_candidates = (
                inputs.battery_power,
                inputs.grid_import_power,
                inputs.grid_export_power,
            )
            reason = (
                "required_data_stale"
                if any(reading.available and not reading.fresh for reading in battery_candidates)
                else "battery_flow_unavailable"
            )
            return _result("unavailable", reason, data_fresh=False)

        if battery_discharge > cfg.hvac_solar_battery_discharge_tolerance_kw:
            return _result("blocked", "battery_discharging", data_fresh=True)

        estimated_inputs = (inputs.solar_power_now, inputs.sun_above_horizon)
        estimated_inputs_available = all(
            reading.available for reading in estimated_inputs
        )
        estimated_inputs_fresh = all(reading.fresh for reading in estimated_inputs)
        if estimated_inputs_available and estimated_inputs_fresh:
            estimated_opportunity = max(
                max(pv_kw, float(inputs.solar_power_now.value)) - load_kw,
                0.0,
            )
            hidden_opportunity = max(
                estimated_opportunity - measured_opportunity,
                0.0,
            )

        if measured_opportunity >= cfg.hvac_solar_start_kw:
            return _result(
                "start",
                "measured_opportunity_start",
                source="measured",
                data_fresh=True,
            )
        if (
            previous_allows_continue
            and measured_opportunity >= cfg.hvac_solar_continue_kw
        ):
            return _result(
                "continue",
                "measured_opportunity_continue",
                source="measured",
                data_fresh=True,
            )
        return _result(
            "blocked",
            "insufficient_measured_surplus",
            data_fresh=True,
        )

    def _hvac_solar_cycle_error_result(self) -> HVACSolarPermissionResult:
        evaluated_at = datetime.now(timezone.utc)
        return HVACSolarPermissionResult(
            state="unavailable",
            reason_code="optimizer_cycle_error",
            source="none",
            export_constraint_active=False,
            control_mode="unavailable",
            data_fresh=False,
            measured_opportunity_kw=None,
            estimated_opportunity_kw=None,
            hidden_opportunity_kw=None,
            start_threshold_kw=self.cfg.hvac_solar_start_kw,
            continue_threshold_kw=self.cfg.hvac_solar_continue_kw,
            battery_discharge_kw=None,
            battery_flow_source="unavailable",
            observed_ems_mode=None,
            desired_ems_mode=None,
            previous_permission=str(
                self._last_published_hvac_solar_permission_result.state
                if self._last_published_hvac_solar_permission_result is not None
                else "none"
            ),
            desired_export_limit_kw=None,
            observed_export_limit_kw=None,
            evaluated_at=evaluated_at,
            expires_at=evaluated_at
            + timedelta(seconds=self.cfg.hvac_solar_data_max_age_seconds),
        )

    async def _publish_hvac_solar_permission(
        self,
        result: HVACSolarPermissionResult,
    ) -> bool:
        entity_id = self.cfg.hvac_solar_permission_entity
        try:
            published = await self.ha.set_state(
                entity_id,
                result.state,
                result.attributes(),
            )
        except Exception as exc:
            logger.warning("HVAC solar permission publication failed for %s: %s", entity_id, exc)
            return False
        if not published:
            logger.warning("HVAC solar permission publication failed for %s", entity_id)
            return False
        self._last_published_hvac_solar_permission_result = result
        return True

    def _record_price_tracking(self, s: SolarState, d: Decision | None = None) -> None:
        if self._price_job is not None:
            return
        now = datetime.now(self._tz)
        now_block = int(now.timestamp()) // 300
        import_kw = max(0.0, float(s.grid_import_power_kw or 0.0))
        export_kw = max(0.0, float(s.grid_export_power_kw or 0.0))
        import_price = s.current_price if s.current_price is not None else None
        feedin_price = s.feedin_price if s.feedin_price is not None else None
        should_record = False
        if self._last_tracked_block is None or now_block != self._last_tracked_block:
            should_record = True
        if abs(import_kw - self._last_tracked_import_kw) >= 0.25:
            should_record = True
        if abs(export_kw - self._last_tracked_export_kw) >= 0.25:
            should_record = True
        if import_price is not None and import_price != self._last_tracked_import_price:
            should_record = True
        if feedin_price is not None and feedin_price != self._last_tracked_feedin_price:
            should_record = True
        if not should_record:
            return
        block_start = datetime.fromtimestamp(now_block * 300, tz=self._tz).replace(second=0, microsecond=0)
        payload = dict(
            ts=now.isoformat(timespec="seconds"),
            block_ts=block_start.isoformat(timespec="seconds"),
            grid_import_kw=import_kw,
            grid_export_kw=export_kw,
            import_price=import_price,
            feedin_price=feedin_price,
            battery_soc=float(s.battery_soc),
        )
        def acknowledged():
            self._price_job = None
            self._last_tracked_block = now_block
            self._last_tracked_import_kw = import_kw
            self._last_tracked_export_kw = export_kw
            self._last_tracked_import_price = import_price
            self._last_tracked_feedin_price = feedin_price
            if now.hour == 0 and now.minute < 10:
                self._enqueue_storage("purge_old_price_tracking", retain_days=60)
        if self._storage_worker is None:
            self._state_store.record_price_event(**payload)
            acknowledged()
        else:
            self._price_job = self._enqueue_storage(
                "record_price_event", on_success=acknowledged,
                on_failure=lambda: setattr(self, "_price_job", None), **payload,
            )

    def _enqueue_storage(self, operation, *, on_success=None, on_failure=None, **payload):
        if self._storage_worker is None:
            result = getattr(self._state_store, operation)(**payload)
            if on_success is not None:
                on_success()
            return result
        try:
            future = self._storage_worker.submit(operation, **payload)
        except StorageUnavailable:
            logger.warning("Best-effort storage admission unavailable: %s", operation)
            return None
        wrapped = asyncio.wrap_future(future)
        def completed(done):
            try:
                done.result()
            except (Exception, asyncio.CancelledError):
                logger.warning("Best-effort storage outcome unavailable: %s", operation)
                if on_failure is not None:
                    on_failure()
            else:
                if on_success is not None:
                    on_success()
        wrapped.add_done_callback(completed)
        return wrapped

    async def storage_call(self, operation, *args, **kwargs):
        if self._storage_worker is None:
            return getattr(self._state_store, operation)(*args, **kwargs)
        return await self._storage_worker.call(operation, *args, **kwargs)

    async def _reconcile_import_storage(self) -> None:
        if self._storage_worker is None:
            return
        if self._ledger_job is None:
            now = datetime.now(self._tz)
            day = now.date().isoformat()
            key, payloads, checkpoint_needed = self._import_topup_ledger.reconciliation_snapshot(
                day, self._import_topup_source(),
            )
            try:
                future = self._storage_worker.submit(
                    "ledger_snapshot", payloads, day, checkpoint_needed, accounting=True,
                )
            except StorageUnavailable:
                return  # Immutable pending head remains unacknowledged.
            self._ledger_job = asyncio.wrap_future(future)
            def completed(done):
                self._ledger_job = None
                try:
                    self._import_topup_ledger.accept_reconciliation(key, done.result())
                except (Exception, asyncio.CancelledError):
                    logger.warning("Import accounting storage unavailable; history remains unknown")
            self._ledger_job.add_done_callback(completed)
        try:
            # One total storage wait per cycle, including an older outstanding
            # call. Shield preserves the real job and its eventual exact ack.
            await asyncio.wait_for(asyncio.shield(self._ledger_job), 0.05)
        except (Exception, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise

    def _import_topup_source(self) -> str:
        return "|".join((self.cfg.daily_import_energy, self.cfg.grid_import_power_sensor, str(self._tz)))

    @staticmethod
    def _observed_import_permission(s: SolarState) -> Optional[bool]:
        if not (s.sigenergy_mode_observed and s.current_import_limit_observed):
            return None
        try:
            limit = float(s.current_import_limit)
        except (TypeError, ValueError, OverflowError):
            return None
        return limit > 0.011 if math.isfinite(limit) and limit >= 0 else None

    def _record_optimizer_import_topup(self, s: SolarState, d: Decision | None, now: datetime) -> None:
        self._import_topup_ledger.begin_capture()
        if now.utcoffset() is None:
            now = datetime.fromtimestamp(now.timestamp(), tz=self._tz)
        observed_import_active = self._observed_import_permission(s) is True
        self._import_topup_ledger.record(
            now=now, source=self._import_topup_source(), daily_import_kwh=s.daily_import_meter_value,
            grid_import_kw=s.grid_import_power_kw, import_price=s.current_price,
            price_trusted=s.price_is_actual,
            import_active=((self._import_topup_ledger.import_active or observed_import_active)
                           if d is None else d.import_limit > 0.011),
            permission_known=(self._import_topup_ledger.permission_known if d is None else True),
        )

    def price_tracking_events(self, date: str | None = None, limit: int = 2000) -> list[dict[str, Any]]:
        return self._state_store.get_price_events(date=date, limit=limit)

    async def daily_earnings_summary(self, date: str | None = None) -> dict[str, Any]:
        target_date = date or datetime.now(self._tz).date().isoformat()
        return await self._earnings.daily_summary(target_date)

    async def earnings_history(self, days: int = 7) -> dict[str, Any]:
        return await self._earnings.history(days)

    def audit_events(self, limit: int = 200) -> list[dict[str, Any]]:
        return self._state_store.get_audit_events(limit=limit)

    def record_audit_event(
        self,
        *,
        action: str,
        source: str,
        actor: str,
        result: str,
        target_key: str | None = None,
        old_value: Any = None,
        new_value: Any = None,
        details: Any = None,
    ) -> None:
        self._enqueue_storage("record_audit_event",
            action=action,
            source=source,
            actor=actor,
            result=result,
            target_key=target_key,
            old_value=old_value,
            new_value=new_value,
            details=details,
        )

    def list_threshold_presets(self) -> list[dict[str, Any]]:
        return self._state_store.list_threshold_presets()

    def get_threshold_preset(self, name: str) -> dict[str, Any] | None:
        return self._state_store.get_threshold_preset(name)

    def save_threshold_preset(self, name: str, payload: dict[str, Any]) -> None:
        self._state_store.save_threshold_preset(name, payload)

    def delete_threshold_preset(self, name: str) -> bool:
        return self._state_store.delete_threshold_preset(name)

    def decision_trace(self, limit: int = 200) -> list[dict[str, Any]]:
        n = max(1, min(int(limit), 2000))
        return list(self._decision_trace)[:n]

    def _record_application_trace(
        self, s: SolarState, d: Decision,
        result: Optional[_ActuatorApplicationResult] = None,
        *, application_raised: bool = False,
    ) -> None:
        """Record an application outcome without changing control/error handling."""
        try:
            application = {
                "status": "exception" if application_raised else "unreported",
                "succeeded": None,
                "transition_phase": None,
                "fallback_attempted": None,
                "fallback_succeeded": None,
            }
            if isinstance(result, _ActuatorApplicationResult):
                application.update(
                    status=(
                        "succeeded" if result.succeeded else
                        "pending" if result.transition_pending or result.restrictive_settlement_pending or result.discharge_pending else "failed"
                    ),
                    succeeded=result.succeeded,
                    fallback_attempted=result.fallback_attempted,
                    fallback_succeeded=result.fallback_succeeded,
                )
                if result.restrictive_settlement_purpose is not None:
                    application["restrictive_settlement"] = {
                        "pending": result.restrictive_settlement_pending,
                        "purpose": result.restrictive_settlement_purpose,
                        "cause": result.restrictive_settlement_cause,
                        "deadline_monotonic": result.restrictive_settlement_deadline_monotonic,
                    }
                if result.transition_pending:
                    phase = d.trace_values.get("msc_transition_phase")
                    application["transition_phase"] = (
                        phase if phase in ("close", "msc") else "unknown"
                    )
            error = result.error if isinstance(result, _ActuatorApplicationResult) else ""
            application["error_code"] = (
                "application_exception" if application_raised else
                "pending_discharge_confirmation" if isinstance(result, _ActuatorApplicationResult) and result.discharge_pending else
                "accepted_restrictive_settlement_pending" if isinstance(result, _ActuatorApplicationResult) and result.restrictive_settlement_pending else
                "pending_msc" if isinstance(result, _ActuatorApplicationResult) and result.transition_pending and application["transition_phase"] == "msc" else
                "pending_close" if isinstance(result, _ActuatorApplicationResult) and result.transition_pending else
                "maintenance_proof_changed" if "maintenance proof changed" in error else
                "msc_report_unproven" if "Maximum Self Consumption" in error and ("settle" in error or "settlement" in error) else
                "authority_unverified" if "ownership" in error or "Remote EMS" in error else
                "actuator_application_failed" if error else None
            )
            evidence = self._msc_diagnostic("snapshot")
            if isinstance(evidence, dict):
                evidence["context"] = dict(self._msc_diagnostic_context)
                application["msc_settlement"] = evidence
            self._record_decision_trace(s, d, application=application)
        except Exception:
            # Diagnostic failures must not mask application failures or stop control.
            logger.warning("Decision trace recording failed")

    def _charge_allocation_trace_evidence(
        self, s: SolarState, values: dict[str, Any],
    ) -> dict[str, Any]:
        """Describe the input snapshot and feedback epochs, never control them.

        Report timestamps are HA metadata, not physical sampling guarantees.
        The recording-time epoch may precede later application-error cleanup.
        Acknowledgment identifies Solar's feedback boundary, not ESS settlement
        or a complete history of successful charge writes.
        """
        def finite_number(value: Any) -> Optional[float]:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            try:
                result = float(value)
            except (ValueError, OverflowError):
                return None
            return result if math.isfinite(result) else None

        def observation(item: Any) -> dict[str, Any]:
            value = finite_number(getattr(item, "value", None))
            available = getattr(item, "available", False) is True and value is not None
            return {
                "value_kw": value,
                "available": available,
                "fresh": available and getattr(item, "fresh", False) is True,
                "reported_at_ts": finite_number(getattr(item, "observed_at_ts", None)),
            }

        inputs = s.hvac_solar_inputs
        flows = {
            "pv": observation(inputs.pv_power),
            "load": observation(inputs.load_power),
            "grid_import": observation(inputs.grid_import_power),
            "grid_export": observation(inputs.grid_export_power),
            "battery": observation(inputs.battery_power),
        }
        components = [flows[name] for name in ("pv", "load", "grid_import", "grid_export")]
        balance = None
        if all(item["available"] and item["value_kw"] >= 0.0 for item in components):
            balance = finite_number(
                flows["pv"]["value_kw"] + flows["grid_import"]["value_kw"]
                - flows["grid_export"]["value_kw"] - flows["load"]["value_kw"]
            )
        return {
            "snapshot_phase": "pre_application",
            "snapshot_timestamp": s.timestamp.isoformat(),
            "ess_charge_limit_readback": observation(s.current_ess_charge_limit_observation),
            "flows": flows,
            # Signed diagnostic arithmetic, even for stale observations. This
            # does not replace the controller's freshness/coherence checks.
            "derived_balance_kw": balance,
            "solar_feedback_before_evaluation": {
                "command_kw": finite_number(values.get("solar_physical_relief_feedback_command_kw")),
                "acknowledged_at_ts": finite_number(values.get("solar_physical_relief_feedback_command_ts")),
            },
            "solar_feedback_at_recording": {
                "command_kw": finite_number(self._solar_relief.command_kw),
                "acknowledged_at_ts": finite_number(self._solar_relief.command_ts),
            },
        }

    def _o4_sunset_trace_evidence(
        self, snapshot_at: datetime, rest: dict[str, dict[str, Any]],
        state_objects: dict[str, dict[str, Any]], enriched: dict[str, dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        """Record bounded pre-application HA evidence for the sunset investigation."""
        cfg = self.cfg
        now_ts = snapshot_at.timestamp()

        def stamp(value: Any) -> Optional[float]:
            if not isinstance(value, str) or len(value) > 64:
                return None
            parsed = self._parse_aware_metadata_timestamp(value)
            return parsed.timestamp() if parsed is not None else None

        def attributes(obj: Any) -> dict[str, Any]:
            attrs = obj.get("attributes") if isinstance(obj, dict) else None
            return attrs if isinstance(attrs, dict) else {}

        rest_sun = rest.get(cfg.sun_entity)
        template_sun = state_objects.get(cfg.sun_entity)
        anchors = [self._last_state.next_sunset_ts if self._last_state else None]
        for sun, horizons in ((rest_sun, attributes(rest_sun)), (template_sun, template_sun)):
            if not isinstance(sun, dict):
                continue
            setting = stamp(horizons.get("next_setting"))
            anchors.append(setting)
            if sun.get("state") == "below_horizon" and setting is not None:
                changed = stamp(sun.get("last_changed"))
                # A night-time HA restart can also set below_horizon. Anchor
                # to that change only near the previous local day's sunset.
                prior_local_setting = (
                    datetime.fromtimestamp(setting, self._tz) - timedelta(days=1)
                ).timestamp()
                if (
                    changed is not None and changed <= now_ts
                    and abs(changed - prior_local_setting) <= _O4_SUNSET_TRACE_WINDOW_SECONDS
                    and abs(now_ts - prior_local_setting) <= _O4_SUNSET_TRACE_WINDOW_SECONDS
                ):
                    anchors.append(changed)
        if not any(
            anchor is not None and abs(now_ts - anchor) <= _O4_SUNSET_TRACE_WINDOW_SECONDS
            for anchor in anchors
        ):
            return None

        def reading(role: str, obj: Any, *, template: bool = False) -> dict[str, Any]:
            obj = obj if isinstance(obj, dict) else {}
            value = obj.get("state")
            if role == "export_limit":
                try:
                    value = float(value) if not isinstance(value, bool) else None
                    if value is not None and (not math.isfinite(value) or value < 0.0):
                        value = None
                except (TypeError, ValueError, OverflowError):
                    value = None
            elif not isinstance(value, str):
                value = None
            elif role == "control_mode":
                if value == cfg.automated_option:
                    value = "automated"
                elif value in (
                    cfg.manual_option, cfg.full_export_option, cfg.full_import_option,
                    cfg.full_import_pv_option, cfg.block_flow_option,
                ):
                    value = "operator"
                else:
                    value = None
            elif value not in known_states[role]:
                value = None
            result = {
                "state": value,
                "last_changed_ts": stamp(obj.get("last_changed")),
                "last_updated_ts": stamp(obj.get("last_updated")),
                "last_reported_ts": stamp(obj.get("last_reported")),
            }
            if role == "sun":
                horizons = obj if template else attributes(obj)
                result["next_rising_ts"] = stamp(horizons.get("next_rising"))
                result["next_setting_ts"] = stamp(horizons.get("next_setting"))
            return result

        known_states = {
            "sun": {"above_horizon", "below_horizon"},
            "remote_ems": {"on", "off"},
            "ems_mode": {MODE_MAX_SELF} | DISCHARGE_MODES | CHARGE_MODES,
        }
        roles = {
            "sun": cfg.sun_entity,
            "control_mode": cfg.sigenergy_mode_select,
            "remote_ems": cfg.ha_control_switch,
            "ems_mode": cfg.ems_mode_select,
            "export_limit": cfg.grid_export_limit,
        }
        evidence = {"snapshot_phase": "pre_application", "snapshot_at_ts": now_ts}
        for role, entity in roles.items():
            first = reading(role, rest.get(entity))
            second = reading(role, state_objects.get(entity), template=True)
            control = enriched.get(entity) or {}
            status = control.get("_msc_metadata_status")
            if status not in ("accepted", "metadata_conflict", "invalid_timestamp", "read_failed"):
                status = "missing"
            conflict = bool(
                control.get("_control_mode_metadata_conflict")
                or control.get("_actuator_metadata_conflict")
            )
            changed = second["last_changed_ts"]
            updated = second["last_updated_ts"]
            reported = second["last_reported_ts"]
            correlated = (
                status == "accepted" and not conflict and first["state"] is not None
                and changed is not None and changed == first["last_changed_ts"]
                and updated is not None and reported is not None
                and changed <= updated <= reported <= now_ts
            )
            if role == "sun":
                correlated = correlated and all(
                    second[key] is not None and second[key] == first[key]
                    for key in ("next_rising_ts", "next_setting_ts")
                )
            report = self._state_metadata_timestamp(control)
            evidence[role] = {
                "rest": first,
                "state_object": second,
                "metadata_status": status,
                "control_metadata_conflict": conflict,
                "correlated_chronology": correlated,
                "effective_report_ts": report.timestamp() if report is not None else None,
            }
        return evidence

    def _record_decision_trace(
        self, s: SolarState, d: Decision,
        *, application: Optional[dict[str, Any]] = None,
    ) -> None:
        gates = d.trace_gates if isinstance(d.trace_gates, dict) else {}
        values = d.trace_values if isinstance(d.trace_values, dict) else {}
        sunset_provenance = getattr(s, "_o4_sunset_provenance", None)
        outcome_reason = d.outcome_reason
        if (
            application is not None and application.get("status") == "pending"
            and application.get("fallback_attempted") is True
            and application.get("error_code") == "accepted_restrictive_settlement_pending"
        ):
            outcome_reason = _MSC_EXPORT_PENDING_REASON
        self._decision_trace.appendleft(
            {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "summary": {
                    "ems_mode": d.ems_mode,
                    "export_limit_kw": d.export_limit,
                    "import_limit_kw": d.import_limit,
                    "pv_max_power_limit_kw": d.pv_max_power_limit,
                    "ess_charge_limit_kw": d.ess_charge_limit,
                    "ess_discharge_limit_kw": d.ess_discharge_limit,
                    "outcome_reason": outcome_reason,
                },
                "state": {
                    "battery_soc": s.battery_soc,
                    "pv_kw": s.pv_kw,
                    "load_kw": s.load_kw,
                    "grid_import_power_kw": s.grid_import_power_kw,
                    "grid_export_power_kw": s.grid_export_power_kw,
                    "current_price": s.current_price,
                    "feedin_price": s.feedin_price,
                    "forecast_remaining_kwh": s.forecast_remaining_kwh,
                    "forecast_today_kwh": s.forecast_today_kwh,
                    "forecast_tomorrow_kwh": s.forecast_tomorrow_kwh,
                },
                "gates": gates,
                "values": values,
                "charge_allocation": self._charge_allocation_trace_evidence(s, values),
                **({"o4_sunset_provenance": sunset_provenance} if sunset_provenance is not None else {}),
                **({"application": dict(application)} if application is not None else {}),
            }
        )

    def _record_automation_audit(self, s: SolarState, d: Decision, prev: Optional[Decision]) -> None:
        cfg = self.cfg
        effective_mode = self._manual_mode_override or s.sigenergy_mode
        if effective_mode not in {cfg.automated_option, ""}:
            return
        if prev is None:
            return

        def _changed(a: float | None, b: float | None, tol: float = 0.1) -> bool:
            try:
                return abs(float(a) - float(b)) > tol
            except Exception:
                return a != b

        changed_keys: list[str] = []
        if prev.ems_mode != d.ems_mode:
            changed_keys.append("ems_mode")
        if _changed(prev.export_limit, d.export_limit):
            changed_keys.append("export_limit")
        if _changed(prev.import_limit, d.import_limit):
            changed_keys.append("import_limit")
        if _changed(prev.pv_max_power_limit, d.pv_max_power_limit):
            changed_keys.append("pv_max_power_limit")
        if _changed(prev.ess_charge_limit, d.ess_charge_limit):
            changed_keys.append("ess_charge_limit")
        if _changed(prev.ess_discharge_limit, d.ess_discharge_limit):
            changed_keys.append("ess_discharge_limit")

        if not changed_keys:
            return

        self.record_audit_event(
            action="optimizer_apply",
            source="optimizer_cycle",
            actor="system:optimizer",
            result="ok",
            old_value={
                "ems_mode": prev.ems_mode,
                "export_limit": prev.export_limit,
                "import_limit": prev.import_limit,
                "pv_max_power_limit": prev.pv_max_power_limit,
                "ess_charge_limit": prev.ess_charge_limit,
                "ess_discharge_limit": prev.ess_discharge_limit,
            },
            new_value={
                "ems_mode": d.ems_mode,
                "export_limit": d.export_limit,
                "import_limit": d.import_limit,
                "pv_max_power_limit": d.pv_max_power_limit,
                "ess_charge_limit": d.ess_charge_limit,
                "ess_discharge_limit": d.ess_discharge_limit,
            },
            details={
                "initiator": "system",
                "changed_keys": changed_keys,
                "reason": d.outcome_reason,
            },
        )

    def _accumulate_history(self, s, d) -> None:
        import time as _time
        if not hasattr(self, "_chart_history_power"):
            self._chart_history_power = []
            self._chart_history_price = []
        now_ms = int(_time.time() * 1000)
        cutoff = now_ms - 86_400_000
        self._chart_history_power.append({
            "t": now_ms, "battery": s.battery_soc, "pv": s.pv_kw,
            "load": s.load_kw, "exp": s.grid_export_power_kw,
            "imp": s.grid_import_power_kw, "minSoc": d.min_soc_to_sunrise,
            "pvForecast": s.solar_power_now_kw,
        })
        self._chart_history_price.append({"t": now_ms, "imp": s.current_price, "fit": s.feedin_price})
        self._chart_history_power = [x for x in self._chart_history_power if x["t"] >= cutoff]
        self._chart_history_price = [x for x in self._chart_history_price if x["t"] >= cutoff]

    # ------------------------------------------------------------------
    # 1. Read all HA entities into a SolarState snapshot
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_aware_metadata_timestamp(
        raw_timestamp: object,
    ) -> Optional[datetime]:
        if not raw_timestamp:
            return None
        try:
            parsed = datetime.fromisoformat(
                str(raw_timestamp).replace("Z", "+00:00")
            )
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return None

    async def _enrich_state_report_metadata(
        self,
        bulk: dict[str, dict[str, Any]],
        entity_ids: list[str],
        *,
        state_objects: Optional[dict[str, dict[str, Any]]] = None,
    ) -> dict[str, dict[str, Any]]:
        """Merge only correlated State-object ``last_reported`` metadata."""
        report_metadata_reader = getattr(self.ha, "get_state_report_metadata", None)
        mode_entity = self.cfg.sigenergy_mode_select
        mode_obj = bulk.get(mode_entity)
        if mode_entity in entity_ids and isinstance(mode_obj, dict):
            # Keep invalid direct chronology rejected even if sanitizing an
            # unreliable REST last_reported would otherwise hide the defect.
            mode_obj = dict(mode_obj)
            if self._state_metadata_timestamp(mode_obj) is None:
                mode_obj["_control_mode_metadata_conflict"] = True
            bulk[mode_entity] = mode_obj
        if not callable(report_metadata_reader):
            return bulk

        report_entity_ids = list(dict.fromkeys(filter(None, entity_ids)))
        # Never use an unverified REST last_reported value when the reliable
        # metadata path is available. A failed enrichment safely falls back to
        # genuine state-change time via last_updated.
        for entity_id in report_entity_ids:
            snapshot = bulk.get(entity_id)
            if isinstance(snapshot, dict):
                sanitized = dict(snapshot)
                sanitized.pop("last_reported", None)
                sanitized["_msc_metadata_status"] = "missing"
                bulk[entity_id] = sanitized

        try:
            report_metadata = await report_metadata_reader(report_entity_ids)
        except Exception as exc:
            logger.warning("State report metadata enrichment failed: %s", exc)
            report_metadata = {}
            for entity_id in report_entity_ids:
                if isinstance(bulk.get(entity_id), dict):
                    bulk[entity_id]["_msc_metadata_status"] = "read_failed"
        if not isinstance(report_metadata, dict):
            report_metadata = {}
        if state_objects is not None:
            state_objects.update(report_metadata)

        for entity_id in report_entity_ids:
            snapshot = bulk.get(entity_id)
            metadata = report_metadata.get(entity_id)
            if not isinstance(snapshot, dict) or not isinstance(metadata, dict):
                continue
            if metadata.get("entity_id") != entity_id:
                continue
            snapshot_updated_at = self._parse_aware_metadata_timestamp(
                snapshot.get("last_updated")
            )
            metadata_updated_at = self._parse_aware_metadata_timestamp(
                metadata.get("last_updated")
            )
            metadata_reported_at = self._parse_aware_metadata_timestamp(
                metadata.get("last_reported")
            )
            if snapshot.get("state") != metadata.get("state") or (
                snapshot_updated_at != metadata_updated_at
            ):
                snapshot["_msc_metadata_status"] = "metadata_conflict"
                if entity_id in {
                    self.cfg.grid_export_limit, self.cfg.grid_import_limit,
                    self.cfg.ems_mode_select, self.cfg.pv_max_power_limit,
                    self.cfg.ess_max_charging_limit, self.cfg.ess_max_discharging_limit,
                    self.cfg.demand_window_sensor,
                }:
                    # Neither conflicting read can prove actuator settlement or
                    # current Demand Window permission to reopen grid import.
                    rejected = dict(snapshot)
                    rejected["_actuator_metadata_conflict"] = True
                    bulk[entity_id] = rejected
                if (
                    entity_id in {mode_entity, self.cfg.ha_control_switch}
                    and metadata_updated_at is not None
                    and metadata_reported_at is not None
                    and metadata_reported_at >= metadata_updated_at
                    and (snapshot_updated_at is None or metadata_updated_at >= snapshot_updated_at)
                    and metadata_reported_at <= datetime.now(timezone.utc) + timedelta(seconds=5)
                ):
                    # A conflicting later read revokes authority. It does not
                    # manufacture a confirmed operator selection from metadata.
                    rejected = dict(snapshot)
                    rejected["_control_mode_metadata_conflict"] = True
                    bulk[entity_id] = rejected
                continue
            if (
                snapshot_updated_at is None
                or metadata_updated_at is None
                or metadata_reported_at is None
                or snapshot_updated_at != metadata_updated_at
                or metadata_reported_at < metadata_updated_at
            ):
                snapshot["_msc_metadata_status"] = "invalid_timestamp"
                continue
            enriched = dict(snapshot)
            enriched["_msc_metadata_status"] = "accepted"
            enriched["last_reported"] = metadata_reported_at.isoformat()
            bulk[entity_id] = enriched
        return bulk

    @classmethod
    def _state_metadata_timestamp(
        cls,
        obj: dict[str, Any],
    ) -> Optional[datetime]:
        if obj.get("_actuator_metadata_conflict"):
            return None
        updated = cls._parse_aware_metadata_timestamp(obj.get("last_updated"))
        if updated is None:
            return None
        if "last_reported" not in obj:
            return updated
        reported = cls._parse_aware_metadata_timestamp(obj.get("last_reported"))
        return reported if reported is not None and reported >= updated else None

    def _evening_boost_sun_report_times(
        self, rest: dict[str, Any], metadata: dict[str, Any],
        enriched: dict[str, Any], observed_at: datetime,
    ) -> tuple[Optional[float], Optional[float]]:
        """Verify the horizon transition against both reads in this HA batch."""
        if enriched.get("_msc_metadata_status") != "accepted":
            return None, None
        changed = self._parse_aware_metadata_timestamp(rest.get("last_changed"))
        updated = self._parse_aware_metadata_timestamp(rest.get("last_updated"))
        reported = self._state_metadata_timestamp(enriched)
        if not (
            changed is not None and updated is not None and reported is not None
            and changed == self._parse_aware_metadata_timestamp(metadata.get("last_changed"))
            and changed <= updated <= reported <= observed_at
        ):
            return None, None
        attributes = rest.get("attributes")
        if not isinstance(attributes, dict):
            return None, None
        for key in ("next_rising", "next_setting"):
            horizon = self._parse_aware_metadata_timestamp(attributes.get(key))
            if horizon is None or horizon != self._parse_aware_metadata_timestamp(metadata.get(key)):
                return None, None
        return changed.timestamp(), updated.timestamp()

    @classmethod
    def _state_metadata_is_fresh(
        cls,
        obj: dict[str, Any],
        max_age_seconds: float,
        *,
        observed_at: datetime,
    ) -> bool:
        updated_at = cls._state_metadata_timestamp(obj)
        if updated_at is None:
            return False
        try:
            age_seconds = (observed_at - updated_at).total_seconds()
            return -5.0 <= age_seconds <= max_age_seconds
        except (TypeError, ValueError):
            return False

    async def _read_trusted_live_number(
        self,
        entity_id: str,
        *,
        observed_after: Optional[float] = None,
    ) -> tuple[Optional[float], bool]:
        """Read a non-negative grid limit and its independently proven liveness."""
        bulk = await self.ha.bulk_states([entity_id])
        bulk = await self._enrich_state_report_metadata(bulk, [entity_id])
        obj = bulk.get(entity_id)
        if entity_id == self.cfg.grid_export_limit:
            if self._discharge_watch is not None:
                self._discharge_watch.observe(
                    (obj or {}).get("state"), self._discharge_stamp(obj or {}), primary=True,
                )
            self._msc_last_number_observation = {
                key: obj[key] for key in (
                    "state", "last_updated", "last_reported",
                    "_actuator_metadata_conflict", "_msc_metadata_status",
                ) if isinstance(obj, dict) and key in obj
            }
        if not isinstance(obj, dict):
            return None, False
        raw_value = obj.get("state", "")
        if str(raw_value).strip().lower() in {"unknown", "unavailable", "none", ""}:
            return None, False
        try:
            value = float(raw_value)
        except (TypeError, ValueError, OverflowError):
            return None, False
        if not math.isfinite(value):
            return None, False
        if value < 0.0:
            return value, False
        trusted = self._state_metadata_is_fresh(
            obj,
            self.cfg.hvac_solar_data_max_age_seconds,
            observed_at=datetime.now(timezone.utc),
        )
        reported = self._state_metadata_timestamp(obj)
        if observed_after is not None:
            trusted = bool(trusted and reported is not None and reported.timestamp() > observed_after)
        return value, trusted

    def _control_mode_observation(
        self, obj: Optional[dict[str, Any]], *, observed_at: datetime,
    ) -> HVACObservedValue:
        """Recognize ownership from a current read, never a default or cache."""
        if not isinstance(obj, dict) or obj.get("_control_mode_metadata_conflict"):
            return HVACObservedValue()
        value = str(obj.get("state", "")).strip()
        if value not in {
            self.cfg.automated_option, self.cfg.manual_option,
            self.cfg.full_export_option, self.cfg.full_import_option,
            self.cfg.full_import_pv_option, self.cfg.block_flow_option,
        }:
            return HVACObservedValue()
        reported = self._state_metadata_timestamp(obj)
        chronology_valid = bool(
            reported is not None and reported <= observed_at + timedelta(seconds=5)
        )
        fresh = chronology_valid and (
            str(self.cfg.sigenergy_mode_select).startswith("input_select.")
            or self._state_metadata_is_fresh(
                obj, self.cfg.hvac_solar_data_max_age_seconds, observed_at=observed_at,
            )
        )
        return HVACObservedValue(
            value=value, available=True, fresh=bool(fresh),
            observed_at_ts=reported.timestamp() if reported is not None else None,
        )

    def _remember_control_mode(
        self,
        observation: HVACObservedValue,
        state_obj: Optional[dict[str, Any]] = None,
        state_object_report: Optional[dict[str, Any]] = None,
    ) -> None:
        if self._direct_ess_overrides:
            current = self._verified_direct_ess_selection(observation, state_obj, state_object_report)
            self._direct_ess_display_selection = current
            if current is not None:
                self._remember_direct_ess_selection(current)
        if not (observation.available and observation.fresh):
            return
        mode = str(observation.value)
        # Report freshness proves currentness, not a new operator selection.
        # A pending authenticated request yields only to a verified state change
        # strictly after that request; an old pin has no such claim.
        if self._manual_mode_override and mode != self._manual_mode_override:
            if self._manual_mode_requested_at is not None:
                changed = self._parse_aware_metadata_timestamp((state_obj or {}).get("last_changed"))
                updated = self._parse_aware_metadata_timestamp((state_obj or {}).get("last_updated"))
                if not (
                    changed is not None and updated is not None
                    and observation.observed_at_ts is not None
                    and max(
                        self._manual_mode_requested_at,
                        self._control_identity_activated_at or self._manual_mode_requested_at,
                    ) < changed.timestamp()
                    <= updated.timestamp() <= observation.observed_at_ts
                ):
                    return
            self._manual_mode_override = None
            self._manual_mode_requested_at = None
            self._manual_ess_charge_override_kw = None
            self._manual_ess_discharge_override_kw = None
        self._last_observed_control_mode = mode

    async def _read_control_authority(
        self, evidence: Optional[dict[str, dict[str, Any]]] = None,
        *,
        remember_mode: bool = True,
        state_objects: Optional[dict[str, dict[str, Any]]] = None,
    ) -> tuple[HVACObservedValue, str]:
        """Refresh ownership and Remote EMS together; evaluate after all awaits."""
        entities = [self.cfg.sigenergy_mode_select, self.cfg.ha_control_switch]
        if evidence is not None:
            entities.extend(entity for entity in evidence if entity not in entities)
        if remember_mode and self._direct_ess_overrides and state_objects is None:
            state_objects = {}
        try:
            bulk = await self.ha.bulk_states(entities)
            bulk = await self._enrich_state_report_metadata(
                bulk, entities, state_objects=state_objects,
            )
            if evidence is not None:
                for entity in evidence:
                    evidence[entity] = bulk.get(entity, {})
            observation = self._control_mode_observation(
                bulk.get(entities[0]), observed_at=datetime.now(timezone.utc),
            )
            if remember_mode:
                self._remember_control_mode(
                    observation, bulk.get(entities[0]), (state_objects or {}).get(entities[0]),
                )
            switch = bulk.get(entities[1], {})
            switch_state = str(switch.get("state", "")).strip().lower()
            if (
                not str(entities[1]).startswith("switch.")
                or switch_state not in {"on", "off"}
                or switch.get("_control_mode_metadata_conflict")
            ):
                switch_state = "unknown"
            return observation, switch_state
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if remember_mode:
                self._direct_ess_display_selection = None
            logger.warning("Current control authority read failed: %s", exc)
            return HVACObservedValue(), "unknown"

    async def _read_direct_ess_control_selection(self) -> _DirectESSSelection | None:
        """Read current selector evidence without changing cached ownership."""
        entity_id = self.cfg.sigenergy_mode_select
        evidence: dict[str, dict[str, Any]] = {entity_id: {}}
        state_objects: dict[str, dict[str, Any]] = {}
        observation, _ = await self._read_control_authority(
            evidence, remember_mode=False, state_objects=state_objects,
        )
        if not (observation.available and observation.fresh):
            return None
        mode = str(observation.value)
        if (
            self._manual_mode_override
            and self._manual_mode_requested_at is not None
            and self._manual_mode_override != mode
        ):
            return None

        current = self._verified_direct_ess_selection(
            observation, evidence[entity_id], state_objects.get(entity_id),
        )
        if current is not None and any(
            current.entity_id == override.selection.entity_id
            and current.regressed_since(override.selection)
            for override in self._direct_ess_overrides.values()
        ):
            return None
        return current

    def _verified_direct_ess_selection(
        self,
        observation: HVACObservedValue,
        state: dict[str, Any] | None,
        state_object_report: dict[str, Any] | None,
    ) -> _DirectESSSelection | None:
        if state is None or not (observation.available and observation.fresh):
            return None
        changed_at = self._parse_aware_metadata_timestamp(state.get("last_changed"))
        updated_at = self._parse_aware_metadata_timestamp(state.get("last_updated"))
        reported_at = self._state_metadata_timestamp(state)
        if not (
            changed_at is not None and updated_at is not None and reported_at is not None
            and changed_at <= updated_at <= reported_at
        ):
            return None
        if callable(getattr(self.ha, "get_state_report_metadata", None)):
            # Enrichment finished after the bulk read. Without a matching fresh
            # snapshot the earlier REST read cannot authorize a direct write.
            if state.get("_msc_metadata_status") != "accepted":
                return None
            if changed_at != self._parse_aware_metadata_timestamp(
                (state_object_report or {}).get("last_changed")
            ):
                return None
        return _DirectESSSelection(
            self.cfg.sigenergy_mode_select, str(observation.value), changed_at, updated_at, reported_at,
        )

    async def _state_batch(self) -> tuple[dict, dict, dict]:
        """Read HA only. A delayed confirmation may fetch this without the operator lock."""
        cfg = self.cfg
        # ---- bulk fetch -----------------------------------------------
        entity_ids = [
            cfg.pv_power_sensor, cfg.consumed_power_sensor, cfg.battery_soc_sensor,
            cfg.rated_capacity_sensor, cfg.available_discharge_sensor,
            cfg.ess_rated_discharge_power_sensor, cfg.ess_rated_charge_power_sensor,
            cfg.sun_entity, cfg.price_sensor, cfg.feedin_sensor,
            cfg.demand_window_sensor, cfg.price_spike_sensor,
            cfg.price_forecast_sensor, cfg.feedin_forecast_sensor,
            cfg.forecast_remaining_sensor, cfg.forecast_today_sensor,
            cfg.forecast_tomorrow_sensor, cfg.solar_power_now_sensor,
            cfg.solcast_api_last_polled_sensor,
            cfg.daily_export_energy, cfg.daily_import_energy, cfg.daily_load_energy,
            cfg.daily_pv_energy, cfg.daily_battery_charge_energy, cfg.daily_battery_discharge_energy,
            cfg.grid_export_limit, cfg.grid_import_limit, cfg.pv_max_power_limit,
            cfg.ems_mode_select, cfg.ha_control_switch,
            cfg.export_session_start, cfg.import_session_start,
            cfg.last_export_notification, cfg.last_import_notification,
            cfg.sigenergy_mode_select,
        ]
        if cfg.ess_max_charging_limit:
            entity_ids.append(cfg.ess_max_charging_limit)
        if cfg.ess_max_discharging_limit:
            entity_ids.append(cfg.ess_max_discharging_limit)
        if cfg.battery_power_sensor:
            entity_ids.append(cfg.battery_power_sensor)
        if cfg.grid_import_power_sensor:
            entity_ids.append(cfg.grid_import_power_sensor)
        if cfg.grid_export_power_sensor:
            entity_ids.append(cfg.grid_export_power_sensor)
        for candidate in forecast_entity_candidates(cfg.price_sensor, cfg.price_forecast_sensor):
            if candidate and candidate not in entity_ids:
                entity_ids.append(candidate)
        for candidate in forecast_entity_candidates(cfg.feedin_sensor, cfg.feedin_forecast_sensor):
            if candidate and candidate not in entity_ids:
                entity_ids.append(candidate)
        bulk = await self.ha.bulk_states(entity_ids)
        # REST state JSON may retain a frozen last_reported value for unchanged
        # entities.  Only the optimizer's freshness-sensitive observations request
        # current State-object metadata; other bulk_states consumers remain a
        # single-request read path.
        report_entity_ids = list(dict.fromkeys(filter(None, (
            cfg.pv_power_sensor,
            cfg.consumed_power_sensor,
            cfg.battery_soc_sensor,
            cfg.available_discharge_sensor,
            cfg.sun_entity,
            cfg.battery_power_sensor,
            cfg.grid_import_power_sensor,
            cfg.grid_export_power_sensor,
            cfg.forecast_remaining_sensor,
            cfg.forecast_today_sensor,
            cfg.forecast_tomorrow_sensor,
            cfg.solar_power_now_sensor,
            cfg.grid_export_limit,
            cfg.grid_import_limit,
            cfg.ess_max_charging_limit,
            cfg.ems_mode_select,
            cfg.demand_window_sensor,
            cfg.sigenergy_mode_select,
            cfg.ha_control_switch,
        ))))
        rest = bulk.copy()
        state_objects: dict[str, dict[str, Any]] = {}
        bulk = await self._enrich_state_report_metadata(
            bulk, report_entity_ids, state_objects=state_objects,
        )

        return rest, bulk, state_objects

    async def _read_state(
        self, *, capture_solar_handoff: bool = False, prefetched: tuple | None = None,
        solar_handoff: SolarProviderHandoff | None = None,
    ) -> SolarState:
        cfg = self.cfg
        msc_read_identity = self._msc_maintenance_identity()
        s = SolarState()
        self._refresh_solar_provider_source()
        s.solcast_provider_epoch = self._solar_provider_epoch
        s.solcast_provider_source = self._solar_provider_source
        s.solcast_provider_continuity = self._ws_connected
        handoff_revision = self._solar_provider_revision
        s._dump_provider_revision = handoff_revision
        handoff_witness = {}
        cached_handoff_forecast = None
        if s.solcast_provider_continuity and (
            capture_solar_handoff or (
                solar_handoff is not None and solar_handoff.source == s.solcast_provider_source
                and solar_handoff.clock_is_current(
                    self._solar_provider_boot_id, datetime.now(timezone.utc).timestamp(), monotonic(),
                )
            )
        ):
            handoff_witness, cached_handoff_forecast = await self._read_solar_handoff_witness(
                s.solcast_provider_source, solar_handoff,
            )
        elif solar_handoff is not None or capture_solar_handoff:
            logger.info("Solar restart handoff witness: probe_not_eligible")

        rest, bulk, state_objects = prefetched if prefetched is not None else await self._state_batch()
        if handoff_witness:
            if not self._solar_handoff_matches_rest(handoff_witness, rest):
                logger.info("Solar restart handoff witness: rest_snapshot_mismatch")
            else:
                forecast_row = rest.get(s.solcast_provider_source[0], {})
                attributes = forecast_row.get("attributes")
                forecast = attributes.get("detailedForecast") if isinstance(attributes, dict) else None
                if solar_handoff is not None and (
                    cached_handoff_forecast is None
                    or self._normalize_detailed_forecast(forecast) != cached_handoff_forecast
                ):
                    logger.info("Solar restart handoff restore: cache_snapshot_mismatch")
                else:
                    s.solcast_handoff_receipt = solar_handoff
                    s.solcast_handoff_witness_digest = self._solar_handoff_witness_digest(handoff_witness)
                    s.solcast_handoff_revision = handoff_revision

        def _fv(eid: str, default: Optional[float] = 0.0) -> Optional[float]:
            obj = bulk.get(eid)
            if not obj:
                return default
            try:
                value = float(obj["state"])
            except (TypeError, ValueError):
                return default
            return value if math.isfinite(value) else default

        def _sv(eid: str, default: str = "") -> str:
            obj = bulk.get(eid)
            if not obj:
                return default
            v = obj.get("state", "")
            return v if v not in {"unknown", "unavailable", "none", ""} else default

        def _bv(eid: str) -> bool:
            return _sv(eid, "off").lower() in ("on", "true", "1")

        def _attr(eid: str, attr: str, default=None):
            obj = bulk.get(eid)
            if not obj:
                return default
            return obj.get("attributes", {}).get(attr, default)

        observed_at = datetime.now(timezone.utc)
        unavailable_states = {"unknown", "unavailable", "none", ""}

        def _metadata_timestamp(obj: dict[str, Any]) -> Optional[datetime]:
            return self._state_metadata_timestamp(obj)

        def _metadata_is_fresh(
            obj: dict[str, Any],
            max_age_seconds: float,
        ) -> bool:
            return self._state_metadata_is_fresh(
                obj,
                max_age_seconds,
                observed_at=observed_at,
            )

        def _observed_number(
            eid: str,
            converter=None,
            *,
            max_age_seconds: float,
        ) -> HVACObservedValue:
            obj = bulk.get(eid)
            if not obj:
                return HVACObservedValue()
            raw_value = obj.get("state", "")
            if str(raw_value).strip().lower() in unavailable_states:
                return HVACObservedValue()
            try:
                value = float(raw_value)
                if not math.isfinite(value):
                    return HVACObservedValue()
                if converter is not None:
                    value = float(converter(value))
                return HVACObservedValue(
                    value=value,
                    available=True,
                    fresh=_metadata_is_fresh(obj, max_age_seconds),
                    observed_at_ts=(
                        timestamp.timestamp()
                        if (timestamp := _metadata_timestamp(obj)) is not None else None
                    ),
                )
            except (TypeError, ValueError, OverflowError):
                return HVACObservedValue()

        def _observed_text(
            eid: str,
            *,
            current_when_present: bool = False,
            max_age_seconds: float,
        ) -> HVACObservedValue:
            obj = bulk.get(eid)
            if not obj:
                return HVACObservedValue()
            value = str(obj.get("state", "")).strip()
            if value.lower() in unavailable_states:
                return HVACObservedValue()
            return HVACObservedValue(
                value=value,
                available=True,
                fresh=current_when_present
                or _metadata_is_fresh(obj, max_age_seconds),
                observed_at_ts=(
                    timestamp.timestamp()
                    if (timestamp := _metadata_timestamp(obj)) is not None else None
                ),
            )

        def _positive_power_kw(value: float) -> float:
            return value / 1000.0 if value > 100 else value

        def _directional_power_kw(value: float) -> float:
            if value < 0.0:
                raise ValueError("directional grid power cannot be negative")
            return _positive_power_kw(value)

        def _battery_power_kw(value: float) -> float:
            value = value / 1000.0 if abs(value) > 100 else value
            return -value if cfg.battery_power_sensor_invert else value

        live_max_age = cfg.hvac_solar_data_max_age_seconds
        forecast_max_age = cfg.hvac_solar_forecast_max_age_seconds
        sun_observation = _observed_text(
            cfg.sun_entity,
            max_age_seconds=live_max_age,
        )
        if sun_observation.available:
            if sun_observation.value in {"above_horizon", "below_horizon"}:
                sun_observation = HVACObservedValue(
                    value=sun_observation.value == "above_horizon",
                    available=True,
                    fresh=sun_observation.fresh,
                    observed_at_ts=sun_observation.observed_at_ts,
                )
            else:
                sun_observation = HVACObservedValue()

        control_mode_observation = self._control_mode_observation(
            bulk.get(cfg.sigenergy_mode_select), observed_at=observed_at,
        )
        self._remember_control_mode(
            control_mode_observation, bulk.get(cfg.sigenergy_mode_select),
            state_objects.get(cfg.sigenergy_mode_select),
        )

        pv_power_observation = _observed_number(
            cfg.pv_power_sensor,
            _positive_power_kw,
            max_age_seconds=live_max_age,
        )
        load_power_observation = _observed_number(
            cfg.consumed_power_sensor,
            _positive_power_kw,
            max_age_seconds=live_max_age,
        )
        pv_load_timestamps = tuple(
            _metadata_timestamp(bulk.get(entity_id) or {})
            for entity_id in (cfg.pv_power_sensor, cfg.consumed_power_sensor)
        )
        if all(timestamp is not None for timestamp in pv_load_timestamps):
            usable_pv_load_timestamps = tuple(
                timestamp for timestamp in pv_load_timestamps if timestamp is not None
            )
            s.pv_load_observation_span_seconds = (
                max(usable_pv_load_timestamps) - min(usable_pv_load_timestamps)
            ).total_seconds()
        s.pv_load_observations_coherent = bool(
            pv_power_observation.available
            and pv_power_observation.fresh
            and load_power_observation.available
            and load_power_observation.fresh
            and s.pv_load_observation_span_seconds is not None
            and s.pv_load_observation_span_seconds
            <= _DERIVED_POWER_FLOW_MAX_SKEW_SECONDS
        )
        battery_power_observation = _observed_number(
            cfg.battery_power_sensor,
            _battery_power_kw,
            max_age_seconds=live_max_age,
        )
        grid_import_power_observation = _observed_number(
            cfg.grid_import_power_sensor,
            _directional_power_kw,
            max_age_seconds=live_max_age,
        )
        grid_export_power_observation = _observed_number(
            cfg.grid_export_power_sensor,
            _directional_power_kw,
            max_age_seconds=live_max_age,
        )
        derived_power_observations = (
            pv_power_observation,
            load_power_observation,
            grid_import_power_observation,
            grid_export_power_observation,
        )
        derived_power_timestamps = tuple(
            _metadata_timestamp(bulk.get(entity_id) or {})
            for entity_id in (
                cfg.pv_power_sensor,
                cfg.consumed_power_sensor,
                cfg.grid_import_power_sensor,
                cfg.grid_export_power_sensor,
            )
        )
        if all(timestamp is not None for timestamp in derived_power_timestamps):
            usable_timestamps = tuple(
                timestamp
                for timestamp in derived_power_timestamps
                if timestamp is not None
            )
            s.derived_power_flow_span_seconds = (
                max(usable_timestamps) - min(usable_timestamps)
            ).total_seconds()
        s.derived_power_flow_coherent = bool(
            all(
                observation.available
                and observation.fresh
                and observation.value is not None
                and float(observation.value) >= 0.0
                for observation in derived_power_observations
            )
            and s.derived_power_flow_span_seconds is not None
            and s.derived_power_flow_span_seconds
            <= _DERIVED_POWER_FLOW_MAX_SKEW_SECONDS
        )

        s.hvac_solar_inputs = HVACSolarInputContext(
            pv_power=pv_power_observation,
            load_power=load_power_observation,
            battery_power=battery_power_observation,
            grid_import_power=grid_import_power_observation,
            grid_export_power=grid_export_power_observation,
            solar_power_now=_observed_number(
                cfg.solar_power_now_sensor,
                _positive_power_kw,
                max_age_seconds=forecast_max_age,
            ),
            sun_above_horizon=sun_observation,
            control_mode=control_mode_observation,
            observed_ems_mode=_observed_text(
                cfg.ems_mode_select,
                current_when_present=True,
                max_age_seconds=live_max_age,
            ),
            remote_ems_control=_observed_text(
                cfg.ha_control_switch,
                max_age_seconds=live_max_age,
            ),
            observed_export_limit=_observed_number(
                cfg.grid_export_limit,
                max_age_seconds=live_max_age,
            ),
            live_snapshot=True,
        )

        # ---- PV / battery ---------------------------------------------
        pv_raw = _fv(cfg.pv_power_sensor)
        s.pv_kw = pv_raw / 1000 if pv_raw > 100 else pv_raw
        s.pv_power_trusted = bool(
            pv_power_observation.available
            and pv_power_observation.fresh
            and pv_power_observation.value is not None
            and float(pv_power_observation.value) >= 0.0
        )

        load_raw = _fv(cfg.consumed_power_sensor)
        s.load_kw = load_raw / 1000 if load_raw > 100 else load_raw
        s.load_power_trusted = bool(
            load_power_observation.available
            and load_power_observation.fresh
            and load_power_observation.value is not None
            and float(load_power_observation.value) >= 0.0
        )
        if grid_import_power_observation.available:
            s.grid_import_power_kw = float(grid_import_power_observation.value)
        if grid_export_power_observation.available:
            s.grid_export_power_kw = float(grid_export_power_observation.value)
        if cfg.battery_power_sensor:
            battery_power_raw = _fv(cfg.battery_power_sensor, None)
            if isinstance(battery_power_raw, (int, float)):
                battery_power_kw = battery_power_raw / 1000 if abs(battery_power_raw) > 100 else battery_power_raw
                if cfg.battery_power_sensor_invert:
                    battery_power_kw = -battery_power_kw
                s.battery_power_sensor_kw = battery_power_kw

        soc_observation = _observed_number(
            cfg.battery_soc_sensor,
            max_age_seconds=live_max_age,
        )
        soc_raw = soc_observation.value if soc_observation.available else None
        soc_in_range = bool(
            soc_raw is not None and 0.0 <= float(soc_raw) <= 100.0
        )
        s.battery_soc = (
            max(0.0, min(100.0, float(soc_raw)))
            if soc_raw is not None
            else 0.0
        )
        s.battery_soc_trusted = bool(soc_in_range and soc_observation.fresh)

        capacity_observation = _observed_number(
            cfg.rated_capacity_sensor,
            max_age_seconds=live_max_age,
        )
        cap_raw = (
            float(capacity_observation.value)
            if capacity_observation.available
            else None
        )
        cap_uom = str(
            _attr(cfg.rated_capacity_sensor, "unit_of_measurement", "") or ""
        ).strip().lower()
        capacity_unit_supported = cap_uom in {"wh", "kwh", "mwh"}
        if cap_raw is None:
            normalized_capacity_kwh = 10.0
        elif cap_uom == "wh":
            normalized_capacity_kwh = cap_raw / 1000
        elif cap_uom == "mwh":
            normalized_capacity_kwh = cap_raw * 1000
        elif cap_uom == "kwh":
            normalized_capacity_kwh = cap_raw
        else:
            normalized_capacity_kwh = 10.0
        capacity_usable = bool(
            capacity_observation.available
            and capacity_unit_supported
            and math.isfinite(normalized_capacity_kwh)
            and normalized_capacity_kwh > 0.0
        )
        s.battery_capacity_kwh = (
            normalized_capacity_kwh if capacity_usable else 10.0
        )
        # Rated capacity is static capability data.  Its current valid snapshot
        # does not become unsafe merely because the value remains unchanged.
        s.battery_capacity_trusted = capacity_usable

        available_energy_observation = _observed_number(
            cfg.available_discharge_sensor,
            max_age_seconds=live_max_age,
        )
        available_energy_entity = bulk.get(cfg.available_discharge_sensor)
        available_energy_raw_state = (
            available_energy_entity.get("state", "")
            if available_energy_entity
            else None
        )
        avail_raw = (
            float(available_energy_observation.value)
            if available_energy_observation.available
            else None
        )
        avail_uom = str(
            _attr(cfg.available_discharge_sensor, "unit_of_measurement", "") or ""
        ).strip().lower()
        available_energy_unit_supported = avail_uom in {"wh", "kwh", "mwh"}
        if avail_raw is None:
            normalized_available_energy_kwh = 0.0
        elif avail_uom == "wh":
            normalized_available_energy_kwh = avail_raw / 1000
        elif avail_uom == "mwh":
            normalized_available_energy_kwh = avail_raw * 1000
        elif avail_uom == "kwh":
            normalized_available_energy_kwh = avail_raw
        else:
            normalized_available_energy_kwh = 0.0
        available_energy_usable = bool(
            available_energy_observation.available
            and not isinstance(available_energy_raw_state, bool)
            and available_energy_unit_supported
            and math.isfinite(normalized_available_energy_kwh)
            and normalized_available_energy_kwh >= 0.0
        )
        s.available_discharge_energy_raw_kwh = (
            normalized_available_energy_kwh
            if available_energy_observation.available
            and not isinstance(available_energy_raw_state, bool)
            and available_energy_unit_supported
            else None
        )
        s.available_discharge_energy_clamped_to_capacity = bool(
            available_energy_usable
            and available_energy_observation.fresh
            and s.battery_capacity_trusted
            and normalized_available_energy_kwh > s.battery_capacity_kwh
        )
        if not available_energy_usable:
            s.available_discharge_energy_kwh = 0.0
        elif s.battery_capacity_trusted:
            s.available_discharge_energy_kwh = min(
                normalized_available_energy_kwh,
                s.battery_capacity_kwh,
            )
        else:
            s.available_discharge_energy_kwh = normalized_available_energy_kwh
        s.available_discharge_energy_trusted = bool(
            available_energy_usable and available_energy_observation.fresh
        )
        if available_energy_entity is None:
            s.available_discharge_energy_trust_reason = "missing"
        elif str(available_energy_raw_state).strip().lower() in unavailable_states:
            s.available_discharge_energy_trust_reason = "unavailable"
        elif isinstance(available_energy_raw_state, bool):
            s.available_discharge_energy_trust_reason = "non_numeric"
        elif not available_energy_observation.available:
            try:
                parsed_available_energy = float(available_energy_raw_state)
            except (TypeError, ValueError, OverflowError):
                s.available_discharge_energy_trust_reason = "non_numeric"
            else:
                s.available_discharge_energy_trust_reason = (
                    "non_finite"
                    if not math.isfinite(parsed_available_energy)
                    else "invalid"
                )
        elif not available_energy_unit_supported:
            s.available_discharge_energy_trust_reason = "unsupported_unit"
        elif normalized_available_energy_kwh < 0.0:
            s.available_discharge_energy_trust_reason = "negative"
        elif not available_energy_observation.fresh:
            s.available_discharge_energy_trust_reason = "stale"
        else:
            s.available_discharge_energy_trust_reason = "trusted"

        def _kw_from_sensor(raw: Optional[float]) -> float:
            if raw is None or raw <= 0:
                return 999.0
            return raw / 1000 if raw >= 1000 else raw

        s.ess_max_discharge_kw = _kw_from_sensor(
            _fv(cfg.ess_rated_discharge_power_sensor, None)
        )
        s.ess_max_charge_kw = _kw_from_sensor(
            _fv(cfg.ess_rated_charge_power_sensor, None)
        )
        if self._valid_legacy_manual_cap_kw(s.ess_max_charge_kw):
            self._last_legacy_manual_charge_cap_kw = float(s.ess_max_charge_kw)
        if self._valid_legacy_manual_cap_kw(s.ess_max_discharge_kw):
            self._last_legacy_manual_discharge_cap_kw = float(s.ess_max_discharge_kw)
        if self._valid_hw_cap_kw(s.ess_max_charge_kw):
            self._last_hw_charge_cap_kw = float(s.ess_max_charge_kw)
        if self._valid_hw_cap_kw(s.ess_max_discharge_kw):
            self._last_hw_discharge_cap_kw = float(s.ess_max_discharge_kw)

        # ---- Grid limits / EMS mode -----------------------------------
        def _trusted_number_entity_max_kw(
            entity_id: str,
            *,
            allow_zero: bool,
        ) -> Optional[float]:
            obj = bulk.get(entity_id)
            if not obj:
                return None
            raw_state = obj.get("state", "")
            if str(raw_state).strip().lower() in unavailable_states:
                return None
            raw_maximum = obj.get("attributes", {}).get("max")
            if isinstance(raw_state, bool) or isinstance(raw_maximum, bool):
                return None
            try:
                current_value = float(raw_state)
                maximum_kw = float(raw_maximum)
            except (TypeError, ValueError, OverflowError):
                return None
            if not math.isfinite(current_value) or not math.isfinite(maximum_kw):
                return None
            if allow_zero:
                return maximum_kw if 0.0 <= maximum_kw <= _POWER_LIMIT_MAX_KW else None
            return maximum_kw if 0.0 < maximum_kw <= _POWER_LIMIT_MAX_KW else None

        export_limit_observation = _observed_number(
            cfg.grid_export_limit,
            max_age_seconds=live_max_age,
        )
        current_export_limit = (
            float(export_limit_observation.value)
            if export_limit_observation.available
            else None
        )
        s.current_export_limit_observed = bool(
            export_limit_observation.available
            and export_limit_observation.fresh
            and current_export_limit is not None
            and current_export_limit >= 0.0
        )
        s.current_export_limit = (
            float(current_export_limit) if current_export_limit is not None else 0.0
        )
        s.grid_export_limit_entity_max_kw = _trusted_number_entity_max_kw(
            cfg.grid_export_limit,
            allow_zero=True,
        )
        import_limit_observation = _observed_number(
            cfg.grid_import_limit,
            max_age_seconds=live_max_age,
        )
        s.current_import_limit_observation = import_limit_observation
        current_import_limit = (
            float(import_limit_observation.value)
            if import_limit_observation.available
            else None
        )
        s.current_import_limit_observed = bool(
            import_limit_observation.available
            and import_limit_observation.fresh
            and current_import_limit is not None
            and current_import_limit >= 0.0
        )
        s.current_import_limit = (
            float(current_import_limit) if current_import_limit is not None else 0.0
        )
        s.current_pv_max_power_limit = _fv(cfg.pv_max_power_limit)

        def _legacy_manual_number_entity_max_kw(entity_id: str) -> Optional[float]:
            raw_maximum = _attr(entity_id, "max")
            if raw_maximum is None:
                return None
            try:
                return float(raw_maximum)
            except (TypeError, ValueError):
                return None

        legacy_charge_entity_max_kw = None
        legacy_discharge_entity_max_kw = None
        if cfg.ess_max_charging_limit:
            s.current_ess_charge_limit = _fv(cfg.ess_max_charging_limit)
            s.current_ess_charge_limit_observation = _observed_number(
                cfg.ess_max_charging_limit, max_age_seconds=live_max_age,
            )
            legacy_charge_entity_max_kw = _legacy_manual_number_entity_max_kw(
                cfg.ess_max_charging_limit
            )
            s.ess_charge_limit_entity_max_kw = _trusted_number_entity_max_kw(
                cfg.ess_max_charging_limit,
                allow_zero=False,
            )
        if cfg.ess_max_discharging_limit:
            s.current_ess_discharge_limit = _fv(cfg.ess_max_discharging_limit)
            legacy_discharge_entity_max_kw = _legacy_manual_number_entity_max_kw(
                cfg.ess_max_discharging_limit
            )
            s.ess_discharge_limit_entity_max_kw = _trusted_number_entity_max_kw(
                cfg.ess_max_discharging_limit,
                allow_zero=False,
            )
        # Keep pre-Package-6A raw metadata attached only to this state snapshot.
        # Automated capability decisions continue to use the sanitized public fields.
        setattr(
            s,
            "_legacy_manual_ess_charge_limit_entity_max_kw",
            legacy_charge_entity_max_kw,
        )
        setattr(
            s,
            "_legacy_manual_ess_discharge_limit_entity_max_kw",
            legacy_discharge_entity_max_kw,
        )
        # Preserve an unknown/unavailable EMS selector as unknown. Safety-critical
        # export paths must not infer Maximum Self Consumption from a missing state.
        ems_mode_obj = bulk.get(cfg.ems_mode_select)
        ems_mode_raw = (
            str(ems_mode_obj.get("state", "")).strip()
            if ems_mode_obj
            else ""
        )
        s.ems_mode_observed = bool(
            ems_mode_raw
            and ems_mode_raw.lower() not in unavailable_states
        )
        s.current_ems_mode = ems_mode_raw if s.ems_mode_observed else ""
        # Transition settlement needs report provenance, independently of the
        # legacy selector-presence flag used by other control policies.
        ems_reported_at = self._state_metadata_timestamp(ems_mode_obj or {})
        setattr(s, "_msc_ems_reported_at", (
            ems_reported_at.timestamp() if ems_reported_at is not None else None
        ))
        # Passive evidence from this same read only; no raw payload or identity
        # is serialized by the bounded diagnostic recorder.
        setattr(s, "_msc_pending_observations", {
            label: {key: obj[key] for key in (
                "state", "last_updated", "last_reported",
                "_actuator_metadata_conflict", "_msc_metadata_status",
            ) if isinstance(obj, dict) and key in obj}
            for label, obj in (("msc", ems_mode_obj), ("export", bulk.get(cfg.grid_export_limit)))
        })
        ha_control_entity = str(cfg.ha_control_switch or "").strip()
        ha_control_obj = bulk.get(ha_control_entity)
        ha_control_raw_state = (
            str(ha_control_obj.get("state", "")).strip().lower()
            if ha_control_obj
            else ""
        )
        if not ha_control_entity.startswith("switch."):
            s.ha_control_switch_state = "invalid_domain"
        elif not ha_control_obj:
            s.ha_control_switch_state = "missing"
        elif ha_control_raw_state not in {"on", "off"}:
            s.ha_control_switch_state = ha_control_raw_state or "unknown"
        else:
            s.ha_control_switch_state = ha_control_raw_state
            s.ha_control_switch_available = True
        s.ha_control_enabled = (
            s.ha_control_switch_available and s.ha_control_switch_state == "on"
        )

        # ---- Prices ---------------------------------------------------
        price_obj = bulk.get(cfg.price_sensor, {})
        price_state = price_obj.get("state", "") if price_obj else ""
        price_is_estimate = str(_attr(cfg.price_sensor, "estimate") or "false").lower() == "true"
        price_available = price_state not in {"unknown", "unavailable", "none", ""}

        if price_available:
            try:
                raw_price = float(price_state)
                if not math.isfinite(raw_price):
                    raise ValueError("non-finite price")
                s.price_is_actual = not price_is_estimate
                s.price_is_estimated = price_is_estimate
                s.current_price = raw_price
                s.current_price_cents = raw_price * cfg.price_multiplier
            except (TypeError, ValueError):
                self._warn_parse_issue(cfg.price_sensor, str(price_state), "Price")
                s.current_price = 1.0
                s.current_price_cents = 1.0 * cfg.price_multiplier
        else:
            s.current_price = 1.0
            s.current_price_cents = 1.0 * cfg.price_multiplier

        fit_state = _sv(cfg.feedin_sensor, "")
        fit_available = fit_state != ""
        if fit_available:
            try:
                raw_feedin_price = float(fit_state)
                if not math.isfinite(raw_feedin_price):
                    raise ValueError("non-finite FIT")
                s.feedin_price = raw_feedin_price
                s.feedin_price_cents = s.feedin_price * cfg.price_multiplier
            except (TypeError, ValueError):
                self._warn_parse_issue(cfg.feedin_sensor, str(fit_state), "FIT")
                s.feedin_price = -999.0
                s.feedin_price_cents = -999.0
                fit_available = False
        else:
            s.feedin_price = -999.0
            s.feedin_price_cents = -999.0

        s.price_is_negative = s.price_is_actual and s.current_price < 0
        s.feedin_is_negative = fit_available and s.feedin_price < 0
        s.price_spike_active = _bv(cfg.price_spike_sensor)
        demand_window_observation = _observed_text(
            cfg.demand_window_sensor,
            max_age_seconds=_DEMAND_WINDOW_MAX_AGE_SECONDS,
        )
        demand_window_state = (
            str(demand_window_observation.value).strip().lower()
            if demand_window_observation.available
            else ""
        )
        demand_window_value_valid = demand_window_state in {"on", "off"}
        s.demand_window_active = bool(
            demand_window_value_valid and demand_window_state == "on"
        )
        s.demand_window_observed = bool(
            demand_window_value_valid and demand_window_observation.fresh
        )

        # ---- Forecasts ------------------------------------------------
        forecast_remaining_observation = _observed_number(
            cfg.forecast_remaining_sensor,
            max_age_seconds=forecast_max_age,
        )
        forecast_today_observation = _observed_number(
            cfg.forecast_today_sensor,
            max_age_seconds=forecast_max_age,
        )
        forecast_tomorrow_observation = _observed_number(
            cfg.forecast_tomorrow_sensor,
            max_age_seconds=forecast_max_age,
        )
        s.forecast_remaining_kwh = (
            forecast_remaining_observation.value
            if forecast_remaining_observation.available
            else 0.0
        )
        s.forecast_today_kwh = (
            forecast_today_observation.value
            if forecast_today_observation.available
            else 0.0
        )
        s.forecast_tomorrow_kwh = (
            forecast_tomorrow_observation.value
            if forecast_tomorrow_observation.available
            else 0.0
        )
        tomorrow_detail_total_kwh: Optional[float] = None
        local_today = datetime.now(self._tz).date()
        if forecast_tomorrow_observation.available:
            tomorrow_start = datetime.combine(
                local_today + timedelta(days=1),
                time.min,
                tzinfo=self._tz,
            )
            tomorrow_end = datetime.combine(
                local_today + timedelta(days=2),
                time.min,
                tzinfo=self._tz,
            )
            tomorrow_detail_total_kwh = self._detailed_forecast_energy_for_window(
                _attr(cfg.forecast_tomorrow_sensor, "detailedForecast") or [],
                tomorrow_start.timestamp(),
                tomorrow_end.timestamp(),
            )
        tomorrow_detail_corroborates_aggregate = bool(
            tomorrow_detail_total_kwh is not None
            and math.isclose(
                tomorrow_detail_total_kwh,
                s.forecast_tomorrow_kwh,
                rel_tol=0.0,
                abs_tol=0.01,
            )
        )
        s.forecast_remaining_observation_trusted = bool(
            forecast_remaining_observation.available
            and forecast_remaining_observation.fresh
        )
        s.forecast_today_observation_trusted = bool(
            forecast_today_observation.available
            and forecast_today_observation.fresh
        )
        s.forecast_tomorrow_observation_trusted = bool(
            forecast_tomorrow_observation.available
            and (
                forecast_tomorrow_observation.fresh
                or tomorrow_detail_corroborates_aggregate
            )
        )

        solar_raw = _fv(cfg.solar_power_now_sensor)
        # Solcast power_now can return Watts (e.g. 554 W) or kW (e.g. 0.554 kW).
        # Values > 100 are assumed to be in Watts and converted; <= 100 assumed already kW.
        s.solar_power_now_kw = solar_raw / 1000 if solar_raw > 100 else solar_raw

        s.solcast_detailed = _attr(cfg.forecast_today_sensor, "detailedForecast") or []
        s.solcast_detailed_source_trusted = bool(
            forecast_today_observation.available
        )
        if cfg.morning_min_daily_pv_forecast_kwh > 0:
            local_tomorrow = local_today + timedelta(days=1)
            today_start_ts = datetime.combine(local_today, time.min, tzinfo=self._tz).timestamp()
            tomorrow_start_ts = datetime.combine(local_tomorrow, time.min, tzinfo=self._tz).timestamp()
            today_detail_total_kwh = None
            if forecast_today_observation.available:
                today_detail_total_kwh = self._detailed_forecast_energy_for_window(
                    s.solcast_detailed, today_start_ts, tomorrow_start_ts,
                )
            for target_day, aggregate, detail_total in (
                (local_today, forecast_today_observation, today_detail_total_kwh),
                (local_tomorrow, forecast_tomorrow_observation, tomorrow_detail_total_kwh),
            ):
                total = self._trusted_morning_daily_pv_forecast(
                    aggregate, detail_total, today_start_ts, tomorrow_start_ts, observed_at.timestamp(),
                )
                if total is not None:
                    s.morning_daily_pv_forecast_kwh[target_day.isoformat()] = total
        provider_obj = bulk.get(s.solcast_provider_source[1])
        if isinstance(provider_obj, dict):
            s.solcast_provider_polled = provider_obj.get("state")
            provider_attrs = provider_obj.get("attributes", {})
            if isinstance(provider_attrs, dict):
                s.solcast_provider_next_update = provider_attrs.get("next_auto_update")
        price_forecast_diagnostics: dict[str, Any] = {}
        s.price_forecast_entries = extract_forecast_entries(
            bulk,
            primary_entity=cfg.price_sensor,
            explicit_entity=cfg.price_forecast_sensor,
            preferred_attr=cfg.price_forecast_attribute,
            preferred_time_key=cfg.price_forecast_time_key,
            preferred_value_key=cfg.price_forecast_value_key,
            diagnostics=price_forecast_diagnostics,
        )
        selected_price_forecast_entity = price_forecast_diagnostics.get("selected_entity")
        selected_price_forecast_obj = (
            bulk.get(selected_price_forecast_entity)
            if selected_price_forecast_entity
            else None
        )
        selected_price_forecast_available = bool(
            selected_price_forecast_obj
            and str(selected_price_forecast_obj.get("state", "")).strip().lower()
            not in unavailable_states
        )
        selected_price_forecast_fresh = bool(
            selected_price_forecast_available
            and _metadata_is_fresh(selected_price_forecast_obj, forecast_max_age)
        )
        s.price_forecast_source_trusted = bool(
            selected_price_forecast_available and selected_price_forecast_fresh
        )
        price_forecast_diagnostics.update({
            "selected_source_available": selected_price_forecast_available,
            "selected_source_fresh": selected_price_forecast_fresh,
            "selected_source_trusted": s.price_forecast_source_trusted,
        })
        self._warn_forecast_issue("Price forecast", price_forecast_diagnostics)
        feedin_forecast_diagnostics: dict[str, Any] = {}
        s.feedin_forecast_entries = extract_forecast_entries(
            bulk,
            primary_entity=cfg.feedin_sensor,
            explicit_entity=cfg.feedin_forecast_sensor,
            preferred_attr=cfg.feedin_forecast_attribute,
            preferred_time_key=cfg.price_forecast_time_key,
            preferred_value_key=cfg.feedin_forecast_value_key,
            diagnostics=feedin_forecast_diagnostics,
        )
        self._warn_forecast_issue("Feed-in forecast", feedin_forecast_diagnostics)

        # ---- Sun ------------------------------------------------------
        s.sun_elevation = float(_attr(cfg.sun_entity, "elevation") or 0)
        s.sun_above_horizon = bool(
            sun_observation.value if sun_observation.available else False
        )
        s.sun_state_observation_trusted = bool(
            sun_observation.available and sun_observation.fresh
        )

        def _ts(attr: str) -> Optional[float]:
            v = _attr(cfg.sun_entity, attr)
            if not v:
                return None
            try:
                return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
            except Exception:
                return None

        s.next_sunrise_ts = _ts("next_rising")
        s.next_sunset_ts = _ts("next_setting")

        now_ts = datetime.now().timestamp()
        s.sunrise_observation_trusted = bool(
            s.sun_state_observation_trusted
            and s.next_sunrise_ts is not None
            and math.isfinite(s.next_sunrise_ts)
            and s.next_sunrise_ts > now_ts
        )
        s.sunset_observation_trusted = bool(
            s.sun_state_observation_trusted
            and s.next_sunset_ts is not None
            and math.isfinite(s.next_sunset_ts)
            and s.next_sunset_ts > now_ts
        )
        if cfg.evening_boost_enabled:
            (
                s.evening_boost_sun_changed_at_ts, s.evening_boost_sun_updated_at_ts,
            ) = self._evening_boost_sun_report_times(
                rest.get(cfg.sun_entity) or {}, state_objects.get(cfg.sun_entity) or {},
                bulk.get(cfg.sun_entity) or {}, observed_at,
            )
        if s.next_sunrise_ts:
            raw_h = (s.next_sunrise_ts - now_ts) / 3600
            s.hours_to_sunrise = max(0.0, raw_h)
        if s.next_sunset_ts:
            s.hours_to_sunset = max(0.0, (s.next_sunset_ts - now_ts) / 3600)

        # ---- Daily totals / session tracking --------------------------
        s.daily_export_kwh = _fv(cfg.daily_export_energy)
        s.daily_import_kwh = _fv(cfg.daily_import_energy)
        s.daily_import_meter_value = _fv(cfg.daily_import_energy, None)
        s.daily_load_kwh = _fv(cfg.daily_load_energy)
        s.daily_pv_kwh = _fv(cfg.daily_pv_energy)
        s.daily_battery_charge_kwh = _fv(cfg.daily_battery_charge_energy)
        s.daily_battery_discharge_kwh = _fv(cfg.daily_battery_discharge_energy)
        s.export_session_start_kwh = _fv(cfg.export_session_start)
        s.import_session_start_kwh = _fv(cfg.import_session_start)
        s.last_export_notification = _sv(cfg.last_export_notification, "stopped")
        s.last_import_notification = _sv(cfg.last_import_notification, "stopped")

        # ---- Mode select ----------------------------------------------
        s.sigenergy_mode_observed = bool(
            control_mode_observation.available and control_mode_observation.fresh
        )
        last_mode = self._last_state.sigenergy_mode if self._last_state else ""
        mode_default = (
            self._manual_mode_override or self._last_observed_control_mode
            or last_mode or cfg.automated_option
        )
        s.sigenergy_mode = (
            str(control_mode_observation.value) if s.sigenergy_mode_observed else mode_default
        )
        if self._manual_mode_override and s.sigenergy_mode != self._manual_mode_override:
            s.sigenergy_mode = self._manual_mode_override
            s.sigenergy_mode_observed = False

        setattr(s, "_msc_read_identity", msc_read_identity if msc_read_identity == self._msc_maintenance_identity() else None)
        try:
            sunset_provenance = self._o4_sunset_trace_evidence(
                observed_at, rest, state_objects, bulk,
            )
            if sunset_provenance is not None:
                setattr(s, "_o4_sunset_provenance", sunset_provenance)
        except Exception:
            logger.warning("Sunset trace evidence could not be recorded")
        return s

    # ------------------------------------------------------------------
    # 2. Pure decision logic
    # ------------------------------------------------------------------

    def _decide(self, s: SolarState) -> Decision:
        """Translate the full YAML variable block into a Decision object."""
        cfg = self.cfg
        d = Decision()
        d._dump_generation = self._dump_generation
        now = datetime.now()
        now_ts = now.timestamp()
        demand_window_observation_trusted = bool(s.demand_window_observed)
        trusted_demand_window_active = bool(
            s.demand_window_active and demand_window_observation_trusted
        )
        demand_window_import_blocked = bool(
            s.demand_window_active or not demand_window_observation_trusted
        )

        # ---- Time windows -------------------------------------------
        day_start_ts, day_end_ts = self._day_window(s)
        is_evening_or_night = now_ts < day_start_ts or now_ts > day_end_ts
        d.is_evening_or_night = is_evening_or_night

        sunset_ts = s.next_sunset_ts or (now_ts + 86400)
        sunrise_ts = s.next_sunrise_ts or (now_ts + 86400)
        if s.sun_above_horizon:
            actual_sunrise_ts = sunrise_ts - 86400
        else:
            actual_sunrise_ts = sunrise_ts

        hours_to_sunrise = s.hours_to_sunrise
        hours_to_sunset = s.hours_to_sunset
        sun_state_observation_trusted = (
            s.sun_state_observation_trusted is not False
        )
        sunrise_observation_trusted = bool(
            s.next_sunrise_ts is not None
            and math.isfinite(float(s.next_sunrise_ts))
            and s.sunrise_observation_trusted is not False
        )
        sunset_observation_trusted = bool(
            s.next_sunset_ts is not None
            and math.isfinite(float(s.next_sunset_ts))
            and s.sunset_observation_trusted is not False
        )
        close_to_sunset = bool(
            sunset_observation_trusted
            and hours_to_sunset <= cfg.sunset_export_grace_hours
        )
        d.hours_to_sunrise = hours_to_sunrise

        # ---- Re-derive price trust/flags (hand-built test states may bypass _read_state) ----
        try:
            current_price = float(s.current_price)
        except (TypeError, ValueError, OverflowError):
            current_price = float("nan")
        current_price_finite = math.isfinite(current_price)
        s.price_is_actual = bool(s.price_is_actual and current_price_finite)
        s.price_is_estimated = bool(s.price_is_estimated and current_price_finite)
        import_price_trusted = bool(
            current_price_finite and (s.price_is_actual or s.price_is_estimated)
        )
        if not current_price_finite:
            s.current_price = 1.0
            s.current_price_cents = 1.0 * cfg.price_multiplier
        s.price_is_negative = bool(s.price_is_actual and s.current_price < 0)

        try:
            feedin_price = float(s.feedin_price)
        except (TypeError, ValueError, OverflowError):
            feedin_price = float("nan")
        # Live reads retain availability provenance in feedin_is_negative. This
        # disambiguates a genuinely observed -999 tariff from the legacy -999
        # diagnostic fallback without adding sentinel-based permission.
        feedin_price_trusted = bool(
            math.isfinite(feedin_price)
            and (feedin_price != -999.0 or s.feedin_is_negative)
        )
        if not feedin_price_trusted:
            s.feedin_price = -999.0
            s.feedin_price_cents = -999.0
        s.feedin_is_negative = bool(
            feedin_price_trusted and s.feedin_price < 0
        )

        # Live state reads carry explicit provenance. Finite hand-built states with
        # None provenance retain the legacy unit-level calling contract.
        try:
            battery_soc_value = float(s.battery_soc)
        except (TypeError, ValueError, OverflowError):
            battery_soc_value = float("nan")
        battery_soc_valid = bool(
            math.isfinite(battery_soc_value)
            and 0.0 <= battery_soc_value <= 100.0
        )
        battery_soc_trusted = bool(
            battery_soc_valid and s.battery_soc_trusted is not False
        )

        try:
            battery_capacity_value = float(s.battery_capacity_kwh)
        except (TypeError, ValueError, OverflowError):
            battery_capacity_value = float("nan")
        battery_capacity_valid = bool(
            math.isfinite(battery_capacity_value) and battery_capacity_value > 0.0
        )
        battery_capacity_trusted = bool(
            battery_capacity_valid and s.battery_capacity_trusted is not False
        )

        try:
            available_energy_value = float(s.available_discharge_energy_kwh)
        except (TypeError, ValueError, OverflowError):
            available_energy_value = float("nan")
        available_discharge_energy_valid = bool(
            math.isfinite(available_energy_value) and available_energy_value >= 0.0
        )
        available_discharge_energy_trusted = bool(
            available_discharge_energy_valid
            and s.available_discharge_energy_trusted is not False
        )
        if s.available_discharge_energy_raw_kwh is not None:
            available_energy_raw_kwh: Optional[float] = float(
                s.available_discharge_energy_raw_kwh
            )
        elif s.available_discharge_energy_trust_reason is None:
            available_energy_raw_kwh = available_energy_value
        else:
            available_energy_raw_kwh = None

        try:
            pv_power_value = float(s.pv_kw)
        except (TypeError, ValueError, OverflowError):
            pv_power_value = float("nan")
        pv_power_valid = bool(
            math.isfinite(pv_power_value) and pv_power_value >= 0.0
        )
        pv_power_trusted = bool(
            pv_power_valid and s.pv_power_trusted is not False
        )

        try:
            load_power_value = float(s.load_kw)
        except (TypeError, ValueError, OverflowError):
            load_power_value = float("nan")
        load_power_valid = bool(
            math.isfinite(load_power_value) and load_power_value >= 0.0
        )
        load_power_trusted = bool(
            load_power_valid and s.load_power_trusted is not False
        )

        try:
            solar_power_now_value = float(s.solar_power_now_kw)
        except (TypeError, ValueError, OverflowError):
            solar_power_now_value = float("nan")
        solar_power_now_valid = bool(
            math.isfinite(solar_power_now_value) and solar_power_now_value >= 0.0
        )
        solar_power_now_observation = s.hvac_solar_inputs.solar_power_now
        if s.hvac_solar_inputs.live_snapshot:
            try:
                observed_solar_power_now_kw = float(
                    solar_power_now_observation.value
                )
            except (TypeError, ValueError, OverflowError):
                observed_solar_power_now_kw = float("nan")
            solar_power_now_trusted = bool(
                solar_power_now_observation.available
                and solar_power_now_observation.fresh
                and math.isfinite(observed_solar_power_now_kw)
                and observed_solar_power_now_kw >= 0.0
            )
            control_solar_power_now_kw = (
                observed_solar_power_now_kw if solar_power_now_trusted else 0.0
            )
        else:
            # Hand-built decision states predate the live observation wrapper.
            # Preserve their finite legacy behavior without allowing live snapshots
            # to bypass the explicit availability/freshness provenance above.
            solar_power_now_trusted = solar_power_now_valid
            control_solar_power_now_kw = (
                solar_power_now_value if solar_power_now_trusted else 0.0
            )

        def _forecast_observation_trusted(
            value: object,
            provenance: Optional[bool],
        ) -> bool:
            try:
                return bool(
                    math.isfinite(float(value)) and provenance is not False
                )
            except (TypeError, ValueError, OverflowError):
                return False

        forecast_remaining_observation_trusted = _forecast_observation_trusted(
            s.forecast_remaining_kwh,
            s.forecast_remaining_observation_trusted,
        )
        forecast_today_observation_trusted = _forecast_observation_trusted(
            s.forecast_today_kwh,
            s.forecast_today_observation_trusted,
        )
        forecast_tomorrow_observation_trusted = _forecast_observation_trusted(
            s.forecast_tomorrow_kwh,
            s.forecast_tomorrow_observation_trusted,
        )
        detailed_forecast_periods = self._normalize_detailed_forecast(
            s.solcast_detailed
        )
        detailed_forecast_validation_required = bool(
            s.solcast_detailed_source_trusted is not None
        )
        if detailed_forecast_validation_required:
            solcast_detailed_source_trusted = bool(
                s.solcast_detailed_source_trusted
                and detailed_forecast_periods is not None
            )
        else:
            # Preserve the legacy pure-decision calling contract for hand-built
            # SolarState instances.  Live snapshots always carry explicit source
            # provenance and therefore use the strict validation path above.
            solcast_detailed_source_trusted = True

        # ---- Battery capacity helpers --------------------------------
        cap = s.battery_capacity_kwh
        if not available_discharge_energy_trusted:
            control_available_energy_kwh = 0.0
        elif battery_capacity_trusted:
            control_available_energy_kwh = min(
                available_energy_value,
                battery_capacity_value,
            )
        else:
            control_available_energy_kwh = available_energy_value
        available_energy_clamped_to_capacity = bool(
            s.available_discharge_energy_clamped_to_capacity
            if s.available_discharge_energy_clamped_to_capacity is not None
            else (
                available_discharge_energy_trusted
                and battery_capacity_trusted
                and available_energy_value > battery_capacity_value
            )
        )
        available_energy_trust_reason = (
            s.available_discharge_energy_trust_reason
            or (
                "trusted"
                if available_discharge_energy_trusted
                else "invalid_or_untrusted"
            )
        )
        bat_fill_need_kwh = max(0.0, cap - control_available_energy_kwh)
        morning_slow_owner_end_ts = self._today_at(
            cfg.morning_slow_charge_until
        ).timestamp()
        morning_refill_deadline_ts: Optional[float] = None
        try:
            refill_cutoff_hours = float(cfg.morning_slow_charge_sunset_cutoff)
            candidate_refill_deadline_ts = (
                float(sunset_ts) - refill_cutoff_hours * 3600.0
            )
            if (
                sunset_observation_trusted
                and math.isfinite(refill_cutoff_hours)
                and refill_cutoff_hours >= 0.0
                and math.isfinite(candidate_refill_deadline_ts)
                and candidate_refill_deadline_ts > now_ts
            ):
                morning_refill_deadline_ts = candidate_refill_deadline_ts
        except (TypeError, ValueError, OverflowError):
            morning_refill_deadline_ts = None
        trusted_charge_capability_kw = self._trusted_charge_capability_kw(s)

        # ---- Sunrise SoC target (dynamic calculation) ----------------
        soc_required = self._battery_soc_required_to_sunrise(s)
        d.battery_soc_required_to_sunrise = soc_required
        sunrise_soc_target = max(soc_required, cfg.sunrise_reserve_soc)
        d.sunrise_soc_target = sunrise_soc_target
        sunrise_fill_need_kwh = max(0.0, cap * ((sunrise_soc_target - s.battery_soc) / 100))
        d.min_soc_to_sunrise = soc_required

        # ---- Price forecasts -----------------------------------------
        standby_holdoff_cutoff_ts = self._standby_holdoff_cutoff_ts(now_ts)
        negative_price_before_cutoff = self._negative_price_before_cutoff(s, now_ts)
        price_forecast_source_trusted = s.price_forecast_source_trusted is not False

        # ---- Productive solar window ---------------------------------
        productive_solar_end_ts = (
            self._productive_solar_end_ts(
                s,
                sunset_ts,
                now_ts,
                detailed_periods=(
                    detailed_forecast_periods
                    if detailed_forecast_validation_required
                    else None
                ),
            )
            if solcast_detailed_source_trusted
            else None
        )

        # ---- Morning dump -------------------------------------------
        if sun_state_observation_trusted and sunrise_observation_trusted:
            morning_dump_start_ts, morning_dump_end_ts = self._morning_dump_window(
                s,
                actual_sunrise_ts,
            )
        else:
            morning_dump_start_ts, morning_dump_end_ts = None, None
        morning_dump_refill_timing = self._refill_timing_assessment(
            detailed_forecast_periods,
            detailed_source_trusted=solcast_detailed_source_trusted,
            window_start_ts=(
                max(now_ts, morning_dump_end_ts)
                if morning_dump_end_ts is not None
                else None
            ),
            refill_deadline_ts=morning_refill_deadline_ts,
            slow_charge_end_ts=morning_slow_owner_end_ts,
            fill_need_kwh=bat_fill_need_kwh,
            slow_phase_enabled=bool(cfg.morning_slow_charge_enabled),
            trusted_charge_capability_kw=trusted_charge_capability_kw,
        )
        morning_dump_detailed_coverage = bool(
            solcast_detailed_source_trusted
            and (
                not detailed_forecast_validation_required
                or (
                    sunset_observation_trusted
                    and morning_dump_end_ts is not None
                    and self._detailed_forecast_covers(
                        detailed_forecast_periods,
                        morning_dump_end_ts,
                        sunset_ts,
                    )
                )
            )
        )
        morning_dump_window = (
            (datetime.fromtimestamp(actual_sunrise_ts, self._tz).date().isoformat(),
             morning_dump_start_ts, morning_dump_end_ts)
            if morning_dump_start_ts is not None and morning_dump_end_ts is not None
            else None
        )
        applied_dump_window = self._morning_dump_applied_window
        morning_day = datetime.fromtimestamp(now_ts, tz=self._tz).date().isoformat()
        dump_forecast_day = morning_dump_window[0] if morning_dump_window else None
        dump_daily_pv = s.morning_daily_pv_forecast_kwh.get(dump_forecast_day) if dump_forecast_day else None
        slow_daily_pv = s.morning_daily_pv_forecast_kwh.get(morning_day)
        morning_daily_pv_floor = cfg.morning_min_daily_pv_forecast_kwh
        dump_pv_floor_passed = morning_daily_pv_floor == 0 or (
            dump_daily_pv is not None and dump_daily_pv >= morning_daily_pv_floor
        )
        slow_pv_floor_passed = morning_daily_pv_floor == 0 or (
            slow_daily_pv is not None and slow_daily_pv >= morning_daily_pv_floor
        )
        morning_continuation = (
            self._morning_pv_floor_continuation
            if not self._manual_mode_override and self._accepted_restrictive_settlement is None
            and s.sigenergy_mode_observed and s.sigenergy_mode == cfg.automated_option
            and s.ha_control_enabled and s.ha_control_switch_available and s.ha_control_switch_state == "on"
            and s.ems_mode_observed
            else None
        )
        dump_pv_floor_continuing = bool(
            morning_continuation == ("morning_dump", dump_forecast_day)
            and self._morning_dump_window_current(morning_dump_window, now_ts)
            and self._morning_dump_window_current(applied_dump_window, now_ts)
            and applied_dump_window[0] == dump_forecast_day
            and s.current_ems_mode == MODE_CMD_DISCHARGE_PV
            and self._grid_limit_is_observed(s.current_export_limit, s.current_export_limit_observed)
            and s.current_export_limit > 0.011
            # Successful discharge arms this barrier for the eventual return to MSC.
            and (self._msc_transition is None or self._msc_transition == _MscTransition())
        )
        slow_pv_floor_continuing = bool(
            morning_continuation == ("morning_slow", morning_day)
            and s.current_ems_mode == MODE_MAX_SELF and self._msc_transition is None
        )
        # Decisions expose a restrictive candidate; only actual application may
        # retire the episode. Preview/decision-only calls cannot set the latch.
        morning_dump_refill_retire_candidate = (
            applied_dump_window
            if self._morning_dump_window_current(applied_dump_window, now_ts)
            and not (battery_capacity_trusted and available_discharge_energy_trusted
                     and morning_dump_refill_timing["evidence_trusted"]
                     and morning_dump_refill_timing["timing_passed"])
            else None
        )
        morning_dump_floor_retire_candidate = (
            applied_dump_window
            if self._morning_dump_window_current(applied_dump_window, now_ts)
            and battery_soc_trusted and s.battery_soc <= cfg.morning_dump_min_soc
            else None
        )
        morning_dump_current_window_id = (
            morning_dump_window[0] if morning_dump_window is not None
            else applied_dump_window[0]
            if self._morning_dump_window_current(applied_dump_window, now_ts)
            else None
        )
        morning_dump_refill_window_retired = bool(
            morning_dump_current_window_id is not None
            and morning_dump_current_window_id == self._morning_dump_retired_window_id
        )
        morning_dump_floor_window_retired = bool(
            morning_dump_current_window_id is not None
            and morning_dump_current_window_id == self._morning_dump_floor_retired_window_id
        )
        # Only a fresh decision can request the single re-entry. Retirement
        # remains committed until this exact application succeeds.
        recovery = self._dump_recovery
        retry_dump = bool(
            recovery and morning_dump_refill_window_retired
            and morning_dump_window == recovery.anchor.window and dump_pv_floor_passed
            and self._dump_retry_ready(s, recovery, now_ts)
        )
        morning_dump_active = bool(
            (dump_pv_floor_passed or dump_pv_floor_continuing)
            and (not morning_dump_refill_window_retired or retry_dump)
            and not morning_dump_floor_window_retired
            and battery_soc_trusted
            and battery_capacity_trusted
            and available_discharge_energy_trusted
            and morning_dump_detailed_coverage
            and (
                not detailed_forecast_validation_required
                or (
                    morning_dump_refill_timing["evidence_trusted"]
                    and morning_dump_refill_timing["timing_passed"]
                )
            )
            and sun_state_observation_trusted
            and sunrise_observation_trusted
            and sunset_observation_trusted
            and self._morning_dump_active(
                s, morning_dump_start_ts, morning_dump_end_ts,
                productive_solar_end_ts, bat_fill_need_kwh, now_ts,
                detailed_periods=(
                    detailed_forecast_periods
                    if detailed_forecast_validation_required
                    else None
                ),
                refill_timing_feasible=(
                    bool(morning_dump_refill_timing["timing_passed"])
                    if detailed_forecast_validation_required
                    else None
                ),
            )
        )
        if retry_dump and morning_dump_active:
            d._dump_retry = (recovery, id(s))
        within_morning_grace = (
            cfg.morning_dump_enabled
            and morning_dump_end_ts is not None
            and now_ts >= morning_dump_end_ts
            and now_ts < morning_dump_end_ts + 7200
        )

        d.morning_dump_active = morning_dump_active

        # ---- Morning slow charge ------------------------------------
        morning_slow_charge_end_ts = (
            (sunset_ts - cfg.morning_slow_charge_sunset_cutoff * 3600)
            if sunset_ts else now_ts
        )
        morning_slow_charge_active = bool(
            (slow_pv_floor_passed or slow_pv_floor_continuing)
            and battery_capacity_trusted
            and available_discharge_energy_trusted
            and self._morning_slow_charge_active(
                s,
                now,
                now_ts,
                morning_slow_charge_end_ts,
                feedin_price_trusted=feedin_price_trusted,
                forecast_remaining_trusted=forecast_remaining_observation_trusted,
            )
        )
        d.morning_slow_charge_active = morning_slow_charge_active
        morning_slow_refill_timing = self._refill_timing_assessment(
            detailed_forecast_periods,
            detailed_source_trusted=solcast_detailed_source_trusted,
            window_start_ts=now_ts,
            refill_deadline_ts=morning_refill_deadline_ts,
            slow_charge_end_ts=morning_slow_owner_end_ts,
            fill_need_kwh=bat_fill_need_kwh,
            slow_phase_enabled=True,
            trusted_charge_capability_kw=trusted_charge_capability_kw,
        )
        morning_slow_normal_capability_improves_refill = bool(
            morning_slow_refill_timing["evidence_trusted"]
            and morning_slow_refill_timing["normal_charge_capability_kw"] is not None
            and morning_slow_refill_timing["slow_charge_capability_kw"] is not None
            and morning_slow_refill_timing["normal_charge_capability_kw"]
            > morning_slow_refill_timing["slow_charge_capability_kw"]
            and morning_slow_refill_timing[
                "normal_only_safe_timed_charge_opportunity_kwh"
            ]
            is not None
            and morning_slow_refill_timing["safe_timed_charge_opportunity_kwh"]
            is not None
            and morning_slow_refill_timing[
                "normal_only_safe_timed_charge_opportunity_kwh"
            ]
            > morning_slow_refill_timing["safe_timed_charge_opportunity_kwh"]
        )
        morning_slow_forecast_refill_relief_candidate = bool(
            morning_slow_charge_active
            and morning_slow_refill_timing["evidence_trusted"]
            and not morning_slow_refill_timing["timing_passed"]
            and morning_slow_normal_capability_improves_refill
        )

        # ---- Standby holdoff ----------------------------------------
        battery_can_reach_from_pv = (
            forecast_remaining_observation_trusted
            and s.forecast_remaining_kwh
            >= sunrise_fill_need_kwh * cfg.forecast_safety_charging
        )
        standby_holdoff_active = (
            cfg.standby_holdoff_enabled
            and battery_soc_trusted
            and battery_capacity_trusted
            and forecast_today_observation_trusted
            and s.forecast_today_kwh >= cfg.pv_forecast_holdoff_kwh
            and negative_price_before_cutoff
            and now_ts < standby_holdoff_cutoff_ts
            and import_price_trusted
            and s.current_price > cfg.import_threshold_low
            and battery_can_reach_from_pv
        )
        d.standby_holdoff_active = standby_holdoff_active
        
        # Store holdoff floor at entry to prevent drift from forecast updates mid-holdoff
        prev_holdoff = (
            self._last_decision.standby_holdoff_active
            if self._last_decision is not None
            else self._configuration_holdoff_continuity
        )
        if standby_holdoff_active and not prev_holdoff:
            # Holdoff just became active — snapshot the SoC floor
            soc_required = self._battery_soc_required_to_sunrise(s)
            holdoff_sunrise_target = max(soc_required, cfg.sunrise_reserve_soc)
            self._holdoff_entry_floor = holdoff_sunrise_target + cfg.soc_hysteresis
        elif not standby_holdoff_active:
            # Holdoff expired — clear the stored floor
            self._holdoff_entry_floor = None
            self._configuration_holdoff_continuity = False

        # ---- Evening boost ------------------------------------------
        now_local_day = datetime.fromtimestamp(now_ts, tz=self._tz).date()
        tomorrow = datetime.combine(
            now_local_day + timedelta(days=1), time.min, tzinfo=self._tz,
        )
        sunset_rolled_to_tomorrow = bool(
            detailed_forecast_validation_required
            and tomorrow.timestamp() <= sunset_ts < (tomorrow + timedelta(days=1)).timestamp()
        )
        evening_coverage_start_ts = now_ts
        evening_coverage_end_ts = sunset_ts
        if sunset_rolled_to_tomorrow:
            evening_coverage_start_ts = productive_solar_end_ts
            evening_coverage_end_ts = now_ts
        evening_boost_detailed_coverage = bool(
            solcast_detailed_source_trusted
            and (
                not detailed_forecast_validation_required
                or (
                    sunset_observation_trusted
                    and self._detailed_forecast_covers(
                        detailed_forecast_periods,
                        evening_coverage_start_ts,
                        evening_coverage_end_ts,
                    )
                )
            )
        )
        evening_export_boost_active = bool(
            battery_soc_trusted
            and battery_capacity_trusted
            and available_discharge_energy_trusted
            and load_power_trusted
            and sunrise_observation_trusted
            and forecast_tomorrow_observation_trusted
            and solcast_detailed_source_trusted
            and evening_boost_detailed_coverage
            and feedin_price_trusted
            and s.feedin_price >= cfg.evening_boost_min_feedin_price
            and self._evening_export_boost_active(
                s, now_ts, productive_solar_end_ts, sunrise_soc_target, bat_fill_need_kwh
            )
        )
        d.evening_export_boost_active = evening_export_boost_active

        # ---- Effective min SoC for export ---------------------------
        if is_evening_or_night:
            relaxed = sunrise_soc_target - cfg.sunrise_export_relax_percent
            effective_min_soc = max(relaxed, cfg.sunrise_reserve_soc)
        else:
            effective_min_soc = cfg.min_soc_floor

        export_sunrise_guard_active = is_evening_or_night
        export_min_soc = effective_min_soc
        if export_sunrise_guard_active:
            export_min_soc = max(effective_min_soc, soc_required)

        # ---- Export flags -------------------------------------------
        export_spike_active = (
            feedin_price_trusted
            and s.price_spike_active
            and s.feedin_price >= cfg.export_spike_threshold
        )
        d.export_spike_active = export_spike_active

        positive_fit_override = (
            feedin_price_trusted
            and cfg.allow_low_medium_export_positive_fit
            and s.feedin_price >= 0.01
        )
        positive_fit_battery_export_authorized = bool(
            positive_fit_override
            and cfg.allow_positive_fit_battery_discharging
            # Persisted Low settings and legacy opt-ins cannot enable Low sale.
            and (export_spike_active or s.feedin_price >= cfg.export_threshold_medium)
        )

        # Retain raw power values for diagnostics, but derive every permissive
        # control surplus from trusted sources only. Solcast power_now uses the
        # existing live observation wrapper instead of its unqualified scalar.
        solar_potential_kw = max(s.pv_kw, s.solar_power_now_kw)
        pv_surplus = max(solar_potential_kw - s.load_kw, 0.0)
        pv_surplus_actual = max(s.pv_kw - s.load_kw, 0.0)
        control_pv_kw = pv_power_value if pv_power_trusted else 0.0
        control_load_kw = load_power_value if load_power_trusted else 0.0
        control_solar_potential_kw = max(
            control_pv_kw,
            control_solar_power_now_kw,
        )
        solar_potential_power_trusted = bool(
            load_power_trusted
            and (pv_power_trusted or solar_power_now_trusted)
        )
        control_pv_surplus_kw = (
            max(control_solar_potential_kw - control_load_kw, 0.0)
            if solar_potential_power_trusted
            else 0.0
        )
        control_measured_pv_surplus_kw = (
            max(control_pv_kw - control_load_kw, 0.0)
            if pv_power_trusted and load_power_trusted
            else 0.0
        )

        export_solar_override = (
            feedin_price_trusted
            and battery_soc_trusted
            and battery_capacity_trusted
            and available_discharge_energy_trusted
            and forecast_remaining_observation_trusted
            and solar_potential_power_trusted
            and s.feedin_price > 0
            and s.feedin_price >= cfg.export_threshold_medium
            and s.battery_soc >= cfg.max_battery_soc
            and not is_evening_or_night
            and control_pv_surplus_kw > cfg.min_grid_transfer_kw
            and (
                s.forecast_remaining_kwh >= bat_fill_need_kwh * 1.25
                or bat_fill_need_kwh <= 0
            )
        )

        # ---- PV safeguard -------------------------------------------
        full_export_override_check = (
            battery_soc_trusted
            and solar_potential_power_trusted
            and s.battery_soc >= cfg.max_battery_soc
            and not is_evening_or_night
            and control_pv_surplus_kw > cfg.min_grid_transfer_kw
        )
        est_load_kwh = s.load_kw * hours_to_sunset
        net_forecast = s.forecast_remaining_kwh - est_load_kwh
        tomorrow_kwh = s.forecast_tomorrow_kwh
        low_today = (
            not load_power_trusted
            or not forecast_remaining_observation_trusted
            or (
                s.forecast_remaining_kwh > 0
                and net_forecast
                <= bat_fill_need_kwh * cfg.forecast_safety_charging
            )
        )
        low_tomorrow = bool(
            is_evening_or_night
            and (
                not forecast_tomorrow_observation_trusted
                or tomorrow_kwh < cap * cfg.forecast_safety_charging
            )
        )
        pv_safeguard_active = (
            not full_export_override_check
            and not positive_fit_override
            and (low_today or low_tomorrow)
        )
        d.pv_safeguard_active = pv_safeguard_active

        # ---- Solar surplus bypass -----------------------------------
        previous_cycle_solar_surplus_policy_owned = bool(
            self._last_decision
            and self._last_decision.solar_surplus_policy_active
        )

        try:
            solar_fit_cents = float(s.feedin_price_cents)
        except (TypeError, ValueError, OverflowError):
            solar_fit_cents = float("nan")
        solar_fit_at_least_one_cent = bool(
            feedin_price_trusted
            and math.isfinite(solar_fit_cents)
            and solar_fit_cents >= 1.0
        )
        solar_pv_load_observations_coherent = bool(
            s.pv_load_observations_coherent is True
            if s.hvac_solar_inputs.live_snapshot
            else s.pv_load_observations_coherent is not False
        )
        try:
            solar_safety_factor = float(cfg.solar_surplus_forecast_safety_factor)
        except (TypeError, ValueError, OverflowError):
            solar_safety_factor = float("nan")
        solar_safety_factor_valid = bool(
            math.isfinite(solar_safety_factor) and solar_safety_factor >= 1.0
        )
        solar_forecast_remaining_valid = False
        try:
            solar_forecast_remaining_valid = bool(
                forecast_remaining_observation_trusted
                and math.isfinite(float(s.forecast_remaining_kwh))
                and float(s.forecast_remaining_kwh) >= 0.0
            )
        except (TypeError, ValueError, OverflowError):
            pass

        solar_same_local_day_sunset = False
        solar_hours_to_sunset: Optional[float] = None
        if sunset_observation_trusted:
            try:
                solar_same_local_day_sunset = bool(
                    sunset_ts > now_ts
                    and datetime.fromtimestamp(sunset_ts, tz=self._tz).date()
                    == datetime.fromtimestamp(now_ts, tz=self._tz).date()
                )
                if solar_same_local_day_sunset:
                    solar_hours_to_sunset = (sunset_ts - now_ts) / 3600.0
            except (OSError, OverflowError, ValueError):
                solar_same_local_day_sunset = False
                solar_hours_to_sunset = None
        solar_sunset_horizon_trusted = bool(
            sun_state_observation_trusted
            and s.sun_above_horizon
            and sunset_observation_trusted
            and solar_same_local_day_sunset
            and solar_hours_to_sunset is not None
            and math.isfinite(solar_hours_to_sunset)
            and solar_hours_to_sunset > 0.0
        )

        solar_energy_budget: Optional[dict[str, float | bool]] = None
        solar_energy_budget_error: Optional[str] = None
        solar_energy_evidence_trusted = bool(
            pv_power_trusted
            and load_power_trusted
            and solar_pv_load_observations_coherent
            and solar_forecast_remaining_valid
            and battery_soc_trusted
            and battery_capacity_trusted
            and solar_sunset_horizon_trusted
            and solar_safety_factor_valid
        )
        if solar_energy_evidence_trusted and solar_hours_to_sunset is not None:
            try:
                solar_energy_budget = _solar_surplus_energy_budget(
                    remaining_forecast_kwh=s.forecast_remaining_kwh,
                    current_load_kw=control_load_kw,
                    hours_to_sunset=solar_hours_to_sunset,
                    rated_capacity_kwh=battery_capacity_value,
                    battery_soc_pct=battery_soc_value,
                    safety_factor=solar_safety_factor,
                )
            except ValueError as exc:
                solar_energy_budget_error = str(exc)

        solar_detailed_timing_required = bool(
            solar_energy_budget is not None
            and float(solar_energy_budget["fill_need_kwh"]) > 0.0
        )
        solar_detailed_forecast_coverage = False
        solar_charge_capability_kw: Optional[float] = None
        solar_timing_budget: Optional[dict[str, float | bool]] = None
        solar_timing_error: Optional[str] = None
        solar_timing_passed = bool(
            solar_energy_budget is not None and not solar_detailed_timing_required
        )
        if solar_detailed_timing_required:
            solar_detailed_forecast_coverage = bool(
                solcast_detailed_source_trusted
                and self._detailed_forecast_covers(
                    detailed_forecast_periods,
                    now_ts,
                    sunset_ts,
                )
            )
            solar_charge_capability_kw = self._trusted_charge_capability_kw(s)
            if (
                solar_detailed_forecast_coverage
                and solar_charge_capability_kw is not None
                and detailed_forecast_periods is not None
            ):
                try:
                    solar_timing_budget = _solar_surplus_timing_budget(
                        detailed_forecast_periods,
                        forecast_period_hours=cfg.solcast_forecast_period_hours,
                        now_ts=now_ts,
                        sunset_ts=sunset_ts,
                        current_load_kw=control_load_kw,
                        charge_capability_kw=solar_charge_capability_kw,
                        fill_need_kwh=float(solar_energy_budget["fill_need_kwh"]),
                        safety_factor=solar_safety_factor,
                    )
                    solar_timing_passed = bool(
                        solar_timing_budget["timing_passed"]
                    )
                except ValueError as exc:
                    solar_timing_error = str(exc)

        solar_measured_surplus_kw = control_measured_pv_surplus_kw
        solar_surplus_threshold_kw = (
            0.2 if previous_cycle_solar_surplus_policy_owned else 0.5
        )
        solar_measured_surplus_gate = bool(
            solar_measured_surplus_kw > solar_surplus_threshold_kw
        )
        # A decision or cached high reading cannot create a new hold. Proof is
        # committed only after a successful application and expires from the
        # older source report, not from decision/application completion time.
        dip_evidence = self._solar_dip_evidence(s, now_ts)
        solar_dip_clock_regressed = bool(
            self._solar_dip_last_clock is not None and now_ts < self._solar_dip_last_clock
        )
        if self._solar_dip_proof is not None and (
            dip_evidence is None
            or now_ts >= min(self._solar_dip_proof) + _SOLAR_SURPLUS_DIP_HOLD_SECONDS
            or any(new < old for new, old in zip(dip_evidence, self._solar_dip_proof))
            or solar_dip_clock_regressed
        ):
            self._solar_dip_proof = None
        self._solar_dip_last_clock = now_ts
        solar_dip_hold = bool(
            cfg.solar_surplus_bypass_enabled
            and not morning_slow_charge_active
            and not morning_dump_active
            and not evening_export_boost_active
            and previous_cycle_solar_surplus_policy_owned
            and not solar_measured_surplus_gate
            and self._solar_dip_proof is not None
            and dip_evidence is not None
            and s.current_export_limit_observed
            and s.hvac_solar_inputs.observed_export_limit.available
            and s.hvac_solar_inputs.observed_export_limit.fresh
            and self._solar_dip_ceiling_observed(s)
        )
        solar_energy_budget_passed = bool(
            solar_energy_budget is not None
            and solar_energy_budget["budget_passed"]
        )

        if not cfg.solar_surplus_bypass_enabled:
            solar_surplus_fail_reason = "disabled"
        elif morning_slow_charge_active:
            solar_surplus_fail_reason = "morning_slow_charge_active"
        elif not solar_fit_at_least_one_cent:
            solar_surplus_fail_reason = "feedin_tariff_below_one_cent_or_untrusted"
        elif not pv_power_trusted:
            solar_surplus_fail_reason = "pv_power_untrusted_or_invalid"
        elif not load_power_trusted:
            solar_surplus_fail_reason = "load_power_untrusted_or_invalid"
        elif not solar_pv_load_observations_coherent:
            solar_surplus_fail_reason = "pv_load_observations_incoherent"
        elif not solar_forecast_remaining_valid:
            solar_surplus_fail_reason = "remaining_forecast_untrusted_or_invalid"
        elif not battery_soc_trusted:
            solar_surplus_fail_reason = "battery_soc_untrusted_or_invalid"
        elif not battery_capacity_trusted:
            solar_surplus_fail_reason = "rated_capacity_untrusted_or_invalid"
        elif not solar_sunset_horizon_trusted:
            solar_surplus_fail_reason = "same_day_sunset_horizon_untrusted_or_invalid"
        elif not solar_safety_factor_valid:
            solar_surplus_fail_reason = "solar_safety_factor_invalid"
        elif solar_energy_budget_error is not None:
            solar_surplus_fail_reason = f"energy_budget_invalid: {solar_energy_budget_error}"
        elif not solar_energy_budget_passed:
            solar_surplus_fail_reason = "energy_budget_not_positive"
        elif solar_detailed_timing_required and not solcast_detailed_source_trusted:
            solar_surplus_fail_reason = "detailed_forecast_untrusted_or_invalid"
        elif solar_detailed_timing_required and not solar_detailed_forecast_coverage:
            solar_surplus_fail_reason = "detailed_forecast_does_not_cover_horizon"
        elif solar_detailed_timing_required and solar_charge_capability_kw is None:
            solar_surplus_fail_reason = "trusted_charge_capability_unavailable"
        elif solar_timing_error is not None:
            solar_surplus_fail_reason = f"timing_budget_invalid: {solar_timing_error}"
        elif not solar_timing_passed:
            solar_surplus_fail_reason = "timed_charge_opportunity_insufficient"
        elif not solar_measured_surplus_gate and not solar_dip_hold:
            solar_surplus_fail_reason = "measured_pv_surplus_below_hysteresis_threshold"
        else:
            solar_surplus_fail_reason = "eligible_pending_final_arbitration"

        solar_surplus_bypass = bool(
            solar_fit_at_least_one_cent
            and solar_energy_evidence_trusted
            and solar_energy_budget_passed
            and solar_timing_passed
            and (solar_dip_hold or self._solar_surplus_bypass(
                s,
                morning_slow_charge_active,
                cap,
                solar_measured_surplus_kw,
                previously_active=previous_cycle_solar_surplus_policy_owned,
            ))
        )
        # A failed aggregate budget closes immediately. Only reacquisition of
        # this Solar policy waits; independent export owners retain arbitration.
        if previous_cycle_solar_surplus_policy_owned and (
            solar_energy_budget is not None and not solar_energy_budget_passed
        ):
            self._solar_budget_reentry.arm("aggregate_budget_failed")
        solar_budget_raw_candidate = solar_surplus_bypass
        solar_budget_reentry_required = self._solar_budget_reentry.required
        reentry_discharge_kw, _ = self._battery_discharge_kw_for_pv_only_check(s)
        solar_budget_reentry_allowed = self._solar_budget_reentry.evaluate(
            candidate=bool(
                solar_surplus_bypass
                and reentry_discharge_kw is not None and reentry_discharge_kw <= 0.1
            ),
            reports=self._solar_reentry_reports(s, now_ts),
            now_ts=now_ts, now_mono=monotonic(),
            context=self._solar_reentry_context(s, now_ts),
        )
        solar_surplus_bypass = solar_surplus_bypass and solar_budget_reentry_allowed
        if solar_budget_raw_candidate and not solar_budget_reentry_allowed:
            solar_surplus_fail_reason = "aggregate_budget_reentry_qualifying"
        d.solar_surplus_bypass = solar_surplus_bypass

        # ---- Battery full safeguard ---------------------------------
        battery_full_forecast_target_ts = (
            sunset_ts - cfg.battery_full_hours_before_sunset * 3600
        )
        battery_full_detailed_coverage = bool(
            solcast_detailed_source_trusted
            and (
                not detailed_forecast_validation_required
                or (
                    sunset_observation_trusted
                    and self._detailed_forecast_covers(
                        detailed_forecast_periods,
                        now_ts,
                        battery_full_forecast_target_ts,
                    )
                )
            )
        )
        trusted_exact_full_soc_with_untrusted_available_energy = bool(
            battery_soc_trusted
            and battery_soc_value == 100.0
            and not available_discharge_energy_trusted
        )
        # Only the incident combination is exempt: untrusted available-energy
        # telemetry must not use its synthetic zero to invent a refill need when
        # SoC is separately trusted at exact 100%.  A trusted contradictory
        # available-energy reading retains normal safeguard authority.
        battery_full_safeguard_block = bool(
            not trusted_exact_full_soc_with_untrusted_available_energy
            and self._battery_full_safeguard_block(
                s,
                now_ts,
                sunset_ts,
                bat_fill_need_kwh,
                is_evening_or_night,
                detailed_forecast_trusted=bool(
                    load_power_trusted
                    and solcast_detailed_source_trusted
                    and battery_full_detailed_coverage
                ),
                detailed_periods=(
                    detailed_forecast_periods
                    if detailed_forecast_validation_required
                    else None
                ),
            )
        )
        battery_full_safeguard_soc_headroom_block: Optional[bool] = None
        if solar_energy_evidence_trusted and solar_energy_budget is not None:
            battery_full_safeguard_soc_headroom_block = bool(
                self._battery_full_safeguard_block(
                    s,
                    now_ts,
                    sunset_ts,
                    float(solar_energy_budget["fill_need_kwh"]),
                    is_evening_or_night,
                    detailed_forecast_trusted=bool(
                        load_power_trusted
                        and solcast_detailed_source_trusted
                        and battery_full_detailed_coverage
                    ),
                    detailed_periods=(
                        detailed_forecast_periods
                        if detailed_forecast_validation_required
                        else None
                    ),
                )
            )
        d.battery_full_safeguard = battery_full_safeguard_block

        # ---- Export blocked for forecast ----------------------------
        export_blocked_for_forecast = self._export_blocked_for_forecast(
            s,
            control_pv_surplus_kw,
            is_evening_or_night,
            bat_fill_need_kwh,
            hours_to_sunset,
            close_to_sunset,
            load_power_trusted=load_power_trusted,
            forecast_remaining_trusted=forecast_remaining_observation_trusted,
        )
        export_forecast_guard = self._export_forecast_guard(
            s, sunrise_fill_need_kwh, is_evening_or_night,
            evening_export_boost_active, close_to_sunset,
            forecast_remaining_trusted=forecast_remaining_observation_trusted,
        )
        export_blocked_effective = export_blocked_for_forecast

        # ---- Morning dump limit -------------------------------------
        morning_dump_limit = min(cfg.export_limit_high, s.ess_max_discharge_kw)

        # Select once: a rejected tier cannot borrow another tier's floor or
        # economic eligibility. Low is classification/PV-only context, not sale.
        battery_export_tier = (
            "spike" if export_spike_active else
            "high" if s.feedin_price >= cfg.export_threshold_high else
            "medium" if s.feedin_price >= cfg.export_threshold_medium else
            "low"
        )
        battery_export_selected_soc_floor = getattr(
            cfg, f"battery_export_min_soc_{battery_export_tier}"
        )
        battery_export_protected_soc_floor = export_min_soc
        battery_export_control_soc_floor = max(
            battery_export_selected_soc_floor, battery_export_protected_soc_floor
        )
        # Legacy Solar Override may not bypass the selected tier or reserve floor.
        # Refine its shared flag so independently qualified MSC/PV-only paths
        # remain available when deliberate battery export is below its floor.
        export_solar_override = bool(
            export_solar_override
            and s.battery_soc > battery_export_control_soc_floor
        )
        battery_export_candidate_kw = 0.0
        battery_export_candidate_source = "closed_battery_tier"
        battery_export_candidate_tier_limit = 0.0
        battery_export_rejection = "none"
        tier_import_summary = self._optimizer_import_topup_summary_today()
        tier_import_floor = self._known_import_cost_floor(tier_import_summary)
        tier_import_cost_veto = bool(
            tier_import_floor is not None
            and s.feedin_price + 1e-9 < tier_import_floor
        )
        battery_export_automated_authority = bool(
            not self._manual_mode_override and s.sigenergy_mode_observed
            and str(s.sigenergy_mode or "") == str(cfg.automated_option)
        )
        if not feedin_price_trusted or not import_price_trusted:
            battery_export_rejection = "untrusted_tariff"
        elif not battery_soc_trusted or not battery_capacity_trusted:
            battery_export_rejection = "untrusted_soc_or_capacity"
        elif not available_discharge_energy_trusted or control_available_energy_kwh <= 0:
            battery_export_rejection = "untrusted_or_empty_available_energy"
        elif is_evening_or_night and not sunrise_observation_trusted:
            battery_export_rejection = "untrusted_forecast_or_reserve_evidence"
        elif s.price_is_negative or s.feedin_price < 0.01 or standby_holdoff_active:
            battery_export_rejection = "price_or_standby_protection"
        elif battery_export_tier == "low":
            battery_export_rejection = "low_battery_export_disabled_by_policy"
        elif s.battery_soc <= battery_export_control_soc_floor:
            battery_export_rejection = (
                "protected_soc_floor" if battery_export_protected_soc_floor
                > battery_export_selected_soc_floor else "selected_soc_floor"
            )
        else:
            battery_export_candidate_tier_limit = self._export_tier_limit(
                s, export_spike_active, False, pv_safeguard_active, False, False,
                feedin_price_trusted=feedin_price_trusted,
                battery_soc_floor=battery_export_selected_soc_floor,
            )
            # At night the legacy forecast guard uses the old economic 90%
            # target. The selected tier now owns that target; the protected
            # sunrise/physical floor above remains independently binding.
            tier_forecast_guard = (
                s.battery_soc <= battery_export_control_soc_floor
                if is_evening_or_night else export_forecast_guard
            )
            candidate = self._desired_export_limit(
                s, export_spike_active, False, export_blocked_effective,
                tier_forecast_guard, battery_export_control_soc_floor,
                battery_export_tier == "low", False, False, False,
                morning_dump_limit, battery_full_safeguard_block,
                battery_export_candidate_tier_limit, hours_to_sunrise, cap,
                control_pv_surplus_kw, is_evening_or_night, False, False,
                feedin_price_trusted,
                measured_pv_surplus=control_measured_pv_surplus_kw,
                forecast_tomorrow_trusted=forecast_tomorrow_observation_trusted,
                battery_soc_floor=battery_export_selected_soc_floor,
            )
            if math.isfinite(candidate) and candidate > 0.01:
                battery_export_candidate_kw = float(candidate)
                battery_export_candidate_source = (
                    "high_price_or_spike" if battery_export_tier in {"high", "spike"}
                    else "medium_price" if battery_export_tier == "medium"
                    else "positive_fit_override"
                )
            else:
                battery_export_rejection = str(getattr(candidate, "source", "nonpositive_candidate"))
                if battery_export_rejection == "closed_forecast_guard" and not forecast_remaining_observation_trusted:
                    battery_export_rejection = "untrusted_forecast_or_reserve_evidence"

        # Qualification is independent of execution permission. Retain this
        # bounded proposal for advisory calculations, including cold starts.
        battery_export_proposal_qualified = battery_export_candidate_kw > 0.01
        battery_export_execution_permitted = bool(
            battery_export_proposal_qualified
            and not tier_import_cost_veto
            and battery_export_automated_authority
        )
        if battery_export_proposal_qualified:
            if tier_import_cost_veto:
                battery_export_rejection = "actual_import_cost"
            elif not battery_export_automated_authority:
                battery_export_rejection = "automated_authority_unavailable"

        morning_preemption_requested = bool(
            battery_export_tier in {"high", "spike"}
            and (morning_dump_active or morning_slow_charge_active)
        )
        morning_preempted = bool(
            morning_preemption_requested and battery_export_execution_permitted
        )
        if morning_preempted:
            morning_dump_active = False
            morning_slow_charge_active = False
            d.morning_dump_active = False
            d.morning_slow_charge_active = False

        # ---- Desired export limit -----------------------------------
        # Keep exact policy provenance with the numeric result. Activity flags can
        # overlap, but only the branch that produced the limit may claim PV-only
        # high-ceiling authority.
        def choose_export_limit(
            *,
            surplus_bypass_for_policy: bool,
            morning_slow_for_policy: bool,
            battery_full_safeguard_for_arbitration: bool,
        ) -> tuple[float, str, float]:
            if (
                not morning_dump_active and not morning_slow_for_policy
                and (
                    (
                        battery_export_tier in {"high", "spike"}
                        and (
                            battery_export_proposal_qualified
                            or not (surplus_bypass_for_policy or evening_export_boost_active)
                        )
                    )
                    or (
                        battery_export_tier == "medium"
                        and not (surplus_bypass_for_policy or export_solar_override)
                        and (
                            battery_export_proposal_qualified
                            or not evening_export_boost_active
                        )
                    )
                )
            ):
                # Qualified proposals retain priority and their execution vetoes.
                # A rejected tier stays closed unless a separate policy qualifies;
                # it never borrows another battery tier's floor or authority.
                return (
                    battery_export_candidate_kw,
                    battery_export_candidate_source,
                    battery_export_candidate_tier_limit,
                )
            tier_limit = self._export_tier_limit(
                s,
                export_spike_active,
                export_solar_override,
                pv_safeguard_active,
                evening_export_boost_active,
                surplus_bypass_for_policy,
                feedin_price_trusted=feedin_price_trusted,
            )
            raw_choice = self._desired_export_limit(
                s, export_spike_active, export_solar_override,
                export_blocked_effective, export_forecast_guard,
                export_min_soc,
                # Low's legacy positive-FiT context is MSC-only. It must not
                # displace independently qualified Solar or Evening ownership.
                positive_fit_override and not (
                    battery_export_tier == "low"
                    and (surplus_bypass_for_policy or evening_export_boost_active)
                ),
                surplus_bypass_for_policy,
                evening_export_boost_active, morning_dump_active, morning_dump_limit,
                battery_full_safeguard_for_arbitration,
                tier_limit, hours_to_sunrise, cap,
                # Forecast potential avoids the old self-curtailed measured-PV loop.
                control_pv_surplus_kw, is_evening_or_night, morning_slow_for_policy,
                within_morning_grace, feedin_price_trusted,
                forecast_tomorrow_trusted=forecast_tomorrow_observation_trusted,
                measured_pv_surplus=control_measured_pv_surplus_kw,
                independent_policy_only=bool(
                    surplus_bypass_for_policy or evening_export_boost_active
                ),
                solar_dip_hold=bool(solar_dip_hold and surplus_bypass_for_policy),
            )
            raw_source = getattr(raw_choice, "source", "")
            if raw_source == "high_price_or_spike" or (
                raw_source == "positive_fit_override"
                and positive_fit_battery_export_authorized
            ):
                # Deliberate tier candidates must pass the selected floor and
                # independent guards above, including below-Low positive-FiT.
                # MSC-only Positive-FiT retains its original provenance and
                # independent observed ownership/flow checks below.
                return 0.0, "closed_battery_tier", float(tier_limit)
            return (
                float(raw_choice),
                str(getattr(raw_choice, "source", "external_override")),
                float(tier_limit),
            )

        if self._solar_budget_reentry.required and solar_budget_raw_candidate:
            # Waiting must not accumulate time behind an independent winner.
            # Preserve the existing SoC-based exception for synthetic refill
            # need caused solely by untrusted available-energy telemetry.
            probe_full_block = battery_full_safeguard_block
            if (
                not available_discharge_energy_trusted
                and battery_full_safeguard_soc_headroom_block is False
                and reentry_discharge_kw is not None and reentry_discharge_kw <= 0.1
                and self._grid_export_kw_for_ordinary_msc_check(s)[0] is not None
                and not any((export_spike_active, morning_dump_active,
                             morning_slow_charge_active, evening_export_boost_active,
                             export_solar_override, positive_fit_override, standby_holdoff_active,
                             s.price_is_negative, s.feedin_is_negative))
            ):
                probe_full_block = False
            probe_limit, probe_source, _ = choose_export_limit(
                surplus_bypass_for_policy=True,
                morning_slow_for_policy=morning_slow_charge_active,
                battery_full_safeguard_for_arbitration=probe_full_block,
            )
            if probe_source != "solar_surplus_pv_high" or probe_limit <= 0.01:
                self._solar_budget_reentry.reset("raw_solar_not_independent_winner")
                solar_budget_reentry_allowed = False
                solar_surplus_bypass = False
                d.solar_surplus_bypass = False
                solar_surplus_fail_reason = "aggregate_budget_reentry_independent_owner"

        (
            desired_export_limit,
            desired_export_source,
            export_tier_limit,
        ) = choose_export_limit(
            surplus_bypass_for_policy=solar_surplus_bypass,
            morning_slow_for_policy=morning_slow_charge_active,
            battery_full_safeguard_for_arbitration=battery_full_safeguard_block,
        )
        deliberate_source_requires_soc = bool(
            desired_export_source in {"morning_dump", "high_price_or_spike", "medium_price", "solar_override"}
            or (
                desired_export_source == "positive_fit_override"
                and positive_fit_battery_export_authorized
            )
        )
        if deliberate_source_requires_soc and not battery_soc_trusted:
            desired_export_limit = 0.0
            desired_export_source = "closed_untrusted_battery_soc"
        initial_desired_export_source = desired_export_source
        # Surviving Morning Slow ownership remains PV-only under MSC. Only a
        # fully qualified High/Spike candidate can have preempted it above.
        pv_only_branch_policy_deferred = bool(
            solar_surplus_bypass
            and initial_desired_export_source in {
                "solar_surplus_pv_high",
                "solar_surplus_pv_closed",
                "solar_surplus_closed",
            }
            and (
                export_solar_override
                or evening_export_boost_active
            )
        )
        pv_only_branch_policy_deferred_reason = "inactive: no competing policy owner"
        if pv_only_branch_policy_deferred:
            competing_limit, competing_source, competing_tier_limit = choose_export_limit(
                surplus_bypass_for_policy=False,
                morning_slow_for_policy=morning_slow_charge_active,
                battery_full_safeguard_for_arbitration=battery_full_safeguard_block,
            )
            # A closed legacy Override cannot displace a qualified PV-only ceiling.
            if (
                initial_desired_export_source == "solar_surplus_pv_high"
                and desired_export_limit > 0.01
                and export_solar_override
                and not evening_export_boost_active
                and competing_limit <= 0.01
            ):
                pv_only_branch_policy_deferred = False
                pv_only_branch_policy_deferred_reason = "inactive: competing Solar Override target is closed"
            else:
                desired_export_limit = competing_limit
                desired_export_source = competing_source
                export_tier_limit = competing_tier_limit
                pv_only_branch_policy_deferred_reason = (
                    "Solar Surplus Bypass PV-only ceiling deferred to independently "
                    f"selected policy source {desired_export_source}."
                )
        export_value_gate_vetoed = False
        measured_pv_surplus_kw = control_measured_pv_surplus_kw
        export_value_gate_pv_surplus_initiated_active = False
        export_value_gate_pv_surplus_carveout_active = False
        export_value_gate_export_type = "unknown"
        pv_surplus_export_allowed_below_import_floor = False
        pv_surplus_initiation_source = "none"
        pv_surplus_estimated_init_active = False
        pv_surplus_breathe_probe_active = False
        pv_surplus_breathe_probe_continuation_active = False
        pv_only_msc_stage1_active = False
        pv_only_msc_transition_ready = False
        pv_only_msc_high_ceiling_active = False
        pv_only_msc_high_ceiling_kw = 0.0
        pv_only_msc_authoritative_cap_kw: Optional[float] = None
        pv_only_msc_transition_reason = "inactive"
        pv_only_msc_high_ceiling_reason = "inactive"
        ordinary_msc_surplus_context = False
        ordinary_msc_surplus_ceiling_active = False
        ordinary_msc_surplus_ceiling_reason = "inactive"
        pv_surplus_estimated_init_reason = (
            "diagnostic-only: legacy measured/estimated/breathe PV discovery cannot "
            "change the live export ceiling."
        )
        pv_surplus_probe_export_cap_kw = 0.0
        topoff_target_soc = self._topoff_target_soc()
        topoff_target_met = bool(
            battery_soc_trusted
            and s.battery_soc + 1e-6 >= topoff_target_soc
        )
        mode_label = str(s.sigenergy_mode or cfg.automated_option)
        manual_exempt_modes = {
            str(cfg.full_export_option),
            str(cfg.full_import_option),
            str(cfg.full_import_pv_option),
            str(cfg.block_flow_option),
            str(cfg.manual_option),
        }
        automatic_control_mode = mode_label not in manual_exempt_modes
        observed_automated_control_mode = bool(
            not self._manual_mode_override
            and s.sigenergy_mode_observed
            and
            str(s.sigenergy_mode or "") == str(cfg.automated_option)
        )
        observed_max_self_consumption = bool(
            s.ems_mode_observed
            and s.current_ems_mode == MODE_MAX_SELF
        )
        battery_discharge_kw_for_pv_only, battery_flow_source_for_pv_only = (
            self._battery_discharge_kw_for_pv_only_check(s)
        )
        pv_only_discharge_tolerance_kw = 0.1
        pv_only_discharge_ok = (
            battery_discharge_kw_for_pv_only is not None
            and battery_discharge_kw_for_pv_only <= pv_only_discharge_tolerance_kw
        )
        (
            ordinary_grid_export_kw,
            ordinary_grid_export_flow_source,
        ) = self._grid_export_kw_for_ordinary_msc_check(s)
        (
            morning_slow_actual_grid_export_kw,
            morning_slow_actual_battery_charge_kw,
            morning_slow_physical_relief_flow_source,
        ) = self._coherent_physical_relief_flows(s)
        try:
            physical_export_limit_kw = float(
                cfg.grid_connection_export_limit_kw
            )
            physical_export_headroom_kw = float(
                cfg.morning_slow_physical_export_headroom_kw
            )
        except (TypeError, ValueError, OverflowError):
            physical_export_limit_kw = 0.0
            physical_export_headroom_kw = 0.0
        morning_slow_physical_export_configured = bool(
            math.isfinite(physical_export_limit_kw)
            and math.isfinite(physical_export_headroom_kw)
            and physical_export_limit_kw > 0.0
            and physical_export_headroom_kw > 0.0
            and physical_export_headroom_kw < physical_export_limit_kw
        )
        morning_slow_physical_relief_threshold_kw = (
            physical_export_limit_kw - physical_export_headroom_kw
            if morning_slow_physical_export_configured
            else None
        )
        morning_slow_physical_export_flow_trusted = bool(
            morning_slow_actual_grid_export_kw is not None
            and morning_slow_actual_battery_charge_kw is not None
        )
        morning_slow_estimated_export_if_slow_cap_restored_kw: Optional[float] = None
        if morning_slow_physical_export_flow_trusted:
            morning_slow_estimated_export_if_slow_cap_restored_kw = (
                float(morning_slow_actual_grid_export_kw)
                + max(
                    float(morning_slow_actual_battery_charge_kw)
                    - max(float(cfg.morning_slow_charge_rate_kw), 0.0),
                    0.0,
                )
            )
        # The static charge + export balance remains diagnostic only. It cannot
        # prove unmeasured PV or grant the normal ESS charge limit.
        meaningful_grid_export_threshold_kw = float(cfg.min_grid_transfer_kw)
        ordinary_msc_flow_trusted = bool(
            battery_discharge_kw_for_pv_only is not None
            and ordinary_grid_export_kw is not None
        )
        ordinary_load_serving_battery_discharge = bool(
            ordinary_msc_flow_trusted
            and battery_discharge_kw_for_pv_only > pv_only_discharge_tolerance_kw
            and ordinary_grid_export_kw < meaningful_grid_export_threshold_kw
        )
        ordinary_simultaneous_battery_grid_export = bool(
            ordinary_msc_flow_trusted
            and battery_discharge_kw_for_pv_only > pv_only_discharge_tolerance_kw
            and ordinary_grid_export_kw >= meaningful_grid_export_threshold_kw
        )
        ordinary_msc_flow_ok = bool(
            ordinary_msc_flow_trusted
            and not ordinary_simultaneous_battery_grid_export
        )
        if not ordinary_msc_flow_trusted:
            ordinary_msc_flow_classification = "unknown"
        elif ordinary_simultaneous_battery_grid_export:
            ordinary_msc_flow_classification = (
                "simultaneous_battery_discharge_and_grid_export"
            )
        elif ordinary_load_serving_battery_discharge:
            ordinary_msc_flow_classification = "load_serving_battery_discharge"
        else:
            ordinary_msc_flow_classification = "battery_within_tolerance"
        battery_full_safeguard_effective_export_block = battery_full_safeguard_block
        battery_full_safeguard_solar_exception_active = False
        # Keep the raw safeguard result above.  Re-arbitrate only when its sole
        # blocker is the synthetic fill need from untrusted available-energy
        # telemetry and the independently qualified Solar request is already
        # observed, MSC-owned, PV-only-safe, and free of competing export owners.
        if (
            initial_desired_export_source == "closed_battery_full_safeguard"
            and battery_full_safeguard_block
            and not available_discharge_energy_trusted
            and battery_full_safeguard_soc_headroom_block is False
            and solar_surplus_bypass
            and observed_automated_control_mode
            and observed_max_self_consumption
            and pv_only_discharge_ok
            and ordinary_msc_flow_ok
            and not export_spike_active
            and not morning_dump_active
            and not morning_slow_charge_active
            and not evening_export_boost_active
            and not export_solar_override
            and not positive_fit_override
            and not standby_holdoff_active
            and not s.price_is_negative
            and not s.feedin_is_negative
        ):
            (
                solar_candidate_export_limit,
                solar_candidate_export_source,
                solar_candidate_tier_limit,
            ) = choose_export_limit(
                surplus_bypass_for_policy=True,
                morning_slow_for_policy=False,
                battery_full_safeguard_for_arbitration=False,
            )
            if (
                solar_candidate_export_source == "solar_surplus_pv_high"
                and solar_candidate_export_limit > 0.01
            ):
                desired_export_limit = solar_candidate_export_limit
                desired_export_source = solar_candidate_export_source
                export_tier_limit = solar_candidate_tier_limit
                initial_desired_export_source = solar_candidate_export_source
                battery_full_safeguard_effective_export_block = False
                battery_full_safeguard_solar_exception_active = True
        # Identify the two PV-only high-ceiling branches from the exact winning
        # policy source, never from overlapping activity flags.
        morning_slow_pv_only_high_ceiling_requested = bool(
            desired_export_source == "morning_slow_pv_high"
            and desired_export_limit > 0.01
        )
        solar_surplus_pv_only_high_ceiling_requested = bool(
            desired_export_source == "solar_surplus_pv_high"
            and desired_export_limit > 0.01
        )
        pv_only_branch_zero_ceiling = bool(
            desired_export_source in {
                "morning_slow_pv_closed",
                "solar_surplus_pv_closed",
            }
            or (
                desired_export_source == "morning_slow_closed"
                and observed_automated_control_mode
            )
        )
        pv_only_branch_high_ceiling_requested = bool(
            morning_slow_pv_only_high_ceiling_requested
            or solar_surplus_pv_only_high_ceiling_requested
        )
        pv_only_branch_source = (
            "morning_slow_charge"
            if morning_slow_pv_only_high_ceiling_requested
            else (
                "solar_surplus_bypass"
                if solar_surplus_pv_only_high_ceiling_requested
                else "none"
            )
        )
        pv_only_branch_battery_safety_blocked = bool(
            (
                morning_slow_pv_only_high_ceiling_requested
                and not ordinary_msc_flow_ok
            )
            or (
                solar_surplus_pv_only_high_ceiling_requested
                and not pv_only_discharge_ok
            )
        )
        pv_only_branch_automated_ownership_blocked = bool(
            pv_only_branch_high_ceiling_requested
            and not observed_automated_control_mode
        )
        pv_only_branch_exception_rejected = bool(
            pv_only_branch_battery_safety_blocked
            or pv_only_branch_automated_ownership_blocked
        )
        if pv_only_branch_exception_rejected:
            # Reject only the PV-only high-ceiling exception. Re-run without either
            # overlay so an independently valid battery-export branch remains
            # available and still receives normal classification/economic guards.
            (
                desired_export_limit,
                desired_export_source,
                export_tier_limit,
            ) = choose_export_limit(
                surplus_bypass_for_policy=False,
                morning_slow_for_policy=False,
                battery_full_safeguard_for_arbitration=battery_full_safeguard_block,
            )
        desired_export_limit_pre_value_gate = desired_export_limit
        pv_only_branch_high_ceiling_active = bool(
            pv_only_branch_high_ceiling_requested
            and not pv_only_branch_exception_rejected
        )
        if not pv_only_branch_high_ceiling_requested:
            pv_only_branch_safety_reason = "inactive: no PV-only operating ceiling requested"
        elif pv_only_branch_automated_ownership_blocked:
            pv_only_branch_safety_reason = (
                f"blocked {pv_only_branch_source}: Automated ownership is unavailable "
                "or not genuinely observed"
            )
        elif morning_slow_pv_only_high_ceiling_requested:
            if not ordinary_msc_flow_trusted:
                pv_only_branch_safety_reason = (
                    "blocked morning_slow_charge: battery or grid-export flow is "
                    "unknown or untrustworthy"
                )
            elif ordinary_simultaneous_battery_grid_export:
                pv_only_branch_safety_reason = (
                    "blocked morning_slow_charge: meaningful battery discharge and "
                    "grid export are simultaneously observed"
                )
            else:
                pv_only_branch_safety_reason = (
                    "active morning_slow_charge: trusted ordinary MSC flow is safe "
                    f"({ordinary_msc_flow_classification})"
                )
        elif battery_discharge_kw_for_pv_only is None:
            pv_only_branch_safety_reason = (
                f"blocked {pv_only_branch_source}: battery flow is unknown or untrustworthy"
            )
        elif battery_discharge_kw_for_pv_only > pv_only_discharge_tolerance_kw:
            pv_only_branch_safety_reason = (
                f"blocked {pv_only_branch_source}: battery discharge "
                f"{battery_discharge_kw_for_pv_only:.2f} kW exceeds PV-only tolerance "
                f"{pv_only_discharge_tolerance_kw:.2f} kW"
            )
        else:
            pv_only_branch_safety_reason = (
                f"active {pv_only_branch_source}: trusted battery discharge "
                f"{battery_discharge_kw_for_pv_only:.2f} kW is within PV-only tolerance"
            )
        pv_only_ems_safe = s.current_ems_mode in ({MODE_MAX_SELF} | CHARGE_MODES)
        live_pv_value = float(s.pv_kw or 0.0)
        live_load_value = float(s.load_kw or 0.0)
        live_pv_and_load_finite = bool(
            math.isfinite(live_pv_value) and math.isfinite(live_load_value)
        )
        live_pv_kw = max(live_pv_value, 0.0) if live_pv_and_load_finite else 0.0
        live_pv_plausible_for_msc_ceiling = bool(
            pv_power_trusted
            and load_power_trusted
            and live_pv_and_load_finite
            and live_pv_kw > 0.05
        )
        feedin_price_for_pv_only = (
            float(s.feedin_price) if feedin_price_trusted else 0.0
        )
        pv_surplus_common_conditions = (
            not is_evening_or_night
            and math.isfinite(feedin_price_for_pv_only)
            and feedin_price_for_pv_only >= 0.01
            and not s.feedin_is_negative
            and not export_spike_active
            and not morning_dump_active
            and not evening_export_boost_active
        )
        pv_surplus_base_conditions = (
            pv_surplus_common_conditions
            and pv_power_trusted
            and load_power_trusted
            and measured_pv_surplus_kw >= cfg.min_grid_transfer_kw
        )
        pv_surplus_only_proven = (
            pv_surplus_base_conditions
            and topoff_target_met
            and pv_only_discharge_ok
            and pv_only_ems_safe
        )
        pv_surplus_topoff_block_active = bool(
            pv_surplus_base_conditions
            and feedin_price_for_pv_only < cfg.export_threshold_low
            and not topoff_target_met
        )

        (
            pv_only_msc_high_ceiling_kw,
            pv_only_msc_authoritative_cap_kw,
        ) = self._bounded_pv_only_high_ceiling(s)
        pv_only_classification_cap_kw = pv_only_msc_high_ceiling_kw
        # Eligibility belongs to the configured PV-surplus policy, not to the
        # earlier refill/forecast result.  The independently observed MSC and
        # physical-flow gates below decide whether its ceiling is safe to open.
        positive_fit_msc_surplus_policy_active = bool(
            positive_fit_override
            and not positive_fit_battery_export_authorized
        )
        ordinary_msc_economic_policy_active = bool(
            (
                feedin_price_for_pv_only >= cfg.export_threshold_low
                and not positive_fit_override
            )
            or positive_fit_msc_surplus_policy_active
        )
        ordinary_msc_surplus_context = bool(
            automatic_control_mode
            and desired_export_source != "medium_price"
            and math.isfinite(feedin_price_for_pv_only)
            and ordinary_msc_economic_policy_active
            and forecast_remaining_observation_trusted
            and forecast_tomorrow_observation_trusted
            and feedin_price_for_pv_only < cfg.export_threshold_high
            and not s.feedin_is_negative
            and not s.price_is_negative
            and not (
                is_evening_or_night
                and (export_blocked_effective or export_forecast_guard)
            )
            and not export_spike_active
            and not morning_dump_active
            and not morning_slow_charge_active
            and not evening_export_boost_active
            and not export_solar_override
            and (not solar_surplus_bypass or pv_only_branch_policy_deferred)
            and (
                not previous_cycle_solar_surplus_policy_owned
                or pv_only_branch_policy_deferred
            )
            and not standby_holdoff_active
            # Battery Full Safeguard is a refill preference.  It may close
            # deliberate export.  Trusted PV and load evidence may permit a
            # separately proven MSC surplus ceiling that creates no stored-
            # battery export intent.
            and (
                not battery_full_safeguard_block
                or (pv_power_trusted and load_power_trusted)
            )
            and desired_export_source != "external_override"
        )
        # Sunset grace can otherwise reopen the ordinary ceiling every time
        # load pushes Boost out of qualification. Require house-serving
        # discharge as well as weak PV so a curtailed, idle plant can recover.
        ordinary_msc_sunset_hold = bool(
            ordinary_msc_surplus_context
            and not positive_fit_msc_surplus_policy_active
            and cfg.evening_boost_enabled
            and is_evening_or_night
            and close_to_sunset
            and evening_boost_detailed_coverage
            and productive_solar_end_ts is not None
            and now_ts >= productive_solar_end_ts
            and battery_soc_trusted
            and s.battery_soc < min(cfg.min_export_target_soc, cfg.export_guard_relax_soc)
            and pv_power_trusted
            and load_power_trusted
            and pv_power_value < load_power_value
            and (pv_power_value == 0.0 or pv_power_value < cfg.productive_solar_threshold_kw)
            and ordinary_load_serving_battery_discharge
        )
        ordinary_msc_surplus_ceiling_active = bool(
            ordinary_msc_surplus_context
            and not ordinary_msc_sunset_hold
            and observed_automated_control_mode
            and observed_max_self_consumption
            and ordinary_msc_flow_ok
            and pv_only_msc_high_ceiling_kw >= float(cfg.min_grid_transfer_kw)
        )
        if ordinary_msc_surplus_ceiling_active:
            desired_export_limit = pv_only_msc_high_ceiling_kw
            desired_export_source = "ordinary_msc_surplus_ceiling"
            export_value_gate_pv_surplus_initiated_active = True
            pv_surplus_initiation_source = "ordinary_msc_surplus_ceiling"
            if positive_fit_msc_surplus_policy_active:
                ordinary_msc_surplus_ceiling_reason = (
                    "active: configured positive-FiT export permission has battery "
                    "discharging disabled and is a bounded Maximum Self Consumption "
                    "PV-surplus ceiling, not stored-battery export intent; trusted flow "
                    "does not show meaningful simultaneous battery discharge and grid export."
                )
            else:
                ordinary_msc_surplus_ceiling_reason = (
                    "active: ordinary economic export permission is a bounded Maximum "
                    "Self Consumption PV-surplus ceiling, not stored-battery export intent; "
                    "trusted flow does not show meaningful simultaneous battery discharge "
                    "and grid export."
                )
        elif ordinary_msc_surplus_context:
            # Close the underlying ordinary tier too. Application verifies
            # the transition independently of this policy.
            desired_export_limit = 0.0
            desired_export_source = "ordinary_msc_surplus_closed"
            if not observed_automated_control_mode:
                ordinary_msc_surplus_ceiling_reason = (
                    "blocked: Automated control is not genuinely observed."
                )
            elif not observed_max_self_consumption:
                ordinary_msc_surplus_ceiling_reason = (
                    "blocked: exact Maximum Self Consumption is not genuinely observed."
                )
            elif battery_discharge_kw_for_pv_only is None:
                ordinary_msc_surplus_ceiling_reason = (
                    "blocked: battery flow is unknown or untrustworthy."
                )
            elif ordinary_grid_export_kw is None:
                ordinary_msc_surplus_ceiling_reason = (
                    "blocked: grid export flow is unknown or untrustworthy."
                )
            elif ordinary_simultaneous_battery_grid_export:
                ordinary_msc_surplus_ceiling_reason = (
                    "blocked: meaningful battery discharge and grid export are "
                    "simultaneously observed."
                )
            elif ordinary_msc_sunset_hold:
                ordinary_msc_surplus_ceiling_reason = (
                    "PV below house load near sunset while the battery is serving the house."
                )
            else:
                ordinary_msc_surplus_ceiling_reason = (
                    "blocked: ordinary MSC flow evidence is not safely established."
                )
        battery_export_owner_by_source = {
            "morning_dump": "morning_dump",
            "medium_price": "medium_price",
            "high_price_or_spike": (
                "export_spike" if export_spike_active else "high_price"
            ),
            "positive_fit_override": (
                "positive_fit_override"
                if positive_fit_battery_export_authorized
                else "none"
            ),
            "solar_override": "solar_override",
            # Unit-level policy overrides retain their established deliberate
            # target semantics; live manual modes are handled separately.
            "external_override": "external_override",
        }
        battery_export_owner = battery_export_owner_by_source.get(
            desired_export_source,
            "none",
        )
        battery_export_proposal_selected = bool(
            battery_export_proposal_qualified
            and desired_export_source == battery_export_candidate_source
        )
        if (
            desired_export_source == "ordinary_tier"
            and evening_export_boost_active
        ):
            # Evening Boost currently shares the legacy numeric tier source, so
            # retain its explicit ownership without granting that source generic
            # battery-export authority.
            battery_export_owner = "evening_export_boost"
        explicit_battery_export_owner_active = bool(
            desired_export_limit > 0.01
            and battery_export_owner != "none"
        )
        pv_only_msc_transition_ready = bool(
            observed_automated_control_mode
            and pv_surplus_common_conditions
            and forecast_remaining_observation_trusted
            and forecast_tomorrow_observation_trusted
            and topoff_target_met
            and ordinary_msc_flow_ok
            and live_pv_plausible_for_msc_ceiling
            and not s.price_is_negative
            and not morning_slow_charge_active
            and not standby_holdoff_active
            and not battery_full_safeguard_block
            and not export_blocked_effective
            and not export_forecast_guard
            and not positive_fit_override
            and not explicit_battery_export_owner_active
            and pv_only_msc_high_ceiling_kw >= float(cfg.min_grid_transfer_kw)
        )
        pv_only_msc_stage1_active = bool(
            pv_only_msc_transition_ready
            and not observed_max_self_consumption
        )
        pv_only_msc_high_ceiling_active = bool(
            pv_only_msc_transition_ready
            and observed_max_self_consumption
        )

        if pv_only_msc_stage1_active:
            desired_export_limit = 0.0
            pv_only_msc_transition_reason = (
                "stage 1: full-battery PV-only opportunity qualifies, but Maximum "
                "Self Consumption is not genuinely observed; keep export closed, "
                "command Maximum Self Consumption, and wait for a later cycle."
            )
        if pv_only_msc_high_ceiling_active:
            desired_export_limit = pv_only_msc_high_ceiling_kw
            export_value_gate_pv_surplus_initiated_active = True
            pv_surplus_initiation_source = "msc_full_battery_high_ceiling"
            pv_only_msc_transition_reason = (
                "stage 2: genuine Automated and Maximum Self Consumption observations "
                "are present in this cycle; open the configured high export ceiling directly."
            )
            pv_only_msc_high_ceiling_reason = (
                "active: genuinely observed Automated and Maximum Self Consumption with "
                "the 100% top-off target met, trusted ordinary MSC flow that does not "
                "show meaningful simultaneous battery discharge and grid export, "
                "qualifying daytime PV, and FiT at or above 1c/kWh; the export setpoint "
                "is a ceiling."
            )

        unowned_ordinary_tier_blocked = bool(
            desired_export_limit > 0.01
            and desired_export_source == "ordinary_tier"
            and battery_export_owner == "none"
            and not pv_only_msc_high_ceiling_active
        )
        if unowned_ordinary_tier_blocked:
            desired_export_limit = 0.0
            desired_export_source = "ordinary_msc_surplus_closed"
            if ordinary_msc_surplus_ceiling_reason == "inactive":
                ordinary_msc_surplus_ceiling_reason = (
                    "blocked: the ordinary tier has no explicit stored-battery "
                    "export owner and MSC surplus-ceiling readiness is unavailable."
                )

        unowned_positive_fit_override_blocked = bool(
            desired_export_limit > 0.01
            and desired_export_source == "positive_fit_override"
            and not positive_fit_battery_export_authorized
        )
        if unowned_positive_fit_override_blocked:
            desired_export_limit = 0.0
            desired_export_source = "positive_fit_msc_surplus_closed"
            if ordinary_msc_surplus_ceiling_reason == "inactive":
                ordinary_msc_surplus_ceiling_reason = (
                    "blocked: configured positive-FiT export permission has battery "
                    "discharging disabled, and verified MSC surplus-ceiling readiness "
                    "is unavailable."
                )

        msc_surplus_ceiling_requested = bool(
            desired_export_limit > 0.01
            and (
                ordinary_msc_surplus_ceiling_active
                or pv_only_branch_high_ceiling_active
                or pv_only_msc_high_ceiling_active
            )
        )
        deliberate_battery_export_requested = bool(
            desired_export_limit > 0.01
            and battery_export_owner != "none"
        )
        if msc_surplus_ceiling_requested:
            requested_export_intent = MSC_SURPLUS_CEILING
        elif deliberate_battery_export_requested:
            requested_export_intent = BATTERY_EXPORT
        else:
            requested_export_intent = EXPORT_BLOCKED

        def classify_export_type() -> tuple[str, bool, float, str]:
            if desired_export_limit <= 0.01:
                return "no_live_export", False, 0.0, "export limit closed"
            if requested_export_intent == MSC_SURPLUS_CEILING:
                return (
                    "pv_surplus_only",
                    True,
                    measured_pv_surplus_kw,
                    (
                        "Maximum Self Consumption export ceiling; the ceiling is "
                        "permission for inverter-controlled PV surplus, not a request "
                        "for stored battery energy"
                    ),
                )
            if requested_export_intent == BATTERY_EXPORT:
                if battery_discharge_kw_for_pv_only is None:
                    return (
                        "unknown_or_mixed",
                        False,
                        0.0,
                        "explicit stored-battery export intent with unknown battery flow",
                    )
                return (
                    "battery_backed",
                    False,
                    0.0,
                    (
                        "explicit stored-battery export intent owned by "
                        f"{battery_export_owner}"
                    ),
                )
            if battery_discharge_kw_for_pv_only is None:
                return (
                    "unknown_or_mixed",
                    False,
                    0.0,
                    "battery flow unknown, so export cannot be proven PV-only",
                )
            if battery_discharge_kw_for_pv_only > pv_only_discharge_tolerance_kw:
                return (
                    "battery_backed",
                    False,
                    0.0,
                    "battery discharge above PV-only tolerance",
                )

            if pv_only_branch_high_ceiling_active:
                return (
                    "pv_surplus_only",
                    True,
                    measured_pv_surplus_kw,
                    (
                        f"PV-only {pv_only_branch_source} Maximum Self Consumption "
                        "export ceiling; dispatch requires exact MSC confirmation and "
                        "known battery discharge remains within tolerance"
                    ),
                )

            pv_only_context_ok = bool(
                automatic_control_mode
                and pv_surplus_common_conditions
                and topoff_target_met
                and pv_only_discharge_ok
                and pv_only_ems_safe
            )
            if not pv_only_context_ok:
                return (
                    "unknown_or_mixed",
                    False,
                    0.0,
                    "PV-only safety context not satisfied",
                )

            if pv_only_msc_high_ceiling_active:
                return (
                    "pv_surplus_only",
                    True,
                    measured_pv_surplus_kw,
                    (
                        "confirmed PV-only Automated Maximum Self Consumption export "
                        "ceiling; the ceiling is not a request for battery energy"
                    ),
                )

            if not pv_surplus_only_proven:
                return (
                    "unknown_or_mixed",
                    False,
                    0.0,
                    "export source is not safely identified as PV-only",
                )
            if (
                desired_export_limit <= (measured_pv_surplus_kw + 0.05)
                and desired_export_limit <= (pv_only_classification_cap_kw + 1e-6)
            ):
                return (
                    "pv_surplus_only",
                    True,
                    measured_pv_surplus_kw,
                    "confirmed PV-only export capped to measured surplus",
                )
            return (
                "unknown_or_mixed",
                False,
                measured_pv_surplus_kw,
                "export cap exceeds confirmed PV-only basis",
            )

        export_value_gate = self._export_value_gate_advisory(
            s,
            desired_export_limit=desired_export_limit,
            sunrise_soc_target=sunrise_soc_target,
            soc_required=soc_required,
            productive_solar_end_ts=productive_solar_end_ts,
            now_ts=now_ts,
            export_spike_active=export_spike_active,
            import_summary=tier_import_summary,
        )
        d.protected_reserve_soc = float(export_value_gate["protected_reserve_soc"])
        d.export_surplus_soc = float(export_value_gate["export_surplus_soc"])
        d.stored_energy_value_floor = float(export_value_gate["stored_energy_value_floor"])
        d.export_value_gate_would_allow = bool(export_value_gate["export_value_gate_would_allow"])
        d.export_value_gate_would_block = bool(export_value_gate["export_value_gate_would_block"])
        d.export_value_gate_reason = str(export_value_gate["export_value_gate_reason"])
        export_value_gate_block_reason = str(export_value_gate.get("export_value_gate_block_reason", "unknown"))
        export_value_gate_mode = str(export_value_gate.get("export_value_gate_mode", "Disabled"))
        export_value_gate_fit_cents = float(export_value_gate.get("export_value_gate_fit_cents", float(s.feedin_price or 0.0) * 100.0))
        export_value_gate_floor_cents = float(export_value_gate.get("export_value_gate_floor_cents", d.stored_energy_value_floor * 100.0))
        export_value_gate_difference_cents = float(export_value_gate.get("export_value_gate_difference_cents", export_value_gate_fit_cents - export_value_gate_floor_cents))
        today_import_topup_kwh = float(export_value_gate.get("today_import_topup_kwh", 0.0) or 0.0)
        today_highest_actual_import_price = export_value_gate.get("today_highest_actual_import_price")
        import_cost_export_floor = export_value_gate.get("import_cost_export_floor")
        effective_battery_export_floor = float(export_value_gate.get("effective_battery_export_floor", d.stored_energy_value_floor) or 0.0)
        import_cost_floor_trusted = bool(export_value_gate.get("import_cost_floor_trusted", True))
        import_cost_floor_unknown = bool(export_value_gate.get("import_cost_floor_unknown", False))
        # Value Gate is advisory only. It may calculate and report what it would
        # have blocked, but it has no authority to alter the live export decision.
        value_gate_enforcement_active = False
        actual_import_cost_guard_active = bool(
            automatic_control_mode
            and (import_cost_floor_unknown or today_highest_actual_import_price is not None)
        )
        actual_import_cost_guard_blocking = False
        automatic_export_blocked_below_actual_import_cost = False
        actual_import_cost_guard_reason = "inactive: no optimiser import/top-up recorded today."

        (
            export_value_gate_export_type,
            pv_surplus_only_safe_for_export,
            pv_surplus_limit_basis_kw,
            export_classification_reason,
        ) = classify_export_type()
        export_value_gate_applies_to_export_type = export_value_gate_export_type in {
            "battery_backed",
            "unknown_or_mixed",
        }
        if export_value_gate_export_type == "no_live_export" and pv_surplus_topoff_block_active:
            d.export_value_gate_reason = (
                "PV-surplus export not initiated because battery SoC "
                f"{s.battery_soc:.1f}% is below top-off target {topoff_target_soc:.1f}%."
            )
            export_value_gate_block_reason = "topoff_target_not_met"

        if (
            (pv_only_msc_high_ceiling_active or ordinary_msc_surplus_ceiling_active)
            and d.export_value_gate_would_block
            and export_value_gate_block_reason in {"price_below_floor", "price_below_import_cost_floor", "import_cost_floor_untrusted"}
            and pv_surplus_only_safe_for_export
        ):
            pv_surplus_export_allowed_below_import_floor = True
            d.export_value_gate_would_allow = True
            d.export_value_gate_would_block = False
            if ordinary_msc_surplus_ceiling_active:
                d.export_value_gate_reason = (
                    "Ordinary PV-surplus-only MSC export ceiling allowed: feed-in price "
                    f"{export_value_gate_fit_cents:.1f}c/kWh is below floor "
                    f"{export_value_gate_floor_cents:.1f}c/kWh, but the "
                    f"{desired_export_limit:.1f} kW Maximum Self Consumption setpoint "
                    "is a ceiling and trusted flow does not show meaningful simultaneous "
                    "battery discharge and grid export."
                )
            else:
                d.export_value_gate_reason = (
                    "PV-surplus-only MSC export ceiling allowed: feed-in price "
                    f"{export_value_gate_fit_cents:.1f}c/kWh is below floor "
                    f"{export_value_gate_floor_cents:.1f}c/kWh, but the "
                    f"{desired_export_limit:.1f} kW Maximum Self Consumption setpoint "
                    "is a ceiling and trusted flow does not show meaningful simultaneous "
                    "battery discharge and grid export."
                )
            export_value_gate_export_type = "pv_surplus_only"

        if (
            not export_value_gate_pv_surplus_initiated_active
            and
            d.export_value_gate_would_block
            and export_value_gate_block_reason in {"price_below_floor", "price_below_import_cost_floor", "import_cost_floor_untrusted"}
            and requested_export_intent != BATTERY_EXPORT
            and pv_surplus_only_proven
            and desired_export_limit <= (measured_pv_surplus_kw + 0.05)
            and d.export_surplus_soc > 0.05
        ):
            export_value_gate_pv_surplus_carveout_active = True
            pv_surplus_export_allowed_below_import_floor = True
            d.export_value_gate_would_allow = True
            d.export_value_gate_would_block = False
            d.export_value_gate_reason = (
                "PV-surplus-only export allowed: feed-in price "
                f"{export_value_gate_fit_cents:.0f}c/kWh is below floor {export_value_gate_floor_cents:.0f}c/kWh, "
                f"but daytime surplus PV export is capped to measured surplus {measured_pv_surplus_kw:.1f} kW."
            )
            export_value_gate_export_type = "pv_surplus_only"
            if value_gate_enforcement_active:
                desired_export_limit = min(desired_export_limit, measured_pv_surplus_kw)

        export_value_gate_applies_to_export_type = export_value_gate_export_type in {
            "battery_backed",
            "unknown_or_mixed",
        }
        actual_import_cost_guard_applies_to_export_type = export_value_gate_applies_to_export_type
        actual_import_cost_guard_bypassed_for_pv_surplus_only = bool(
            export_value_gate_export_type == "pv_surplus_only"
            and pv_surplus_only_safe_for_export
        )
        value_gate_would_veto_live = bool(
            value_gate_enforcement_active
            and d.export_value_gate_would_block
            and desired_export_limit > 0
            and export_value_gate_applies_to_export_type
        )

        if not automatic_control_mode:
            actual_import_cost_guard_reason = (
                f"inactive: manual mode '{mode_label}' is exempt from automatic import-cost guard."
            )
        elif not actual_import_cost_guard_active:
            actual_import_cost_guard_reason = "inactive: no optimiser import/top-up recorded today."
        elif desired_export_limit <= 0.01:
            actual_import_cost_guard_reason = "active: no automatic export requested."
        elif actual_import_cost_guard_bypassed_for_pv_surplus_only:
            if (
                import_cost_floor_unknown
                or (
                    import_cost_export_floor is not None
                    and float(s.feedin_price or 0.0) < float(import_cost_export_floor)
                )
            ):
                pv_surplus_export_allowed_below_import_floor = True
            if ordinary_msc_surplus_ceiling_active:
                actual_import_cost_guard_reason = (
                    "bypassed: ordinary Maximum Self Consumption PV-surplus ceiling; "
                    "the ceiling is not requested battery energy and trusted flow does "
                    "not show meaningful simultaneous battery discharge and grid export."
                )
            elif pv_only_msc_high_ceiling_active:
                actual_import_cost_guard_reason = (
                    "bypassed: confirmed exact-full Maximum Self Consumption export "
                    "ceiling; the ceiling is not requested battery energy and trusted "
                    "flow does not show meaningful simultaneous battery discharge and "
                    "grid export."
                )
            elif pv_only_branch_high_ceiling_active:
                actual_import_cost_guard_reason = (
                    "bypassed: confirmed PV-only Maximum Self Consumption export ceiling; "
                    "the ceiling is not requested battery energy and battery discharge "
                    "remains within tolerance."
                )
            else:
                actual_import_cost_guard_reason = (
                    "bypassed: confirmed measured PV-surplus-only export; battery discharge within tolerance."
                )
        elif not actual_import_cost_guard_applies_to_export_type:
            actual_import_cost_guard_reason = (
                f"inactive: export type {export_value_gate_export_type} is not subject to the import-cost guard."
            )
        else:
            import_cost_floor_value = (
                float(import_cost_export_floor)
                if import_cost_export_floor is not None
                else None
            )
            if tier_import_cost_veto:
                actual_import_cost_guard_blocking = True
                automatic_export_blocked_below_actual_import_cost = True
                actual_import_cost_guard_reason = (
                    "blocking: automatic battery-backed/mixed export below today's highest actual import price "
                    f"({float(s.feedin_price or 0.0) * 100.0:.0f}c/kWh < {import_cost_floor_value * 100.0:.0f}c/kWh)."
                )
            elif import_cost_floor_value is None:
                actual_import_cost_guard_reason = (
                    "advisory: no recorded import-cost floor is available."
                )
            else:
                actual_import_cost_guard_reason = (
                    "active: feed-in price meets today's recorded actual import-cost floor."
                )

        if import_cost_floor_unknown:
            actual_import_cost_guard_reason += _IMPORT_COST_HISTORY_WARNING

        if actual_import_cost_guard_blocking and desired_export_limit > 0:
            if value_gate_would_veto_live:
                export_value_gate_vetoed = True
                d.export_value_gate_reason = (
                    "Enforced veto: export blocked by value gate. "
                    f"{d.export_value_gate_reason}"
                )
            desired_export_limit = 0.0

        if (
            value_gate_would_veto_live
            and not export_value_gate_vetoed
            and desired_export_limit > 0
        ):
            export_value_gate_vetoed = True
            desired_export_limit = 0.0
            d.export_value_gate_reason = (
                "Enforced veto: export blocked by value gate. "
                f"{d.export_value_gate_reason}"
            )

        if (
            import_cost_floor_unknown
            and _IMPORT_COST_HISTORY_WARNING not in d.export_value_gate_reason
        ):
            d.export_value_gate_reason += _IMPORT_COST_HISTORY_WARNING

        battery_export_proposed_intent = requested_export_intent
        if battery_export_proposal_selected:
            # Preserve proposal provenance under a cost veto. Execution stays
            # blocked below; battery_export_final_owner reports no live owner.
            if not battery_export_execution_permitted:
                # Advisory proposals never grant actuator authority. Keep cold
                # operator restrictions and genuine cost vetoes independent of
                # Value Gate's would_allow/would_block result.
                desired_export_limit = 0.0
                explicit_battery_export_owner_active = False
                deliberate_battery_export_requested = False
                requested_export_intent = EXPORT_BLOCKED

        desired_export_limit = self._bound_grid_export_request_kw(
            s,
            desired_export_limit,
        )
        d.export_limit = desired_export_limit
        d.export_intent = (
            requested_export_intent
            if desired_export_limit > 0.01
            else EXPORT_BLOCKED
        )
        d.requires_verified_msc_before_export = bool(
            desired_export_limit > 0.01
            and d.export_intent == MSC_SURPLUS_CEILING
        )
        export_value_gate_bypassed_for_pv_surplus_only = bool(
            export_value_gate_export_type == "pv_surplus_only"
            and pv_surplus_only_safe_for_export
            and pv_surplus_export_allowed_below_import_floor
        )

        # ---- Import limit (grid_limit_base → desired_import_limit) --
        desired_import_limit = self._desired_import_limit(
            s, morning_dump_active, demand_window_active=demand_window_import_blocked,
            standby_holdoff_active=standby_holdoff_active,
            import_price_trusted=import_price_trusted,
            feedin_price_trusted=feedin_price_trusted,
            feedin_price_ok=(
                feedin_price_trusted
                and s.feedin_price >= cfg.export_threshold_low
            ),
            pv_surplus=pv_surplus_actual,
            battery_soc_trusted=battery_soc_trusted,
            battery_capacity_trusted=battery_capacity_trusted,
        )
        d.import_limit = desired_import_limit
        morning_slow_genuinely_owns_charging = bool(
            morning_slow_charge_active
            and not morning_dump_active
            and desired_import_limit <= 0.0
            and observed_automated_control_mode
        )
        morning_slow_forecast_refill_relief = bool(
            morning_slow_genuinely_owns_charging
            and morning_slow_forecast_refill_relief_candidate
        )
        morning_slow_physical_export_relief = False
        morning_slow_charge_relief_active = morning_slow_forecast_refill_relief
        morning_slow_relief_reason = (
            "forecast_refill" if morning_slow_forecast_refill_relief else "none"
        )
        morning_slow_physical_export_reason = "not_evaluated"

        # ---- Desired EMS mode ---------------------------------------
        desired_ems_mode = self._desired_ems_mode(
            s, morning_dump_active, standby_holdoff_active, export_solar_override,
            desired_export_limit, d.export_intent, desired_import_limit,
            sunrise_soc_target, within_morning_grace,
            import_price_trusted=import_price_trusted,
            feedin_price_trusted=feedin_price_trusted,
            battery_soc_trusted=battery_soc_trusted,
            battery_capacity_trusted=battery_capacity_trusted,
            forecast_remaining_trusted=forecast_remaining_observation_trusted,
            demand_window_import_blocked=demand_window_import_blocked,
        )
        if (
            morning_slow_charge_active
            and morning_slow_pv_only_high_ceiling_requested
            and pv_only_branch_automated_ownership_blocked
            and s.current_ems_mode in DISCHARGE_MODES
        ):
            # A rejected Morning Slow ceiling does not grant authority to change the
            # live EMS when Automated ownership was not genuinely observed.
            desired_ems_mode = s.current_ems_mode
        pv_surplus_only_ems_safety_clamp = False
        pv_surplus_only_ems_safety_clamp_reason = (
            f"inactive: final export type is {export_value_gate_export_type}."
        )
        if (
            desired_export_limit > 0.01
            and pv_only_branch_high_ceiling_active
        ):
            pv_surplus_only_ems_safety_clamp = desired_ems_mode != MODE_MAX_SELF
            pv_surplus_only_ems_safety_clamp_reason = (
                "Maximum Self Consumption is required for Morning Slow Charge "
                "and Solar Surplus Bypass high export ceilings."
            )
            desired_ems_mode = MODE_MAX_SELF
        elif pv_only_branch_zero_ceiling:
            pv_surplus_only_ems_safety_clamp = desired_ems_mode != MODE_MAX_SELF
            if desired_export_source == "morning_slow_closed":
                pv_surplus_only_ems_safety_clamp_reason = (
                    "Maximum Self Consumption retained because Morning Slow "
                    "Charge owns the cycle while export waits for its PV "
                    "start/continuation threshold."
                )
            else:
                pv_surplus_only_ems_safety_clamp_reason = (
                    "Maximum Self Consumption retained because the authoritative "
                    "PV-only export ceiling is effectively closed."
                )
            desired_ems_mode = MODE_MAX_SELF
        elif pv_only_msc_stage1_active or pv_only_msc_high_ceiling_active:
            pv_surplus_only_ems_safety_clamp = desired_ems_mode != MODE_MAX_SELF
            if pv_only_msc_stage1_active:
                pv_surplus_only_ems_safety_clamp_reason = (
                    "Stage 1 commands Maximum Self Consumption while the automatic "
                    "PV-only export ceiling remains closed."
                )
            else:
                pv_surplus_only_ems_safety_clamp_reason = (
                    "Maximum Self Consumption is required for the qualifying "
                    "full-battery PV-only high export ceiling."
                )
            desired_ems_mode = MODE_MAX_SELF
        elif (
            export_value_gate_export_type == "pv_surplus_only"
            and desired_ems_mode in DISCHARGE_MODES
        ):
            pv_surplus_only_ems_safety_clamp = True
            pv_surplus_only_ems_safety_clamp_reason = (
                "forced Maximum Self Consumption because final export type is confirmed PV-only; "
                "discharge EMS is not allowed for PV-only export."
            )
            desired_ems_mode = MODE_MAX_SELF
        elif export_value_gate_export_type == "pv_surplus_only":
            pv_surplus_only_ems_safety_clamp_reason = (
                "inactive: confirmed PV-only export already uses a non-discharge EMS mode."
            )
        if (
            export_value_gate_pv_surplus_carveout_active
            and (value_gate_enforcement_active or actual_import_cost_guard_active)
            and desired_ems_mode in DISCHARGE_MODES
        ):
            # Keep below-floor PV-only carve-outs from entering a discharge/export EMS mode.
            desired_ems_mode = MODE_MAX_SELF
        if export_value_gate_vetoed and desired_ems_mode in DISCHARGE_MODES:
            desired_ems_mode = MODE_MAX_SELF
        if actual_import_cost_guard_blocking and desired_ems_mode in DISCHARGE_MODES:
            desired_ems_mode = MODE_MAX_SELF
        # Evaluate admission only after arbitration, economic vetoes and charging
        # ownership. A waiting Boost cannot displace another selected policy.
        evening_reentry_selected = bool(
            evening_export_boost_active
            and battery_export_owner == "evening_export_boost"
            and desired_export_limit > 0.01
            and d.export_intent == BATTERY_EXPORT
        )
        evening_reentry_candidate = bool(
            evening_reentry_selected
            and desired_ems_mode in DISCHARGE_MODES
            and desired_import_limit <= 0.0
        )
        evening_reentry_allowed = self._evening_boost_reentry_allowed(
            s, candidate=evening_reentry_candidate, now_ts=now_ts,
        )
        evening_reentry_waiting = bool(
            evening_reentry_candidate and not evening_reentry_allowed
        )
        evening_reentry_suppressed = bool(
            evening_reentry_selected and not evening_reentry_allowed
        )
        if evening_reentry_suppressed:
            desired_export_limit = 0.0
            d.export_limit = 0.0
            requested_export_intent = EXPORT_BLOCKED
            d.export_intent = EXPORT_BLOCKED
            d.requires_verified_msc_before_export = False
            explicit_battery_export_owner_active = False
            deliberate_battery_export_requested = False
            if evening_reentry_candidate:
                desired_ems_mode = MODE_MAX_SELF
        evening_reentry_values = self._evening_boost_reentry_diagnostics()
        d.ems_mode = desired_ems_mode
        msc_transition_pending = bool(
            observed_automated_control_mode
            and desired_ems_mode == MODE_MAX_SELF
            and self._msc_transition is not None
            and not self._msc_transition_observed(s)
        )
        if msc_transition_pending:
            desired_export_limit = 0.0
            d.export_limit = 0.0
            d.export_intent = EXPORT_BLOCKED
            d.requires_verified_msc_before_export = False
        d.solar_surplus_policy_active = bool(
            solar_surplus_bypass
            and solar_surplus_pv_only_high_ceiling_requested
            and pv_only_branch_high_ceiling_active
            and desired_export_source == "solar_surplus_pv_high"
            and desired_export_limit > 0.01
            and d.export_intent == MSC_SURPLUS_CEILING
            and battery_export_owner == "none"
            and desired_ems_mode == MODE_MAX_SELF
        )
        if d.solar_surplus_policy_active:
            solar_surplus_fail_reason = (
                "active_final_solar_surplus_owner_dip_hold" if solar_dip_hold
                else "active_final_solar_surplus_owner"
            )
        elif solar_surplus_bypass:
            if pv_only_branch_battery_safety_blocked:
                solar_surplus_fail_reason = "battery_flow_protection_rejected_solar"
            elif pv_only_branch_automated_ownership_blocked:
                solar_surplus_fail_reason = "automated_authority_unavailable"
            elif desired_export_source != "solar_surplus_pv_high":
                solar_surplus_fail_reason = (
                    f"final_policy_source_is_{desired_export_source}"
                )
            elif desired_export_limit <= 0.01:
                solar_surplus_fail_reason = "final_solar_export_ceiling_closed"
            elif d.export_intent != MSC_SURPLUS_CEILING:
                solar_surplus_fail_reason = (
                    f"final_export_intent_is_{d.export_intent}"
                )
            else:
                solar_surplus_fail_reason = "solar_not_selected_by_final_arbitration"

        # ---- PV max power ---------------------------------------------
        desired_pv_max = self._desired_pv_max_power(
            s, standby_holdoff_active, morning_dump_active,
            morning_slow_charge_active, desired_export_limit,
        )
        d.pv_max_power_limit = desired_pv_max

        pv_diagnostics = diagnose_pv_curtailment(
            configured_pv_max_kw=cfg.pv_max_power_normal,
            observed_pv_max_kw=s.current_pv_max_power_limit,
            requested_pv_max_kw=desired_pv_max,
            measured_surplus_kw=pv_surplus_actual,
            estimated_surplus_kw=pv_surplus,
            standby_holdoff_active=standby_holdoff_active,
            min_grid_transfer_kw=cfg.min_grid_transfer_kw,
        )

        # ---- ESS charge / discharge limits --------------------------
        provider_authority = self._update_solar_provider(s, now_ts)
        provider_gates, provider_values = self._solar_provider_trace(s, now_ts)
        morning_slow_physical_trace_values: dict[str, Any] = {}
        morning_slow_physical_target_kw: Optional[float] = None
        morning_slow_slow_kw = self._bound_ess_request_kw(
            max(0.0, float(cfg.morning_slow_charge_rate_kw)),
            self.get_power_caps_kw(s)[0],
        )
        morning_slow_normal_kw = (
            self._bound_ess_request_kw(
                max(0.0, float(cfg.ess_charge_limit_value)),
                trusted_charge_capability_kw,
            )
            if trusted_charge_capability_kw is not None else None
        )
        if (
            morning_slow_physical_export_configured
            and morning_slow_normal_kw is not None
            and cfg.ess_max_charging_limit
        ):
            physical_owned = bool(
                morning_slow_genuinely_owns_charging
                and not morning_slow_forecast_refill_relief
                and not morning_dump_active
                and not msc_transition_pending
                and observed_max_self_consumption
                and desired_ems_mode == MODE_MAX_SELF
                and d.export_intent == MSC_SURPLUS_CEILING
                and battery_export_owner == "none"
                and battery_soc_trusted and s.battery_soc < 100.0
            )
            (
                morning_slow_physical_target_kw,
                morning_slow_physical_export_reason,
                morning_slow_physical_trace_values,
            ) = self._morning_slow_physical_export_relief(
                s, now_ts=now_ts, slow_kw=morning_slow_slow_kw,
                normal_kw=morning_slow_normal_kw,
                limit_kw=physical_export_limit_kw,
                headroom_kw=physical_export_headroom_kw,
                owned=physical_owned,
            )
            morning_slow_physical_export_flow_trusted = bool(
                morning_slow_physical_trace_values.get(
                    "morning_slow_physical_relief_feedback_trusted", False,
                )
            )
        else:
            self._clear_morning_slow_physical_relief()
            morning_slow_physical_export_reason = (
                "physical_export_relief_unconfigured"
                if not morning_slow_physical_export_configured else
                "trusted_charge_capability_unavailable"
                if morning_slow_normal_kw is None else
                "ess_charge_actuator_unconfigured"
            )
        morning_slow_physical_export_relief = bool(
            not morning_slow_forecast_refill_relief
            and morning_slow_physical_target_kw is not None
            and morning_slow_physical_target_kw > morning_slow_slow_kw + 0.001
        )
        morning_slow_charge_relief_active = bool(
            morning_slow_forecast_refill_relief or morning_slow_physical_export_relief
        )
        morning_slow_relief_reason = (
            "forecast_refill" if morning_slow_forecast_refill_relief else
            "physical_export" if morning_slow_physical_export_relief else "none"
        )
        d.ess_charge_limit = self._desired_ess_charge_limit(
            s, desired_import_limit, morning_slow_charge_active,
            desired_export_limit, pv_surplus_actual,
            morning_slow_charge_relief_active=morning_slow_forecast_refill_relief,
            morning_slow_physical_target_kw=morning_slow_physical_target_kw,
        )
        # Charge restriction is a separate, stricter authority than Solar's
        # export permission. Never derive it from pre-arbitration eligibility.
        # Use the import-policy decision that already selects the first branch
        # in _desired_ess_charge_limit, not the resulting numeric ESS request.
        grid_import_owns_charging = desired_import_limit > 0.0
        solar_charge_ceiling_owned = False
        solar_charge_ceiling_evidence_trusted = False
        # Keep the aggregate and export-eligibility horizon at sunset. Only
        # the separately owned charge trajectory uses this earlier deadline.
        solar_fill_margin = None
        solar_fill_deadline = None
        try:
            solar_fill_margin = _solar_surplus_finite_number(
                "solar_surplus_fill_deadline_margin_minutes",
                cfg.solar_surplus_fill_deadline_margin_minutes,
            )
            if solar_fill_margin >= 0.0 and solar_sunset_horizon_trusted:
                deadline = sunset_ts - solar_fill_margin * 60.0
                if math.isfinite(deadline):
                    solar_fill_deadline = deadline
        except ValueError:
            pass
        solar_charge_ceiling_values: dict[str, Any] = {
            "ess_charge_limit_owner": (
                "grid_import" if grid_import_owns_charging
                else "morning_slow" if morning_slow_charge_active else "normal"
            ),
            "solar_charge_ceiling_requested_kw": None,
            "solar_charge_ceiling_normal_request_kw": d.ess_charge_limit,
            "solar_charge_ceiling_protected_fill_need_kwh": None,
            "solar_charge_ceiling_future_opportunity_kwh": None,
            "solar_charge_ceiling_required_now_kwh": None,
            "solar_charge_ceiling_current_window_hours": None,
            "solar_charge_ceiling_fill_progress_floor_kw": None,
            "solar_charge_ceiling_fill_progress_hours": None,
            "solar_charge_ceiling_trajectory_source": None,
            "solar_charge_ceiling_fill_deadline_ts": solar_fill_deadline,
            "solar_charge_ceiling_fill_deadline_margin_minutes": solar_fill_margin,
        }
        solar_charge_ceiling_reason = f"solar_not_owner: {solar_surplus_fail_reason}"
        solar_charge_reentry_required = self._solar_charge_reentry.required
        solar_charge_reentry_allowed = not solar_charge_reentry_required
        solar_charge_reentry_candidate = False
        if grid_import_owns_charging:
            solar_charge_ceiling_reason = "higher_priority_grid_import_charging"
        elif d.solar_surplus_policy_active and not morning_slow_charge_active:
            if solar_fill_deadline is None:
                solar_charge_ceiling_reason = "fill_deadline_untrusted_or_invalid"
            elif solar_fill_deadline <= now_ts:
                solar_charge_ceiling_reason = "fill_deadline_reached"
            elif (
                s.solcast_detailed_source_trusted is not True
                or not provider_authority
            ):
                solar_charge_ceiling_reason = "solcast_provider_authority_untrusted"
            elif not all(value is True for value in (
                s.load_power_trusted, s.battery_soc_trusted,
                s.battery_capacity_trusted, s.sunset_observation_trusted,
                s.sun_state_observation_trusted,
            )):
                solar_charge_ceiling_reason = "charge_evidence_provenance_untrusted"
            elif trusted_charge_capability_kw is None:
                solar_charge_ceiling_reason = "trusted_charge_capability_unavailable"
            elif not self._detailed_forecast_covers(
                detailed_forecast_periods, now_ts, solar_fill_deadline,
            ):
                solar_charge_ceiling_reason = "detailed_forecast_does_not_cover_horizon"
            else:
                charge_plan = plan_solar_charge(
                    detailed_forecast_periods,
                    forecast_period_hours=cfg.solcast_forecast_period_hours,
                    now_ts=now_ts,
                    fill_deadline_ts=solar_fill_deadline,
                    charge_capability_kw=trusted_charge_capability_kw,
                    normal_charge_request_kw=d.ess_charge_limit,
                    load_kw=control_load_kw,
                    safety_factor=solar_safety_factor,
                    battery_capacity_kwh=battery_capacity_value,
                    battery_soc_pct=battery_soc_value,
                )
                if charge_plan is None:
                    solar_charge_ceiling_reason = "detailed_forecast_current_window_or_coverage_invalid"
                else:
                    solar_charge_reentry_candidate = True
                    # Exact-full keeps its separate semantics. This guard only
                    # postpones a partial-battery restriction after a relieved
                    # Morning owner, never Solar's independent export ceiling.
                    solar_charge_reentry_allowed = bool(
                        battery_soc_value == 100.0
                        or self._solar_charge_reentry.evaluate(
                            candidate=True,
                            reports=self._solar_reentry_reports(s, now_ts),
                            now_ts=now_ts, now_mono=monotonic(),
                            context=self._solar_reentry_context(s, now_ts, charge=True),
                        )
                    )
                    if solar_charge_reentry_allowed:
                        d.ess_charge_limit = charge_plan.requested_kw
                        solar_charge_ceiling_owned = True
                    solar_charge_ceiling_evidence_trusted = True
                    solar_charge_ceiling_reason = (
                        "fill_progress_floor_for_protected_fill"
                        if charge_plan.trajectory_source == "fill_progress_floor"
                        else "present_charging_required_for_fill_trajectory"
                        if charge_plan.trajectory_source == "urgent_current_interval"
                        else "battery_exact_full"
                    )
                    solar_charge_ceiling_values.update({
                        "ess_charge_limit_owner": (
                            "solar_surplus" if solar_charge_ceiling_owned else "normal"
                        ),
                        "solar_charge_ceiling_requested_kw": (
                            charge_plan.requested_kw if solar_charge_ceiling_owned else None
                        ),
                        "solar_charge_ceiling_protected_fill_need_kwh": charge_plan.protected_fill_kwh,
                        "solar_charge_ceiling_future_opportunity_kwh": charge_plan.future_opportunity_kwh,
                        "solar_charge_ceiling_required_now_kwh": charge_plan.required_now_kwh,
                        "solar_charge_ceiling_current_window_hours": charge_plan.current_window_hours,
                        "solar_charge_ceiling_fill_progress_floor_kw": charge_plan.fill_progress_floor_kw,
                        "solar_charge_ceiling_fill_progress_hours": charge_plan.fill_progress_hours,
                        "solar_charge_ceiling_trajectory_source": charge_plan.trajectory_source,
                    })
                    if not solar_charge_reentry_allowed:
                        solar_charge_ceiling_reason = "morning_handoff_qualifying"
        if self._solar_charge_reentry.required and (
            not solar_charge_reentry_candidate or battery_soc_value == 100.0
        ):
            self._solar_charge_reentry.reset("charge_candidate_unavailable_or_exact_full")
        if self._solar_budget_reentry.required and (
            battery_export_owner != "none" or morning_slow_charge_active
            or morning_dump_active or grid_import_owns_charging
            or standby_holdoff_active
            or (solar_budget_reentry_allowed and not d.solar_surplus_policy_active)
        ):
            self._solar_budget_reentry.reset("independent_owner_or_final_solar_not_selected")
        d.ess_charge_limit, solar_relief_gates, solar_relief_values = self._solar_physical_export_relief(
            s, now_ts=now_ts, baseline_kw=d.ess_charge_limit,
            normal_kw=solar_charge_ceiling_values["solar_charge_ceiling_normal_request_kw"],
            owned=solar_charge_ceiling_owned, ems_mode=d.ems_mode,
            battery_export_owner=battery_export_owner,
            trajectory_context=(
                self._solar_fill_progress_feedback_context(s, solar_fill_deadline, now_ts)
                if solar_charge_ceiling_owned else None
            ),
        )
        if solar_charge_ceiling_owned:
            solar_charge_ceiling_values["solar_charge_ceiling_requested_kw"] = d.ess_charge_limit
        positive_fit_owns_live_battery_export = bool(
            d.export_intent == BATTERY_EXPORT
            and battery_export_owner == "positive_fit_override"
        )
        d.ess_discharge_limit = self._desired_ess_discharge_limit(
            s, standby_holdoff_active, positive_fit_owns_live_battery_export,
            evening_export_boost_active
        )

        # ---- Needs HA control auto-enable? --------------------------
        d.needs_ha_control_switch = (
            cfg.auto_enable_ha_control
            and s.ha_control_switch_available
            and not s.ha_control_enabled
            and (
                s.feedin_is_negative
                or desired_export_limit > 0
                or desired_import_limit > 0
                or s.current_ems_mode != desired_ems_mode
            )
        )

        # ---- Battery ETA -------------------------------------------
        # Prefer measured grid flow for battery power estimation; setpoint-based math
        # can diverge from actual inverter behavior and misreport charge/discharge.
        if s.battery_power_sensor_kw is not None:
            battery_power_kw = float(s.battery_power_sensor_kw)
            battery_power_source = "direct_battery_sensor"
            effective_import_for_math = 0.0
        elif s.grid_import_power_kw is not None and s.grid_export_power_kw is not None:
            measured_import = max(float(s.grid_import_power_kw), 0.0)
            measured_export = max(float(s.grid_export_power_kw), 0.0)
            battery_power_kw = s.pv_kw + measured_import - measured_export - s.load_kw
            battery_power_source = "measured_grid_flow"
            effective_import_for_math = measured_import
        else:
            # Keep holdoff sentinel (0.01 kW) out of analytical flow/ETA math.
            effective_import_for_math = 0.0 if desired_import_limit <= 0.011 else desired_import_limit
            battery_power_kw = s.pv_kw + (effective_import_for_math - desired_export_limit) - s.load_kw
            battery_power_source = "setpoint_balance_fallback"
        d.battery_power_kw = battery_power_kw
        d.battery_eta_formatted = self._battery_eta(s, battery_power_kw)

        # ---- Reason strings -----------------------------------------
        d.export_reason = self._export_reason(
            s, export_spike_active, desired_export_source == "solar_override", morning_dump_active,
            export_blocked_effective, export_forecast_guard, is_evening_or_night,
            export_min_soc, pv_safeguard_active, export_tier_limit,
            morning_slow_charge_active, solar_surplus_bypass, evening_export_boost_active,
            battery_full_safeguard_effective_export_block,
            desired_export_limit, positive_fit_override,
            battery_export_owner=battery_export_owner if d.export_intent == BATTERY_EXPORT else "none",
        )
        if msc_transition_pending:
            d.export_reason = _MSC_EXPORT_PENDING_REASON
        elif evening_reentry_waiting:
            d.export_reason = (
                "Evening Boost waiting for 120 seconds of qualifying fresh load "
                "reports with gaps no greater than 60 seconds; export closed."
            )
        elif evening_reentry_suppressed:
            d.export_reason = "Evening Boost export withheld while another control policy owns charging."
        elif actual_import_cost_guard_blocking:
            d.export_reason = "Export vetoed by actual import-cost guard; export limit forced to 0.0 kW"
        elif export_value_gate_vetoed:
            d.export_reason = "Export vetoed by value gate enforcement; export limit forced to 0.0 kW"
        elif pv_only_branch_exception_rejected:
            if desired_export_limit > 0.01:
                d.export_reason = (
                    "PV-only high export ceiling rejected; independent "
                    f"{desired_export_source} policy selected {desired_export_limit:.1f} kW. "
                    f"{pv_only_branch_safety_reason}"
                )
            else:
                d.export_reason = (
                    "PV-only high export ceiling held closed: "
                    f"{pv_only_branch_safety_reason}"
                )
        elif pv_only_branch_zero_ceiling:
            if desired_export_source == "morning_slow_closed":
                d.export_reason = (
                    "Morning Slow Charge remains under MSC; export stays closed "
                    "until PV potential meets its start/continuation threshold."
                )
            else:
                d.export_reason = (
                    "PV-only export remains closed because the authoritative high "
                    "ceiling is at the 0.01 kW closed sentinel; MSC is retained."
                )
        elif pv_only_msc_stage1_active:
            d.export_reason = (
                "PV-only MSC transition stage 1: export remains closed while Maximum "
                "Self Consumption is commanded and must be observed on a later cycle."
            )
        elif pv_only_msc_high_ceiling_active:
            d.export_reason = (
                "PV-only MSC ceiling active: export limit set directly to "
                f"{desired_export_limit:.1f} kW; Maximum Self Consumption controls "
                "actual surplus-PV export without commanded battery discharge."
            )
        elif ordinary_msc_surplus_ceiling_active:
            d.export_reason = (
                "Ordinary MSC surplus ceiling active: export limit set directly to "
                f"{desired_export_limit:.1f} kW; Maximum Self Consumption controls "
                "actual surplus-PV export without stored-battery export intent."
            )
        elif ordinary_msc_surplus_context:
            d.export_reason = (
                "Ordinary MSC surplus ceiling held closed: "
                f"{ordinary_msc_surplus_ceiling_reason}"
            )
        elif unowned_ordinary_tier_blocked:
            d.export_reason = (
                "Ordinary export held closed: no explicit stored-battery export "
                "owner is active."
            )
        elif unowned_positive_fit_override_blocked:
            d.export_reason = (
                "Positive-FiT export held closed: battery discharging is disabled "
                "and verified MSC surplus-ceiling readiness is unavailable."
            )
        d.import_reason = self._import_reason(
            s, morning_dump_active, standby_holdoff_active,
            sunrise_soc_target, desired_import_limit, pv_surplus_actual,
            demand_window_import_blocked=demand_window_import_blocked,
        )
        eta_label = ""
        if d.battery_eta_formatted not in ("idle", "Full", "Empty"):
            if battery_power_kw > 0.1:
                eta_label = f"Bat→Full:{d.battery_eta_formatted}"
            elif battery_power_kw < -0.1:
                eta_label = f"Bat→Empty:{d.battery_eta_formatted}"
        parts = [d.export_reason, d.import_reason]
        if eta_label:
            parts.append(eta_label)
        if s.price_is_estimated:
            parts.append("*est")
        d.outcome_reason = "; ".join(p for p in parts if p and p != "n/a")

        export_branch_by_source = {
            "medium_price": "medium_price",
            "morning_dump": "morning_dump",
            "morning_slow_closed": "morning_slow_charge",
            "morning_slow_pv_closed": "morning_slow_charge",
            "morning_slow_pv_high": "morning_slow_charge",
            "high_price_or_spike": (
                "export_spike" if export_spike_active else "high_price"
            ),
            "positive_fit_override": "positive_fit_override",
            "solar_surplus_pv_high": "solar_surplus_bypass",
            "solar_override": "solar_override",
            "ordinary_tier": "normal_tier",
            "ordinary_msc_surplus_ceiling": "ordinary_msc_surplus_ceiling",
        }
        export_branch = export_branch_by_source.get(
            desired_export_source,
            "blocked_or_zero" if desired_export_limit <= 0 else "normal_tier",
        )
        if morning_dump_active and desired_export_source == "morning_dump":
            export_branch = "morning_dump"
        elif pv_only_msc_stage1_active:
            export_branch = "msc_full_battery_stage1_closed"
        elif pv_only_msc_high_ceiling_active:
            export_branch = "msc_full_battery_high_ceiling"
        elif actual_import_cost_guard_blocking:
            export_branch = "actual_import_cost_guard"
        elif export_value_gate_vetoed:
            export_branch = "value_gate_veto"

        import_branch = "blocked"
        if morning_dump_active:
            import_branch = "morning_dump_block"
        elif demand_window_import_blocked:
            import_branch = (
                "demand_window_block"
                if s.demand_window_active and demand_window_observation_trusted
                else "demand_window_untrusted_block"
            )
        elif standby_holdoff_active:
            import_branch = "standby_holdoff_block"
        elif desired_import_limit > 0 and s.price_is_negative:
            import_branch = "negative_price_import"
        elif desired_import_limit > 0:
            import_branch = "cheap_topup_import"

        d.trace_gates = {
            "is_evening_or_night": is_evening_or_night,
            "close_to_sunset": close_to_sunset,
            "within_morning_grace": within_morning_grace,
            "morning_dump_active": morning_dump_active,
            "morning_dump_pv_forecast_floor_passed": dump_pv_floor_passed,
            "morning_slow_pv_forecast_floor_passed": slow_pv_floor_passed,
            "morning_dump_pv_forecast_floor_continuing": dump_pv_floor_continuing,
            "morning_slow_pv_forecast_floor_continuing": slow_pv_floor_continuing,
            "morning_dump_refill_window_retired": morning_dump_refill_window_retired,
            "morning_dump_floor_window_retired": morning_dump_floor_window_retired,
            "morning_slow_charge_active": morning_slow_charge_active,
            "morning_slow_genuinely_owns_charging": (
                morning_slow_genuinely_owns_charging
            ),
            "morning_slow_refill_timing_evidence_trusted": bool(
                morning_slow_refill_timing["evidence_trusted"]
            ),
            "morning_slow_refill_timing_coverage": bool(
                morning_slow_refill_timing["coverage"]
            ),
            "morning_slow_refill_timing_feasible": bool(
                morning_slow_refill_timing["timing_passed"]
            ),
            "morning_slow_refill_normal_only_feasible": bool(
                morning_slow_refill_timing["normal_only_timing_passed"]
            ),
            "morning_slow_forecast_refill_relief": (
                morning_slow_forecast_refill_relief
            ),
            "morning_slow_physical_export_configured": (
                morning_slow_physical_export_configured
            ),
            "morning_slow_physical_export_flow_trusted": (
                morning_slow_physical_export_flow_trusted
            ),
            "morning_slow_physical_export_relief": (
                morning_slow_physical_export_relief
            ),
            "morning_slow_charge_relief_active": (
                morning_slow_charge_relief_active
            ),
            "morning_dump_refill_timing_evidence_trusted": bool(
                morning_dump_refill_timing["evidence_trusted"]
            ),
            "morning_dump_refill_timing_feasible": bool(
                morning_dump_refill_timing["timing_passed"]
            ),
            "standby_holdoff_active": standby_holdoff_active,
            "negative_price_before_cutoff": negative_price_before_cutoff,
            "price_forecast_source_trusted": price_forecast_source_trusted,
            "battery_can_reach_from_pv": battery_can_reach_from_pv,
            "evening_export_boost_active": evening_export_boost_active,
            "evening_boost_reentry_candidate": evening_reentry_candidate,
            "evening_boost_reentry_selected": evening_reentry_selected,
            "evening_boost_reentry_suppressed": evening_reentry_suppressed,
            "evening_boost_reentry_allowed": evening_reentry_allowed,
            "evening_boost_reentry_waiting": evening_reentry_waiting,
            "export_spike_active": export_spike_active,
            "positive_fit_override": positive_fit_override,
            "positive_fit_battery_export_authorized": positive_fit_battery_export_authorized,
            "positive_fit_msc_surplus_policy_active": positive_fit_msc_surplus_policy_active,
            "export_solar_override": export_solar_override,
            "pv_safeguard_active": pv_safeguard_active,
            "solar_surplus_bypass": solar_surplus_bypass,
            "previous_cycle_solar_surplus_policy_owned": previous_cycle_solar_surplus_policy_owned,
            "solar_surplus_enabled": bool(cfg.solar_surplus_bypass_enabled),
            "solar_fit_at_least_one_cent": solar_fit_at_least_one_cent,
            "solar_pv_load_observations_coherent": solar_pv_load_observations_coherent,
            "solar_forecast_remaining_valid": solar_forecast_remaining_valid,
            "solar_safety_factor_valid": solar_safety_factor_valid,
            "solar_sunset_horizon_trusted": solar_sunset_horizon_trusted,
            "solar_energy_evidence_trusted": solar_energy_evidence_trusted,
            "solar_energy_budget_passed": solar_energy_budget_passed,
            "solar_detailed_timing_required": solar_detailed_timing_required,
            "solar_detailed_forecast_coverage": solar_detailed_forecast_coverage,
            "solar_timing_passed": solar_timing_passed,
            "solar_measured_surplus_gate": solar_measured_surplus_gate,
            "solar_surplus_dip_hold_active": bool(solar_dip_hold and d.solar_surplus_policy_active),
            "solar_surplus_strong_measured_proof": solar_measured_surplus_kw > 0.5,
            "solar_surplus_dip_clock_regressed": solar_dip_clock_regressed,
            "solar_surplus_policy_active": d.solar_surplus_policy_active,
            "solar_charge_ceiling_evidence_trusted": solar_charge_ceiling_evidence_trusted,
            "solar_charge_ceiling_owned": solar_charge_ceiling_owned,
            **solar_relief_gates,
            **provider_gates,
            "battery_full_safeguard_block": battery_full_safeguard_block,
            "battery_full_safeguard_soc_headroom_block": (
                battery_full_safeguard_soc_headroom_block is True
            ),
            "battery_full_safeguard_effective_export_block": (
                battery_full_safeguard_effective_export_block
            ),
            "battery_full_safeguard_solar_exception_active": (
                battery_full_safeguard_solar_exception_active
            ),
            "export_blocked_for_forecast": export_blocked_for_forecast,
            "export_forecast_guard": export_forecast_guard,
            "export_blocked_effective": export_blocked_effective,
            # Retained as a compatibility trace field; the legacy PV-MAX mode is removed.
            "battery_only_mode": False,
            "ha_control_switch_available": s.ha_control_switch_available,
            "needs_ha_control_switch": d.needs_ha_control_switch,
            "demand_window_active": s.demand_window_active,
            "demand_window_observed": demand_window_observation_trusted,
            "trusted_demand_window_active": trusted_demand_window_active,
            "demand_window_import_blocked": demand_window_import_blocked,
            "price_is_negative": s.price_is_negative,
            "feedin_is_negative": s.feedin_is_negative,
            "export_value_gate_enabled": bool(cfg.export_value_gate_enabled),
            "export_value_gate_dry_run": bool(cfg.export_value_gate_dry_run),
            "export_value_gate_enforce": bool(cfg.export_value_gate_enforce),
            "export_value_gate_would_allow": d.export_value_gate_would_allow,
            "export_value_gate_would_block": d.export_value_gate_would_block,
            "export_value_gate_enforcement_active": value_gate_enforcement_active,
            "export_value_gate_vetoed": export_value_gate_vetoed,
            "export_value_gate_veto_active": export_value_gate_vetoed,
            "export_value_gate_applies_to_export_type": export_value_gate_applies_to_export_type,
            "export_value_gate_bypassed_for_pv_surplus_only": export_value_gate_bypassed_for_pv_surplus_only,
            "export_value_gate_pv_surplus_initiated_active": export_value_gate_pv_surplus_initiated_active,
            "export_value_gate_pv_surplus_carveout_active": export_value_gate_pv_surplus_carveout_active,
            "pv_surplus_export_allowed_below_import_floor": pv_surplus_export_allowed_below_import_floor,
            "pv_surplus_only_proven": pv_surplus_only_proven,
            "pv_surplus_estimated_init_enabled": bool(cfg.pv_surplus_estimated_init_enabled),
            "pv_surplus_estimated_init_active": pv_surplus_estimated_init_active,
            "pv_surplus_breathe_probe_active": pv_surplus_breathe_probe_active,
            "pv_surplus_breathe_probe_continuation_active": pv_surplus_breathe_probe_continuation_active,
            "sigenergy_mode_observed": s.sigenergy_mode_observed,
            "ems_mode_observed": s.ems_mode_observed,
            "observed_automated_control_mode": observed_automated_control_mode,
            "observed_max_self_consumption": observed_max_self_consumption,
            "pv_surplus_common_conditions": pv_surplus_common_conditions,
            "live_pv_plausible_for_msc_ceiling": live_pv_plausible_for_msc_ceiling,
            "pv_only_msc_transition_ready": pv_only_msc_transition_ready,
            "pv_only_msc_stage1_active": pv_only_msc_stage1_active,
            "pv_only_msc_high_ceiling_active": pv_only_msc_high_ceiling_active,
            "ordinary_msc_surplus_context": ordinary_msc_surplus_context,
            "ordinary_msc_surplus_ceiling_active": ordinary_msc_surplus_ceiling_active,
            "ordinary_msc_flow_trusted": ordinary_msc_flow_trusted,
            "ordinary_msc_load_serving_battery_discharge": ordinary_load_serving_battery_discharge,
            "ordinary_msc_simultaneous_battery_discharge_and_grid_export": ordinary_simultaneous_battery_grid_export,
            "ordinary_msc_flow_safe": ordinary_msc_flow_ok,
            "explicit_battery_export_owner_active": explicit_battery_export_owner_active,
            "unowned_ordinary_tier_blocked": unowned_ordinary_tier_blocked,
            "unowned_positive_fit_override_blocked": unowned_positive_fit_override_blocked,
            "morning_slow_pv_only_high_ceiling_requested": morning_slow_pv_only_high_ceiling_requested,
            "solar_surplus_pv_only_high_ceiling_requested": solar_surplus_pv_only_high_ceiling_requested,
            "pv_only_branch_high_ceiling_requested": pv_only_branch_high_ceiling_requested,
            "pv_only_branch_high_ceiling_active": pv_only_branch_high_ceiling_active,
            "pv_only_branch_battery_safety_blocked": pv_only_branch_battery_safety_blocked,
            "pv_only_branch_automated_ownership_blocked": pv_only_branch_automated_ownership_blocked,
            "pv_only_branch_exception_rejected": pv_only_branch_exception_rejected,
            "pv_only_branch_policy_deferred": pv_only_branch_policy_deferred,
            "pv_only_branch_zero_ceiling": pv_only_branch_zero_ceiling,
            "pv_only_discovery_active": False,
            "pv_only_discovery_continuation_active": False,
            "pv_only_discovery_state_active": False,
            "pv_only_discovery_state_fresh": False,
            "pv_surplus_breathe_probe_state_active": False,
            "pv_surplus_breathe_probe_state_fresh": False,
            "pv_surplus_breathe_probe_state_from_carveout": False,
            "pv_surplus_discovery_state_from_controller": False,
            "meaningful_live_export_open_for_discovery": False,
            "export_effectively_closed_for_discovery": True,
            "pv_surplus_topoff_block_active": pv_surplus_topoff_block_active,
            "topoff_target_met": topoff_target_met,
            "battery_soc_trusted": battery_soc_trusted,
            "battery_capacity_trusted": battery_capacity_trusted,
            "available_discharge_energy_trusted": available_discharge_energy_trusted,
            "available_discharge_energy_clamped_to_capacity": available_energy_clamped_to_capacity,
            "pv_power_trusted": pv_power_trusted,
            "load_power_trusted": load_power_trusted,
            "solar_power_now_trusted": solar_power_now_trusted,
            "solar_potential_power_trusted": solar_potential_power_trusted,
            "forecast_remaining_observation_trusted": forecast_remaining_observation_trusted,
            "forecast_today_observation_trusted": forecast_today_observation_trusted,
            "forecast_tomorrow_observation_trusted": forecast_tomorrow_observation_trusted,
            "solcast_detailed_source_trusted": solcast_detailed_source_trusted,
            "morning_dump_detailed_coverage": morning_dump_detailed_coverage,
            "evening_boost_detailed_coverage": evening_boost_detailed_coverage,
            "battery_full_detailed_coverage": battery_full_detailed_coverage,
            "sun_state_observation_trusted": sun_state_observation_trusted,
            "sunrise_observation_trusted": sunrise_observation_trusted,
            "sunset_observation_trusted": sunset_observation_trusted,
            "derived_power_flow_coherent": s.derived_power_flow_coherent is True,
            "import_cost_floor_trusted": import_cost_floor_trusted,
            "import_cost_floor_unknown": import_cost_floor_unknown,
            "import_cost_floor_block_active": export_value_gate_block_reason in {
                "price_below_import_cost_floor",
                "import_cost_floor_untrusted",
            },
            "actual_import_cost_guard_active": actual_import_cost_guard_active,
            "actual_import_cost_guard_applies_to_export_type": actual_import_cost_guard_applies_to_export_type,
            "actual_import_cost_guard_bypassed_for_pv_surplus_only": actual_import_cost_guard_bypassed_for_pv_surplus_only,
            "actual_import_cost_guard_blocking": actual_import_cost_guard_blocking,
            "automatic_export_blocked_below_actual_import_cost": automatic_export_blocked_below_actual_import_cost,
            "pv_surplus_only_ems_safety_clamp": pv_surplus_only_ems_safety_clamp,
            "pv_only_discharge_ok": pv_only_discharge_ok,
            "pv_only_ems_safe": pv_only_ems_safe,
            "pv_cap_active": pv_diagnostics.pv_cap_active,
            "hidden_pv_possible": pv_diagnostics.hidden_pv_possible,
            "pv_surplus_trusted_for_export": pv_diagnostics.pv_surplus_trusted_for_export,
        }
        d.trace_values = {
            **solar_charge_ceiling_values,
            **solar_relief_values,
            **provider_values,
            "solar_charge_ceiling_reason": solar_charge_ceiling_reason,
            "battery_soc": s.battery_soc,
            "ha_control_switch_state": s.ha_control_switch_state,
            "current_price": s.current_price,
            "feedin_price": s.feedin_price,
            "pv_kw": s.pv_kw,
            "solar_potential_kw": solar_potential_kw,
            "control_solar_power_now_kw": control_solar_power_now_kw,
            "control_solar_potential_kw": control_solar_potential_kw,
            "control_pv_surplus_kw": control_pv_surplus_kw,
            "control_measured_pv_surplus_kw": control_measured_pv_surplus_kw,
            "solar_measured_pv_surplus_kw": solar_measured_surplus_kw,
            "solar_surplus_threshold_kw": solar_surplus_threshold_kw,
            "solar_surplus_dip_hold_deadline_ts": (
                min(self._solar_dip_proof) + _SOLAR_SURPLUS_DIP_HOLD_SECONDS
                if self._solar_dip_proof is not None else None
            ),
            "solar_remaining_forecast_kwh": s.forecast_remaining_kwh,
            "solar_expected_remaining_load_kwh": (
                solar_energy_budget["remaining_load_kwh"]
                if solar_energy_budget is not None
                else None
            ),
            "solar_fill_need_to_full_kwh": (
                solar_energy_budget["fill_need_kwh"]
                if solar_energy_budget is not None
                else None
            ),
            "solar_forecast_safety_factor": solar_safety_factor,
            "solar_protected_required_energy_kwh": (
                solar_energy_budget["protected_requirement_kwh"]
                if solar_energy_budget is not None
                else None
            ),
            "solar_raw_exportable_energy_kwh": (
                solar_energy_budget["raw_exportable_kwh"]
                if solar_energy_budget is not None
                else None
            ),
            "solar_exportable_energy_kwh": (
                solar_energy_budget["exportable_kwh"]
                if solar_energy_budget is not None
                else None
            ),
            "solar_timed_charge_opportunity_kwh": (
                solar_timing_budget["timed_charge_opportunity_kwh"]
                if solar_timing_budget is not None
                else 0.0
            ),
            "solar_safe_timed_charge_opportunity_kwh": (
                solar_timing_budget["safe_timed_charge_opportunity_kwh"]
                if solar_timing_budget is not None
                else 0.0
            ),
            "solar_trusted_charge_capability_kw": solar_charge_capability_kw,
            "solar_hours_to_same_day_sunset": solar_hours_to_sunset,
            "solar_surplus_fail_reason": solar_surplus_fail_reason,
            "morning_slow_refill_deadline_ts": morning_refill_deadline_ts,
            "morning_slow_owner_end_ts": morning_slow_owner_end_ts,
            "morning_slow_refill_need_kwh": bat_fill_need_kwh,
            "morning_slow_refill_timing_reason": morning_slow_refill_timing[
                "reason"
            ],
            "morning_slow_slow_charge_capability_kw": morning_slow_refill_timing[
                "slow_charge_capability_kw"
            ],
            "morning_slow_normal_charge_capability_kw": morning_slow_refill_timing[
                "normal_charge_capability_kw"
            ],
            "morning_slow_slow_charge_opportunity_kwh": morning_slow_refill_timing[
                "slow_charge_opportunity_kwh"
            ],
            "morning_slow_normal_charge_opportunity_kwh": morning_slow_refill_timing[
                "normal_charge_opportunity_kwh"
            ],
            "morning_slow_timed_charge_opportunity_kwh": morning_slow_refill_timing[
                "timed_charge_opportunity_kwh"
            ],
            "morning_slow_safe_timed_charge_opportunity_kwh": (
                morning_slow_refill_timing[
                    "safe_timed_charge_opportunity_kwh"
                ]
            ),
            "morning_slow_normal_only_safe_timed_charge_opportunity_kwh": (
                morning_slow_refill_timing[
                    "normal_only_safe_timed_charge_opportunity_kwh"
                ]
            ),
            "morning_slow_physical_relief_threshold_kw": (
                morning_slow_physical_relief_threshold_kw
            ),
            "morning_slow_actual_grid_export_kw": (
                morning_slow_actual_grid_export_kw
            ),
            "morning_slow_actual_grid_export_source": (
                morning_slow_physical_relief_flow_source
            ),
            "morning_slow_actual_battery_charge_kw": (
                morning_slow_actual_battery_charge_kw
            ),
            "morning_slow_actual_battery_charge_source": (
                morning_slow_physical_relief_flow_source
            ),
            "morning_slow_estimated_export_if_slow_cap_restored_kw": (
                morning_slow_estimated_export_if_slow_cap_restored_kw
            ),
            "morning_slow_physical_export_reason": (
                morning_slow_physical_export_reason
            ),
            **morning_slow_physical_trace_values,
            "morning_slow_relief_reason": morning_slow_relief_reason,
            "morning_dump_application_window": morning_dump_window,
            "morning_dump_refill_retire_candidate": morning_dump_refill_retire_candidate,
            "morning_dump_floor_retire_candidate": morning_dump_floor_retire_candidate,
            "morning_dump_floor_retirement_reason": (
                "floor_reached_retired_this_window" if morning_dump_floor_window_retired
                else "floor_stop_pending_application" if morning_dump_floor_retire_candidate
                else "not_retired"
            ),
            "morning_dump_refill_retirement_reason": (
                "refill_veto_retired_this_window" if morning_dump_refill_window_retired
                else "refill_veto_pending_application" if morning_dump_refill_retire_candidate
                else "not_retired"
            ),
            "morning_min_daily_pv_forecast_kwh": morning_daily_pv_floor,
            "morning_dump_pv_forecast_target_day": dump_forecast_day,
            "morning_dump_daily_pv_forecast_kwh": dump_daily_pv,
            "morning_slow_pv_forecast_target_day": morning_day,
            "morning_slow_daily_pv_forecast_kwh": slow_daily_pv,
            "morning_dump_refill_timing_reason": morning_dump_refill_timing[
                "reason"
            ],
            "morning_dump_timed_charge_opportunity_kwh": (
                morning_dump_refill_timing["timed_charge_opportunity_kwh"]
            ),
            "morning_dump_safe_timed_charge_opportunity_kwh": (
                morning_dump_refill_timing[
                    "safe_timed_charge_opportunity_kwh"
                ]
            ),
            "pv_load_observation_span_seconds": s.pv_load_observation_span_seconds,
            "load_kw": s.load_kw,
            "grid_import_power_kw": s.grid_import_power_kw,
            "grid_export_power_kw": s.grid_export_power_kw,
            "pv_surplus_actual": pv_surplus_actual,
            "pv_surplus_estimated": pv_surplus,
            "cap_kwh": cap,
            "available_discharge_energy_raw_kwh": available_energy_raw_kwh,
            "available_discharge_energy_control_kwh": control_available_energy_kwh,
            "available_discharge_energy_trust_reason": available_energy_trust_reason,
            **evening_reentry_values,
            "bat_fill_need_kwh": bat_fill_need_kwh,
            "soc_required": soc_required,
            "sunrise_soc_target": sunrise_soc_target,
            "sunrise_fill_need_kwh": sunrise_fill_need_kwh,
            "hours_to_sunrise": hours_to_sunrise,
            "hours_to_sunset": hours_to_sunset,
            "protected_reserve_soc": d.protected_reserve_soc,
            **{
                key: value for key, value in export_value_gate.items()
                if key.startswith("reserve_planning_")
            },
            "export_surplus_soc": d.export_surplus_soc,
            "stored_energy_value_floor": d.stored_energy_value_floor,
            "export_value_gate_reason": d.export_value_gate_reason,
            "export_value_gate_mode": export_value_gate_mode,
            "export_value_gate_block_reason": export_value_gate_block_reason,
            "actual_import_cost_guard_reason": actual_import_cost_guard_reason,
            "pv_surplus_only_ems_safety_clamp_reason": pv_surplus_only_ems_safety_clamp_reason,
            "export_value_gate_export_type": export_value_gate_export_type,
            "export_classification_reason": export_classification_reason,
            "requested_export_intent": requested_export_intent,
            "export_intent": d.export_intent,
            "battery_export_owner": battery_export_owner,
            "battery_export_tier": battery_export_tier,
            "battery_export_selected_soc_floor": battery_export_selected_soc_floor,
            "battery_export_protected_soc_floor": battery_export_protected_soc_floor,
            "battery_export_control_soc_floor": battery_export_control_soc_floor,
            "battery_export_proposal_qualified": battery_export_proposal_qualified,
            "battery_export_proposal_source": battery_export_candidate_source,
            "battery_export_proposal_selected": battery_export_proposal_selected,
            "battery_export_proposed_intent": battery_export_proposed_intent,
            "battery_export_candidate_eligible": battery_export_execution_permitted,
            "battery_export_actual_import_cost_permitted": not tier_import_cost_veto,
            "battery_export_rejection": battery_export_rejection,
            "battery_export_calculated_power_kw": battery_export_candidate_kw,
            "battery_export_final_owner": battery_export_owner if d.export_intent == BATTERY_EXPORT else "none",
            "battery_export_binding_protection": (
                "actual_import_cost" if actual_import_cost_guard_blocking else
                "msc_transition" if msc_transition_pending else battery_export_rejection
            ),
            "morning_preemption_requested": morning_preemption_requested,
            "morning_preempted": morning_preempted,
            "morning_preemption_reason": (
                "qualified_positive_candidate" if morning_preempted else
                battery_export_rejection if morning_preemption_requested else "not_requested"
            ),
            "pv_surplus_initiation_source": pv_surplus_initiation_source,
            "pv_surplus_estimated_init_reason": pv_surplus_estimated_init_reason,
            "pv_surplus_probe_export_cap_kw": pv_surplus_probe_export_cap_kw,
            "pv_only_msc_high_ceiling_kw": pv_only_msc_high_ceiling_kw,
            "pv_only_msc_authoritative_cap_kw": pv_only_msc_authoritative_cap_kw,
            "pv_only_msc_transition_reason": pv_only_msc_transition_reason,
            "pv_only_msc_high_ceiling_reason": pv_only_msc_high_ceiling_reason,
            "ordinary_msc_surplus_ceiling_reason": ordinary_msc_surplus_ceiling_reason,
            "pv_only_branch_source": pv_only_branch_source,
            "pv_only_branch_safety_reason": pv_only_branch_safety_reason,
            "pv_only_branch_policy_deferred_reason": pv_only_branch_policy_deferred_reason,
            "initial_desired_export_source": initial_desired_export_source,
            "desired_export_source": desired_export_source,
            "pv_only_discovery_source": "none",
            "pv_only_discovery_reason": pv_surplus_estimated_init_reason,
            "pv_only_discovery_cap_kw": 0.0,
            "pv_only_discovery_state_source": "none",
            "pv_only_discovery_state_cap_kw": 0.0,
            "pv_only_discovery_state_last_safe_cap_kw": 0.0,
            "pv_surplus_breathe_probe_state_source": "none",
            "pv_surplus_breathe_probe_state_cap_kw": 0.0,
            "pv_surplus_breathe_probe_state_age_s": None,
            "export_value_gate_fit_cents": export_value_gate_fit_cents,
            "export_value_gate_floor_cents": export_value_gate_floor_cents,
            "export_value_gate_difference_cents": export_value_gate_difference_cents,
            "export_value_gate_pv_surplus_kw": pv_diagnostics.measured_pv_surplus_kw,
            "today_import_topup_kwh": today_import_topup_kwh,
            "today_highest_actual_import_price": today_highest_actual_import_price,
            "import_cost_export_floor": import_cost_export_floor,
            "effective_battery_export_floor": effective_battery_export_floor,
            "topoff_target_soc": topoff_target_soc,
            "battery_discharge_kw_for_pv_only": battery_discharge_kw_for_pv_only,
            "battery_flow_source_for_pv_only": battery_flow_source_for_pv_only,
            "derived_power_flow_span_seconds": s.derived_power_flow_span_seconds,
            "derived_power_flow_max_skew_seconds": _DERIVED_POWER_FLOW_MAX_SKEW_SECONDS,
            "pv_only_discharge_tolerance_kw": pv_only_discharge_tolerance_kw,
            "ordinary_msc_grid_export_kw": ordinary_grid_export_kw,
            "ordinary_msc_grid_export_source": ordinary_grid_export_flow_source,
            "ordinary_msc_flow_classification": ordinary_msc_flow_classification,
            "ordinary_msc_meaningful_export_threshold_kw": meaningful_grid_export_threshold_kw,
            "meaningful_export_open_threshold_kw": 0.0,
            "pv_cap_reason": pv_diagnostics.pv_cap_reason,
            "current_pv_max_limit_kw": pv_diagnostics.current_pv_max_limit_kw,
            "desired_pv_max_limit_kw": pv_diagnostics.desired_pv_max_limit_kw,
            "normal_pv_max_limit_kw": pv_diagnostics.normal_pv_max_limit_kw,
            "measured_pv_surplus_kw": pv_diagnostics.measured_pv_surplus_kw,
            "estimated_pv_surplus_kw": pv_diagnostics.estimated_pv_surplus_kw,
            "hidden_pv_surplus_kw": pv_diagnostics.hidden_pv_surplus_kw,
            "curtailment_diagnostic_reason": pv_diagnostics.curtailment_diagnostic_reason,
            "export_min_soc": export_min_soc,
            "export_tier_limit": export_tier_limit,
            "morning_dump_limit": morning_dump_limit,
            "desired_export_limit_pre_value_gate": desired_export_limit_pre_value_gate,
            "desired_export_limit": desired_export_limit,
            "desired_import_limit": desired_import_limit,
            "desired_ems_mode": desired_ems_mode,
            "desired_pv_max": desired_pv_max,
            "effective_import_for_math": effective_import_for_math,
            "battery_power_kw": battery_power_kw,
            "battery_power_source": battery_power_source,
            "battery_power_sensor_kw": s.battery_power_sensor_kw,
            "ess_charge_limit": d.ess_charge_limit,
            "ess_discharge_limit": d.ess_discharge_limit,
            "holdoff_entry_floor": self._holdoff_entry_floor,
            "current_export_limit": s.current_export_limit,
            "current_import_limit": s.current_import_limit,
            "current_export_limit_observed": bool(s.current_export_limit_observed),
            "current_import_limit_observed": bool(s.current_import_limit_observed),
            "current_pv_max_power_limit": s.current_pv_max_power_limit,
            "current_ems_mode": s.current_ems_mode,
            "sigenergy_mode": s.sigenergy_mode,
            "manual_mode_override": self._manual_mode_override,
            "export_branch": export_branch,
            "import_branch": import_branch,
            "cfg_morning_slow_charge_enabled": cfg.morning_slow_charge_enabled,
            "cfg_morning_slow_charge_rate_kw": cfg.morning_slow_charge_rate_kw,
            "cfg_grid_connection_export_limit_kw": (
                cfg.grid_connection_export_limit_kw
            ),
            "cfg_morning_slow_physical_export_headroom_kw": (
                cfg.morning_slow_physical_export_headroom_kw
            ),
            "cfg_morning_slow_export_start_margin_kw": cfg.morning_slow_export_start_margin_kw,
            "cfg_morning_slow_export_stop_margin_kw": cfg.morning_slow_export_stop_margin_kw,
            "cfg_morning_slow_export_ramp_up_step_kw": cfg.morning_slow_export_ramp_up_step_kw,
            "cfg_morning_slow_export_ramp_down_step_kw": cfg.morning_slow_export_ramp_down_step_kw,
            "cfg_morning_slow_export_probe_enabled": cfg.morning_slow_export_probe_enabled,
            "cfg_morning_slow_export_probe_step_kw": cfg.morning_slow_export_probe_step_kw,
            "cfg_morning_slow_export_probe_saturation_margin_kw": cfg.morning_slow_export_probe_saturation_margin_kw,
            "cfg_target_battery_charge": cfg.target_battery_charge,
            "cfg_max_price_threshold": cfg.max_price_threshold,
            "cfg_export_threshold_low": cfg.export_threshold_low,
            "cfg_export_threshold_medium": cfg.export_threshold_medium,
            "cfg_export_threshold_high": cfg.export_threshold_high,
            "cfg_export_limit_low": cfg.export_limit_low,
            "cfg_export_limit_medium": cfg.export_limit_medium,
            "cfg_export_limit_high": cfg.export_limit_high,
            "cfg_export_value_gate_min_floor": cfg.export_value_gate_min_floor,
            "cfg_export_value_gate_manual_import_premium": cfg.export_value_gate_manual_import_premium,
            "cfg_export_value_gate_winter_premium": cfg.export_value_gate_winter_premium,
            "cfg_export_value_gate_cooling_premium": cfg.export_value_gate_cooling_premium,
            "cfg_export_value_gate_safety_margin": cfg.export_value_gate_safety_margin,
            "cfg_export_value_gate_spike_override_threshold": cfg.export_value_gate_spike_override_threshold,
            "cfg_export_value_gate_useful_solar_offset_hours": cfg.export_value_gate_useful_solar_offset_hours,
            "cfg_min_export_target_soc": cfg.min_export_target_soc,
            "cfg_min_soc_floor": cfg.min_soc_floor,
            "cfg_sunrise_export_relax_percent": cfg.sunrise_export_relax_percent,
            "cfg_pv_max_power_normal": cfg.pv_max_power_normal,
        }

        d.trace_gates["msc_transition_pending"] = msc_transition_pending
        d.trace_values["msc_transition_phase"] = (
            self._msc_transition.phase if self._msc_transition is not None else "idle"
        )
        d.trace_gates.update({
            "solar_budget_reentry_raw_candidate": solar_budget_raw_candidate,
            "solar_budget_reentry_allowed": solar_budget_reentry_allowed,
            "solar_budget_reentry_qualified": bool(
                solar_budget_reentry_required and solar_budget_reentry_allowed
                and d.solar_surplus_policy_active
            ),
            "solar_charge_reentry_allowed": solar_charge_reentry_allowed,
            "solar_charge_reentry_qualified": bool(
                solar_charge_reentry_required and solar_charge_reentry_allowed
                and solar_charge_ceiling_owned and battery_soc_value < 100.0
            ),
            "morning_slow_reentry_arm_candidate": bool(
                morning_slow_genuinely_owns_charging
                and morning_slow_charge_relief_active
                and battery_export_owner == "none"
                and desired_ems_mode == MODE_MAX_SELF
                and not msc_transition_pending
                and math.isclose(d.ess_charge_limit, self._bound_ess_request_kw(
                    max(0.0, float(cfg.ess_charge_limit_value)),
                    self.get_power_caps_kw(s)[0],
                ), abs_tol=0.001)
            ),
        })
        for prefix, guard in (("solar_budget", self._solar_budget_reentry),
                              ("solar_charge", self._solar_charge_reentry)):
            d.trace_values.update(guard.diagnostics(f"{prefix}_reentry"))
        return d

    # ------------------------------------------------------------------
    # 3. Apply decisions to Home Assistant
    # ------------------------------------------------------------------

    def _msc_report_is_current(
        self, s: SolarState, *, ems: bool, after: Optional[float] = None,
    ) -> bool:
        # Hand-built states opt into observation through the existing explicit
        # flags. Real HA snapshots must additionally carry fresh report metadata;
        # missing provenance on a live snapshot can never use that shortcut.
        if not s.hvac_solar_inputs.live_snapshot:
            return True
        reported_at = (
            getattr(s, "_msc_ems_reported_at", None) if ems
            else s.hvac_solar_inputs.observed_export_limit.observed_at_ts
        )
        if reported_at is None or not math.isfinite(reported_at):
            return False
        age = datetime.now(timezone.utc).timestamp() - reported_at
        return bool(
            -5.0 <= age <= self.cfg.hvac_solar_data_max_age_seconds
            and (after is None or reported_at > after)
        )

    def _msc_export_closed(self, s: SolarState) -> bool:
        transition = self._msc_transition
        return bool(
            self._grid_limit_is_observed(
                s.current_export_limit, s.current_export_limit_observed,
            )
            and s.current_export_limit <= 0.011
            and (transition is None or s is not transition.close_request_state)
            and self._msc_report_is_current(
                s, ems=False,
                after=transition.close_requested_at if transition else None,
            )
        )

    def _msc_exact_observed(self, s: SolarState) -> bool:
        return bool(
            s.ems_mode_observed is True and s.current_ems_mode == MODE_MAX_SELF
            and self._msc_report_is_current(s, ems=True)
        )

    def _msc_transition_observed(self, s: SolarState) -> bool:
        transition = self._msc_transition
        return bool(
            transition is not None and transition.phase == "msc"
            and ((transition.identity is None and not s.hvac_solar_inputs.live_snapshot) or (
                transition.identity is not None
                and getattr(s, "_msc_read_identity", None) == transition.identity
                and self._msc_maintenance_identity() == transition.identity
                and transition.msc_accepted
                and (transition.close_requested_at is None or (
                    transition.close_accepted
                    and self._number_settlement_requests.get(self.cfg.grid_export_limit)
                    == (transition.close_value, transition.close_requested_at, False)
                ))
            ))
            and s is not transition.msc_request_state
            and self._msc_export_closed(s) and self._msc_exact_observed(s)
            and self._msc_report_is_current(s, ems=True, after=transition.msc_requested_at)
        )

    async def _live_msc_export_ready(
        self, *, require_closed: bool,
        export_after: Optional[float] = None, msc_after: Optional[float] = None,
    ) -> bool:
        """Recheck live provenance after awaits, immediately before permission."""
        entities = [self.cfg.ems_mode_select, self.cfg.grid_export_limit]
        bulk = await self.ha.bulk_states(entities)
        bulk = await self._enrich_state_report_metadata(bulk, entities)
        now = datetime.now(timezone.utc)
        transition = self._msc_transition
        for entity_id in entities:
            obj = bulk.get(entity_id)
            if not isinstance(obj, dict) or not self._state_metadata_is_fresh(
                obj, self.cfg.hvac_solar_data_max_age_seconds, observed_at=now,
            ):
                return False
            reported_at = self._state_metadata_timestamp(obj)
            if entity_id == self.cfg.ems_mode_select:
                if obj.get("state") != MODE_MAX_SELF:
                    return False
                after = msc_after if msc_after is not None else transition.msc_requested_at if transition else None
            else:
                try:
                    value = float(obj.get("state"))
                except (TypeError, ValueError, OverflowError):
                    return False
                if not math.isfinite(value) or value < 0 or (require_closed and value > 0.011):
                    return False
                after = export_after if export_after is not None else transition.close_requested_at if transition else None
            if after is not None and (reported_at is None or reported_at.timestamp() <= after):
                return False
        self._record_solar_completion_msc_report(bulk[self.cfg.ems_mode_select])
        return True

    async def _wait_for_exact_entity_state(
        self,
        entity_id: str,
        expected: str,
        *,
        timeout_s: float = 4.0,
        observed_after: Optional[float] = None,
    ) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while loop.time() < deadline:
            if observed_after is None:
                current = str(await self.ha.get_state_value(entity_id, "") or "")
                if current == expected:
                    return True
            else:
                # Fallback recovery requires an independently reported state
                # after its request, not an exact but cached state string.
                bulk = await self.ha.bulk_states([entity_id])
                bulk = await self._enrich_state_report_metadata(bulk, [entity_id])
                obj = bulk.get(entity_id)
                accepted = False
                if isinstance(obj, dict) and obj.get("state") == expected:
                    reported_at = self._state_metadata_timestamp(obj)
                    accepted = bool(
                        reported_at is not None
                        and reported_at.timestamp() > observed_after
                        and self._state_metadata_is_fresh(
                            obj, self.cfg.hvac_solar_data_max_age_seconds,
                            observed_at=datetime.now(timezone.utc),
                        )
                    )
                if entity_id == self.cfg.ems_mode_select:
                    self._msc_note_observation("msc", expected, observed_after, obj, accepted)
                if accepted:
                    if entity_id == self.cfg.ems_mode_select and expected == MODE_MAX_SELF:
                        self._record_solar_completion_msc_report(obj)
                    return True
            await asyncio.sleep(0.3)
        return False

    def _discharge_stamp(self, obj: dict, *, demand: bool = False) -> float | None:
        # Unlike ordinary freshness checks, the grace period requires a
        # correlated HA State report and never permits future timestamps.
        stamp = self._state_metadata_timestamp(obj)
        if stamp is None or obj.get("_msc_metadata_status") != "accepted":
            return None
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        max_age = _DEMAND_WINDOW_MAX_AGE_SECONDS if demand else self.cfg.hvac_solar_data_max_age_seconds
        return stamp.timestamp() if 0 <= age <= max_age else None

    def _check_discharge_owner(self, retry: DischargeConfirmation) -> None:
        if (self._operator_epoch != retry.operator_epoch or self._manual_mode_override
                or self._number_settlement_requests.get(self.cfg.grid_export_limit) != retry.request):
            raise _DischargeSuperseded
        if self._msc_maintenance_identity() != retry.identity:
            # A reconnect invalidates proof. Only current restrictive authority
            # may close the original setting after this boundary.
            retry.outcome = "rejected"

    def _discharge_evidence(self) -> dict[str, dict]:
        cfg = self.cfg
        return {entity: {} for entity in (
            cfg.grid_export_limit, cfg.grid_import_limit, cfg.grid_import_power_sensor,
            cfg.ems_mode_select, cfg.demand_window_sensor, cfg.ha_control_switch,
        )}

    def _check_discharge_reports(self, retry: DischargeConfirmation, evidence: dict) -> None:
        self._check_discharge_owner(retry)
        cfg = self.cfg
        if not retry.in_time(asyncio.get_running_loop().time()):
            retry.outcome = "expired"
            return
        try:
            controls = self._discharge_evidence()
            current = (
                all(self._discharge_stamp(evidence.get(key) or {}, demand=key == cfg.demand_window_sensor)
                    is not None for key in controls)
                and evidence[cfg.ems_mode_select]["state"] == retry.ems
                and evidence[cfg.ha_control_switch]["state"] == "on"
                and evidence[cfg.demand_window_sensor]["state"] == ("on" if retry.demand else "off")
                and 0 <= float(evidence[cfg.grid_import_limit]["state"]) <= .011
                and float(evidence[cfg.grid_import_power_sensor]["state"]) == 0
            )
        except (KeyError, ValueError, TypeError, OverflowError):
            current = False
        if not current:
            retry.outcome = "rejected"
            return
        export = evidence[cfg.grid_export_limit]
        retry.observe(export.get("state"), self._discharge_stamp(export))

    async def _observe_discharge(self, retry: DischargeConfirmation) -> tuple | None:
        """Observe outside the operator lock. No writes, state publication or new requests."""
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout_at(retry.deadline):
                while retry.in_time(loop.time()):
                    self._check_discharge_owner(retry)
                    if retry.outcome != "pending":
                        return None
                    evidence = self._discharge_evidence()
                    owner, remote = await self._read_control_authority(evidence, remember_mode=False)
                    self._check_discharge_owner(retry)
                    if remote == "off" or (owner.available and owner.fresh and owner.value != self.cfg.automated_option):
                        raise _DischargeSuperseded
                    if not owner.available or not owner.fresh or remote != "on":
                        retry.outcome = "rejected"
                        return None
                    self._check_discharge_reports(retry, evidence)
                    if retry.outcome == "confirmed":
                        batch = await self._state_batch()
                        self._check_discharge_reports(retry, batch[1])
                        return batch
                    if retry.outcome != "pending":
                        return None
                    await asyncio.sleep(min(.3, max(0., retry.deadline - loop.time())))
        except _DischargeSuperseded:
            raise
        except TimeoutError:
            pass
        except Exception:
            logger.warning("Discharge confirmation read failed, retaining safety fallback")
            retry.outcome = "rejected"
            return None
        retry.outcome = "expired"
        return None

    async def _confirmation_authority(self, retry: DischargeConfirmation, evidence: dict):
        """Let a queued operator interrupt only a read, never a service call."""
        try:
            async with asyncio.timeout_at(retry.deadline):
                self._confirmation_read = asyncio.create_task(self._read_control_authority(evidence))
                return await self._confirmation_read
        except asyncio.CancelledError:
            if not asyncio.current_task().cancelling() and self._operator_epoch != retry.operator_epoch:
                raise _DischargeSuperseded from None
            raise
        finally:
            self._confirmation_read = None

    async def _wait_for_number_at_most(
        self,
        entity_id: str,
        maximum: float,
        *,
        timeout_s: float = 4.0,
        tolerance: float = 0.011,
    ) -> bool:
        # Automatic dispatch records the request after its authority refresh.
        # Deliberate discharge needs the intended target, while safety closure
        # and bounded PV corrections retain their separate upper-bound meaning.
        request = self._number_settlement_requests.get(entity_id)
        observed_after = request[1] if request is not None else None
        exact_target = bool(request is not None and request[2])
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while loop.time() < deadline:
            numeric_value, trusted = await self._read_trusted_live_number(
                entity_id, observed_after=observed_after,
            )
            accepted = bool(
                trusted
                and numeric_value is not None
                and numeric_value <= maximum + tolerance
                and (not exact_target or abs(numeric_value - maximum) <= tolerance)
            )
            if entity_id == self.cfg.grid_export_limit:
                self._msc_note_observation(
                    "export", maximum, observed_after,
                    self._msc_last_number_observation, accepted,
                )
            if accepted:
                return True
            await asyncio.sleep(0.3)
        return False

    @staticmethod
    def _grid_limit_is_observed(
        value: float,
        observed: Optional[bool],
    ) -> bool:
        try:
            numeric_value = float(value)
        except (TypeError, ValueError, OverflowError):
            return False
        # Missing provenance is never current actuator proof. Hand-built states
        # that intentionally model a live readback must opt in explicitly.
        return observed is True and math.isfinite(numeric_value) and numeric_value >= 0.0

    def _msc_diagnostic(self, method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return getattr(self._msc_settlement_evidence, method)(*args, **kwargs)
        except Exception:
            return None

    def _msc_note_observation(
        self, label: str, expected: Any, after: Optional[float],
        obj: Any, accepted: bool,
    ) -> None:
        try:
            now = datetime.now(timezone.utc)
            reason = "accepted" if accepted else "state_mismatch"
            if not isinstance(obj, dict):
                reason = "missing"
            elif str(obj.get("state", "")).strip().lower() in {"unknown", "unavailable", "none", ""}:
                reason = "unavailable"
            elif obj.get("_actuator_metadata_conflict"):
                reason = "metadata_conflict"
            else:
                reported = self._state_metadata_timestamp(obj)
                if reported is None:
                    reason = "invalid_timestamp"
                elif reported.timestamp() > now.timestamp() + 5.0:
                    reason = "future"
                elif not self._state_metadata_is_fresh(
                    obj, self.cfg.hvac_solar_data_max_age_seconds, observed_at=now,
                ):
                    reason = "stale"
                elif after is not None and reported.timestamp() <= after:
                    reason = "equal_request" if reported.timestamp() == after else "pre_request"
                elif not accepted and label == "export":
                    reason = "target_mismatch"
            self._msc_diagnostic(
                "record_observation", label, self._msc_diagnostic_phase,
                expected, after, obj, now.isoformat(), accepted, reason,
            )
        except Exception:
            pass

    def _msc_maintenance_identity(self) -> tuple:
        # Kept in process memory only; never serialize credential-bearing config.
        context = tuple(
            (name, getattr(self.cfg, name))
            for name in sorted(set(_CONFIG_EVIDENCE_IDENTITY_ATTRS))
        )
        digest = hashlib.sha256(json.dumps(context, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).digest()
        return (id(self.ha), self._msc_maintenance_generation, self._control_identity_activated_at, digest)

    def _retire_accepted_restrictive_settlement(self, *, require_close: bool = False) -> None:
        attempt = getattr(self, "_accepted_restrictive_settlement", None)
        self._accepted_restrictive_settlement = None
        self._accepted_restrictive_last_monotonic = None
        self._accepted_restrictive_recheck_at = None
        self._accepted_restrictive_phase_request = None
        if attempt is not None and require_close:
            self._msc_transition = _MscTransition(identity=())
            self._msc_baseline_established = False
            self._msc_maintenance_epoch = None

    def _accepted_restrictive_wait_seconds(self) -> Optional[float]:
        attempt = getattr(self, "_accepted_restrictive_settlement", None)
        if attempt is None:
            return None
        now = monotonic()
        if not math.isfinite(now):
            return 0.0
        recheck = getattr(self, "_accepted_restrictive_recheck_at", None)
        return max(0.0, min(1.0, attempt.deadline_monotonic - now,
                            (recheck - now) if recheck is not None else 1.0))

    def _accepted_restrictive_error(self, s: Optional[SolarState] = None) -> Optional[str]:
        attempt = getattr(self, "_accepted_restrictive_settlement", None)
        if attempt is None:
            return None
        now = monotonic()
        previous = self._accepted_restrictive_last_monotonic
        if not (math.isfinite(now) and math.isfinite(attempt.started_monotonic)
                and math.isfinite(attempt.deadline_monotonic)
                and attempt.deadline_monotonic == attempt.started_monotonic + 15.0
                and now >= attempt.started_monotonic
                and (previous is None or now >= previous)):
            return "accepted restrictive settlement monotonic clock invalid"
        if now >= attempt.deadline_monotonic:
            return "accepted restrictive settlement deadline expired"
        self._accepted_restrictive_last_monotonic = now
        if (attempt.purpose not in {"fallback", "ordinary_close", "ordinary_close_retry"}
            or attempt.identity != self._msc_maintenance_identity()
            or self._number_settlement_requests.get(self.cfg.grid_export_limit) != attempt.close_request
            or (attempt.purpose != "ordinary_close" and (
                attempt.transition is None or self._msc_transition is not attempt.transition
                or self._accepted_restrictive_phase_request != self._accepted_restrictive_phase_signature(attempt.transition)
            ))
            or (attempt.purpose == "ordinary_close" and self._msc_transition is not None)):
            return "accepted restrictive settlement request identity changed"
        if s is not None:
            if not (s.hvac_solar_inputs.live_snapshot
                    and getattr(s, "_msc_read_identity", None) == attempt.identity):
                return "accepted restrictive settlement reader identity changed"
            if (s.current_export_limit_observed
                and self._msc_report_is_current(s, ems=False, after=attempt.close_request[1])
                and s.current_export_limit > attempt.close_request[0] + .001):
                return "accepted restrictive settlement contradicted by export report"
            transition = attempt.transition
            if (transition is not None and transition.msc_requested_at is not None
                and s.ems_mode_observed and s.current_ems_mode != MODE_MAX_SELF
                and self._msc_report_is_current(s, ems=True, after=transition.msc_requested_at)):
                return "accepted restrictive settlement contradicted by EMS report"
        return None

    @staticmethod
    def _accepted_restrictive_phase_signature(transition: _MscTransition) -> tuple:
        return (transition.phase, transition.msc_requested_at, id(transition.msc_request_state),
                transition.msc_accepted, transition.close_requested_at, id(transition.close_request_state),
                transition.close_value, transition.close_accepted, transition.identity)

    def _accepted_restrictive_pending_result(self) -> _ActuatorApplicationResult:
        attempt = self._accepted_restrictive_settlement
        assert attempt is not None
        self._accepted_restrictive_recheck_at = min(monotonic() + 1.0, attempt.deadline_monotonic)
        return _ActuatorApplicationResult(
            succeeded=False, error=attempt.reason,
            fallback_attempted=attempt.purpose == "fallback",
            fallback_succeeded=False if attempt.purpose == "fallback" else None,
            restrictive_settlement_pending=True,
            restrictive_settlement_purpose=attempt.purpose,
            restrictive_settlement_cause=attempt.cause,
            restrictive_settlement_deadline_monotonic=attempt.deadline_monotonic,
        )

    async def _apply(
        self, s: SolarState, d: Decision,
    ) -> _ActuatorApplicationResult:
        # Consume prior proof before any await. Failure or cancellation leaves
        # the restrictive retirement intact and cannot orphan a live retry.
        prior, self._dump_anchor = self._dump_anchor, None
        recovery, self._dump_recovery = self._dump_recovery, None
        retry = self._admit_dump_retry(recovery, s, d)
        self._morning_pv_floor_continuation = None
        self._apply_morning_dump_retirement(d, s, retry=retry)
        if recovery is None and prior and d.trace_values.get("morning_dump_refill_retire_candidate"):
            recovery = self._start_dump_recovery(prior, s, d)
        closure_proven = bool(recovery and not retry and self._msc_transition_observed(s))
        self._msc_diagnostic("start")
        self._msc_diagnostic_phase = "primary"
        self._msc_diagnostic_context = {
            "runtime_signature": _RUNTIME_SIGNATURE,
            "phase_before": self._msc_transition.phase if self._msc_transition else "idle",
            "original_close_requested_at": self._msc_transition.close_requested_at if self._msc_transition else None,
            "original_msc_requested_at": self._msc_transition.msc_requested_at if self._msc_transition else None,
        }
        self._msc_last_number_observation = {}
        try:
            if retry:
                async with AsyncExitStack() as interrupted:
                    result = await self._apply_with_msc_proof(s, d, interrupted=interrupted)
                    interrupted.pop_all()
            else:
                result = await self._apply_with_msc_proof(s, d)
        except _DischargeSuperseded:
            self._msc_diagnostic("finish", "cancelled")
            raise
        except (Exception, asyncio.CancelledError) as exc:
            self._retire_accepted_restrictive_settlement(require_close=True)
            self._accepted_restrictive_retry = None
            self._retire_solar_physical_completion()
            self._msc_maintenance_epoch = None
            if self._msc_transition is not None:
                # Keep the unfinished object/barrier, but retire its permission.
                # The next application must establish a fresh request epoch.
                self._msc_transition.identity = ()
                self._msc_transition.close_accepted = False
                self._msc_transition.msc_accepted = False
            self._msc_diagnostic("finish", "cancelled" if isinstance(exc, asyncio.CancelledError) else "exception")
            raise
        if result.discharge_pending:
            self._msc_diagnostic("finish", "pending")
            return result
        if result.succeeded and not result.automatic_application_completed:
            self._accepted_restrictive_retry = None
        attempt = self._accepted_restrictive_settlement
        if attempt is not None:
            failure = self._accepted_restrictive_error(s)
            if failure is not None:
                self._retire_accepted_restrictive_settlement(require_close=True)
                # A deadline can be crossed by the final application await.
                # Re-enter only the existing restrictive hold, never leave an
                # earlier opening behind with its recheck timer retired.
                restricted = replace(d, ems_mode=MODE_MAX_SELF, export_limit=0.0,
                                     export_intent=EXPORT_BLOCKED, requires_verified_msc_before_export=False)
                await self._apply_with_msc_proof(s, restricted)
                result = _ActuatorApplicationResult(
                    succeeded=False, error=f"{attempt.reason}; {failure}",
                    fallback_attempted=attempt.purpose == "fallback",
                    fallback_succeeded=False if attempt.purpose == "fallback" else None,
                    restrictive_settlement_purpose=attempt.purpose,
                    restrictive_settlement_cause=attempt.cause,
                    restrictive_settlement_deadline_monotonic=attempt.deadline_monotonic,
                )
            elif result.transition_pending or result.restrictive_settlement_pending:
                result = self._accepted_restrictive_pending_result()
            else:
                self._retire_accepted_restrictive_settlement(require_close=not result.succeeded)
        if not (
            result.succeeded and result.automatic_application_completed
            and not result.fallback_attempted and not result.transition_pending
        ):
            self._retire_solar_physical_completion()
            self._msc_maintenance_epoch = None
        self._msc_diagnostic_context["phase_after"] = self._msc_transition.phase if self._msc_transition else "idle"
        self._msc_diagnostic("finish", "succeeded" if result.succeeded else "pending" if result.transition_pending or result.restrictive_settlement_pending else "failed")
        completed_automatic = (
            result.succeeded and result.automatic_application_completed
            and not result.fallback_attempted and not result.transition_pending
            and not result.restrictive_settlement_pending
        )
        if recovery:
            self._finish_dump_recovery(
                recovery, s, d, result, completed_automatic, closure_proven, retry,
            )
        if (
            completed_automatic and d.morning_dump_active and d.export_intent == BATTERY_EXPORT
            and d.trace_values.get("battery_export_final_owner") == "morning_dump"
            and d.ems_mode in DISCHARGE_MODES and d.export_limit > .01
        ):
            window = d.trace_values.get("morning_dump_application_window")
            if (self._morning_dump_window_current(window, datetime.now().timestamp())
                    and window[0] != self._morning_dump_retired_window_id
                    and window[0] != self._morning_dump_floor_retired_window_id):
                self._morning_dump_applied_window = window
                self._morning_pv_floor_continuation = ("morning_dump", window[0])
                self._dump_anchor = self._completed_dump_anchor(window, s, d)
        elif (
            completed_automatic and d.morning_slow_charge_active
            and d.trace_gates.get("morning_slow_genuinely_owns_charging")
            and d.trace_values.get("ess_charge_limit_owner") == "morning_slow"
            and d.ems_mode == MODE_MAX_SELF and d.import_limit <= 0.0
            and d.export_intent != BATTERY_EXPORT
        ):
            local_day = datetime.now(self._tz).date().isoformat()
            if d.trace_values.get("morning_slow_pv_forecast_target_day") == local_day:
                self._morning_pv_floor_continuation = ("morning_slow", local_day)
        return result

    async def _apply_with_msc_proof(
        self,
        s: SolarState,
        d: Decision,
        *,
        interrupted: AsyncExitStack | None = None,
    ) -> _ActuatorApplicationResult:
        cfg = self.cfg
        ha = self.ha
        application_failures: list[str] = []
        safe_export_close_kw = self._bound_grid_export_request_kw(s, 0.01)
        normal_charge_cap_kw, normal_discharge_cap_kw = self.get_power_caps_kw(s)
        safe_ess_discharge_close_kw = self._bound_ess_request_kw(
            0.01,
            normal_discharge_cap_kw,
        )
        normal_ess_charge_kw = self._bound_ess_request_kw(
            max(0.0, float(cfg.ess_charge_limit_value)),
            normal_charge_cap_kw,
        )
        normal_ess_discharge_kw = self._bound_ess_request_kw(
            max(0.0, float(cfg.ess_discharge_limit_value)),
            normal_discharge_cap_kw,
        )
        normal_grid_import_kw = min(
            max(0.0, float(cfg.cap_total_import)),
            _POWER_LIMIT_MAX_KW,
        )
        normal_pv_max_kw = min(
            max(0.0, float(cfg.pv_max_power_normal)),
            _POWER_LIMIT_MAX_KW,
        )
        # Independent PV safety ownership survives transition completion and
        # every application failure, including fallback before PV application.
        restrictive_pv_max_kw = None
        negative_price_curtailment_active = self._negative_price_curtailment_active(s)
        pv_safety_owner = d.standby_holdoff_active or negative_price_curtailment_active
        if (
            pv_safety_owner and math.isfinite(d.pv_max_power_limit)
            and 0.0 <= d.pv_max_power_limit < normal_pv_max_kw
        ):
            restrictive_pv_max_kw = d.pv_max_power_limit
            current_pv_max = s.current_pv_max_power_limit
            if (
                current_pv_max is not None and math.isfinite(current_pv_max)
                and current_pv_max >= 0.0
            ):
                restrictive_pv_max_kw = min(restrictive_pv_max_kw, current_pv_max)

        authority_revoked = False
        had_automated_authority = False
        last_mode_requested_at: Optional[float] = None
        application_identity = self._msc_maintenance_identity()
        operator_epoch = self._operator_epoch
        dump_retry = d._dump_retry[0] if getattr(d, "_dump_retry_admitted", False) else None
        dump_evidence = (cfg.grid_import_limit, cfg.demand_window_sensor, cfg.sun_entity)
        resume = self._discharge_resume
        confirming = resume is not None
        export_started = None
        accepted_budget = self._accepted_restrictive_settlement
        accepted_budget_last = monotonic()

        def _accepted_budget_current() -> bool:
            nonlocal accepted_budget_last
            if accepted_budget is None:
                return True
            now = monotonic()
            current = bool(
                math.isfinite(now) and math.isfinite(accepted_budget_last)
                and accepted_budget.started_monotonic <= accepted_budget_last <= now
                and now < accepted_budget.deadline_monotonic
                and self._msc_maintenance_identity() == accepted_budget.identity
            )
            if current:
                accepted_budget_last = now
            return current
        application_solar_relief = self._solar_relief
        application_solar_context = application_solar_relief.trajectory_context
        self._solar_completion_msc_high_water = None
        maintenance_epoch: Optional[_MscMaintenanceEpoch] = None
        maintenance_key: Optional[tuple] = None
        initialize_export_anchor = False

        def _pending_reader_current() -> bool:
            return bool(
                s.hvac_solar_inputs.live_snapshot
                and getattr(s, "_msc_read_identity", None) == application_identity
                and self._msc_maintenance_identity() == application_identity
            )

        if self._msc_transition is not None and self._msc_transition.identity is not None:
            pending = self._msc_transition
            close_request_changed = bool(
                pending.close_accepted
                and self._number_settlement_requests.get(cfg.grid_export_limit)
                != (pending.close_value, pending.close_requested_at, False)
            )
            if (not _pending_reader_current() or pending.identity != application_identity
                or close_request_changed):
                # Retain the barrier, never proof from a retired source epoch.
                # Even a currently closed setting needs a new correlated close.
                self._msc_transition = _MscTransition(close_request_state=s)
        elif self._msc_transition is not None and _pending_reader_current():
            # Config invalidation also retains a barrier without request proof.
            # Carry only the scheduling origin of a completed Boost. No proof
            # or request from the discharge placeholder survives this reset.
            self._msc_transition = _MscTransition(
                close_request_state=s, boost_origin=self._msc_transition.boost_origin,
            )

        def _maintenance_current() -> bool:
            epoch = maintenance_epoch
            return bool(
                epoch is not None and self._msc_maintenance_epoch is epoch
                and self._msc_transition is None
                and self._msc_baseline_established
                and self._msc_maintenance_identity() == application_identity == epoch.identity
                and maintenance_key == (
                    epoch.identity, epoch.target_kw, epoch.msc_requested_at,
                    epoch.export_requested_at, epoch.export_exact,
                )
                and self._number_settlement_requests.get(cfg.grid_export_limit)
                == (epoch.target_kw, epoch.export_requested_at, epoch.export_exact)
            )

        def _maintenance_evidence_current(evidence: dict[str, dict[str, Any]]) -> bool:
            if not _maintenance_current():
                return False
            epoch = maintenance_epoch
            ems_obj = evidence.get(cfg.ems_mode_select, {})
            export_obj = evidence.get(cfg.grid_export_limit, {})
            ems_ok = _msc_matches(ems_obj, epoch.msc_requested_at)
            export_ok = _number_matches(export_obj, epoch.target_kw, epoch.export_requested_at, exact=True)
            if not (ems_ok and export_ok):
                self._msc_note_observation("msc", MODE_MAX_SELF, epoch.msc_requested_at, ems_obj, ems_ok)
                self._msc_note_observation("export", epoch.target_kw, epoch.export_requested_at, export_obj, export_ok)
                return False
            ems_ts = self._state_metadata_timestamp(ems_obj).timestamp()
            export_ts = self._state_metadata_timestamp(export_obj).timestamp()
            now_ts = datetime.now(timezone.utc).timestamp()
            if not (
                abs(float(export_obj['state']) - epoch.target_kw) <= 0.001
                and ems_ts <= now_ts and export_ts <= now_ts
                and (epoch.last_checked_at is None or now_ts >= epoch.last_checked_at)
                and (epoch.last_ems_reported_at is None or ems_ts >= epoch.last_ems_reported_at)
                and (epoch.last_export_reported_at is None or export_ts >= epoch.last_export_reported_at)
            ):
                reason = (
                    "future" if ems_ts > now_ts or export_ts > now_ts else
                    "clock_regression" if epoch.last_checked_at is not None and now_ts < epoch.last_checked_at else
                    "target_mismatch" if abs(float(export_obj['state']) - epoch.target_kw) > 0.001 else
                    "report_regression"
                )
                self._msc_diagnostic_context["maintenance_rejection"] = reason
                for label, expected, boundary, obj in (
                    ("msc", MODE_MAX_SELF, epoch.msc_requested_at, ems_obj),
                    ("export", epoch.target_kw, epoch.export_requested_at, export_obj),
                ):
                    self._msc_diagnostic("record_observation", label, "maintenance", expected, boundary,
                                         obj, datetime.now(timezone.utc).isoformat(), False, reason)
                return False
            self._msc_note_observation("msc", MODE_MAX_SELF, epoch.msc_requested_at, ems_obj, True)
            self._msc_note_observation("export", epoch.target_kw, epoch.export_requested_at, export_obj, True)
            epoch.last_ems_reported_at = ems_ts
            epoch.last_export_reported_at = export_ts
            epoch.last_checked_at = now_ts
            return True
        reused_msc_epoch: Optional[_MscTransition] = None
        reused_close_requested_at: Optional[float] = None
        reused_msc_requested_at: Optional[float] = None
        reused_export_request: Optional[tuple] = None

        def _reused_msc_epoch_current() -> bool:
            return bool(
                reused_msc_epoch is not None
                and self._msc_transition is reused_msc_epoch
                and reused_msc_epoch.phase == "msc"
                and reused_msc_epoch.close_requested_at == reused_close_requested_at
                and reused_msc_epoch.msc_requested_at == reused_msc_requested_at
                and ((reused_msc_epoch.identity is None and not s.hvac_solar_inputs.live_snapshot) or (
                    reused_msc_epoch.identity is not None and _pending_reader_current() and reused_msc_epoch.identity == application_identity
                    and reused_msc_epoch.msc_accepted
                    and (reused_close_requested_at is None or reused_msc_epoch.close_accepted)
                    and (reused_export_request is None and reused_close_requested_at is None
                         or self._number_settlement_requests.get(cfg.grid_export_limit) == (
                             reused_export_request if reused_export_request is not None
                             else (reused_msc_epoch.close_value, reused_close_requested_at, False)
                         ))
                ))
            )

        def _authority_paused(*, fallback_attempted: bool = False) -> _ActuatorApplicationResult:
            self._retire_accepted_restrictive_settlement(require_close=True)
            self._accepted_restrictive_retry = None
            if self._msc_transition is not None:
                self._msc_transition.identity = ()
                self._msc_transition.close_accepted = False
                self._msc_transition.msc_accepted = False
            self._msc_baseline_established = False
            self._msc_maintenance_epoch = None
            self._clear_solar_physical_relief(d, "control_authority_lost")
            self._clear_morning_slow_physical_relief()
            return _ActuatorApplicationResult(
                succeeded=False, error="current Automated ownership or Remote EMS ON is unverified",
                fallback_attempted=fallback_attempted,
                fallback_succeeded=False if fallback_attempted else None,
            )

        async def _authority_permits(
            *, restrictive: bool = False,
            evidence: Optional[dict[str, dict[str, Any]]] = None,
        ) -> bool:
            nonlocal authority_revoked, had_automated_authority
            if confirming:
                self._check_discharge_owner(resume)
                joint = self._discharge_evidence()
                joint.update(evidence or {})
                try:
                    ownership, remote = await self._confirmation_authority(resume, joint)
                except TimeoutError:
                    resume.outcome = "expired"
                    return False
                self._check_discharge_reports(resume, joint)
                if resume.outcome != "confirmed":
                    return False
                if evidence:
                    for key in evidence:
                        evidence[key] = joint[key]
            else:
                ownership, remote = await self._read_control_authority(evidence)
            if resume is not None and self._operator_epoch != resume.operator_epoch:
                raise _DischargeSuperseded
            observed = bool(ownership.available and ownership.fresh)
            automated = bool(
                observed and ownership.value == cfg.automated_option
                and not self._manual_mode_override
            )
            if not automated or remote != "on":
                authority_revoked = True
                self._reset_evening_boost_reentry("dispatch_authority_lost")
                self._reset_solar_reentry("dispatch_authority_lost")
            if automated and remote == "on" and not authority_revoked:
                had_automated_authority = True
                return True
            # Unknown is not confirmed Manual/Force. Only already-owned safety
            # restrictions may continue, with current control capability and no
            # credible operator takeover, including one remembered before loss.
            operator_mode = self._manual_mode_override or self._last_observed_control_mode
            if self._last_state and self._last_state.sigenergy_mode != cfg.automated_option:
                operator_mode = operator_mode or self._last_state.sigenergy_mode
            return bool(
                restrictive and had_automated_authority and remote == "on"
                and not (observed and ownership.value != cfg.automated_option)
                and operator_mode in {None, "", cfg.automated_option}
            )

        def _number_matches(obj: dict[str, Any], value: float, after: Optional[float], *, exact: bool) -> bool:
            try:
                current = float(obj.get("state"))
            except (TypeError, ValueError, OverflowError):
                return False
            reported = self._state_metadata_timestamp(obj)
            return bool(
                math.isfinite(current) and current >= 0.0
                and (abs(current - value) <= 0.011 if exact else current <= value + 0.001)
                and reported is not None and (after is None or reported.timestamp() > after)
                and self._state_metadata_is_fresh(
                    obj, cfg.hvac_solar_data_max_age_seconds, observed_at=datetime.now(timezone.utc),
                )
            )

        def _msc_matches(obj: dict[str, Any], after: Optional[float]) -> bool:
            reported = self._state_metadata_timestamp(obj)
            matched = bool(
                obj.get("state") == MODE_MAX_SELF and reported is not None
                and (after is None or reported.timestamp() > after)
                and self._state_metadata_is_fresh(
                    obj, cfg.hvac_solar_data_max_age_seconds, observed_at=datetime.now(timezone.utc),
                )
            )
            if matched:
                self._record_solar_completion_msc_report(obj)
            return matched

        normal_import_blocked_at_dispatch = False

        async def _automatic_number(
            entity: str, value: float, *, restrictive: bool = False, exact: bool = False,
            recovery: Optional[tuple[float, float]] = None,
            recovery_budget_current: Optional[Callable[[], bool]] = None,
        ) -> bool:
            nonlocal reused_export_request, normal_import_blocked_at_dispatch, export_started
            evidence: dict[str, dict[str, Any]] = {}
            positive_grid_import = entity == cfg.grid_import_limit and value > 0.011
            if recovery is not None or (entity == cfg.grid_export_limit and value > 0.011 and d.requires_verified_msc_before_export):
                evidence[cfg.ems_mode_select] = {}
                evidence[cfg.grid_export_limit] = {}
            if maintenance_epoch is not None and recovery is None and not restrictive:
                evidence[cfg.ems_mode_select] = {}
                evidence[cfg.grid_export_limit] = {}
            if positive_grid_import:
                evidence[cfg.demand_window_sensor] = {}
            # Fallback restores house-serving capability under MSC, using its
            # separate recovery proof rather than the original export target.
            battery_discharge_capability = bool(
                recovery is None
                and entity == cfg.ess_max_discharging_limit and value > 0.011
                and d.export_intent == BATTERY_EXPORT
            )
            if battery_discharge_capability:
                evidence[cfg.grid_export_limit] = {}
            retry_write = bool(
                dump_retry and not restrictive and recovery is None and value > .011
                and (entity == cfg.grid_export_limit or battery_discharge_capability)
            )
            if retry_write:
                evidence.update({key: {} for key in dump_evidence})
            if not await _authority_permits(restrictive=restrictive, evidence=evidence):
                return False
            if self._accepted_restrictive_error() is not None or (not restrictive and not _accepted_budget_current()):
                return False
            if (
                maintenance_epoch is not None and recovery is None and not restrictive
                and not _maintenance_evidence_current(evidence)
            ):
                return False
            if (
                initialize_export_anchor and recovery is None
                and entity == cfg.grid_export_limit and value > 0.011
                and not restrictive
            ):
                current = evidence.get(cfg.grid_export_limit, {})
                if not (
                    self._msc_transition is None
                    and self._msc_maintenance_identity() == application_identity
                    and _number_matches(current, value, None, exact=True)
                    and abs(float(current['state']) - value) <= 0.001
                ):
                    return False
            if positive_grid_import:
                # A late Demand Window veto requires a close under refreshed
                # restrictive authority, including any operator takeover.
                current_demand = evidence.get(cfg.demand_window_sensor)
                if not (
                    isinstance(current_demand, dict)
                    and str(current_demand.get("state", "")).strip().lower() == "off"
                    and self._state_metadata_is_fresh(
                        current_demand, _DEMAND_WINDOW_MAX_AGE_SECONDS,
                        observed_at=datetime.now(timezone.utc),
                    )
                ):
                    if recovery is None:
                        normal_import_blocked_at_dispatch = True
                        d.trace_gates["demand_window_import_dispatch_blocked"] = True
                        return False
                    return await _automatic_number(
                        cfg.grid_import_limit, 0.01, restrictive=True,
                    )
            if (
                not restrictive and recovery is None
                and entity == cfg.grid_export_limit and value > 0.011
                and not self._solar_reentry_dispatch_current(s, d, charge=False)
            ):
                self._solar_budget_reentry.reset("qualification_expired_during_dispatch")
                return False
            if (
                recovery is None and not restrictive
                and d.trace_gates.get("evening_boost_reentry_allowed")
                and (entity == cfg.grid_export_limit or battery_discharge_capability)
                and value > 0.011
                and not self._evening_boost_reentry_dispatch_current(s, d)
            ):
                self._reset_evening_boost_reentry("admission_expired_during_dispatch")
                return False
            if (
                not restrictive and recovery is None
                and d.trace_gates.get("solar_surplus_dip_hold_active")
                and not self._solar_dip_dispatch_current(s)
            ):
                self._solar_dip_proof = None
                d.trace_gates["solar_surplus_dip_dispatch_rejected"] = True
                return False
            if (
                not restrictive and recovery is None and entity == cfg.grid_export_limit
                and value > 0.011 and d.trace_gates.get("solar_surplus_dip_hold_active")
            ):
                # The existing joint authority read may reveal an independent
                # close/reduction that happened after the decision snapshot.
                # Holding permission can lower a live ceiling, never reopen it.
                current = evidence.get(cfg.grid_export_limit, {})
                reported = self._state_metadata_timestamp(current)
                try:
                    current_kw = float(current.get("state"))
                except (TypeError, ValueError, OverflowError):
                    current_kw = math.nan
                if not (
                    math.isfinite(current_kw) and current_kw > 0.011
                    and current_kw >= value - 0.001
                    and not current.get("_control_mode_metadata_conflict")
                    and reported is not None
                    and 0.0 <= datetime.now(timezone.utc).timestamp() - reported.timestamp()
                    <= cfg.hvac_solar_data_max_age_seconds
                ):
                    self._solar_dip_proof = None
                    d.trace_gates["solar_surplus_dip_dispatch_rejected"] = True
                    return False
            if recovery is not None:
                if not (
                    _msc_matches(evidence[cfg.ems_mode_select], recovery[1])
                    and _number_matches(evidence[cfg.grid_export_limit], safe_export_close_kw, recovery[0], exact=False)
                ):
                    return False
            elif cfg.ems_mode_select in evidence:
                # This joint authority/readback await must not turn a replaced
                # or changed transition into permission under the old proof.
                if reused_msc_epoch is not None and not _reused_msc_epoch_current():
                    return False
                if not _msc_matches(evidence[cfg.ems_mode_select], last_mode_requested_at):
                    return False
                if self._msc_transition is not None and not _number_matches(
                    evidence[cfg.grid_export_limit], safe_export_close_kw,
                    self._msc_transition.close_requested_at, exact=False,
                ):
                    return False
            if battery_discharge_capability:
                request = self._number_settlement_requests.get(cfg.grid_export_limit)
                intended = self._bound_grid_export_request_kw(s, d.export_limit)
                after = request[1] if request is not None and abs(request[0] - intended) <= 0.001 else None
                if not _number_matches(evidence[cfg.grid_export_limit], intended, after, exact=True):
                    return False
            if (
                maintenance_epoch is not None and recovery is None
                and entity == cfg.ess_max_charging_limit
            ):
                # The added joint read is an await: refresh charging ownership
                # after it, before dispatching a previously selected cap.
                self._recheck_solar_charge_authority(s, d, datetime.now(timezone.utc).timestamp())
                self._recheck_morning_slow_physical_authority(s, d, datetime.now(timezone.utc).timestamp())
                if (
                    not self._solar_reentry_dispatch_current(s, d, charge=False)
                    or (d.trace_gates.get("solar_surplus_dip_hold_active") and not self._solar_dip_dispatch_current(s))
                    or abs(value - self._bound_ess_request_kw(d.ess_charge_limit, self.get_power_caps_kw(s)[0])) > 0.001
                ):
                    return False
            # Check the first-cycle budget after the final read and any
            # independent Demand Window safety close, before recording a write.
            if recovery_budget_current is not None and not recovery_budget_current():
                return False
            if retry_write and not self._dump_dispatch_current(s, dump_retry, evidence):
                return False
            requested_at = datetime.now(timezone.utc).timestamp()
            if entity == cfg.grid_export_limit and exact:
                export_started = asyncio.get_running_loop().time()
            self._number_settlement_requests[entity] = (value, requested_at, exact)
            if entity == cfg.grid_export_limit and value > 0.011 and reused_msc_epoch is not None:
                reused_export_request = (value, requested_at, exact)
            close_transition = None
            if entity == cfg.grid_export_limit and value <= 0.011 and self._msc_transition is not None:
                close_transition = self._msc_transition
                close_transition.close_requested_at = requested_at
                close_transition.close_request_state = s
                close_transition.close_accepted = False
                close_transition.close_value = value
                close_transition.identity = application_identity if _pending_reader_current() else None
            try:
                result = await ha.set_number(entity, value)
            except (Exception, asyncio.CancelledError) as exc:
                if entity == cfg.grid_export_limit:
                    self._msc_diagnostic("record_request", "export", self._msc_diagnostic_phase, value, requested_at,
                                         "cancelled" if isinstance(exc, asyncio.CancelledError) else "exception")
                raise
            if entity == cfg.grid_export_limit:
                self._msc_diagnostic("record_request", "export", self._msc_diagnostic_phase, value, requested_at, result)
                if self._number_settlement_requests.get(entity) != (value, requested_at, exact):
                    return False
            if close_transition is not None and close_transition.identity is not None:
                if not (
                    _pending_reader_current() and self._msc_transition is close_transition
                    and close_transition.close_requested_at == requested_at
                ):
                    return False
                close_transition.close_accepted = result is True
            if self._accepted_restrictive_error() is not None or (not restrictive and not _accepted_budget_current()):
                return False
            return result

        async def _automatic_charge(value: float) -> bool:
            if (confirming or maintenance_epoch is not None or accepted_budget is not None
                or self._accepted_restrictive_settlement is not None):
                return await _automatic_number(
                    cfg.ess_max_charging_limit, value, restrictive=value <= 0.011,
                )
            return await ha.set_number(cfg.ess_max_charging_limit, value)

        async def _automatic_mode(mode: str, *, restrictive: bool = False) -> bool:
            nonlocal last_mode_requested_at
            evidence = {cfg.grid_export_limit: {}} if mode in DISCHARGE_MODES else {}
            if dump_retry and mode in DISCHARGE_MODES:
                evidence.update({key: {} for key in dump_evidence})
            if not await _authority_permits(restrictive=restrictive, evidence=evidence):
                return False
            if dump_retry and mode in DISCHARGE_MODES and not self._dump_dispatch_current(s, dump_retry, evidence):
                return False
            if self._accepted_restrictive_error() is not None or (not restrictive and not _accepted_budget_current()):
                return False
            if (
                mode in DISCHARGE_MODES
                and d.trace_gates.get("evening_boost_reentry_allowed")
                and not self._evening_boost_reentry_dispatch_current(s, d)
            ):
                self._reset_evening_boost_reentry("admission_expired_before_discharge")
                return False
            if evidence:
                request = self._number_settlement_requests.get(cfg.grid_export_limit)
                if request is None or not _number_matches(
                    evidence[cfg.grid_export_limit], request[0], request[1], exact=True,
                ):
                    return False
            self._msc_maintenance_epoch = None
            last_mode_requested_at = datetime.now(timezone.utc).timestamp()
            mode_transition = None
            if mode == MODE_MAX_SELF and self._msc_transition is not None:
                mode_transition = self._msc_transition
                mode_transition.msc_requested_at = last_mode_requested_at
                mode_transition.msc_request_state = s
                mode_transition.msc_accepted = False
                mode_transition.identity = application_identity if _pending_reader_current() else None
                if self._accepted_restrictive_settlement is not None:
                    self._accepted_restrictive_phase_request = self._accepted_restrictive_phase_signature(mode_transition)
            try:
                result = await ha.select_option(cfg.ems_mode_select, mode)
            except (Exception, asyncio.CancelledError) as exc:
                self._msc_diagnostic("record_request", "msc", self._msc_diagnostic_phase, mode, last_mode_requested_at,
                                     "cancelled" if isinstance(exc, asyncio.CancelledError) else "exception")
                raise
            self._msc_diagnostic("record_request", "msc", self._msc_diagnostic_phase, mode, last_mode_requested_at, result)
            if mode_transition is not None and mode_transition.identity is not None:
                if not (
                    _pending_reader_current() and self._msc_transition is mode_transition
                    and mode_transition.msc_requested_at == last_mode_requested_at
                ):
                    return False
                mode_transition.msc_accepted = result is True
                if self._accepted_restrictive_settlement is not None:
                    self._accepted_restrictive_phase_request = self._accepted_restrictive_phase_signature(mode_transition)
            if self._accepted_restrictive_error() is not None or (not restrictive and not _accepted_budget_current()):
                return False
            return result

        async def _independent_restrictions() -> list[str]:
            requests = [("grid import safety close", cfg.grid_import_limit, 0.01)]
            ess_discharge_limit = d.ess_discharge_limit
            pv_max_limit = restrictive_pv_max_kw
            if normal_import_blocked_at_dispatch and negative_price_curtailment_active:
                # The late veto supersedes the snapshot's economic curtailment.
                # Only independently restrictive values can be written this cycle.
                ess_discharge_limit = self._desired_ess_discharge_limit(
                    s,
                    d.standby_holdoff_active,
                    d.export_intent == BATTERY_EXPORT
                    and d.trace_values.get("battery_export_owner") == "positive_fit_override",
                    d.evening_export_boost_active,
                    allow_negative_price_curtailment=False,
                )
                if not d.standby_holdoff_active:
                    pv_max_limit = None
            if (
                cfg.ess_max_charging_limit and d.ess_charge_limit <= 0.011
                and d.trace_values.get("ess_charge_limit_owner") != "solar_surplus"
            ):
                requests.append(("ESS charge safety restriction", cfg.ess_max_charging_limit,
                                 max(0.0, d.ess_charge_limit)))
            if cfg.ess_max_discharging_limit and ess_discharge_limit <= 0.011:
                requests.append(("ESS discharge safety restriction", cfg.ess_max_discharging_limit,
                                 max(0.0, ess_discharge_limit)))
            if pv_max_limit is not None:
                requests.append(("PV MAX safety restriction", cfg.pv_max_power_limit, pv_max_limit))
            failures = []
            for label, entity, value in requests:
                try:
                    if await _automatic_number(entity, value, restrictive=True) is not True:
                        failures.append(f"{label} returned failure")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failures.append(f"{label} raised {type(exc).__name__}: {exc}")
            return failures

        async def _begin_accepted_settlement(
            purpose: str, cause: str, reason: str, started: float, *, close_phase_retry: bool = False,
            expected_request: Optional[tuple] = None, expected_msc_boundary: Optional[float] = None,
        ) -> Optional[_ActuatorApplicationResult]:
            request = self._number_settlement_requests.get(cfg.grid_export_limit)
            transition = self._msc_transition if purpose != "ordinary_close" else None
            if not (request is not None and _pending_reader_current()
                    and math.isfinite(started)
                    and (transition is None if purpose == "ordinary_close" else
                         transition is not None and transition.identity == application_identity
                         and transition.close_accepted
                         and (transition.msc_accepted or close_phase_retry and transition.phase == "close"))):
                return None
            if expected_request is not None and request != expected_request:
                return None
            if expected_msc_boundary is not None and (
                transition is None or transition.msc_requested_at != expected_msc_boundary
            ):
                return None
            signature = self._accepted_restrictive_phase_signature(transition) if transition is not None else None
            # Use current control evidence, never the diagnostic observation sink.
            current = await self._read_state()
            if not await _authority_permits():
                return None
            if (self._number_settlement_requests.get(cfg.grid_export_limit) != request
                or transition is not None and (
                    self._msc_transition is not transition
                    or self._accepted_restrictive_phase_signature(transition) != signature
                )):
                return None
            self._accepted_restrictive_settlement = _AcceptedRestrictiveSettlement(
                purpose, cause, reason, application_identity, request, transition,
                started, started + 15.0,
            )
            self._accepted_restrictive_last_monotonic = started
            self._accepted_restrictive_phase_request = (
                self._accepted_restrictive_phase_signature(transition) if transition is not None else None
            )
            failure = self._accepted_restrictive_error(current)
            if failure is not None:
                self._retire_accepted_restrictive_settlement(require_close=True)
                return None
            return self._accepted_restrictive_pending_result()

        async def _safe_fallback(
            reason: str, *, accepted_settlement_cause: Optional[str] = None,
        ) -> _ActuatorApplicationResult:
            nonlocal confirming
            confirming = False
            if resume is not None:
                if resume.outcome == "confirmed":
                    resume.outcome = "rejected"
                d.trace_values["discharge_confirmation"] = resume.outcome
            previous_attempt = self._accepted_restrictive_settlement or accepted_budget
            if previous_attempt is not None:
                reason = f"{previous_attempt.reason}; {reason}"
            self._retire_accepted_restrictive_settlement()
            self._accepted_restrictive_retry = None
            if not await _authority_permits(restrictive=True):
                return _authority_paused()
            # Fallback owns its existing emergency sequence. Its service results
            # must not discharge the later automatic export-reopening barrier.
            self._msc_baseline_established = False
            self._msc_maintenance_epoch = None
            self._msc_transition = _MscTransition()
            self._clear_solar_physical_relief(d, "actuator_fallback")
            self._clear_morning_slow_physical_relief()
            self._reset_solar_reentry("actuator_fallback")
            self._msc_diagnostic_phase = "fallback"
            log_fallback = logger.warning if accepted_settlement_cause else logger.error
            log_fallback("Entering safe fallback: %s", reason)
            fallback_failures: list[str] = []
            observation_missing: list[str] = []

            async def _attempt(label: str, request: Any) -> bool:
                try:
                    result = await request()
                    if result is not True:
                        fallback_failures.append(f"{label} returned failure")
                        return False
                    return True
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    fallback_failures.append(
                        f"{label} raised {type(exc).__name__}: {exc}"
                    )
                    return False

            async def _observe(label: str, observation: Any) -> bool:
                try:
                    observed = bool(await observation())
                    if not observed:
                        observation_missing.append(f"{label} was not observed")
                    return observed
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    fallback_failures.append(
                        f"{label} raised {type(exc).__name__}: {exc}"
                    )
                    return False

            restrictive_started = monotonic()
            await _attempt(
                "grid export safety close",
                lambda: _automatic_number(cfg.grid_export_limit, safe_export_close_kw, restrictive=True),
            )
            export_request = self._number_settlement_requests.get(cfg.grid_export_limit)
            export_requested_at = export_request[1] if export_request else None
            await _attempt(
                "Maximum Self Consumption fallback",
                lambda: _automatic_mode(MODE_MAX_SELF, restrictive=True),
            )
            msc_requested_at = last_mode_requested_at
            independent_import_blocked = bool(
                resume is not None or s.demand_window_active or not s.demand_window_observed
                or d.standby_holdoff_active
                or d.morning_dump_active
            )
            if independent_import_blocked:
                await _attempt(
                    "independent grid import safety close",
                    lambda: _automatic_number(cfg.grid_import_limit, 0.01, restrictive=True),
                )
            if (
                cfg.ess_max_charging_limit and d.ess_charge_limit <= 0.011
                and d.trace_values.get("ess_charge_limit_owner") != "solar_surplus"
            ):
                await _attempt(
                    "ESS charge safety restriction",
                    lambda: _automatic_number(cfg.ess_max_charging_limit, max(0.0, d.ess_charge_limit), restrictive=True),
                )
            if cfg.ess_max_discharging_limit:
                await _attempt(
                    "ESS discharge safety clamp",
                    lambda: _automatic_number(
                        cfg.ess_max_discharging_limit,
                        safe_ess_discharge_close_kw,
                        restrictive=True,
                    ),
                )
            if restrictive_pv_max_kw is not None:
                await _attempt(
                    "PV MAX safety restriction",
                    lambda: _automatic_number(cfg.pv_max_power_limit, restrictive_pv_max_kw, restrictive=True),
                )

            export_close_observed = await _observe(
                "grid export safety close settlement",
                lambda: self._wait_for_number_at_most(
                    cfg.grid_export_limit,
                    safe_export_close_kw,
                    timeout_s=3.0,
                    tolerance=0.001,
                ),
            )
            msc_observed = await _observe(
                "Maximum Self Consumption settlement",
                lambda: self._wait_for_exact_entity_state(
                    cfg.ems_mode_select,
                    MODE_MAX_SELF,
                    timeout_s=3.0,
                    observed_after=msc_requested_at,
                ),
            )
            safe_recovery_observed = bool(
                export_close_observed and msc_observed
                and export_requested_at is not None and msc_requested_at is not None
            )

            def _recovery_budget_current() -> bool:
                if not accepted_settlement_cause:
                    return True
                now = monotonic()
                return (
                    math.isfinite(now) and math.isfinite(restrictive_started)
                    and restrictive_started <= now < restrictive_started + 15.0
                )

            async def _recovery_number(entity: str, value: float) -> bool:
                # Settlement can be superseded while awaiting another report or
                # authority refresh. Recheck both immediately before recovery.
                if export_requested_at is None or msc_requested_at is None or not _recovery_budget_current():
                    return False
                result = await _automatic_number(
                    entity, value, recovery=(export_requested_at, msc_requested_at),
                    recovery_budget_current=_recovery_budget_current,
                )
                return result is True and _recovery_budget_current()

            if safe_recovery_observed:
                # Settlement permits recovery only within limits still owned
                # independently of this fallback's temporary safety clamp.
                if not _recovery_budget_current():
                    fallback_failures.append("accepted restrictive settlement deadline expired")
                    safe_recovery_observed = False
                if safe_recovery_observed and not independent_import_blocked:
                    await _attempt(
                        "Automated grid import recovery or safety close",
                        lambda: _recovery_number(
                            cfg.grid_import_limit,
                            normal_grid_import_kw,
                        ),
                    )
                if safe_recovery_observed and cfg.ess_max_charging_limit:
                    await _attempt(
                        "normal Automated ESS charge capability",
                        lambda: _recovery_number(
                            cfg.ess_max_charging_limit,
                            normal_ess_charge_kw
                            if d.trace_values.get("ess_charge_limit_owner") == "solar_surplus"
                            else min(normal_ess_charge_kw, max(0.0, d.ess_charge_limit)),
                        ),
                    )
                if safe_recovery_observed and cfg.ess_max_discharging_limit:
                    await _attempt(
                        "normal Automated ESS discharge capability",
                        lambda: _recovery_number(
                            cfg.ess_max_discharging_limit,
                            min(normal_ess_discharge_kw, max(0.0, d.ess_discharge_limit)),
                        ),
                    )
                if safe_recovery_observed and restrictive_pv_max_kw is None:
                    await _attempt(
                        "normal Automated PV MAX capability",
                        lambda: _recovery_number(cfg.pv_max_power_limit, normal_pv_max_kw),
                    )

            if accepted_settlement_cause and observation_missing and not fallback_failures:
                pending = await _begin_accepted_settlement(
                    "fallback", accepted_settlement_cause,
                    f"{reason}; awaiting accepted restrictive recovery: {'; '.join(observation_missing)}",
                    restrictive_started,
                    expected_request=export_request, expected_msc_boundary=msc_requested_at,
                )
                if pending is not None:
                    return pending
            fallback_failures.extend(observation_missing)
            if fallback_failures:
                fallback_detail = "; ".join(fallback_failures)
                logger.error("Safe fallback incomplete: %s", fallback_detail)
                error = f"{reason}; safe fallback incomplete: {fallback_detail}"
            else:
                error = (
                    f"{reason}; safe fallback recovery was observed and independently "
                    "permitted Automated house-serving capability was requested"
                )
            return _ActuatorApplicationResult(
                succeeded=False,
                error=error,
                fallback_attempted=True,
                fallback_succeeded=(
                    safe_recovery_observed and not fallback_failures
                ),
                restrictive_settlement_purpose=previous_attempt.purpose if previous_attempt else None,
                restrictive_settlement_cause=previous_attempt.cause if previous_attempt else None,
                restrictive_settlement_deadline_monotonic=previous_attempt.deadline_monotonic if previous_attempt else None,
            )

        async def _hold_msc_transition() -> _ActuatorApplicationResult:
            self._clear_solar_physical_relief(d, "msc_transition_pending")
            self._clear_morning_slow_physical_relief()
            self._msc_baseline_established = False
            self._msc_maintenance_epoch = None
            transition = self._msc_transition
            assert transition is not None
            self._msc_diagnostic_phase = transition.phase
            observations = getattr(s, "_msc_pending_observations", {})
            self._msc_note_observation("export", safe_export_close_kw, transition.close_requested_at,
                                       observations.get("export"), self._msc_export_closed(s))
            self._msc_note_observation(
                "msc", MODE_MAX_SELF, transition.msc_requested_at, observations.get("msc"),
                self._msc_exact_observed(s)
                and self._msc_report_is_current(s, ems=True, after=transition.msc_requested_at),
            )
            retained_epoch = bool(
                transition.identity == application_identity and _pending_reader_current()
            )

            def _pending_request_recent(after: Optional[float]) -> bool:
                # Omission is bounded by the existing actuator-report freshness
                # horizon. Expiry requires a real dispatch and latest boundary;
                # a service acceptance cannot suppress retries indefinitely.
                return bool(
                    after is not None
                    and 0.0 <= datetime.now(timezone.utc).timestamp() - after
                    < cfg.hvac_solar_data_max_age_seconds
                )

            close_contradicted = bool(
                self._grid_limit_is_observed(s.current_export_limit, s.current_export_limit_observed)
                and s.current_export_limit > 0.011
                and transition.close_requested_at is not None
                and self._msc_report_is_current(s, ems=False, after=transition.close_requested_at)
            )
            msc_contradicted = bool(
                s.ems_mode_observed and s.current_ems_mode != MODE_MAX_SELF
                and transition.msc_requested_at is not None
                and self._msc_report_is_current(s, ems=True, after=transition.msc_requested_at)
            )

            unaccepted_close_needs_retry = bool(
                transition.identity is not None
                and transition.close_requested_at is not None
                and not transition.close_accepted
            )
            if not self._msc_export_closed(s) or unaccepted_close_needs_retry:
                # A closed report cannot acknowledge a failed close command.
                # Renew its request boundary before requesting/proving MSC.
                # Reopening or loss of closure evidence cancels MSC proof.
                if transition.phase != "close":
                    transition = self._msc_transition = _MscTransition()
                if transition.close_requested_at is None:
                    transition.close_requested_at = datetime.now(timezone.utc).timestamp()
                    transition.close_request_state = s
                keep_close = bool(
                    retained_epoch and transition.phase == "close" and transition.close_accepted
                    and transition.close_value == safe_export_close_kw
                    and self._number_settlement_requests.get(cfg.grid_export_limit)
                    == (safe_export_close_kw, transition.close_requested_at, False)
                    and _pending_request_recent(transition.close_requested_at)
                    and not close_contradicted
                )
                requests = [] if keep_close else [("export close", lambda: _automatic_number(
                    cfg.grid_export_limit, safe_export_close_kw,
                    restrictive=True,
                ))]
            else:
                if transition.phase == "close":
                    transition.phase = "msc"
                    transition.msc_requested_at = datetime.now(timezone.utc).timestamp()
                    transition.msc_request_state = s
                    transition.msc_accepted = False
                    if self._accepted_restrictive_settlement is not None:
                        self._accepted_restrictive_phase_request = self._accepted_restrictive_phase_signature(transition)
                keep_msc = bool(
                    retained_epoch and transition.msc_accepted
                    and _pending_request_recent(transition.msc_requested_at)
                    and not msc_contradicted
                )
                requests = [] if keep_msc else [("MSC request", lambda: _automatic_mode(
                    MODE_MAX_SELF, restrictive=True,
                ))]

            self._msc_diagnostic_phase = transition.phase
            # Attempt every independent restriction even if another actuator
            # fails. None of these writes restore normal permissive capability.
            requests.append(("import close", lambda: _automatic_number(cfg.grid_import_limit, 0.01, restrictive=True)))
            if (
                cfg.ess_max_charging_limit and d.ess_charge_limit <= 0.011
                and d.trace_values.get("ess_charge_limit_owner") != "solar_surplus"
            ):
                requests.append(("ESS charge restriction", lambda: _automatic_number(
                    cfg.ess_max_charging_limit, max(0.0, d.ess_charge_limit), restrictive=True,
                )))
            if cfg.ess_max_discharging_limit:
                requests.append(("ESS discharge clamp", lambda: _automatic_number(
                    cfg.ess_max_discharging_limit, safe_ess_discharge_close_kw,
                    restrictive=True,
                )))
            if restrictive_pv_max_kw is not None:
                requests.append(("PV MAX safety restriction", lambda: _automatic_number(
                    cfg.pv_max_power_limit, restrictive_pv_max_kw,
                    restrictive=True,
                )))
            failures = []
            retry_episode = self._accepted_restrictive_retry
            retry_started = monotonic()
            for label, request in requests:
                try:
                    if await request() is not True:
                        failures.append(f"{label} returned failure")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failures.append(f"{label} raised {type(exc).__name__}: {exc}")
            if failures:
                return await _safe_fallback(
                    "MSC transition: " + "; ".join(failures),
                )
            if retry_episode is not None:
                self._accepted_restrictive_retry = None
                if retry_episode[3] == application_identity and transition.close_accepted:
                    pending = await _begin_accepted_settlement(
                        "fallback" if retry_episode[0] == "fallback" else "ordinary_close_retry",
                        retry_episode[1], retry_episode[2], retry_started,
                        close_phase_retry=True,
                    )
                    if pending is not None:
                        return pending
                return _ActuatorApplicationResult(
                    succeeded=False, error="accepted restrictive retry could not establish current bounded proof",
                    fallback_attempted=retry_episode[0] == "fallback",
                    fallback_succeeded=False if retry_episode[0] == "fallback" else None,
                )
            if authority_revoked or (s.hvac_solar_inputs.live_snapshot and not _pending_reader_current()):
                return _authority_paused()
            if transition.identity is not None and not (
                self._msc_transition is transition and _pending_reader_current()
                and transition.identity == application_identity
            ):
                self._msc_transition = _MscTransition()
                return _authority_paused()
            d.trace_gates["msc_transition_pending"] = True
            d.trace_values["msc_transition_phase"] = transition.phase
            return _ActuatorApplicationResult(
                succeeded=False,
                error=f"MSC transition awaiting later trusted {transition.phase} observation",
                transition_pending=True,
                automatic_transition_pending=not authority_revoked and had_automated_authority,
            )

        selector_evidence: dict[str, dict[str, Any]] = {}
        selector_reports: dict[str, dict[str, Any]] = {}
        if resume is not None:
            # Resolve before entering Manual/Remote-enable/MSC or any export
            # writer. An expired request can only enter the restrictive path.
            self._check_discharge_owner(resume)
            if not resume.in_time(asyncio.get_running_loop().time()):
                resume.outcome = "expired"
            if (not resume.matches(s, d, self._bound_grid_export_request_kw(s, d.export_limit))
                    or not _pending_reader_current() or not s.sigenergy_mode_observed
                    or s.sigenergy_mode != cfg.automated_option or not s.ha_control_enabled
                    or self._accepted_restrictive_settlement is not None
                    or not await _authority_permits()):
                return await _safe_fallback(
                    "delayed discharge target could not be verified",
                    accepted_settlement_cause="accepted_discharge_target_unobserved",
                )
            effective_mode, remote = cfg.automated_option, "on"
        elif self._direct_ess_overrides:
            selector_evidence[cfg.sigenergy_mode_select] = {}
            ownership, remote = await self._read_control_authority(
                selector_evidence, state_objects=selector_reports,
            )
        else:
            ownership, remote = await self._read_control_authority()
        if resume is None:
            if not (ownership.available and ownership.fresh):
                return _authority_paused()
            effective_mode = str(ownership.value)
        if self._manual_mode_override and effective_mode != self._manual_mode_override:
            return _authority_paused()
        if effective_mode != cfg.automated_option or remote != "on":
            # Ownership pauses retire the automatic episode before the existing
            # operator path acts. Its normal targets must run exactly once.
            self._retire_accepted_restrictive_settlement(require_close=True)
            self._accepted_restrictive_retry = None
            accepted_budget = None

        # If in a manual mode, keep manual targets pinned when external writers drift
        # them (e.g. morning slow-charge branch in other automations).
        if effective_mode not in {cfg.automated_option, ""}:
            self._msc_baseline_established = False
            self._msc_maintenance_epoch = None
            self._msc_transition = None
            self._clear_solar_physical_relief(d, "operator_owned")
            self._clear_morning_slow_physical_relief()
            if s.sigenergy_mode != effective_mode or not s.sigenergy_mode_observed:
                return _authority_paused()
            manual_targets = self._manual_mode_targets(
                effective_mode,
                s,
                include_block_flow_ess_limits=(effective_mode == cfg.block_flow_option),
            )
            if manual_targets:
                direct_ess_selections: dict[str, _DirectESSSelection] = {}
                if effective_mode == cfg.block_flow_option and self._direct_ess_overrides:
                    current_selection = self._verified_direct_ess_selection(
                        ownership, selector_evidence.get(cfg.sigenergy_mode_select),
                        selector_reports.get(cfg.sigenergy_mode_select),
                    )
                    direct_ess_selections = self._overlay_direct_ess_targets(
                        manual_targets, current_selection, restore_defaults=True,
                    )
                threshold = max(0.05, float(cfg.min_change_threshold))
                drifted_keys: list[str] = []
                if s.current_ems_mode != str(manual_targets["ems_mode"]):
                    drifted_keys.append("ems_mode")
                if (
                    not self._grid_limit_is_observed(
                        s.current_export_limit,
                        s.current_export_limit_observed,
                    )
                    or abs(float(manual_targets["grid_export_limit"]) - s.current_export_limit) >= threshold
                ):
                    drifted_keys.append("grid_export_limit")
                if (
                    not self._grid_limit_is_observed(
                        s.current_import_limit,
                        s.current_import_limit_observed,
                    )
                    or abs(float(manual_targets["grid_import_limit"]) - s.current_import_limit) >= threshold
                ):
                    drifted_keys.append("grid_import_limit")
                if abs(float(manual_targets["pv_max_power_limit"]) - s.current_pv_max_power_limit) >= threshold:
                    drifted_keys.append("pv_max_power_limit")
                if "ess_charge_limit" in manual_targets and s.current_ess_charge_limit is not None:
                    if abs(float(manual_targets["ess_charge_limit"]) - float(s.current_ess_charge_limit)) >= threshold:
                        drifted_keys.append("ess_charge_limit")
                if "ess_discharge_limit" in manual_targets and s.current_ess_discharge_limit is not None:
                    if abs(float(manual_targets["ess_discharge_limit"]) - float(s.current_ess_discharge_limit)) >= threshold:
                        drifted_keys.append("ess_discharge_limit")

                if drifted_keys:
                    logger.warning(
                        "Manual mode drift detected (%s): %s; reapplying manual targets",
                        effective_mode,
                        ", ".join(drifted_keys),
                    )
                    write_results = await self._apply_manual_mode_targets(
                        manual_targets,
                        mode_label=effective_mode,
                        direct_ess_selections=direct_ess_selections,
                    )
                    failed = [name for name, ok in write_results.items() if not ok]
                    self.record_audit_event(
                        action="manual_enforce",
                        source="optimizer_cycle",
                        actor="system:optimizer",
                        result="partial" if failed else "ok",
                        old_value={
                            "ems_mode": s.current_ems_mode,
                            "grid_export_limit": s.current_export_limit,
                            "grid_import_limit": s.current_import_limit,
                            "pv_max_power_limit": s.current_pv_max_power_limit,
                            "ess_charge_limit": s.current_ess_charge_limit,
                            "ess_discharge_limit": s.current_ess_discharge_limit,
                        },
                        new_value=manual_targets,
                        details={
                            "mode": effective_mode,
                            "drifted_keys": drifted_keys,
                            "failed": failed,
                        },
                    )
                    if failed:
                        logger.error("Manual mode drift correction had failures: %s", ", ".join(failed))
                        application_failures.append(
                            "manual mode drift correction failed: " + ", ".join(failed)
                        )

            logger.debug("Manual mode active (%s); optimizer decisions paused", effective_mode)
            if application_failures:
                return _ActuatorApplicationResult(
                    succeeded=False,
                    error="; ".join(application_failures),
                )
            return _ActuatorApplicationResult(succeeded=True)

        if not (s.sigenergy_mode_observed and s.sigenergy_mode == cfg.automated_option):
            return _authority_paused()

        if cfg.auto_enable_ha_control and remote not in {"on", "off"}:
            self._msc_baseline_established = False
            self._msc_maintenance_epoch = None
            self._clear_solar_physical_relief(d, "ha_control_unavailable")
            self._clear_morning_slow_physical_relief()
            now_ts = datetime.now().timestamp()
            warning_key = (str(cfg.ha_control_switch), s.ha_control_switch_state)
            warning_due = (
                warning_key != self._last_ha_control_switch_warning_key
                or self._last_ha_control_switch_warning_at is None
                or now_ts - self._last_ha_control_switch_warning_at
                >= _HA_CONTROL_WARNING_INTERVAL_SECONDS
            )
            if warning_due:
                logger.warning(
                    "Remote EMS control switch unavailable: configured entity=%s status=%s; "
                    "automatic EMS writes are paused and no turn_on call will be made until "
                    "a real available switch entity is observed",
                    cfg.ha_control_switch,
                    s.ha_control_switch_state,
                )
                self._last_ha_control_switch_warning_at = now_ts
                self._last_ha_control_switch_warning_key = warning_key
            return _ActuatorApplicationResult(succeeded=True)

        effective_ha_control = remote == "on"

        # Auto-enable an explicitly available HA control switch if needed.
        if d.needs_ha_control_switch and remote == "off":
            self._clear_solar_physical_relief(d, "ha_control_not_observed")
            self._clear_morning_slow_physical_relief()
            now_ts = datetime.now().timestamp()
            last_attempt = self._last_ha_control_enable_attempt_at
            if (
                last_attempt is not None
                and now_ts - last_attempt < _HA_CONTROL_ENABLE_RETRY_SECONDS
            ):
                logger.debug(
                    "Remote EMS control switch remains off; enable retry suppressed for %s",
                    cfg.ha_control_switch,
                )
                return _ActuatorApplicationResult(succeeded=True)
            self._last_ha_control_enable_attempt_at = now_ts
            logger.info("Auto-enabling Remote EMS control switch %s", cfg.ha_control_switch)
            enable_ok = await ha.turn_on(cfg.ha_control_switch)
            if not enable_ok:
                logger.warning(
                    "Failed to enable Remote EMS control switch %s; automatic EMS writes "
                    "remain paused and retry is delayed",
                    cfg.ha_control_switch,
                )
                return _ActuatorApplicationResult(succeeded=True)
            logger.info(
                "Remote EMS control switch enable requested successfully: %s; "
                "awaiting an observed ON state before inverter writes",
                cfg.ha_control_switch,
            )
            return _ActuatorApplicationResult(succeeded=True)

        if not effective_ha_control:
            self._msc_baseline_established = False
            self._msc_maintenance_epoch = None
            self._clear_morning_slow_physical_relief()
            return _ActuatorApplicationResult(succeeded=True)

        had_automated_authority = True

        attempt = self._accepted_restrictive_settlement
        if attempt is not None:
            failure = self._accepted_restrictive_error(s)
            if attempt.purpose == "ordinary_close" and (
                d.ems_mode != MODE_MAX_SELF or d.requires_verified_msc_before_export or d.export_limit > .011
            ):
                failure = "accepted restrictive settlement purpose changed"
            if failure is None and attempt.purpose != "ordinary_close" and self._msc_transition_observed(s):
                # Keep the deadline through this joint proof and its authority
                # await. Normal dispatch still retains the local budget below.
                ready = await self._live_msc_export_ready(
                    require_closed=True, export_after=attempt.close_request[1],
                    msc_after=attempt.transition.msc_requested_at,
                )
                permitted = await _authority_permits()
                failure = self._accepted_restrictive_error(s)
                if not ready or not permitted:
                    failure = failure or "accepted restrictive settlement final proof changed"
                if failure is None:
                    self._retire_accepted_restrictive_settlement()
            elif failure is None and attempt.purpose == "ordinary_close" and (
                self._grid_limit_is_observed(s.current_export_limit, s.current_export_limit_observed)
                and s.current_export_limit <= attempt.close_request[0] + .001
                and self._msc_report_is_current(s, ems=False, after=attempt.close_request[1])
            ):
                if not await _authority_permits():
                    failure = "accepted restrictive settlement authority changed"
                else:
                    failure = self._accepted_restrictive_error(s)
                if failure is None:
                    self._retire_accepted_restrictive_settlement()
            if failure is not None:
                self._retire_accepted_restrictive_settlement(require_close=True)
                restrictions = await _independent_restrictions()
                if "deadline expired" in failure and not restrictions:
                    self._accepted_restrictive_retry = (
                        attempt.purpose, attempt.cause, attempt.reason, application_identity,
                    )
                return _ActuatorApplicationResult(
                    succeeded=False,
                    error="; ".join([attempt.reason, failure, *restrictions]),
                    fallback_attempted=attempt.purpose == "fallback",
                    fallback_succeeded=False if attempt.purpose == "fallback" else None,
                    restrictive_settlement_expired=failure == "accepted restrictive settlement deadline expired",
                    restrictive_settlement_purpose=attempt.purpose,
                    restrictive_settlement_cause=attempt.cause,
                    restrictive_settlement_deadline_monotonic=attempt.deadline_monotonic,
                )
            if self._accepted_restrictive_settlement is not None:
                if attempt.purpose != "ordinary_close":
                    return await _hold_msc_transition()
                restrictions = await _independent_restrictions()
                if restrictions:
                    return await _safe_fallback("; ".join(restrictions))
                if not await _authority_permits():
                    return _authority_paused()
                return self._accepted_restrictive_pending_result()

        if not (
            s.sigenergy_mode_observed
            and str(effective_mode) == str(cfg.automated_option)
        ):
            self._msc_baseline_established = False
            self._msc_maintenance_epoch = None
            self._clear_morning_slow_physical_relief()
            logger.debug(
                "Automatic inverter writes paused: SigEnergy Optimizer ownership "
                "is not observed as %s",
                cfg.automated_option,
            )
            return _ActuatorApplicationResult(succeeded=True)

        ems_mode_to_apply = d.ems_mode
        near_zero = 0.011

        if interrupted is not None:
            # A request can reach the plant before an interrupted HA await
            # returns. Re-read authority and bound cleanup, then propagate.
            async def close_interrupted_dump() -> None:
                try:
                    async with asyncio.timeout(5):
                        await _safe_fallback("Morning Dump recovery interrupted during dispatch")
                except Exception:
                    logger.warning("Could not confirm interrupted Morning Dump closure")

            interrupted.push_async_callback(close_interrupted_dump)

        if ems_mode_to_apply in DISCHARGE_MODES:
            # Remember even an attempted entry: the next safe return must prove
            # closure independently of whether a discharge write reports success.
            self._msc_baseline_established = False
            self._msc_maintenance_epoch = None
            self._msc_transition = _MscTransition()
        elif ems_mode_to_apply == MODE_MAX_SELF:
            transition_required = bool(
                self._msc_transition is not None
                or s.current_ems_mode in DISCHARGE_MODES
                or not s.ems_mode_observed
                or (
                    d.requires_verified_msc_before_export
                    and (
                        not self._msc_exact_observed(s)
                        or (not self._msc_baseline_established and not self._msc_export_closed(s))
                    )
                )
            )
            if transition_required:
                if self._msc_transition is None:
                    self._msc_transition = _MscTransition()
                if not self._msc_transition_observed(s):
                    return await _hold_msc_transition()
                if (
                    d.requires_verified_msc_before_export
                    and d.export_intent == MSC_SURPLUS_CEILING
                    and self._msc_transition.msc_requested_at is not None
                ):
                    # A later snapshot has already proven this exact pending
                    # request. Keep its boundaries through all dispatch awaits.
                    reused_msc_epoch = self._msc_transition
                    reused_close_requested_at = reused_msc_epoch.close_requested_at
                    reused_msc_requested_at = reused_msc_epoch.msc_requested_at

        export_limit_observed = self._grid_limit_is_observed(
            s.current_export_limit,
            s.current_export_limit_observed,
        )
        import_limit_observed = self._grid_limit_is_observed(
            s.current_import_limit,
            s.current_import_limit_observed,
        )
        export_val = self._bound_grid_export_request_kw(
            s,
            d.export_limit if d.export_limit > 0 else 0.01,
        )
        deliberate_battery_export = bool(
            d.export_intent == BATTERY_EXPORT and export_val > near_zero
        )
        ownerless_export_opening_withheld = bool(
            not export_limit_observed
            and export_val > near_zero
            and not deliberate_battery_export
        )
        if ownerless_export_opening_withheld:
            export_val = safe_export_close_kw
            application_failures.append(
                "permissive export withheld because current export-limit readback is untrusted"
            )
        export_turning_on = bool(
            export_limit_observed
            and s.current_export_limit <= near_zero
            and export_val > near_zero
        )
        export_turning_off = bool(
            export_limit_observed
            and s.current_export_limit > near_zero
            and export_val <= near_zero
        )
        pv_only_over_cap_correction_required = bool(
            export_limit_observed
            and d.requires_verified_msc_before_export
            and float(s.current_export_limit or 0.0) > export_val + 1e-6
        )
        # Required deliberate-export target corrections must agree with the
        # existing exact readback check, independently of ordinary write debounce.
        deliberate_export_target_correction_required = bool(
            export_limit_observed and deliberate_battery_export
            and abs(export_val - s.current_export_limit) > 0.011
        )
        export_write_required = bool(
            export_val <= near_zero or deliberate_battery_export
            if not export_limit_observed
            else (
                abs(export_val - s.current_export_limit) >= cfg.min_change_threshold
                or export_turning_on
                or export_turning_off
                or pv_only_over_cap_correction_required
                or deliberate_export_target_correction_required
            )
        )
        export_written = False
        candidate = self._msc_maintenance_epoch
        if (
            candidate is not None and not export_write_required
            and d.requires_verified_msc_before_export
            and d.export_intent == MSC_SURPLUS_CEILING
            and ems_mode_to_apply == MODE_MAX_SELF
            and self._msc_transition is None and self._msc_baseline_established
            and s.hvac_solar_inputs.live_snapshot
            and getattr(s, "_msc_read_identity", None) == application_identity
            and candidate.identity == application_identity
            and abs(candidate.target_kw - export_val) <= 0.001
            and export_limit_observed and s.current_export_limit > near_zero
            and abs(s.current_export_limit - export_val) <= 0.001
            and self._msc_exact_observed(s)
            and self._msc_report_is_current(s, ems=True, after=candidate.msc_requested_at)
            and self._msc_report_is_current(s, ems=False, after=candidate.export_requested_at)
        ):
            maintenance_epoch = candidate
            maintenance_key = (
                candidate.identity, candidate.target_kw, candidate.msc_requested_at,
                candidate.export_requested_at, candidate.export_exact,
            )
        else:
            self._msc_maintenance_epoch = None

        if d.requires_verified_msc_before_export:
            live_ems_mode = str(
                await ha.get_state_value(cfg.ems_mode_select, "") or ""
            ).strip()
            if live_ems_mode != MODE_MAX_SELF:
                # A previously opened ceiling must never overlap EMS drift into a
                # discharge mode while MSC is being reasserted. Close and confirm
                # export first, then reopen only after exact MSC confirmation.
                self._msc_transition = _MscTransition(close_request_state=s)
                return await _hold_msc_transition()

            # The decision snapshot can race an external EMS writer. Reassert and
            # confirm exact MSC immediately before deliberately opening the high
            # automatic PV-only ceiling, even when the snapshot already reported MSC.
            # An already-proven pending epoch instead retains its original
            # request, with fresh joint proof checked again before opening.
            if maintenance_epoch is not None:
                evidence = {cfg.ems_mode_select: {}, cfg.grid_export_limit: {}}
                if not await _authority_permits(evidence=evidence):
                    return _authority_paused()
                if not _maintenance_evidence_current(evidence):
                    return await _safe_fallback("MSC maintenance proof changed before application")
                last_mode_requested_at = maintenance_epoch.msc_requested_at
                self._msc_diagnostic_phase = "maintenance"
                self._msc_diagnostic_context.update(
                    maintenance=True,
                    original_msc_requested_at=maintenance_epoch.msc_requested_at,
                    original_export_requested_at=maintenance_epoch.export_requested_at,
                    target_kw=maintenance_epoch.target_kw,
                )
                d.trace_gates['msc_maintenance_proof_used'] = True
            elif reused_msc_epoch is not None:
                if not _reused_msc_epoch_current():
                    return await _safe_fallback("proven MSC transition changed before PV-only export")
                last_mode_requested_at = reused_msc_requested_at
            else:
                ok_mode = await _automatic_mode(MODE_MAX_SELF)
                if not ok_mode:
                    return await _safe_fallback("failed reasserting Maximum Self Consumption before high PV-only export")
                if not await self._wait_for_exact_entity_state(
                    cfg.ems_mode_select,
                    MODE_MAX_SELF,
                    timeout_s=3.0,
                    observed_after=last_mode_requested_at,
                ):
                    return await _safe_fallback(
                        "Maximum Self Consumption did not settle before high PV-only export",
                        accepted_settlement_cause="accepted_primary_msc_opening_unobserved",
                    )
            if maintenance_epoch is None and not await self._live_msc_export_ready(
                require_closed=self._msc_transition is not None,
                export_after=reused_close_requested_at,
                msc_after=reused_msc_requested_at,
            ):
                self._msc_transition = _MscTransition(close_request_state=s)
                return await _hold_msc_transition()

        if (
            d.requires_verified_msc_before_export and maintenance_epoch is None
            and not export_write_required and self._msc_transition is None
            and getattr(s, "_msc_read_identity", None) == application_identity
            and export_limit_observed and s.current_export_limit > near_zero
            and abs(s.current_export_limit - export_val) <= 0.001
        ):
            request = self._number_settlement_requests.get(cfg.grid_export_limit)
            if request is None or abs(request[0] - export_val) > 0.001:
                # Establish one process-local numeric request at unchanged open
                # startup. Its final joint read must prove this is not a reopen.
                initialize_export_anchor = True
                self._msc_diagnostic_context["unchanged_open_anchor_initialization"] = True
                export_write_required = True

        prepare_export_before_discharge = bool(
            ems_mode_to_apply in DISCHARGE_MODES
            and (
                not export_limit_observed
                or s.current_ems_mode != ems_mode_to_apply
                or abs(export_val - float(s.current_export_limit or 0.0)) >= cfg.min_change_threshold
                or deliberate_export_target_correction_required
            )
        )
        if resume is not None:
            # Never reissue the accepted increase, including when a configured
            # deadband is smaller than the existing exact proof tolerance.
            export_written = True
        elif prepare_export_before_discharge:
            # Never let an unobserved or higher prior export ceiling overlap a newly
            # selected discharge EMS. Write and confirm the deliberate export target
            # first; an intentional battery-export target is preserved rather than
            # replaced with an unrelated blanket low cap.
            ok_export = await _automatic_number(cfg.grid_export_limit, export_val, exact=True)
            if not ok_export:
                return await _safe_fallback(
                    f"failed lowering export limit to {export_val:.2f}kW before discharge EMS"
                )
            watch = None
            request = self._number_settlement_requests.get(cfg.grid_export_limit)
            previous_report = s.hvac_solar_inputs.observed_export_limit.observed_at_ts
            measured_import = s.hvac_solar_inputs.grid_import_power
            owner = d.trace_values.get("battery_export_final_owner")
            if (
                self._cycle_lock.locked() and self._control_lock.locked()
                and ok_export is True and request is not None and request[0] == export_val and request[2]
                and export_started is not None and _pending_reader_current()
                and accepted_budget is None and self._accepted_restrictive_retry is None
                and deliberate_battery_export and not d.requires_verified_msc_before_export
                and owner and owner != "none" and not d.standby_holdoff_active
                and s.ems_mode_observed and s.current_ems_mode == ems_mode_to_apply
                and self._msc_report_is_current(s, ems=True)
                and export_limit_observed and near_zero < s.current_export_limit < export_val - .011
                and previous_report is not None and previous_report < request[1]
                and s.demand_window_observed and import_limit_observed
                and s.current_import_limit <= near_zero and d.import_limit == 0
                and measured_import.available and measured_import.fresh and measured_import.value == 0
            ):
                watch = DischargeConfirmation(
                    request, application_identity, operator_epoch, export_started,
                    s.current_export_limit, previous_report, ems_mode_to_apply, owner, s.demand_window_active,
                )
            self._discharge_watch = watch
            try:
                settled = await self._wait_for_number_at_most(
                    cfg.grid_export_limit, export_val, timeout_s=3.0,
                )
            finally:
                self._discharge_watch = None
            if not settled:
                if (watch is not None and watch.outcome == "pending" and watch.samples >= 2
                        and watch.in_time(asyncio.get_running_loop().time())
                        and self._msc_maintenance_identity() == application_identity
                        and self._number_settlement_requests.get(cfg.grid_export_limit) == request):
                    d.trace_values["discharge_confirmation"] = "pending"
                    return _ActuatorApplicationResult(succeeded=False, discharge_pending=watch)
                return await _safe_fallback(
                    f"export limit did not settle at or below {export_val:.2f}kW before discharge EMS",
                    accepted_settlement_cause="accepted_discharge_target_unobserved",
                )
            export_written = True

        # EMS mode
        if (
            not d.requires_verified_msc_before_export
            and s.current_ems_mode != ems_mode_to_apply
        ):
            logger.info("EMS mode: %s → %s", s.current_ems_mode, ems_mode_to_apply)
            ok_mode = await _automatic_mode(ems_mode_to_apply, restrictive=ems_mode_to_apply == MODE_MAX_SELF)
            if not ok_mode:
                return await _safe_fallback(f"failed setting EMS mode to {ems_mode_to_apply}")

        # Export limit
        if export_write_required and not export_written:
            ordinary_close_started = monotonic()
            ok_export = await _automatic_number(cfg.grid_export_limit, export_val, restrictive=export_val <= near_zero)
            if not ok_export:
                return await _safe_fallback(f"failed setting export limit to {export_val:.2f}kW")
            if (
                pv_only_over_cap_correction_required
                and not await self._wait_for_number_at_most(
                    cfg.grid_export_limit,
                    export_val,
                    timeout_s=3.0,
                    tolerance=0.001,
                )
            ):
                return await _safe_fallback(
                    f"PV-only export limit did not settle at or below {export_val:.2f}kW"
                )
            if export_val <= near_zero and not pv_only_over_cap_correction_required:
                export_close_observed = await self._wait_for_number_at_most(
                    cfg.grid_export_limit, export_val, timeout_s=3.0, tolerance=0.001,
                )
                if not export_close_observed:
                    error = (
                        "ordinary export safety close requested successfully but "
                        "observed readback remains open or unavailable"
                    )
                    restriction_failures = await _independent_restrictions()
                    if restriction_failures:
                        error += "; " + "; ".join(restriction_failures)
                    else:
                        pending = await _begin_accepted_settlement(
                            "ordinary_close", "ordinary_close_unobserved", error, ordinary_close_started,
                        )
                        if pending is not None:
                            return pending
                    return _ActuatorApplicationResult(
                        succeeded=False,
                        error=error,
                    )

        # Import limit
        import_val = 0.01 if d.import_limit == 0 else d.import_limit
        if standby := d.standby_holdoff_active:
            import_val = 0.01
        permissive_import_opening_withheld = bool(
            not import_limit_observed and import_val > near_zero
        )
        if permissive_import_opening_withheld:
            import_val = 0.01
            application_failures.append(
                "permissive import withheld because current import-limit readback is untrusted"
            )
        import_turning_on = bool(
            import_limit_observed
            and s.current_import_limit <= near_zero
            and import_val > near_zero
        )
        import_turning_off = bool(
            import_limit_observed
            and s.current_import_limit > near_zero
            and import_val <= near_zero
        )
        import_write_required = bool(
            import_val <= near_zero
            if not import_limit_observed
            else (
                abs(import_val - s.current_import_limit) >= cfg.min_change_threshold
                or import_turning_on
                or import_turning_off
            )
        )
        if import_write_required:
            ok_import = await _automatic_number(cfg.grid_import_limit, import_val, restrictive=import_val <= near_zero)
            if not ok_import:
                if normal_import_blocked_at_dispatch:
                    restrictions = await _independent_restrictions()
                    return _ActuatorApplicationResult(
                        succeeded=False,
                        error="; ".join(["Demand Window blocked positive import at dispatch", *restrictions]),
                    )
                return await _safe_fallback(f"failed setting import limit to {import_val:.2f}kW")

        # ESS charge / discharge limits
        # All preceding awaits may cross the deadline or a source epoch change.
        # Check again directly before constructing and writing a reduced request.
        if not await _authority_permits():
            if resume is not None:
                return await _safe_fallback("delayed discharge evidence changed before ESS application")
            await _independent_restrictions()
            return _authority_paused()
        if not self._solar_reentry_dispatch_current(s, d, charge=False):
            self._solar_budget_reentry.reset("qualification_expired_before_ess")
            return await _safe_fallback("Solar budget re-entry qualification expired before ESS application")
        if d.trace_gates.get("solar_surplus_dip_hold_active") and not self._solar_dip_dispatch_current(s):
            self._solar_dip_proof = None
            return await _safe_fallback("Solar measured-surplus hold expired before ESS application")
        self._recheck_solar_charge_authority(s, d, datetime.now(timezone.utc).timestamp())
        self._recheck_morning_slow_physical_authority(
            s, d, datetime.now(timezone.utc).timestamp(),
        )
        charge_cap_kw, discharge_cap_kw = self.get_power_caps_kw(s)
        charge_limit = self._bound_ess_request_kw(
            d.ess_charge_limit,
            charge_cap_kw,
        )
        discharge_limit = self._bound_ess_request_kw(
            d.ess_discharge_limit,
            discharge_cap_kw,
        )
        solar_charge_command_ts = None
        morning_slow_charge_command_ts = None
        if cfg.ess_max_charging_limit:
            solar_owned_before_write = d.trace_gates.get("solar_charge_ceiling_owned", False)
            morning_physical_owned_before_write = d.trace_gates.get(
                "morning_slow_physical_export_relief", False,
            )
            ok_chg = await _automatic_charge(charge_limit)
            if not ok_chg:
                if confirming:
                    return await _safe_fallback("ESS charge limit failed during discharge confirmation")
                self._clear_solar_physical_relief(d, "charge_command_failed")
                self._clear_morning_slow_physical_relief()
                logger.error("Failed setting ESS charge limit to %.2fkW", charge_limit)
                application_failures.append(
                    f"failed setting ESS charge limit to {charge_limit:.2f}kW"
                )
            else:
                solar_charge_command_ts = datetime.now(timezone.utc).timestamp()
                morning_slow_charge_command_ts = solar_charge_command_ts
            if morning_physical_owned_before_write:
                if not await _authority_permits():
                    await _independent_restrictions()
                    return _authority_paused()
                self._recheck_morning_slow_physical_authority(
                    s, d, datetime.now(timezone.utc).timestamp(),
                )
                if (
                    not d.trace_gates.get("morning_slow_physical_export_relief")
                    or d.ess_charge_limit != charge_limit
                ):
                    restored_charge = self._bound_ess_request_kw(
                        d.ess_charge_limit, charge_cap_kw,
                    )
                    if not await _automatic_charge(restored_charge):
                        application_failures.append(
                            f"failed restoring Morning Slow ESS charge limit to {restored_charge:.2f}kW"
                        )
                    charge_limit = restored_charge
                    morning_slow_charge_command_ts = None
            if solar_owned_before_write:
                # A pending service request can itself cross D or an epoch
                # boundary. Restore the selected normal request in this same
                # serialized application when that happens.
                if not await _authority_permits():
                    await _independent_restrictions()
                    return _authority_paused()
                if not self._solar_reentry_dispatch_current(s, d, charge=False):
                    self._solar_budget_reentry.reset("qualification_expired_during_ess")
                    return await _safe_fallback("Solar budget re-entry qualification expired during ESS application")
                if d.trace_gates.get("solar_surplus_dip_hold_active") and not self._solar_dip_dispatch_current(s):
                    self._solar_dip_proof = None
                    return await _safe_fallback("Solar measured-surplus hold expired during ESS application")
                self._recheck_solar_charge_authority(s, d, datetime.now(timezone.utc).timestamp())
                if not d.trace_gates.get("solar_charge_ceiling_owned") or d.ess_charge_limit != charge_limit:
                    restored_charge = self._bound_ess_request_kw(d.ess_charge_limit, charge_cap_kw)
                    if not await _automatic_charge(restored_charge):
                        application_failures.append(
                            f"failed restoring ESS charge limit to {restored_charge:.2f}kW"
                        )
                    charge_limit = restored_charge
        if cfg.ess_max_discharging_limit:
            ok_dis = await _automatic_number(cfg.ess_max_discharging_limit, discharge_limit, restrictive=discharge_limit <= near_zero)
            if not ok_dis:
                reason = f"failed setting ESS discharge limit to {discharge_limit:.2f}kW"
                if application_failures:
                    reason = "; ".join([*application_failures, reason])
                return await _safe_fallback(reason)

        # The exact export proof must survive through the ESS handoff. Normal
        # PV, helper and post-application checks do not extend that deadline.
        confirming = False
        # PV max power limit
        if abs(d.pv_max_power_limit - s.current_pv_max_power_limit) > 0.05:
            ok_pv = await _automatic_number(
                cfg.pv_max_power_limit, d.pv_max_power_limit,
                restrictive=restrictive_pv_max_kw is not None and d.pv_max_power_limit <= restrictive_pv_max_kw,
            )
            if not ok_pv:
                if resume is not None:
                    return await _safe_fallback("PV limit failed after discharge confirmation")
                application_failures.append(
                    f"failed setting PV MAX limit to {d.pv_max_power_limit:.2f}kW"
                )

        # Reason text helper
        if authority_revoked:
            return _authority_paused()
        reason = d.outcome_reason[:250]
        if reason:
            await ha.set_input_text(cfg.reason_text_helper, reason)

        # Min SoC to sunrise helper — clamp to 100 for HA entity bounds; raw value may
        # exceed 100 when overnight load exceeds full battery capacity, which is valid
        # for internal logic but rejected by input_number entities with max: 100.
        await ha.set_input_number(cfg.min_soc_to_sunrise_helper, min(d.min_soc_to_sunrise, 100.0))

        if dump_retry:
            evidence = {key: {} for key in dump_evidence}
            if not await _authority_permits(evidence=evidence):
                await _independent_restrictions()
                return _authority_paused()
            if application_failures or not self._dump_dispatch_current(s, dump_retry, evidence):
                return await _safe_fallback("Morning Dump recovery lost confirmation during application")

        if application_failures:
            if reused_msc_epoch is not None or maintenance_epoch is not None:
                return await _safe_fallback("MSC proof application failed: " + "; ".join(application_failures))
            if d.trace_gates.get("solar_surplus_dip_hold_active"):
                self._solar_dip_proof = None
                return await _safe_fallback("Solar held application failed: " + "; ".join(application_failures))
            if self._msc_transition is not None:
                self._msc_transition = _MscTransition()
            self._msc_baseline_established = False
            self._msc_maintenance_epoch = None
            self._clear_solar_physical_relief(d, "actuator_application_failed")
            self._clear_morning_slow_physical_relief()
            return _ActuatorApplicationResult(
                succeeded=False,
                error="; ".join(application_failures),
            )

        if solar_charge_command_ts is not None and d.trace_gates.get("solar_charge_ceiling_owned"):
            self._record_solar_physical_relief_command(
                applied_kw=charge_limit, command_ts=solar_charge_command_ts,
            )
        logger.debug(
            "Applied: mode=%s exp=%.1f imp=%.1f pv=%.1f | %s",
            d.ems_mode, d.export_limit, d.import_limit, d.pv_max_power_limit,
            d.outcome_reason[:80]
        )
        if d.trace_gates.get("solar_surplus_dip_hold_active") and not self._solar_dip_dispatch_current(s):
            self._solar_dip_proof = None
            return await _safe_fallback("Solar measured-surplus hold expired during application")
        if (
            reused_msc_epoch is None and maintenance_epoch is None
            and ems_mode_to_apply == MODE_MAX_SELF and self._msc_exact_observed(s)
        ):
            self._msc_baseline_established = True
            self._msc_transition = None
        if d.trace_gates.get("evening_boost_reentry_candidate"):
            if not await _authority_permits():
                if resume is not None:
                    return await _safe_fallback("Boost authority changed after discharge confirmation")
                await _independent_restrictions()
                return _authority_paused()
            if (
                d.trace_gates.get("evening_boost_reentry_allowed")
                and not self._evening_boost_reentry_dispatch_current(s, d)
            ):
                self._reset_evening_boost_reentry("admission_expired_during_application")
                return await _safe_fallback("Evening Boost admission expired during application")
        if (
            d.trace_gates.get("solar_budget_reentry_qualified")
            or d.trace_gates.get("solar_charge_reentry_qualified")
        ):
            # Helper writes above also await HA. Do not report a completed
            # reacquisition if its proof expired after the actuator writes.
            if not await _authority_permits():
                await _independent_restrictions()
                return _authority_paused()
            if not self._solar_reentry_dispatch_current(s, d, charge=False):
                self._solar_budget_reentry.reset("qualification_expired_during_application")
                return await _safe_fallback("Solar budget re-entry expired during application")
            was_owned = d.trace_gates.get("solar_charge_ceiling_owned")
            self._recheck_solar_charge_authority(s, d, datetime.now(timezone.utc).timestamp())
            if was_owned and not d.trace_gates.get("solar_charge_ceiling_owned"):
                restored_charge = self._bound_ess_request_kw(d.ess_charge_limit, charge_cap_kw)
                if cfg.ess_max_charging_limit and not await _automatic_charge(restored_charge):
                    return await _safe_fallback("Failed restoring expired Solar handoff charge restriction")
                if not self._solar_reentry_dispatch_current(s, d, charge=False):
                    return await _safe_fallback("Solar budget re-entry expired during charge restoration")
        if (
            morning_slow_charge_command_ts is not None
            and self._morning_slow_relief.target_kw is not None
        ):
            if not await _authority_permits():
                await _independent_restrictions()
                return _authority_paused()
            self._recheck_morning_slow_physical_authority(
                s, d, datetime.now(timezone.utc).timestamp(),
            )
            if d.ess_charge_limit != charge_limit:
                restored_charge = self._bound_ess_request_kw(
                    d.ess_charge_limit, charge_cap_kw,
                )
                if not await _automatic_charge(restored_charge):
                    return await _safe_fallback(
                        "Failed restoring expired Morning Slow charge relief"
                    )
                charge_limit = restored_charge
                morning_slow_charge_command_ts = None
        if (
            morning_slow_charge_command_ts is not None
            and d.trace_values.get("ess_charge_limit_owner") == "morning_slow"
            and d.morning_slow_charge_active
            and not d.trace_gates.get("morning_slow_forecast_refill_relief")
            and self._morning_slow_relief.target_kw is not None
        ):
            self._record_morning_slow_physical_relief_command(
                applied_kw=charge_limit,
                command_ts=morning_slow_charge_command_ts,
            )
        final_solar_evidence = None
        if (
            application_solar_context is not None and solar_charge_command_ts is not None
            and d.trace_gates.get("solar_charge_ceiling_owned")
        ):
            self._retire_solar_physical_completion()
            final_solar_evidence = {cfg.ems_mode_select: {}, cfg.grid_export_limit: {}}
            prior_msc_high_water = self._solar_completion_msc_high_water
            if not await _authority_permits(evidence=final_solar_evidence):
                await _independent_restrictions()
                return _authority_paused()
            msc_obj = final_solar_evidence.get(cfg.ems_mode_select, {})
            msc_report = self._state_metadata_timestamp(msc_obj)
            now_ts = datetime.now(timezone.utc).timestamp()
            if not (
                _msc_matches(msc_obj, last_mode_requested_at)
                and msc_report is not None and msc_report.timestamp() <= now_ts
                and (prior_msc_high_water is None or msc_report.timestamp() >= prior_msc_high_water)
            ):
                return await _safe_fallback("Solar completion MSC proof unavailable or regressed")
            if not self._solar_reentry_dispatch_current(s, d, charge=False):
                return await _safe_fallback("Solar budget re-entry expired during completion proof")
            if d.trace_gates.get("solar_surplus_dip_hold_active") and not self._solar_dip_dispatch_current(s):
                self._solar_dip_proof = None
                return await _safe_fallback("Solar measured-surplus hold expired during completion proof")
            self._recheck_solar_charge_authority(s, d, now_ts)
            if d.ess_charge_limit != charge_limit:
                restored_charge = self._bound_ess_request_kw(d.ess_charge_limit, charge_cap_kw)
                if not await _automatic_charge(restored_charge):
                    return await _safe_fallback("Failed restoring expired Solar completion charge permission")
                charge_limit = restored_charge
                solar_charge_command_ts = None
                if not self._solar_reentry_dispatch_current(s, d, charge=False):
                    return await _safe_fallback("Solar budget re-entry expired during completion restoration")
                if d.trace_gates.get("solar_surplus_dip_hold_active") and not self._solar_dip_dispatch_current(s):
                    self._solar_dip_proof = None
                    return await _safe_fallback("Solar measured-surplus hold expired during completion restoration")
        if reused_msc_epoch is not None:
            # Helper writes and final policy checks also await HA. Consume only
            # the same proven epoch after successful automatic completion.
            if final_solar_evidence is None and not await _authority_permits():
                await _independent_restrictions()
                return _authority_paused()
            if not _reused_msc_epoch_current():
                return await _safe_fallback("proven MSC transition changed during application")
            self._msc_baseline_established = True
            self._msc_transition = None
        if maintenance_epoch is not None:
            evidence = final_solar_evidence
            if evidence is None:
                evidence = {cfg.ems_mode_select: {}, cfg.grid_export_limit: {}}
                if not await _authority_permits(evidence=evidence):
                    await _independent_restrictions()
                    return _authority_paused()
            if not _maintenance_evidence_current(evidence):
                return await _safe_fallback("MSC maintenance proof changed during application")
        elif (
            d.requires_verified_msc_before_export
            and d.export_intent == MSC_SURPLUS_CEILING
            and ems_mode_to_apply == MODE_MAX_SELF
            and self._msc_transition is None and self._msc_baseline_established
            and self._msc_maintenance_identity() == application_identity
            and getattr(s, "_msc_read_identity", None) == application_identity
            and last_mode_requested_at is not None
        ):
            request = self._number_settlement_requests.get(cfg.grid_export_limit)
            if request is not None and abs(request[0] - export_val) <= 0.001:
                self._msc_maintenance_epoch = _MscMaintenanceEpoch(
                    identity=application_identity, target_kw=request[0],
                    msc_requested_at=last_mode_requested_at,
                    export_requested_at=request[1], export_exact=request[2],
                )
        else:
            self._msc_maintenance_epoch = None
        if final_solar_evidence is not None:
            state = self._solar_relief
            now_ts = datetime.now(timezone.utc).timestamp()
            _, _, feedback = self._solar_physical_feedback(s, now_ts)
            if (
                solar_charge_command_ts is not None
                and d.trace_gates.get("solar_charge_ceiling_owned")
                and state is application_solar_relief
                and application_solar_context is not None
                and state.trajectory_context == application_solar_context
                == self._solar_fill_progress_feedback_context(
                    s, d.trace_values["solar_charge_ceiling_fill_deadline_ts"], now_ts,
                )
                and self._msc_maintenance_identity() == application_identity
                and feedback is not None
                and self._solar_provider_authority_current(s, now_ts)
                and now_ts < d.trace_values["solar_charge_ceiling_fill_deadline_ts"]
                and state.command_kw == charge_limit == state.target_kw
                and state.command_ts is not None
            ):
                state.completed_total_kw = charge_limit
                state.completed_context = application_solar_context
                state.completed_command_ts = state.command_ts
        if not _accepted_budget_current():
            return await _safe_fallback("accepted restrictive settlement deadline or identity changed before completion")
        return _ActuatorApplicationResult(
            succeeded=True, automatic_application_completed=True,
        )

    def _legacy_manual_power_caps_kw(
        self,
        state: Optional[SolarState] = None,
    ) -> tuple[float, float]:
        """Preserve the pre-Package-6A Manual/Force target calculation."""
        fallback = float(self.cfg.ess_limit_fallback_kw)
        if not (0 < fallback <= _POWER_LIMIT_MAX_KW):
            fallback = min(max(fallback, 1.0), _POWER_LIMIT_MAX_KW)

        charge_cap = fallback
        discharge_cap = fallback
        state = state if state is not None else self._last_state

        legacy_charge_entity_max_kw = (
            getattr(
                state,
                "_legacy_manual_ess_charge_limit_entity_max_kw",
                state.ess_charge_limit_entity_max_kw,
            )
            if state
            else None
        )
        legacy_discharge_entity_max_kw = (
            getattr(
                state,
                "_legacy_manual_ess_discharge_limit_entity_max_kw",
                state.ess_discharge_limit_entity_max_kw,
            )
            if state
            else None
        )

        if state and self._valid_legacy_manual_cap_kw(legacy_charge_entity_max_kw):
            charge_cap = float(legacy_charge_entity_max_kw)
        elif state and self._valid_legacy_manual_cap_kw(state.ess_max_charge_kw):
            charge_cap = float(state.ess_max_charge_kw)
        elif self._valid_legacy_manual_cap_kw(self._last_legacy_manual_charge_cap_kw):
            charge_cap = float(self._last_legacy_manual_charge_cap_kw)

        if state and self._valid_legacy_manual_cap_kw(legacy_discharge_entity_max_kw):
            discharge_cap = float(legacy_discharge_entity_max_kw)
        elif state and self._valid_legacy_manual_cap_kw(state.ess_max_discharge_kw):
            discharge_cap = float(state.ess_max_discharge_kw)
        elif self._valid_legacy_manual_cap_kw(
            self._last_legacy_manual_discharge_cap_kw
        ):
            discharge_cap = float(self._last_legacy_manual_discharge_cap_kw)

        charge_cap = max(charge_cap, max(0.1, float(self.cfg.ess_charge_limit_value)))
        discharge_cap = max(
            discharge_cap,
            max(0.1, float(self.cfg.ess_discharge_limit_value)),
        )
        return charge_cap, discharge_cap

    def _manual_mode_targets(
        self,
        mode_label: str,
        state: Optional[SolarState] = None,
        include_block_flow_ess_limits: bool = False,
    ) -> Optional[dict[str, float | str]]:
        cfg = self.cfg
        if mode_label in {cfg.automated_option, cfg.manual_option, ""}:
            return None

        import_cap, export_cap = self._legacy_manual_power_caps_kw(state)
        block = cfg.block_flow_limit_value
        pv_max = cfg.pv_max_power_value

        ess_charge = max(import_cap, cfg.ess_charge_limit_value)
        ess_discharge = max(export_cap, cfg.ess_discharge_limit_value)

        if mode_label == cfg.block_flow_option:
            if self._manual_ess_charge_override_kw is not None:
                ess_charge = float(self._manual_ess_charge_override_kw)
            if self._manual_ess_discharge_override_kw is not None:
                ess_discharge = float(self._manual_ess_discharge_override_kw)

        if mode_label == cfg.full_export_option:
            return {
                "ems_mode": MODE_CMD_DISCHARGE_PV,
                "grid_export_limit": export_cap,
                "grid_import_limit": block,
                "pv_max_power_limit": pv_max,
                "ess_charge_limit": ess_charge,
                "ess_discharge_limit": ess_discharge,
            }
        if mode_label == cfg.full_import_option:
            return {
                "ems_mode": MODE_CMD_CHARGE_GRID,
                "grid_export_limit": block,
                "grid_import_limit": import_cap,
                "pv_max_power_limit": pv_max,
                "ess_charge_limit": ess_charge,
                "ess_discharge_limit": ess_discharge,
            }
        if mode_label == cfg.full_import_pv_option:
            return {
                "ems_mode": MODE_CMD_CHARGE_PV,
                "grid_export_limit": block,
                "grid_import_limit": import_cap,
                "pv_max_power_limit": pv_max,
                "ess_charge_limit": ess_charge,
                "ess_discharge_limit": ess_discharge,
            }
        if mode_label == cfg.block_flow_option:
            targets = {
                "ems_mode": MODE_MAX_SELF,
                "grid_export_limit": block,
                "grid_import_limit": block,
                "pv_max_power_limit": pv_max,
            }
            if include_block_flow_ess_limits:
                targets["ess_charge_limit"] = ess_charge
                targets["ess_discharge_limit"] = ess_discharge
            return targets
        return None

    def _manual_mode_display_targets(
        self,
        mode_label: str,
        state: Optional[SolarState] = None,
        include_block_flow_ess_limits: bool = False,
    ) -> dict[str, float | str] | None:
        """Use the retained selector observation for status, never for dispatch."""
        targets = self._manual_mode_targets(mode_label, state, include_block_flow_ess_limits)
        if targets is not None and mode_label == self.cfg.block_flow_option:
            selection = self._direct_ess_display_selection
            if selection is not None and (
                selection.entity_id != self.cfg.sigenergy_mode_select or selection.mode != mode_label
            ):
                selection = None
            self._overlay_direct_ess_targets(targets, selection, restore_defaults=False)
        return targets

    def _overlay_direct_ess_targets(
        self,
        targets: dict[str, float | str],
        selection: _DirectESSSelection | None,
        *,
        restore_defaults: bool,
    ) -> dict[str, _DirectESSSelection]:
        verified: dict[str, _DirectESSSelection] = {}
        for key, override in self._direct_ess_overrides.items():
            if key not in targets:
                continue
            if (
                selection is None or not selection.matches(override.selection)
                or selection.regressed_since(override.selection)
                or (override.kw is None and not restore_defaults)
            ):
                # A missing selection cannot justify reapplying the edited cap
                # or restoring the preset. Leave other limits available.
                del targets[key]
                continue
            if override.kw is not None:
                targets[key] = override.kw
            verified[key] = selection
        return verified

    def _freeze_decision_to_live_mode(self, state: SolarState, decision: Decision, mode_label: str) -> None:
        if mode_label != self.cfg.automated_option:
            self._reset_solar_reentry("operator_owned")
            self._solar_dip_proof = None
            self._solar_dip_recheck_at = None
            decision.trace_gates["solar_surplus_dip_hold_active"] = False
            self._clear_solar_physical_relief(decision, "operator_owned")
            decision.export_intent = EXPORT_BLOCKED
            decision.requires_verified_msc_before_export = False
            decision.solar_surplus_policy_active = False
            decision.trace_gates["observed_automated_control_mode"] = False
            decision.trace_gates["pv_only_branch_high_ceiling_active"] = False
            decision.trace_gates["solar_surplus_policy_active"] = False
            decision.trace_gates["solar_charge_ceiling_owned"] = False
            decision.trace_values["ess_charge_limit_owner"] = "user"
            decision.trace_values["solar_charge_ceiling_requested_kw"] = None
            decision.trace_values["solar_charge_ceiling_reason"] = (
                f"operator_mode_user_owned: {mode_label}"
            )
            decision.trace_values["solar_surplus_fail_reason"] = (
                f"operator_mode_user_owned: {mode_label}"
            )
            decision.trace_gates["pv_only_msc_transition_ready"] = False
            decision.trace_gates["pv_only_msc_stage1_active"] = False
            decision.trace_gates["pv_only_msc_high_ceiling_active"] = False
            if decision.trace_gates.get("pv_only_branch_high_ceiling_requested"):
                decision.trace_gates["pv_only_branch_automated_ownership_blocked"] = True
                decision.trace_gates["pv_only_branch_exception_rejected"] = True
                branch_source = decision.trace_values.get("pv_only_branch_source", "PV-only branch")
                decision.trace_values["pv_only_branch_safety_reason"] = (
                    f"blocked {branch_source}: Automated ownership is unavailable "
                    "or not genuinely observed"
                )
            decision.trace_values["export_intent"] = EXPORT_BLOCKED
        decision.ems_mode = state.current_ems_mode
        decision.export_limit = state.current_export_limit
        decision.import_limit = state.current_import_limit
        decision.pv_max_power_limit = state.current_pv_max_power_limit
        decision.ess_charge_limit = (
            state.current_ess_charge_limit
            if state.current_ess_charge_limit is not None
            else decision.trace_values.get(
                "solar_charge_ceiling_normal_request_kw", decision.ess_charge_limit,
            )
        )
        decision.ess_discharge_limit = (
            state.current_ess_discharge_limit
            if state.current_ess_discharge_limit is not None
            else decision.ess_discharge_limit
        )
        decision.export_reason = f"Manual mode active ({mode_label})"
        decision.import_reason = "manual"
        decision.outcome_reason = f"Manual mode active ({mode_label}); optimizer writes paused"

    def set_manual_ess_overrides(
        self,
        charge_kw: Optional[float] = None,
        discharge_kw: Optional[float] = None,
    ) -> None:
        if charge_kw is not None:
            self._manual_ess_charge_override_kw = max(0.0, float(charge_kw))
        if discharge_kw is not None:
            self._manual_ess_discharge_override_kw = max(0.0, float(discharge_kw))

    def set_direct_ess_overrides(
        self,
        selection: _DirectESSSelection,
        *,
        charge_kw: float | None,
        discharge_kw: float | None,
    ) -> None:
        """Retain accepted edits only for the verified selector selection."""
        self._remember_direct_ess_selection(selection)
        self._direct_ess_display_selection = selection
        if charge_kw is not None:
            self._direct_ess_overrides["ess_charge_limit"] = _DirectESSOverride(selection, charge_kw)
            self._manual_ess_charge_override_kw = None
        if discharge_kw is not None:
            self._direct_ess_overrides["ess_discharge_limit"] = _DirectESSOverride(selection, discharge_kw)
            self._manual_ess_discharge_override_kw = None

    def _remember_direct_ess_selection(self, current: _DirectESSSelection) -> None:
        for key, override in tuple(self._direct_ess_overrides.items()):
            previous = override.selection
            if current.regressed_since(previous):
                continue
            same_entity = current.entity_id == previous.entity_id
            if not same_entity and (
                self._control_identity_activated_at is None
                or current.changed_at.timestamp() <= self._control_identity_activated_at
            ):
                # A newly bound selector can be reporting a choice from before activation.
                continue
            if current.changed_at > previous.changed_at:
                # The old target is gone, but restoring the preset also requires
                # the new selection to stay verified until the request is sent.
                self._direct_ess_overrides[key] = _DirectESSOverride(current, None)
            elif current.matches(previous) and current != previous:
                self._direct_ess_overrides[key] = replace(override, selection=current)

    async def _apply_manual_mode_targets(
        self,
        targets: dict[str, float | str],
        mode_label: Optional[str] = None,
        *,
        direct_ess_selections: dict[str, _DirectESSSelection] | None = None,
    ) -> dict[str, bool]:
        cfg = self.cfg
        ha = self.ha
        superseded = False
        direct_ess_selections = direct_ess_selections or {}

        async def _still_owned(direct_ess_field: str | None = None) -> bool:
            nonlocal superseded
            if superseded:
                return False
            if mode_label is None:
                return True
            if direct_ess_field is None:
                observation, _remote = await self._read_control_authority()
            else:
                selector = cfg.sigenergy_mode_select
                evidence: dict[str, dict[str, Any]] = {selector: {}}
                reports: dict[str, dict[str, Any]] = {}
                observation, _remote = await self._read_control_authority(
                    evidence, state_objects=reports,
                )
            if observation.available and observation.fresh and observation.value == mode_label:
                if direct_ess_field is None:
                    return True
                current = self._verified_direct_ess_selection(
                    observation, evidence[selector], reports.get(selector),
                )
                override = self._direct_ess_overrides.get(direct_ess_field)
                return (
                    current is not None and override is not None
                    and current.matches(direct_ess_selections[direct_ess_field])
                    and not current.regressed_since(override.selection)
                )
            if self._manual_mode_override == mode_label and self._manual_mode_requested_at is not None:
                # The authenticated request owns this transaction while HA is
                # catching up. A newer credible selection clears the pin in
                # _remember_control_mode, and stops all subsequent retries.
                return direct_ess_field is None
            superseded = True
            return False

        async def _set_number_with_retry(
            entity_id: str, value: float, retries: int = 3, *, field: str | None = None,
        ) -> bool:
            direct_ess_field = field if field in direct_ess_selections else None
            for attempt in range(retries):
                if attempt:
                    # Allow EMS mode transition and HA integration state to settle.
                    await asyncio.sleep(0.7)
                if not await _still_owned(direct_ess_field):
                    return False
                ok = await ha.set_number(entity_id, value)
                if ok:
                    if direct_ess_field is not None:
                        override = self._direct_ess_overrides.get(direct_ess_field)
                        if (
                            override is not None and override.kw is None
                            and override.selection.matches(direct_ess_selections[direct_ess_field])
                        ):
                            del self._direct_ess_overrides[direct_ess_field]
                    if attempt:
                        logger.info(
                            "Manual set_number retry succeeded for %s on attempt %d",
                            entity_id,
                            attempt + 1,
                        )
                    return True
            return False

        async def _select_mode_with_retry(entity_id: str, expected: str, retries: int = 4) -> bool:
            for attempt in range(retries):
                if not await _still_owned():
                    return False
                requested_at = datetime.now(timezone.utc).timestamp()
                ok = await ha.select_option(entity_id, expected)
                if not ok:
                    await asyncio.sleep(0.5)
                    continue
                settled = await self._wait_for_exact_entity_state(
                    entity_id,
                    expected,
                    timeout_s=3.0,
                    observed_after=requested_at,
                )
                if not await _still_owned():
                    return False
                if settled:
                    if attempt > 0:
                        logger.info(
                            "Manual mode settle succeeded for %s on attempt %d",
                            expected,
                            attempt + 1,
                        )
                    return True
                await asyncio.sleep(0.6)
            return False

        target_mode = str(targets["ems_mode"])
        ok_mode = await _select_mode_with_retry(cfg.ems_mode_select, target_mode)
        if not ok_mode:
            logger.warning(
                "Manual mode target apply: EMS mode did not settle to '%s'; applying non-mode limits anyway",
                target_mode,
            )

        ok_exp = await _set_number_with_retry(cfg.grid_export_limit, float(targets["grid_export_limit"]), retries=1)
        ok_imp = await _set_number_with_retry(cfg.grid_import_limit, float(targets["grid_import_limit"]), retries=1)
        ok_pv = await _set_number_with_retry(cfg.pv_max_power_limit, float(targets["pv_max_power_limit"]), retries=1)

        ok_chg = True
        if cfg.ess_max_charging_limit and "ess_charge_limit" in targets:
            retries = 4 if mode_label == cfg.block_flow_option else 2
            ok_chg = await _set_number_with_retry(
                cfg.ess_max_charging_limit,
                float(targets["ess_charge_limit"]),
                retries=retries,
                field="ess_charge_limit",
            )

        ok_dis = True
        if cfg.ess_max_discharging_limit and "ess_discharge_limit" in targets:
            retries = 4 if mode_label == cfg.block_flow_option else 2
            ok_dis = await _set_number_with_retry(
                cfg.ess_max_discharging_limit,
                float(targets["ess_discharge_limit"]),
                retries=retries,
                field="ess_discharge_limit",
            )

        if not all([ok_mode, ok_exp, ok_imp, ok_pv, ok_chg, ok_dis]):
            logger.error(
                "Manual mode target apply had failures: mode=%s exp=%s imp=%s pv=%s chg=%s dis=%s",
                ok_mode,
                ok_exp,
                ok_imp,
                ok_pv,
                ok_chg,
                ok_dis,
            )
        return {
            "ems_mode": ok_mode,
            "grid_export_limit": ok_exp,
            "grid_import_limit": ok_imp,
            "pv_max_power_limit": ok_pv,
            "ess_charge_limit": ok_chg,
            "ess_discharge_limit": ok_dis,
        }

    # ------------------------------------------------------------------
    # 4. Manual mode application (mirrors sigenergy_manual_control.yaml)
    # ------------------------------------------------------------------

    async def apply_manual_mode(
        self,
        mode_label: str,
        *,
        authorize_before_apply: Callable[[], None] | None = None,
    ) -> None:
        """Push EMS settings for a manual mode selection."""
        cfg = self.cfg
        # Fence a resumed dispatch even when the operator is still queued
        # behind the last joint authority check. Authorization is rechecked below.
        self._operator_epoch += 1
        if self._confirmation_read is not None:
            self._confirmation_read.cancel()
        ha = self.ha
        requested_identity = tuple(getattr(cfg, name) for name in _CONFIG_OWNER_IDENTITY_ATTRS)

        async with self._control_lock:
            if authorize_before_apply is not None:
                authorize_before_apply()
            if requested_identity != tuple(getattr(cfg, name) for name in _CONFIG_OWNER_IDENTITY_ATTRS):
                # Renamed or swapped labels must never reinterpret a queued choice.
                raise RuntimeError("Mode configuration changed while request was waiting; retry the selection")
            # Direct requests can open and close import entirely between ticks.
            self.invalidate_import_accounting("direct_operator_mode_boundary")
            self._morning_pv_floor_continuation = None
            self._reset_evening_boost_reentry("operator_mode_request")
            # Update the input_select in HA
            requested_at = datetime.now(timezone.utc).timestamp()
            ok_mode_select = await ha.select_option(cfg.sigenergy_mode_select, mode_label)
            if not ok_mode_select:
                raise RuntimeError(
                    f"Failed to set mode selector {cfg.sigenergy_mode_select} to '{mode_label}'"
                )
            self._direct_ess_overrides.clear()
            self._direct_ess_display_selection = None
            if mode_label == cfg.automated_option:
                self._manual_mode_override = None
                self._manual_mode_requested_at = None
                self._manual_ess_charge_override_kw = None
                self._manual_ess_discharge_override_kw = None
            else:
                self._manual_mode_override = mode_label
                self._solar_dip_proof = None
                self._solar_dip_recheck_at = None
                self._manual_mode_requested_at = requested_at
                if mode_label in {
                    cfg.block_flow_option,
                    cfg.full_export_option,
                    cfg.full_import_option,
                    cfg.full_import_pv_option,
                }:
                    # Preset modes should start from current capability defaults,
                    # not stale ESS overrides from prior manual edits.
                    self._manual_ess_charge_override_kw = None
                    self._manual_ess_discharge_override_kw = None
            if self._last_state is not None:
                self._last_state.sigenergy_mode = mode_label

            if mode_label == cfg.automated_option:
                # Re-enable the optimiser (nothing else needed — next tick applies)
                logger.info("Mode → Automated")
                return

            # All manual modes disable the optimizer for one cycle
            # (the next _apply will skip because sigenergy_mode != "Automated")
            logger.info("Manual mode → %s", mode_label)

            if mode_label == cfg.manual_option:
                refreshed_state = await self._read_state()
                if self._manual_mode_override != mode_label:
                    raise RuntimeError(f"Manual mode request '{mode_label}' was superseded before application completed")
                refreshed_state.sigenergy_mode = mode_label
                self._last_state = refreshed_state
                self._manual_ess_charge_override_kw = None
                self._manual_ess_discharge_override_kw = None
                decision = self._decide(refreshed_state)
                self._freeze_decision_to_live_mode(refreshed_state, decision, mode_label)
                self._last_decision = decision
                return  # just disables optimizer, no limit changes
            # Re-read live state right before computing manual targets so stale
            # per-cycle values cannot contaminate one-shot manual writes.
            current_state = await self._read_state()
            if self._manual_mode_override != mode_label:
                raise RuntimeError(f"Manual mode request '{mode_label}' was superseded before application completed")
            targets = self._manual_mode_targets(
                mode_label,
                current_state,
                include_block_flow_ess_limits=(mode_label == cfg.block_flow_option),
            )
            if targets:
                write_results = await self._apply_manual_mode_targets(
                    targets,
                    mode_label=mode_label,
                )
                failed = [name for name, ok in write_results.items() if not ok]
                if mode_label == cfg.block_flow_option:
                    self.set_manual_ess_overrides(
                        charge_kw=float(targets.get("ess_charge_limit")) if "ess_charge_limit" in targets else None,
                        discharge_kw=float(targets.get("ess_discharge_limit")) if "ess_discharge_limit" in targets else None,
                    )
                else:
                    self._manual_ess_charge_override_kw = None
                    self._manual_ess_discharge_override_kw = None
                refreshed_state = await self._read_state()
                if self._manual_mode_override != mode_label:
                    raise RuntimeError(f"Manual mode request '{mode_label}' was superseded before application completed")
                refreshed_state.sigenergy_mode = mode_label
                self._last_state = refreshed_state
                decision = self._decide(refreshed_state)
                self._freeze_decision_to_live_mode(refreshed_state, decision, mode_label)
                self._last_decision = decision
                if failed:
                    raise RuntimeError(
                        f"Manual mode target writes failed for: {', '.join(failed)}"
                    )

    # ------------------------------------------------------------------
    # Notification helpers
    # ------------------------------------------------------------------

    async def _handle_notifications(self, s: SolarState, d: Decision, prev: Optional[Decision], prev_state: Optional[SolarState] = None) -> None:
        cfg = self.cfg
        if not cfg.notification_service:
            return

        notify = lambda title, msg: self.ha.send_notification(cfg.notification_service, title, msg)
        measured_export_kw, _ = self._grid_export_kw_for_ordinary_msc_check(s)
        meaningful_export_threshold_kw = float(cfg.min_grid_transfer_kw)
        measured_export_active = bool(
            measured_export_kw is not None
            and measured_export_kw >= meaningful_export_threshold_kw
        )
        if prev is None:
            self._notif_export_active = measured_export_active
            if s.demand_window_observed:
                self._prev_demand_window = s.demand_window_active
            self._battery_full_alert_armed = s.battery_soc < 98.0
            self._battery_empty_alert_armed = s.battery_soc > 2.0
            return

        export_session_kwh = max(0.0, s.daily_export_kwh - s.export_session_start_kwh)
        import_session_kwh = max(0.0, s.daily_import_kwh - s.import_session_start_kwh)

        # Notify only on trusted, meaningful physical grid export. An export limit
        # is permission, not evidence that any energy is actually being exported.
        export_active_prev = self._notif_export_active
        if export_active_prev is None:
            previous_export_kw = None
            if prev_state is not None:
                previous_export_kw, _ = self._grid_export_kw_for_ordinary_msc_check(
                    prev_state
                )
            export_active_prev = bool(
                previous_export_kw is not None
                and previous_export_kw >= meaningful_export_threshold_kw
            )
        # Untrusted telemetry cannot establish either edge. Preserve the last
        # trustworthy classification until a fresh observation resumes.
        export_active_now = (
            export_active_prev
            if measured_export_kw is None
            else measured_export_active
        )
        export_started = (not export_active_prev) and export_active_now
        export_stopped = export_active_prev and (not export_active_now)
        self._notif_export_active = export_active_now

        # Export started
        if export_started:
            await self.ha.set_input_number(cfg.export_session_start, s.daily_export_kwh)
            await self.ha.logbook_log("SigEnergy Export",
                f"Export ENABLED → {d.export_limit:.1f} kW  FIT={s.feedin_price:.3f} $/kWh")
            now = datetime.now(timezone.utc)
            last_notice = self._last_export_start_notice_at
            if last_notice and (now - last_notice) < timedelta(minutes=20):
                logger.debug("Suppressing duplicate export started notification within cooldown window")
            else:
                self._last_export_start_notice_at = now
                if s.last_export_notification != "started":
                    if cfg.notify_export_started_stopped:
                        await notify("📤 SigEnergy: Export Started",
                            f"💲 FIT: {s.feedin_price:.3f} $/kWh\n"
                            f"⚡ Limit: {d.export_limit:.1f} kW\n"
                            f"🔋 Battery: {s.battery_soc:.0f}%\n"
                            f"🌙 Night: {d.is_evening_or_night}")
                    await self.ha.set_input_text(cfg.last_export_notification, "started")

        # Export stopped
        if export_stopped:
            await self.ha.logbook_log("SigEnergy Export",
                f"Export DISABLED → Session {export_session_kwh:.3f} kWh  FIT={s.feedin_price:.3f} $/kWh")
            if s.last_export_notification != "stopped":
                if cfg.notify_export_started_stopped:
                    await notify("🛑 SigEnergy: Export Stopped",
                        f"📤 Session: {export_session_kwh:.3f} kWh\n"
                        f"📈 Daily Total: {s.daily_export_kwh:.3f} kWh\n"
                        f"🔋 Battery: {s.battery_soc:.0f}%\n"
                        f"💲 FIT: {s.feedin_price:.3f} $/kWh")
                await self.ha.set_input_text(cfg.last_export_notification, "stopped")

        # Import started/stopped use near-zero semantics because holdoff mode uses 0.01
        near_zero = 0.011
        prev_import_active = prev.import_limit > near_zero
        now_import_active = d.import_limit > near_zero

        # Import started
        if not prev_import_active and now_import_active:
            await self.ha.set_input_number(cfg.import_session_start, s.daily_import_kwh)
            await self.ha.logbook_log("SigEnergy Import",
                f"Import ENABLED → {d.import_limit:.1f} kW  Price={s.current_price}")
            if s.last_import_notification != "started":
                if cfg.notify_import_started_stopped:
                    await notify("⚡ SigEnergy: Import Started",
                        f"💲 Price: {s.current_price:.3f} $/kWh\n"
                        f"📥 Limit: {d.import_limit:.1f} kW\n"
                        f"🔋 Battery: {s.battery_soc:.0f}%\n"
                        f"🌙 Night: {d.is_evening_or_night}")
                await self.ha.set_input_text(cfg.last_import_notification, "started")

        # Import stopped
        if prev_import_active and not now_import_active:
            await self.ha.logbook_log("SigEnergy Import",
                f"Import DISABLED → Session {import_session_kwh:.3f} kWh")
            if s.last_import_notification != "stopped":
                if cfg.notify_import_started_stopped:
                    await notify("🛑 SigEnergy: Import Stopped",
                        f"📥 Session: {import_session_kwh:.3f} kWh\n"
                        f"📈 Daily Total: {s.daily_import_kwh:.3f} kWh\n"
                        f"💲 Last price: ${s.current_price:.3f}/kWh\n"
                        f"🔋 Battery: {s.battery_soc:.0f}%")
                await self.ha.set_input_text(cfg.last_import_notification, "stopped")

        # Battery alerts
        prev_soc_was_ok = prev_state is None or prev_state.battery_soc >= d.battery_soc_required_to_sunrise
        if cfg.notify_battery_alerts and s.battery_soc < d.battery_soc_required_to_sunrise and prev_soc_was_ok:
            await notify("⚠️ Battery below reserve SoC",
                f"Battery below reserve ({d.battery_soc_required_to_sunrise:.0f}%): {s.battery_soc:.0f}%")

        # Battery full/empty anti-spam:
        # - Hysteresis arming avoids repeated alerts when SoC hovers around thresholds.
        # - Cooldown avoids notification floods from noisy sensors or restart loops.
        if s.battery_soc <= 97.0:
            self._battery_full_alert_armed = True
        if s.battery_soc >= 3.0:
            self._battery_empty_alert_armed = True

        now_utc = datetime.now(timezone.utc)
        alert_cooldown = timedelta(minutes=180)

        full_cooldown_ok = (
            self._last_battery_full_notice_at is None
            or (now_utc - self._last_battery_full_notice_at) >= alert_cooldown
        )
        empty_cooldown_ok = (
            self._last_battery_empty_notice_at is None
            or (now_utc - self._last_battery_empty_notice_at) >= alert_cooldown
        )

        if cfg.notify_battery_alerts and self._battery_empty_alert_armed and s.battery_soc <= 1.0 and empty_cooldown_ok:
            await notify("🪫 Battery Empty!", f"Battery SoC: {s.battery_soc:.0f}%")
            self._battery_empty_alert_armed = False
            self._last_battery_empty_notice_at = now_utc

        if cfg.notify_battery_alerts and self._battery_full_alert_armed and s.battery_soc >= 99.0 and full_cooldown_ok:
            await notify("🔋 Battery Full!", f"Battery SoC: {s.battery_soc:.0f}%")
            self._battery_full_alert_armed = False
            self._last_battery_full_notice_at = now_utc

        if cfg.notify_price_spike_alert and s.price_spike_active and (not prev or not prev.export_spike_active):
            await notify("📈 Price Spike Active",
                f"Buy: ${s.current_price:.3f}/kWh\nFIT: ${s.feedin_price:.3f}/kWh")

        # Trust loss is not a Demand Window edge. Preserve the last trustworthy
        # classification until a current ON/OFF observation resumes.
        if s.demand_window_observed:
            if (
                cfg.notify_demand_window_alert
                and s.demand_window_active
                and not self._prev_demand_window
            ):
                await notify("⏱️ Demand Window In Effect",
                    "Demand window active; import is blocked until it ends.")
            self._prev_demand_window = s.demand_window_active

    async def _handle_daily_summaries(self, s: SolarState, d: Decision) -> None:
        cfg = self.cfg
        if not cfg.notification_service:
            return
        now = datetime.now()
        notify = lambda title, msg: self.ha.send_notification(cfg.notification_service, title, msg)

        if cfg.notify_daily_summary:
            t = self._today_at(cfg.daily_summary_time)
            if abs((now - t).total_seconds()) < cfg.poll_interval_seconds:
                if self._last_daily_summary_date != now.date():
                    self._last_daily_summary_date = now.date()
                    await notify("☀️ SigEnergy Summary",
                        f"🔌 Use: {s.daily_load_kwh:.2f} kWh\n"
                        f"☀️ PV: {s.daily_pv_kwh:.2f} kWh\n"
                        f"🔋 Batt: +{s.daily_battery_charge_kwh:.2f} / -{s.daily_battery_discharge_kwh:.2f} kWh\n"
                        f"📥 Import: {s.daily_import_kwh:.2f} kWh\n"
                        f"📤 Export: {s.daily_export_kwh:.2f} kWh\n"
                        f"🔚 SoC: {s.battery_soc:.0f}%")

        if cfg.notify_morning_summary:
            t = self._today_at(cfg.morning_summary_time)
            if abs((now - t).total_seconds()) < cfg.poll_interval_seconds:
                if self._last_morning_summary_date != now.date():
                    self._last_morning_summary_date = now.date()
                    await notify("🌅 SigEnergy Morning",
                        f"☀️ PV forecast today: {s.forecast_today_kwh:.1f} kWh\n"
                        f"🔋 Batt discharge so far: {s.daily_battery_discharge_kwh:.2f} kWh\n"
                        f"🔚 SoC: {s.battery_soc:.0f}%")

    # ==================================================================
    # Private calculation helpers (pure functions; no I/O)
    # ==================================================================

    @staticmethod
    def _today_at(time_str: str) -> datetime:
        """Return today's date combined with a HH:MM or HH:MM:SS string."""
        try:
            parts = time_str.split(":")
            h, m = int(parts[0]), int(parts[1])
            s = int(parts[2]) if len(parts) > 2 else 0
            return datetime.now().replace(hour=h, minute=m, second=s, microsecond=0)
        except (ValueError, IndexError, AttributeError):
            logger.warning("Invalid time string in config: %r — using end of day", time_str)
            return datetime.now().replace(hour=23, minute=59, second=59, microsecond=0)

    def _day_window(self, s: SolarState):
        """Return (day_start_ts, day_end_ts) in Unix seconds."""
        now_ts = datetime.now().timestamp()
        sunrise_ts = s.next_sunrise_ts or now_ts
        if s.sun_above_horizon:
            actual_sunrise = sunrise_ts - 86400
        else:
            actual_sunrise = sunrise_ts
        day_start = actual_sunrise + 3600

        sunset_ts = s.next_sunset_ts or now_ts
        day_end = sunset_ts - self.cfg.evening_mode_hours_before_sunset * 3600
        return day_start, day_end

    def _battery_soc_required_to_sunrise(self, s: SolarState) -> float:
        """Dynamic overnight SoC target based on current load until sunrise."""
        cfg = self.cfg
        cap = s.battery_capacity_kwh
        sunrise_ts = s.next_sunrise_ts
        if not sunrise_ts:
            return cfg.night_reserve_soc + cfg.night_reserve_buffer

        now_ts = datetime.now().timestamp()
        sunset_ts = s.next_sunset_ts or now_ts
        if s.sun_above_horizon:
            start_ts = sunset_ts
        else:
            start_ts = now_ts

        target_ts = sunrise_ts + 3600
        hours = max(0.0, (target_ts - start_ts) / 3600)
        load_kw = s.load_kw
        energy_need_kwh = load_kw * hours * cfg.sunrise_safety_factor
        need_pct = (energy_need_kwh / cap) * 100 if cap > 0 else 0
        target = need_pct + cfg.sunrise_buffer_percent
        return max(target, cfg.sunrise_reserve_soc)

    def _manual_import_recent_for_value_gate(self) -> bool:
        # TODO: wire this to an explicit manual import or force-import audit signal when one exists.
        return False

    def _topoff_target_soc(self) -> float:
        # PV-surplus export requires a genuinely full battery; ordinary daytime
        # import top-up remains governed separately by daytime_topup_max_soc.
        return 100.0

    def _bounded_pv_only_high_ceiling(
        self,
        s: SolarState,
    ) -> tuple[float, Optional[float]]:
        authoritative_cap_kw = (
            float(s.grid_export_limit_entity_max_kw)
            if self._valid_grid_export_cap_kw(s.grid_export_limit_entity_max_kw)
            else None
        )
        bounded_ceiling_kw = self._bound_grid_export_request_kw(
            s,
            max(float(self.cfg.export_limit_high), 0.0),
        )
        return bounded_ceiling_kw, authoritative_cap_kw

    def _battery_discharge_kw_for_pv_only_check(self, s: SolarState) -> tuple[Optional[float], str]:
        inputs = s.hvac_solar_inputs
        if inputs.live_snapshot:
            direct = inputs.battery_power
            if direct.available and direct.fresh:
                try:
                    direct_battery_power_kw = float(direct.value)
                except (TypeError, ValueError, OverflowError):
                    direct_battery_power_kw = math.nan
                if math.isfinite(direct_battery_power_kw):
                    return max(0.0, -direct_battery_power_kw), "direct_battery_sensor"

            # A present-but-stale/unusable direct sensor is not proof. Derivation is
            # allowed only when every independent power input is fresh and available;
            # this prevents unavailable PV/load values defaulted to 0.0 from looking
            # like a trustworthy zero-discharge measurement.
            derived_observations = (
                inputs.grid_import_power,
                inputs.grid_export_power,
                inputs.pv_power,
                inputs.load_power,
            )
            if not all(
                observation.available and observation.fresh
                for observation in derived_observations
            ):
                return None, "unknown"
            if s.derived_power_flow_coherent is not True:
                return None, "unknown"
            try:
                measured_import, measured_export, pv_kw, load_kw = (
                    float(observation.value) for observation in derived_observations
                )
            except (TypeError, ValueError, OverflowError):
                return None, "unknown"
            if not all(
                math.isfinite(value)
                for value in (measured_import, measured_export, pv_kw, load_kw)
            ):
                return None, "unknown"
            if any(
                value < 0.0
                for value in (measured_import, measured_export, pv_kw, load_kw)
            ):
                return None, "unknown"
            battery_power_kw = (
                pv_kw
                + measured_import
                - measured_export
                - load_kw
            )
            return max(0.0, -battery_power_kw), "measured_grid_flow"

        # Hand-built unit SolarState objects predate the freshness evidence above.
        # Preserve their finite raw-field behavior without weakening live snapshots.
        if s.battery_power_sensor_kw is not None:
            direct_battery_power_kw = float(s.battery_power_sensor_kw)
            if math.isfinite(direct_battery_power_kw):
                return max(0.0, -direct_battery_power_kw), "direct_battery_sensor"
            return None, "unknown"
        if s.grid_import_power_kw is not None and s.grid_export_power_kw is not None:
            derived_inputs = (
                float(s.grid_import_power_kw),
                float(s.grid_export_power_kw),
                float(s.pv_kw),
                float(s.load_kw),
            )
            if not all(math.isfinite(value) for value in derived_inputs):
                return None, "unknown"
            if any(value < 0.0 for value in derived_inputs):
                return None, "unknown"
            measured_import = derived_inputs[0]
            measured_export = derived_inputs[1]
            battery_power_kw = derived_inputs[2] + measured_import - measured_export - derived_inputs[3]
            return max(0.0, -battery_power_kw), "measured_grid_flow"
        return None, "unknown"

    def _coherent_physical_relief_flows(
        self,
        s: SolarState,
    ) -> tuple[Optional[float], Optional[float], str]:
        """Return coherent export and charge flows for Morning Slow relief."""
        inputs = s.hvac_solar_inputs
        if inputs.live_snapshot:
            derived_observations = (
                inputs.grid_import_power,
                inputs.grid_export_power,
                inputs.pv_power,
                inputs.load_power,
            )
            if not all(
                observation.available and observation.fresh
                for observation in derived_observations
            ):
                return None, None, "unknown"
            if s.derived_power_flow_coherent is not True:
                return None, None, "unknown"
            try:
                measured_import, measured_export, pv_kw, load_kw = (
                    float(observation.value) for observation in derived_observations
                )
            except (TypeError, ValueError, OverflowError):
                return None, None, "unknown"
            if not all(
                math.isfinite(value)
                for value in (measured_import, measured_export, pv_kw, load_kw)
            ):
                return None, None, "unknown"
            if any(
                value < 0.0
                for value in (measured_import, measured_export, pv_kw, load_kw)
            ):
                return None, None, "unknown"
            battery_power_kw = (
                pv_kw
                + measured_import
                - measured_export
                - load_kw
            )
            return (
                measured_export,
                max(0.0, battery_power_kw),
                "coherent_measured_grid_flow",
            )

        # Hand-built unit SolarState objects predate live freshness/coherence
        # evidence. Preserve their finite raw-field behavior for compatibility.
        if s.grid_export_power_kw is None:
            return None, None, "unknown"
        try:
            measured_export = float(s.grid_export_power_kw)
        except (TypeError, ValueError, OverflowError):
            return None, None, "unknown"
        if not math.isfinite(measured_export) or measured_export < 0.0:
            return None, None, "unknown"

        if s.battery_power_sensor_kw is not None:
            try:
                direct_battery_power_kw = float(s.battery_power_sensor_kw)
            except (TypeError, ValueError, OverflowError):
                return None, None, "unknown"
            if math.isfinite(direct_battery_power_kw):
                return (
                    measured_export,
                    max(0.0, direct_battery_power_kw),
                    "legacy_direct_flow_fields",
                )
            return None, None, "unknown"
        if s.grid_import_power_kw is not None and s.grid_export_power_kw is not None:
            try:
                derived_inputs = (
                    float(s.grid_import_power_kw),
                    float(s.grid_export_power_kw),
                    float(s.pv_kw),
                    float(s.load_kw),
                )
            except (TypeError, ValueError, OverflowError):
                return None, None, "unknown"
            if not all(math.isfinite(value) for value in derived_inputs):
                return None, None, "unknown"
            if any(value < 0.0 for value in derived_inputs):
                return None, None, "unknown"
            measured_import, measured_export, pv_kw, load_kw = derived_inputs
            battery_power_kw = pv_kw + measured_import - measured_export - load_kw
            return (
                measured_export,
                max(0.0, battery_power_kw),
                "legacy_derived_flow_fields",
            )
        return None, None, "unknown"

    def _grid_export_kw_for_ordinary_msc_check(
        self,
        s: SolarState,
    ) -> tuple[Optional[float], str]:
        """Return trusted non-negative grid export for ordinary MSC flow safety."""
        inputs = s.hvac_solar_inputs
        if inputs.live_snapshot:
            observed = inputs.grid_export_power
            if not (observed.available and observed.fresh):
                return None, "unknown"
            try:
                grid_export_kw = float(observed.value)
            except (TypeError, ValueError, OverflowError):
                return None, "unknown"
            if not math.isfinite(grid_export_kw):
                return None, "unknown"
            if grid_export_kw < 0.0:
                return None, "unknown"
            return grid_export_kw, "direct_grid_export_sensor"

        # Hand-built unit SolarState objects predate the freshness evidence above.
        if s.grid_export_power_kw is None:
            return None, "unknown"
        try:
            grid_export_kw = float(s.grid_export_power_kw)
        except (TypeError, ValueError, OverflowError):
            return None, "unknown"
        if not math.isfinite(grid_export_kw):
            return None, "unknown"
        if grid_export_kw < 0.0:
            return None, "unknown"
        return grid_export_kw, "raw_grid_export_field"

    def _optimizer_import_topup_summary_today(self) -> dict[str, Any]:
        now = datetime.now(self._tz)
        return self._import_topup_ledger.summary(
            now.date().isoformat(), source=self._import_topup_source(), observed_at=now,
        )

    @staticmethod
    def _known_import_cost_floor(import_summary: dict[str, Any]) -> Optional[float]:
        """Return the available priced lower bound without certifying coverage."""
        raw_price = import_summary.get("today_highest_actual_import_price")
        if raw_price is None or isinstance(raw_price, bool):
            return None
        try:
            price = float(raw_price)
        except (TypeError, ValueError, OverflowError):
            return None
        return price if math.isfinite(price) else None

    @staticmethod
    def _reserve_planning_diagnostics(
        s: SolarState, required_soc: Optional[float],
    ) -> dict[str, float | bool | str | None]:
        """Describe the existing reserve estimate without changing its control floor."""
        result: dict[str, float | bool | str | None] = {
            "reserve_planning_required_kwh": None,
            "reserve_planning_full_capacity_shortfall_kwh": None,
            "reserve_planning_exceeds_full_capacity": None,
            "reserve_planning_basis": "current_load_projection_and_existing_floors",
            "reserve_planning_reason": "not_evaluated",
        }
        if required_soc is None:
            return result
        try:
            required = float(required_soc)
            if isinstance(required_soc, bool) or not math.isfinite(required) or required < 0:
                raise ValueError("invalid requirement")
        except (TypeError, ValueError, OverflowError):
            result["reserve_planning_reason"] = "requirement_unavailable"
            return result
        try:
            raw_capacity = s.battery_capacity_kwh
            capacity = float(raw_capacity)
            if isinstance(raw_capacity, bool) or not math.isfinite(capacity) or capacity <= 0:
                raise ValueError("invalid capacity")
        except (TypeError, ValueError, OverflowError):
            result["reserve_planning_reason"] = "capacity_unavailable"
            return result
        required_kwh = capacity * (required / 100.0)
        shortfall_kwh = capacity * (max(0.0, required - 100.0) / 100.0)
        if not math.isfinite(required_kwh) or not math.isfinite(shortfall_kwh):
            result["reserve_planning_reason"] = "projection_out_of_range"
            return result
        result.update({
            "reserve_planning_required_kwh": required_kwh,
            "reserve_planning_full_capacity_shortfall_kwh": shortfall_kwh,
            "reserve_planning_exceeds_full_capacity": required > 100.0,
            "reserve_planning_reason": (
                "exceeds_nominal_capacity" if required > 100.0 else "within_nominal_capacity"
            ),
        })
        return result

    def _export_value_gate_advisory(
        self,
        s: SolarState,
        *,
        desired_export_limit: float,
        sunrise_soc_target: float,
        soc_required: float,
        productive_solar_end_ts: Optional[float],
        now_ts: float,
        export_spike_active: bool,
        import_summary: dict[str, Any] | None = None,
    ) -> dict[str, float | bool | str | None]:
        cfg = self.cfg
        fit_price = float(s.feedin_price or 0.0)
        fit_cents = fit_price * 100.0
        if import_summary is None:
            import_summary = self._optimizer_import_topup_summary_today()

        def _mode_text() -> str:
            if bool(cfg.export_value_gate_enabled or cfg.export_value_gate_dry_run):
                return "Advisory only"
            return "Disabled"

        gate_active = bool(cfg.export_value_gate_enabled or cfg.export_value_gate_dry_run)
        if not gate_active:
            today_highest_actual_import_price = self._known_import_cost_floor(import_summary)
            import_cost_export_floor = today_highest_actual_import_price
            import_cost_floor_unknown = bool(import_summary.get("import_cost_floor_unknown", False))
            return {
                **self._reserve_planning_diagnostics(s, None),
                "protected_reserve_soc": 0.0,
                "export_surplus_soc": 0.0,
                "stored_energy_value_floor": 0.0,
                "today_import_topup_kwh": float(import_summary.get("today_import_topup_kwh") or 0.0),
                "today_highest_actual_import_price": today_highest_actual_import_price,
                "import_cost_export_floor": import_cost_export_floor,
                "effective_battery_export_floor": import_cost_export_floor or 0.0,
                "import_cost_floor_trusted": bool(import_summary.get("import_cost_floor_trusted", True)),
                "import_cost_floor_unknown": import_cost_floor_unknown,
                "export_value_gate_would_allow": False,
                "export_value_gate_would_block": False,
                "export_value_gate_reason": (
                    "Value gate disabled."
                    + (_IMPORT_COST_HISTORY_WARNING if import_cost_floor_unknown else "")
                ),
                "export_value_gate_block_reason": "disabled",
                "export_value_gate_mode": _mode_text(),
                "export_value_gate_fit_cents": fit_cents,
                "export_value_gate_floor_cents": 0.0,
                "export_value_gate_difference_cents": fit_cents,
            }

        cap = max(float(s.battery_capacity_kwh or 0.0), 0.1)
        useful_solar_ts = None
        if s.next_sunrise_ts:
            useful_solar_ts = s.next_sunrise_ts + max(cfg.export_value_gate_useful_solar_offset_hours, 0.0) * 3600

        start_ts = now_ts
        if productive_solar_end_ts is not None:
            start_ts = max(now_ts, productive_solar_end_ts)
        elif s.sun_above_horizon and s.next_sunset_ts:
            start_ts = max(now_ts, s.next_sunset_ts)

        if useful_solar_ts is None:
            useful_solar_hours = max(float(s.hours_to_sunrise or 0.0), 0.0) + max(
                cfg.export_value_gate_useful_solar_offset_hours,
                0.0,
            )
        else:
            useful_solar_hours = max(0.0, (useful_solar_ts - start_ts) / 3600)

        expected_load_until_useful_solar_kwh = (
            max(float(s.load_kw or 0.0), 0.0)
            * useful_solar_hours
            * max(float(cfg.sunrise_safety_factor or 0.0), 0.1)
        )
        useful_solar_soc = ((expected_load_until_useful_solar_kwh / cap) * 100.0) + cfg.sunrise_buffer_percent
        protected_reserve_soc = max(
            float(cfg.export_value_gate_min_floor),
            float(cfg.sunrise_reserve_soc),
            float(sunrise_soc_target),
            float(soc_required),
            useful_solar_soc,
        )
        export_surplus_soc = max(0.0, float(s.battery_soc) - protected_reserve_soc)
        reserve_planning = self._reserve_planning_diagnostics(s, protected_reserve_soc)

        manual_import_recent = self._manual_import_recent_for_value_gate()
        avoided_import_price = max(float(s.current_price or 0.0), float(cfg.export_threshold_low), 0.0)
        manual_import_premium = cfg.export_value_gate_manual_import_premium if manual_import_recent else 0.0
        forecast_modifier = min(
            float(cfg.export_value_gate_safety_margin),
            max(0.0, float(s.forecast_tomorrow_kwh or 0.0) - expected_load_until_useful_solar_kwh) / cap * 0.01,
        )
        stored_energy_value_floor = max(
            float(cfg.export_threshold_low),
            avoided_import_price
            + float(cfg.export_value_gate_safety_margin)
            + float(cfg.export_value_gate_winter_premium)
            + float(cfg.export_value_gate_cooling_premium)
            + manual_import_premium
            - forecast_modifier,
        )
        today_import_topup_kwh = float(import_summary.get("today_import_topup_kwh") or 0.0)
        today_highest_actual_import_price = self._known_import_cost_floor(import_summary)
        import_cost_export_floor = today_highest_actual_import_price
        import_cost_floor_trusted = bool(import_summary.get("import_cost_floor_trusted", True))
        import_cost_floor_unknown = bool(import_summary.get("import_cost_floor_unknown", False))
        effective_battery_export_floor = max(
            stored_energy_value_floor,
            import_cost_export_floor if import_cost_export_floor is not None else 0.0,
        )
        floor_cents = effective_battery_export_floor * 100.0
        difference_cents = fit_cents - floor_cents

        desired_export_active = desired_export_limit > 0.01
        spike_override_threshold = float(cfg.export_value_gate_spike_override_threshold)
        if spike_override_threshold <= 0:
            spike_override_threshold = float(cfg.export_spike_threshold)

        def _payload(
            *,
            would_allow: bool,
            would_block: bool,
            reason: str,
            block_reason: str,
        ) -> dict[str, float | bool | str | None]:
            return {
                **reserve_planning,
                "protected_reserve_soc": protected_reserve_soc,
                "export_surplus_soc": export_surplus_soc,
                "stored_energy_value_floor": stored_energy_value_floor,
                "today_import_topup_kwh": today_import_topup_kwh,
                "today_highest_actual_import_price": today_highest_actual_import_price,
                "import_cost_export_floor": import_cost_export_floor,
                "effective_battery_export_floor": effective_battery_export_floor,
                "import_cost_floor_trusted": import_cost_floor_trusted,
                "import_cost_floor_unknown": import_cost_floor_unknown,
                "export_value_gate_would_allow": would_allow,
                "export_value_gate_would_block": would_block,
                "export_value_gate_reason": (
                    reason + (_IMPORT_COST_HISTORY_WARNING if import_cost_floor_unknown else "")
                ),
                "export_value_gate_block_reason": block_reason,
                "export_value_gate_mode": _mode_text(),
                "export_value_gate_fit_cents": fit_cents,
                "export_value_gate_floor_cents": floor_cents,
                "export_value_gate_difference_cents": difference_cents,
            }

        if not desired_export_active:
            return _payload(
                would_allow=False,
                would_block=False,
                reason="No live export is active, so value gate does not apply.",
                block_reason="inactive",
            )

        if export_surplus_soc <= 0.05:
            return _payload(
                would_allow=False,
                would_block=True,
                reason=(
                    "Would block export because battery is at or below protected reserve "
                    f"{protected_reserve_soc:.1f}% for evening/load until useful solar."
                    + (
                        " This is a projected load requirement, not a charge target; "
                        f"it exceeds full nominal battery capacity by "
                        f"{reserve_planning['reserve_planning_full_capacity_shortfall_kwh']:.2f} kWh."
                        if reserve_planning.get("reserve_planning_exceeds_full_capacity") is True
                        else ""
                    )
                ),
                block_reason="protected_reserve",
            )

        if (
            export_spike_active
            and spike_override_threshold > 0
            and float(s.feedin_price or 0.0) >= spike_override_threshold
            and float(s.feedin_price or 0.0) >= effective_battery_export_floor
        ):
            return _payload(
                would_allow=True,
                would_block=False,
                reason=(
                    "Would allow export because spike feed-in price "
                    f"{fit_cents:.0f}c/kWh exceeds override {(spike_override_threshold * 100.0):.0f}c/kWh "
                    f"and meets effective battery export floor {floor_cents:.0f}c/kWh "
                    f"with {export_surplus_soc:.1f}% above protected reserve."
                ),
                block_reason="spike_override",
            )

        if float(s.feedin_price or 0.0) >= effective_battery_export_floor:
            return _payload(
                would_allow=True,
                would_block=False,
                reason=(
                    "Would allow export because feed-in price "
                    f"{fit_cents:.0f}c/kWh meets effective battery export floor {floor_cents:.0f}c/kWh "
                    f"with {export_surplus_soc:.1f}% above protected reserve."
                ),
                block_reason="price_meets_floor",
            )

        if (
            import_cost_export_floor is not None
            and float(s.feedin_price or 0.0) < import_cost_export_floor
        ):
            return _payload(
                would_allow=False,
                would_block=True,
                reason=(
                    "Would block export because feed-in price "
                    f"{fit_cents:.0f}c/kWh is below today's highest actual optimizer import cost "
                    f"{(import_cost_export_floor * 100.0):.0f}c/kWh."
                ),
                block_reason="price_below_import_cost_floor",
            )

        return _payload(
            would_allow=False,
            would_block=True,
            reason=(
                "Would block export because feed-in price "
                f"{fit_cents:.0f}c/kWh is below effective battery export floor {floor_cents:.0f}c/kWh "
                "and battery is protected for evening/load until useful solar."
            ),
            block_reason="price_below_floor",
        )

    def _negative_price_in_window(
        self,
        s: SolarState,
        now_ts: float,
        cutoff_ts: float,
    ) -> bool:
        if s.price_forecast_source_trusted is False:
            return False
        try:
            now_ts = float(now_ts)
            cutoff_ts = float(cutoff_ts)
        except (TypeError, ValueError, OverflowError):
            return False
        if (
            not math.isfinite(now_ts)
            or not math.isfinite(cutoff_ts)
            or cutoff_ts < now_ts
        ):
            return False
        for f in s.price_forecast_entries:
            if not isinstance(f, dict):
                continue
            try:
                raw_ts = forecast_entry_time(f, self.cfg.price_forecast_time_key)
                if isinstance(raw_ts, bool):
                    continue
                ts = self._parse_ts(raw_ts)
                price = forecast_entry_value(f, self.cfg.price_forecast_value_key)
                if (
                    ts is not None
                    and math.isfinite(ts)
                    and price is not None
                    and math.isfinite(price)
                    and now_ts <= ts <= cutoff_ts
                    and price < 0
                ):
                    return True
            except (TypeError, ValueError, OverflowError):
                continue
        return False

    def _negative_price_forecast_ahead(self, s: SolarState, now_ts: float) -> bool:
        cutoff_ts = now_ts + self.cfg.negative_price_forecast_lookahead_hours * 3600
        return self._negative_price_in_window(s, now_ts, cutoff_ts)

    def _standby_holdoff_cutoff_ts(self, now_ts: float) -> float:
        now_local = datetime.fromtimestamp(now_ts, tz=self._tz)
        try:
            parts = self.cfg.standby_holdoff_end_time.split(":")
            hour, minute = int(parts[0]), int(parts[1])
            second = int(parts[2]) if len(parts) > 2 else 0
            cutoff = now_local.replace(
                hour=hour,
                minute=minute,
                second=second,
                microsecond=0,
            )
        except (ValueError, IndexError, AttributeError):
            logger.warning(
                "Invalid time string in config: %r — using end of day",
                self.cfg.standby_holdoff_end_time,
            )
            cutoff = now_local.replace(hour=23, minute=59, second=59, microsecond=0)
        return cutoff.timestamp()

    def _negative_price_before_cutoff(self, s: SolarState, now_ts: float) -> bool:
        cutoff_ts = self._standby_holdoff_cutoff_ts(now_ts)
        return self._negative_price_in_window(s, now_ts, cutoff_ts)

    def _normalize_detailed_forecast(
        self,
        forecasts: object,
    ) -> Optional[list[tuple[float, float]]]:
        return normalize_solcast_detailed_forecast(
            forecasts, period_hours=self.cfg.solcast_forecast_period_hours,
        )

    def _detailed_forecast_covers(
        self,
        forecasts: Optional[list[tuple[float, float]]],
        start_ts: float,
        end_ts: float,
    ) -> bool:
        return solcast_detailed_forecast_covers(
            forecasts, start_ts, end_ts,
            period_hours=self.cfg.solcast_forecast_period_hours, tz=self._tz,
        )

    def _refill_timing_assessment(
        self,
        detailed_periods: Optional[list[tuple[float, float]]],
        *,
        detailed_source_trusted: bool,
        window_start_ts: Optional[float],
        refill_deadline_ts: Optional[float],
        slow_charge_end_ts: float,
        fill_need_kwh: float,
        slow_phase_enabled: bool,
        trusted_charge_capability_kw: Optional[float],
    ) -> dict[str, Any]:
        """Assess refill timing without treating aggregate energy as rate proof."""
        result: dict[str, Any] = {
            "evidence_trusted": False,
            "coverage": False,
            "timing_passed": False,
            "normal_only_timing_passed": False,
            "reason": "unavailable",
            "fill_need_kwh": float(fill_need_kwh),
            "slow_charge_opportunity_kwh": None,
            "normal_charge_opportunity_kwh": None,
            "timed_charge_opportunity_kwh": None,
            "safe_timed_charge_opportunity_kwh": None,
            "normal_only_safe_timed_charge_opportunity_kwh": None,
            "slow_charge_capability_kw": None,
            "normal_charge_capability_kw": None,
        }
        if not detailed_source_trusted or detailed_periods is None:
            result["reason"] = "detailed_forecast_untrusted"
            return result
        if window_start_ts is None or refill_deadline_ts is None:
            result["reason"] = "refill_deadline_untrusted"
            return result
        if refill_deadline_ts <= window_start_ts:
            result["reason"] = "refill_window_closed"
            return result
        if not self._detailed_forecast_covers(
            detailed_periods,
            window_start_ts,
            refill_deadline_ts,
        ):
            result["reason"] = "detailed_forecast_does_not_cover_refill_window"
            return result
        result["coverage"] = True
        if not self._valid_hw_cap_kw(trusted_charge_capability_kw):
            result["reason"] = "charge_capability_untrusted"
            return result

        try:
            hardware_cap_kw = float(trusted_charge_capability_kw)
            normal_request_kw = max(0.0, float(self.cfg.ess_charge_limit_value))
            normal_cap_kw = self._bound_ess_request_kw(
                normal_request_kw,
                hardware_cap_kw,
            )
            slow_request_kw = (
                max(0.0, float(self.cfg.morning_slow_charge_rate_kw))
                if slow_phase_enabled
                else normal_cap_kw
            )
            slow_cap_kw = self._bound_ess_request_kw(
                slow_request_kw,
                hardware_cap_kw,
            )
            effective_slow_end_ts = (
                slow_charge_end_ts if slow_phase_enabled else window_start_ts
            )
            budget = _piecewise_refill_timing_budget(
                detailed_periods,
                forecast_period_hours=float(self.cfg.solcast_forecast_period_hours),
                window_start_ts=window_start_ts,
                refill_deadline_ts=refill_deadline_ts,
                slow_charge_end_ts=effective_slow_end_ts,
                base_load_kw=float(self.cfg.morning_slow_charge_base_load_kw),
                slow_charge_capability_kw=slow_cap_kw,
                normal_charge_capability_kw=normal_cap_kw,
                fill_need_kwh=fill_need_kwh,
                safety_factor=float(self.cfg.forecast_safety_charging),
            )
            normal_only_budget = _piecewise_refill_timing_budget(
                detailed_periods,
                forecast_period_hours=float(self.cfg.solcast_forecast_period_hours),
                window_start_ts=window_start_ts,
                refill_deadline_ts=refill_deadline_ts,
                slow_charge_end_ts=window_start_ts,
                base_load_kw=float(self.cfg.morning_slow_charge_base_load_kw),
                slow_charge_capability_kw=normal_cap_kw,
                normal_charge_capability_kw=normal_cap_kw,
                fill_need_kwh=fill_need_kwh,
                safety_factor=float(self.cfg.forecast_safety_charging),
            )
        except (TypeError, ValueError, OverflowError):
            result["reason"] = "invalid_refill_timing_input"
            return result

        result.update(budget)
        result.update(
            {
                "evidence_trusted": True,
                "normal_only_timing_passed": bool(
                    normal_only_budget["timing_passed"]
                ),
                "normal_only_safe_timed_charge_opportunity_kwh": (
                    normal_only_budget["safe_timed_charge_opportunity_kwh"]
                ),
                "slow_charge_capability_kw": slow_cap_kw,
                "normal_charge_capability_kw": normal_cap_kw,
            }
        )
        if bool(budget["timing_passed"]):
            result["reason"] = "refill_feasible_with_slow_cap"
        elif bool(normal_only_budget["timing_passed"]):
            result["reason"] = "slow_cap_makes_refill_infeasible"
        else:
            result["reason"] = "refill_infeasible_even_at_normal_capability"
        return result

    @staticmethod
    def _trusted_morning_daily_pv_forecast(
        observation: HVACObservedValue,
        detail_total_kwh: Optional[float],
        report_day_start_ts: float,
        report_day_end_ts: float,
        observed_at_ts: float,
    ) -> Optional[float]:
        total_kwh = observation.value
        report_ts = observation.observed_at_ts
        if not (
            observation.available and isinstance(total_kwh, (int, float))
            and not isinstance(total_kwh, bool) and math.isfinite(total_kwh)
            and total_kwh >= 0.0
            and report_ts is not None and math.isfinite(report_ts)
            and report_ts <= observed_at_ts + 5.0
        ):
            return None
        current_report = (
            observation.fresh and report_day_start_ts <= report_ts < report_day_end_ts
        )
        if detail_total_kwh is not None:
            return float(total_kwh) if math.isclose(
                total_kwh, detail_total_kwh, rel_tol=0.0, abs_tol=0.01,
            ) else None
        return float(total_kwh) if current_report else None

    def _detailed_forecast_energy_for_window(
        self,
        forecasts: object,
        start_ts: float,
        end_ts: float,
    ) -> Optional[float]:
        return solcast_detailed_forecast_energy_for_window(
            forecasts, start_ts, end_ts,
            period_hours=self.cfg.solcast_forecast_period_hours, tz=self._tz,
        )

    def _productive_solar_end_ts(
        self,
        s: SolarState,
        sunset_ts: float,
        now_ts: float,
        *,
        detailed_periods: Optional[list[tuple[float, float]]] = None,
    ) -> Optional[float]:
        cfg = self.cfg
        threshold = cfg.productive_solar_threshold_kw
        forecasts = detailed_periods
        if forecasts is None:
            forecasts = []
            for forecast in s.solcast_detailed:
                if not isinstance(forecast, dict):
                    continue
                try:
                    forecasts.append(
                        (
                            self._parse_ts(forecast.get("period_start", "")),
                            float(forecast.get("pv_estimate", 0)),
                        )
                    )
                except Exception:
                    continue
        if not forecasts:
            return None
        found = None
        try:
            sunset_day = datetime.fromtimestamp(sunset_ts, tz=self._tz).date()
            now_day = datetime.fromtimestamp(now_ts, tz=self._tz).date()
        except (OSError, OverflowError, ValueError):
            return None
        productive_day = sunset_day
        productive_cutoff_ts = sunset_ts
        if (
            s.solcast_detailed_source_trusted is not None
            and sunset_day == now_day + timedelta(days=1)
        ):
            productive_day = now_day
            productive_cutoff_ts = datetime.combine(
                now_day + timedelta(days=1),
                time.min,
                tzinfo=self._tz,
            ).timestamp()
        for f_ts, pv_kw in reversed(forecasts):
            try:
                forecast_day = datetime.fromtimestamp(f_ts, tz=self._tz).date()
            except (OSError, OverflowError, ValueError):
                continue
            if (
                f_ts
                and math.isfinite(f_ts)
                and forecast_day == productive_day
                and f_ts <= productive_cutoff_ts
                and math.isfinite(pv_kw)
                and pv_kw >= threshold
            ):
                found = f_ts
                break
        return found

    def _dump_control_current(self, s: SolarState) -> bool:
        return bool(
            s.hvac_solar_inputs.live_snapshot and self._ws_connected
            and getattr(s, "_msc_read_identity", None) == self._msc_maintenance_identity()
            and s.sigenergy_mode_observed and s.sigenergy_mode == self.cfg.automated_option
            and not self._manual_mode_override and not self._direct_ess_overrides
            and s.ha_control_enabled and s.ha_control_switch_available and s.ha_control_switch_state == "on"
            and s.demand_window_observed and not s.demand_window_active
            and s.current_import_limit_observed and 0 <= s.current_import_limit <= .011
            and s.battery_capacity_trusted and s.available_discharge_energy_trusted
            and s.battery_soc_trusted and self.cfg.morning_dump_min_soc < s.battery_soc <= 100
            and s.pv_power_trusted and s.load_power_trusted
            and self._accepted_restrictive_settlement is None and self._accepted_restrictive_retry is None
            and self._discharge_resume is None
        )

    def _completed_dump_anchor(self, window, s: SolarState, d: Decision) -> DumpAnchor | None:
        deadline = d.trace_values.get("morning_slow_refill_deadline_ts")
        if (self._dump_recovery_used == window[0] or not deadline
                or not d.trace_gates.get("morning_dump_refill_timing_feasible")
                or not d.trace_gates.get("morning_dump_pv_forecast_floor_passed")
                or not d.trace_gates.get("solar_provider_authority_trusted")
                or not self._solar_provider_verified_evidence or not self._dump_control_current(s)):
            return None
        return DumpAnchor(window, deadline, (s._msc_read_identity, self._operator_epoch),
                          self._solar_provider_verified_evidence, monotonic())

    def _start_dump_recovery(self, anchor: DumpAnchor, s: SolarState, d: Decision) -> DumpRecovery | None:
        # A missing deadline masks later checks in the normal timing assessment.
        # Recompute with the previous horizon ONLY to veto a coincident deficit.
        now = monotonic()
        day, _, end = anchor.window
        if not (
            self._morning_dump_retired_window_id == day and self._dump_recovery_used != day
            and d.trace_values.get("morning_dump_refill_retire_candidate") == anchor.window
            and d.trace_values.get("morning_dump_refill_timing_reason") == "refill_deadline_untrusted"
            and s.sun_state_observation_trusted is False and not s.sunset_observation_trusted
            and s.current_ems_mode in DISCHARGE_MODES and self._msc_report_is_current(s, ems=True)
            and s.ems_mode_observed and self._dump_control_current(s)
            and anchor.identity == (s._msc_read_identity, self._operator_epoch)
            and 0 <= now - anchor.completed <= 15
            and s.solcast_provider_continuity and self._solar_provider_verified_evidence == anchor.provider
            and self._solar_provider_metadata_loss_only(s, self._solar_provider_payload_evidence(s))
            and s.morning_daily_pv_forecast_kwh.get(day, 0) >= self.cfg.morning_min_daily_pv_forecast_kwh
        ):
            return None
        check = self._refill_timing_assessment(
            self._normalize_detailed_forecast(s.solcast_detailed), detailed_source_trusted=True,
            window_start_ts=end, refill_deadline_ts=anchor.deadline,
            slow_charge_end_ts=d.trace_values["morning_slow_owner_end_ts"],
            fill_need_kwh=d.trace_values["bat_fill_need_kwh"],
            slow_phase_enabled=self.cfg.morning_slow_charge_enabled,
            trusted_charge_capability_kw=self._trusted_charge_capability_kw(s),
        )
        if not check["evidence_trusted"] or not check["timing_passed"]:
            return None
        self._dump_recovery_used = day
        self._dump_generation += 1
        return DumpRecovery(anchor, now, now)

    def _dump_dispatch_current(
        self, s: SolarState, recovery: DumpRecovery, evidence: dict | None = None,
    ) -> bool:
        anchor = recovery.anchor
        observed = datetime.now(timezone.utc)
        wall = observed.timestamp()
        if evidence is not None:
            cfg = self.cfg
            sun = evidence.get(cfg.sun_entity) or {}
            attrs = sun.get("attributes") or {}
            demand = evidence.get(cfg.demand_window_sensor) or {}
            limit = evidence.get(cfg.grid_import_limit) or {}
            try:
                if not (
                    sun.get("state") == ("above_horizon" if s.sun_above_horizon else "below_horizon")
                    and isinstance(attrs, dict)
                    and self._solar_provider_instant(attrs.get("next_rising")) == s.next_sunrise_ts
                    and self._solar_provider_instant(attrs.get("next_setting")) == s.next_sunset_ts
                    and demand.get("state") == "off" and 0 <= float(limit.get("state")) <= .011
                    and self._state_metadata_is_fresh(demand, _DEMAND_WINDOW_MAX_AGE_SECONDS, observed_at=observed)
                    and all(self._state_metadata_is_fresh(row, cfg.hvac_solar_data_max_age_seconds,
                                                          observed_at=observed) for row in (sun, limit))
                ):
                    return False
            except (TypeError, ValueError, OverflowError):
                return False
        return bool(
            recovery.current(monotonic()) and self._morning_dump_window_current(anchor.window, wall)
            and anchor.identity == (getattr(s, "_msc_read_identity", None), self._operator_epoch)
            and self._dump_control_current(s)
            and self._solar_provider_verified_evidence == anchor.provider
            and getattr(s, "_dump_provider_revision", None) == self._solar_provider_revision
            and (self._solar_provider_ws_high_water is None
                 or self._solar_provider_ws_high_water <= anchor.provider[2])
            and self._solar_provider_authority_current(s, wall)
        )

    def _dump_retry_ready(self, s: SolarState, recovery: DumpRecovery, wall: float) -> bool:
        if (self._msc_transition is not None or not self._msc_exact_observed(s)
                or not self._dump_dispatch_current(s, recovery)):
            return False
        sample = recovery.sample(s, monotonic(), wall)
        return sample is not None and sample.ready()

    def _admit_dump_retry(self, recovery: DumpRecovery | None, s: SolarState, d: Decision) -> bool:
        ticket = getattr(d, "_dump_retry", None)
        d._dump_retry_admitted = False
        if not (ticket and recovery and ticket[0] is recovery and ticket[1] == id(s)
                and d.morning_dump_active and d.export_intent == BATTERY_EXPORT
                and d.trace_values.get("battery_export_final_owner") == "morning_dump"
                and d.ems_mode in DISCHARGE_MODES and d.export_limit > .011 and d.import_limit == 0
                and d.trace_gates.get("solar_provider_authority_trusted")
                and d.trace_values.get("morning_dump_application_window") == recovery.anchor.window
                and self._morning_dump_floor_retired_window_id != recovery.anchor.window[0]
                and self._dump_retry_ready(s, recovery, datetime.now().timestamp())):
            return False
        d._dump_retry_admitted = True
        return True

    def _finish_dump_recovery(
        self, recovery: DumpRecovery, s: SolarState, d: Decision, result: _ActuatorApplicationResult,
        completed: bool, closure_proven: bool, retry: bool,
    ) -> None:
        v = d.trace_values
        v["morning_dump_recovery"] = "retired"
        if (result.fallback_attempted or result.restrictive_settlement_pending
                or not (completed or result.automatic_transition_pending)
                or not self._dump_control_current(s) or d.import_limit > 0):
            return
        now = monotonic()
        if not recovery.current(now):
            return
        if v.get("morning_dump_refill_retire_candidate"):
            if (recovery.started == recovery.last_check and not recovery.settled
                    and self._dump_generation == d._dump_generation + 1
                    and result.automatic_transition_pending and d.ems_mode == MODE_MAX_SELF):
                self._dump_recovery = recovery
                v["morning_dump_recovery"] = "waiting_for_msc"
            return
        if (v.get("morning_dump_application_window") != recovery.anchor.window
                or not d.trace_gates.get("morning_dump_pv_forecast_floor_passed")
                or not d.trace_gates.get("morning_dump_refill_timing_feasible")
                or not self._dump_dispatch_current(s, recovery)):
            return
        if retry:
            if completed:
                self._morning_dump_retired_window_id = None
                self._dump_generation += 1
                d.trace_gates["morning_dump_refill_window_retired"] = False
                v["morning_dump_refill_retirement_reason"] = "not_retired"
                v["morning_dump_recovery"] = "resumed"
            return
        if d.ems_mode != MODE_MAX_SELF or d.export_intent == BATTERY_EXPORT:
            return
        if not recovery.settled and result.automatic_transition_pending:
            self._dump_recovery = replace(recovery, last_check=now)
            v["morning_dump_recovery"] = "waiting_for_msc"
            return
        if (not completed or self._msc_transition is not None or not self._msc_exact_observed(s)
                or not (closure_proven or recovery.settled)):
            return
        self._dump_recovery = replace(recovery, settled=True).sample(s, now, datetime.now().timestamp())
        if self._dump_recovery:
            v["morning_dump_recovery"] = "qualifying"

    @staticmethod
    def _morning_dump_window_current(window: object, now_ts: float) -> bool:
        return bool(
            isinstance(window, tuple) and len(window) == 3
            and isinstance(window[0], str)
            and all(isinstance(value, (int, float)) and not isinstance(value, bool)
                    and math.isfinite(value) for value in (*window[1:], now_ts))
            and window[1] <= now_ts <= window[2]
        )

    def _apply_morning_dump_retirement(
        self, d: Decision, s: Optional[SolarState] = None, *, retry: bool = False,
    ) -> None:
        """Retire only the current applied episode; keep decisions side-effect free."""
        now_ts = datetime.now().timestamp()
        candidate = d.trace_values.get("morning_dump_refill_retire_candidate")
        if (candidate is not None and candidate == self._morning_dump_applied_window
                and self._morning_dump_window_current(candidate, now_ts)):
            self._morning_dump_retired_window_id = candidate[0]
            d.trace_gates["morning_dump_refill_window_retired"] = True
            d.trace_values["morning_dump_refill_retirement_reason"] = "refill_veto_retired_this_window"
        floor_candidate = d.trace_values.get("morning_dump_floor_retire_candidate")
        if (floor_candidate is not None and floor_candidate == self._morning_dump_applied_window
                and self._morning_dump_window_current(floor_candidate, now_ts)
                and s is not None and s.battery_soc_trusted is True
                and math.isfinite(s.battery_soc) and 0.0 <= s.battery_soc <= self.cfg.morning_dump_min_soc
                and s.sigenergy_mode_observed and s.sigenergy_mode == self.cfg.automated_option
                and s.ha_control_enabled and not self._manual_mode_override
                and d.trace_gates.get("observed_automated_control_mode") is True):
            # Admission retirement precedes closure; failure or cancellation must
            # not let a small SoC rebound reopen this already-applied episode.
            # This records no claim that the requested physical stop has settled.
            self._morning_dump_floor_retired_window_id = floor_candidate[0]
            d.trace_gates["morning_dump_floor_window_retired"] = True
            d.trace_values["morning_dump_floor_retirement_reason"] = "floor_reached_retired_this_window"
        window = d.trace_values.get("morning_dump_application_window")
        refill_retired = bool(
            isinstance(window, tuple) and len(window) == 3
            and window[0] == self._morning_dump_retired_window_id
        )
        floor_retired = bool(
            isinstance(window, tuple) and len(window) == 3
            and window[0] == self._morning_dump_floor_retired_window_id
        )
        if (isinstance(window, tuple) and len(window) == 3
                and ((refill_retired and not retry) or floor_retired
                     or getattr(d, "_dump_generation", 0) != self._dump_generation)
                and d.export_intent == BATTERY_EXPORT
                and d.trace_values.get("battery_export_final_owner") == "morning_dump"):
            # A decision captured before another restrictive application must
            # not reopen an already-retired Dump episode.
            d.morning_dump_active = False
            d.export_intent = EXPORT_BLOCKED
            d.export_limit = 0.0
            d.ems_mode = MODE_MAX_SELF
            d.requires_verified_msc_before_export = False
            d.trace_gates["morning_dump_active"] = False
            d.trace_gates["morning_dump_refill_window_retired"] = refill_retired
            d.trace_gates["morning_dump_floor_window_retired"] = floor_retired
            d.trace_values.update({
                "battery_export_owner": "none", "battery_export_final_owner": "none",
                "export_intent": EXPORT_BLOCKED, "desired_export_limit": 0.0,
                "desired_ems_mode": MODE_MAX_SELF,
                "morning_dump_refill_retirement_reason": (
                    "refill_veto_retired_this_window" if refill_retired else "not_retired"
                ),
                "morning_dump_floor_retirement_reason": (
                    "floor_reached_retired_this_window" if floor_retired else "not_retired"
                ),
            })

    def _morning_dump_window(self, s: SolarState, actual_sunrise_ts: float):
        cfg = self.cfg
        day_start = actual_sunrise_ts + 3600
        hours_before = cfg.morning_dump_hours_before_sunrise
        dump_start = day_start - hours_before * 3600
        dump_end = actual_sunrise_ts + 3600
        return dump_start, dump_end

    def _morning_dump_active(
        self,
        s: SolarState,
        dump_start,
        dump_end,
        productive_solar_end_ts,
        bat_fill_need_kwh,
        now_ts,
        *,
        detailed_periods: Optional[list[tuple[float, float]]] = None,
        refill_timing_feasible: Optional[bool] = None,
    ) -> bool:
        cfg = self.cfg
        if not cfg.morning_dump_enabled:
            return False
        if dump_start is None or dump_end is None:
            return False
        if not (dump_start <= now_ts <= dump_end):
            return False
        if s.battery_soc <= cfg.morning_dump_min_soc:
            return False
        if (
            productive_solar_end_ts is not None
            and productive_solar_end_ts <= dump_end
        ):
            return False
        if refill_timing_feasible is False:
            return False

        # Check forecast can refill
        ns_total = 0.0
        if detailed_periods is not None:
            for f_ts, pv_kw in detailed_periods:
                if dump_end <= f_ts < (productive_solar_end_ts or now_ts + 86400):
                    ns_total += pv_kw * cfg.solcast_forecast_period_hours
        else:
            for f in s.solcast_detailed:
                if not isinstance(f, dict):
                    continue
                try:
                    f_ts = self._parse_ts(f.get("period_start", ""))
                    pv_kw = float(f.get("pv_estimate", 0))
                    if (
                        f_ts
                        and math.isfinite(f_ts)
                        and math.isfinite(pv_kw)
                        and dump_end <= f_ts
                        < (productive_solar_end_ts or now_ts + 86400)
                    ):
                        ns_total += pv_kw * cfg.solcast_forecast_period_hours
                except Exception:
                    pass
        load_need = ((productive_solar_end_ts or now_ts + 86400) - dump_end) / 3600 * s.load_kw
        return ns_total >= (bat_fill_need_kwh + load_need) * cfg.forecast_safety_charging

    def _morning_slow_charge_active(
        self,
        s: SolarState,
        now: datetime,
        now_ts: float,
        slow_end_ts: float,
        *,
        feedin_price_trusted: bool | None = None,
        forecast_remaining_trusted: bool,
    ) -> bool:
        if self._morning_slow_charge_runtime_disabled:
            if not self._morning_slow_disable_logged:
                logger.warning("Morning slow charge is runtime-disabled in this build")
                self._morning_slow_disable_logged = True
            return False
        cfg = self.cfg
        if not cfg.morning_slow_charge_enabled:
            return False
        target_dt = self._today_at(cfg.morning_slow_charge_until)
        if now >= target_dt or now.hour < 5:
            return False
        if not s.sun_above_horizon and now.hour < 7:
            return False
        if feedin_price_trusted is None:
            try:
                feedin_price_trusted = math.isfinite(float(s.feedin_price))
            except (TypeError, ValueError, OverflowError):
                feedin_price_trusted = False
        if not feedin_price_trusted:
            return False
        if s.feedin_price < cfg.morning_slow_charge_min_feedin_price:
            return False
        if not forecast_remaining_trusted:
            return False

        # Use remaining-forecast energy from now; this is more robust than requiring
        # fine-grained detailed forecast bins in a narrow post-target slice.
        cap = s.battery_capacity_kwh
        bat_fill_need = max(0.0, cap - s.available_discharge_energy_kwh)
        hours_left = max((slow_end_ts - now_ts) / 3600, 0.0)
        load_need = hours_left * cfg.morning_slow_charge_base_load_kw
        required_kwh = (bat_fill_need + load_need) * cfg.forecast_safety_charging
        return s.forecast_remaining_kwh >= required_kwh

    def _reset_solar_reentry(self, reason: str) -> None:
        # Retire time proof, never the obligation created by a prior exit.
        self._solar_budget_reentry.reset(reason)
        self._solar_charge_reentry.reset(reason)

    def _solar_reentry_context(
        self, s: SolarState, now_ts: float, *, charge: bool = False,
    ) -> tuple:
        names = (
            "solar_surplus_bypass_enabled", "solar_surplus_forecast_safety_factor",
            "solar_surplus_fill_deadline_margin_minutes", "solcast_forecast_period_hours",
            "morning_slow_charge_enabled", "morning_slow_charge_until",
            "morning_slow_charge_rate_kw", "morning_slow_charge_base_load_kw",
            "morning_slow_charge_sunset_cutoff", "forecast_safety_charging",
            "grid_connection_export_limit_kw", "morning_slow_physical_export_headroom_kw",
            "ess_charge_limit_value", "export_limit_high", "pv_power_sensor",
            "consumed_power_sensor", "battery_soc_sensor", "rated_capacity_sensor",
            "ems_mode_select", "ha_control_switch", "sigenergy_mode_select",
            "morning_slow_charge_min_feedin_price",
        )
        return (
            datetime.fromtimestamp(now_ts, tz=self._tz).date().isoformat(),
            s.next_sunset_ts, s.battery_capacity_kwh, self.get_power_caps_kw(s)[0],
            tuple(getattr(self.cfg, name, None) for name in names),
            self._configured_solar_provider_source(),
            self._solar_provider_epoch if charge else None,
        )

    def _solar_reentry_reports(
        self, s: SolarState, now_ts: float,
    ) -> Optional[tuple[float, float]]:
        """Current Solar admission reports; no dip-hold or available-energy gate."""
        inputs = s.hvac_solar_inputs
        if (
            not inputs.live_snapshot or self._manual_mode_override
            or self._msc_transition is not None
            or not s.sigenergy_mode_observed or s.sigenergy_mode != self.cfg.automated_option
            or not s.ems_mode_observed or s.current_ems_mode != MODE_MAX_SELF
            or not s.ha_control_enabled or not s.ha_control_switch_available
            or s.ha_control_switch_state != "on"
        ):
            return None
        for observation, expected in (
            (inputs.control_mode, self.cfg.automated_option),
            (inputs.observed_ems_mode, MODE_MAX_SELF),
            (inputs.remote_ems_control, "on"),
        ):
            if not (observation.available and observation.fresh and observation.value == expected):
                return None
        try:
            reports = tuple(_solar_surplus_finite_number("report", o.observed_at_ts)
                            for o in (inputs.pv_power, inputs.load_power))
            values = tuple(_solar_surplus_finite_number("power", o.value)
                           for o in (inputs.pv_power, inputs.load_power))
        except ValueError:
            return None
        if not (
            all(o.available and o.fresh for o in (inputs.pv_power, inputs.load_power))
            and all(0.0 <= now_ts - stamp <= SOLAR_REENTRY_MAX_REPORT_GAP_SECONDS
                    for stamp in reports)
            and max(reports) - min(reports) <= _DERIVED_POWER_FLOW_MAX_SKEW_SECONDS
            and all(value >= 0.0 for value in values)
            and math.isclose(values[0], s.pv_kw, rel_tol=1e-9, abs_tol=1e-9)
            and math.isclose(values[1], s.load_kw, rel_tol=1e-9, abs_tol=1e-9)
        ):
            return None
        return reports

    def _solar_reentry_dispatch_current(self, s: SolarState, d: Decision, *, charge: bool) -> bool:
        prefix = "solar_charge" if charge else "solar_budget"
        if not d.trace_gates.get(f"{prefix}_reentry_qualified"):
            return True
        guard = self._solar_charge_reentry if charge else self._solar_budget_reentry
        now_ts = datetime.now(timezone.utc).timestamp()
        return guard.current(
            generation=d.trace_values.get(f"{prefix}_reentry_generation"),
            reports=self._solar_reentry_reports(s, now_ts),
            now_ts=now_ts, now_mono=monotonic(),
            context=self._solar_reentry_context(s, now_ts, charge=charge),
        )

    def _finish_solar_reentry_application(self, s: SolarState, d: Decision, result: object) -> None:
        completed = bool(
            isinstance(result, _ActuatorApplicationResult) and result.succeeded
            and result.automatic_application_completed and not result.transition_pending
            and not result.fallback_attempted
        )
        if not completed:
            self._reset_solar_reentry("automatic_application_not_completed")
            return
        for charge, guard, prefix in (
            (False, self._solar_budget_reentry, "solar_budget"),
            (True, self._solar_charge_reentry, "solar_charge"),
        ):
            if d.trace_gates.get(f"{prefix}_reentry_qualified"):
                retained = bool(
                    d.solar_surplus_policy_active
                    and (not charge or d.trace_gates.get("solar_charge_ceiling_owned"))
                    and self._solar_reentry_dispatch_current(s, d, charge=charge)
                )
                if retained:
                    guard.commit(d.trace_values[f"{prefix}_reentry_generation"])
                else:
                    guard.reset("qualified_application_not_retained")
        if (
            d.trace_gates.get("morning_slow_reentry_arm_candidate")
            and d.morning_slow_charge_active
            and d.trace_values.get("ess_charge_limit_owner") == "morning_slow"
            and d.ems_mode == MODE_MAX_SELF and d.import_limit <= 0.0
            and not d.solar_surplus_policy_active
            and d.trace_values.get("battery_export_owner") == "none"
        ):
            self._solar_charge_reentry.arm("completed_relieved_morning_handoff")

    def _reset_evening_boost_reentry(self, reason: str) -> None:
        previous = self._evening_boost_reentry
        self._evening_boost_reentry = _EveningBoostReentry(
            reason=reason, generation=previous.generation + 1,
        )

    def _evening_boost_reentry_context(
        self, s: SolarState, now_ts: float,
    ) -> _EveningBoostContext:
        # A new day, sunrise horizon, capacity or policy configuration cannot
        # inherit qualification obtained under its predecessor.
        names = (
            "evening_boost_enabled", "evening_boost_min_feedin_price",
            "evening_aggressive_floor", "evening_boost_forecast_safety",
            "evening_boost_min_tomorrow_forecast_kwh", "sunrise_reserve_soc",
            "sunrise_safety_factor", "sunrise_buffer_percent",
            "sunrise_export_relax_percent", "min_soc_floor",
            "min_export_target_soc", "export_threshold_low",
            "export_threshold_medium", "export_threshold_high",
            "export_limit_low", "export_limit_medium", "export_limit_high",
            "export_discharge_window_hours", "min_grid_transfer_kw",
            "consumed_power_sensor", "sun_entity", "sigenergy_mode_select",
            "ha_control_switch", "battery_soc_sensor", "rated_capacity_sensor",
            "available_discharge_sensor", "forecast_remaining_sensor",
            "forecast_today_sensor", "forecast_tomorrow_sensor",
            "solcast_api_last_polled_sensor", "solar_power_now_sensor",
            "feedin_sensor", "feedin_forecast_sensor", "price_sensor",
            "price_forecast_sensor", "demand_window_sensor",
        )
        return _EveningBoostContext(
            datetime.fromtimestamp(now_ts, tz=self._tz).date(),
            s.next_sunrise_ts, s.next_sunset_ts, s.sun_above_horizon,
            s.battery_capacity_kwh,
            tuple(getattr(self.cfg, name) for name in names),
        )

    def _evening_boost_sun_observation(
        self, s: SolarState, now_ts: float,
    ) -> Optional[_EveningBoostSunObservation]:
        observation = s.hvac_solar_inputs.sun_above_horizon
        stamp = observation.observed_at_ts
        changed = s.evening_boost_sun_changed_at_ts
        if not (
            s.hvac_solar_inputs.live_snapshot
            and s.sun_state_observation_trusted is True
            and s.sunrise_observation_trusted is True
            and s.next_sunset_ts is not None and math.isfinite(s.next_sunset_ts)
            and observation.available and observation.fresh
            and observation.value is s.sun_above_horizon
            and isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
            and math.isfinite(stamp)
            and changed is not None and changed <= stamp
            and 0.0 <= now_ts - stamp <= self.cfg.hvac_solar_data_max_age_seconds
        ):
            return None
        return _EveningBoostSunObservation(
            self._evening_boost_reentry_context(s, now_ts), changed, stamp, now_ts,
        )

    def _evening_boost_natural_sunset(self, s: SolarState, now_ts: float) -> bool:
        """Continue completed admission only through one observed natural sunset."""
        admission = self._evening_boost_reentry
        previous = admission.applied_sunset_proof
        if (
            admission.phase != "admitted" or previous is None
            or s.sunset_observation_trusted is not True
        ):
            return False
        current = self._evening_boost_sun_observation(s, now_ts)
        if current is None:
            return False
        before, after = previous.context, current.context
        following_day = datetime.combine(
            after.local_day + timedelta(days=1), time.min, tzinfo=self._tz,
        )
        return bool(
            before == admission.context
            and before.sun_above_horizon and not after.sun_above_horizon
            and replace(
                after, next_sunset_ts=before.next_sunset_ts, sun_above_horizon=True,
            ) == before
            and previous.reported_at_ts <= previous.evaluated_at_ts
            < before.next_sunset_ts <= current.changed_at_ts
            and current.changed_at_ts - before.next_sunset_ts <= _EVENING_BOOST_MAX_REPORT_GAP_SECONDS
            and after.next_sunset_ts > after.next_sunrise_ts
            and following_day.timestamp() <= after.next_sunset_ts
            < (following_day + timedelta(days=1)).timestamp()
        )

    def _evening_boost_qualifying_split_sunset(self, s: SolarState, now_ts: float) -> bool:
        """Carry the current qualification through a later next_setting update."""
        admission = self._evening_boost_reentry
        prior = admission.qualifying_split_sunset_proof
        if (
            admission.phase != "qualifying" or prior is None
            or s.sunset_observation_trusted is not True or self._msc_transition is not None
            or not self._msc_export_closed(s) or not self._msc_exact_observed(s)
        ):
            return False
        current = self._evening_boost_sun_observation(s, now_ts)
        if current is None or s.evening_boost_sun_updated_at_ts is None:
            return False
        before, after = prior.context, current.context
        old_setting = before.next_sunset_ts
        if old_setting is None or after.next_sunrise_ts is None:
            return False
        following_day = datetime.combine(after.local_day + timedelta(days=1), time.min, tzinfo=self._tz)
        return bool(
            before == admission.context and not after.sun_above_horizon
            and replace(after, next_sunset_ts=old_setting) == before
            and prior.changed_at_ts == current.changed_at_ts
            and prior.reported_at_ts <= prior.evaluated_at_ts
            < old_setting <= s.evening_boost_sun_updated_at_ts
            <= current.reported_at_ts <= now_ts
            and now_ts - old_setting <= _EVENING_BOOST_MAX_REPORT_GAP_SECONDS
            and after.next_sunset_ts > after.next_sunrise_ts
            and following_day.timestamp() <= after.next_sunset_ts
            < (following_day + timedelta(days=1)).timestamp()
        )

    def _evening_boost_split_closed(self, s: SolarState, d: Decision) -> bool:
        return bool(
            d.export_intent == EXPORT_BLOCKED and d.export_limit == 0.0
            and d.ems_mode == MODE_MAX_SELF
            and d.trace_values.get("battery_export_final_owner") == "none"
            and self._msc_transition is None
            and self._msc_export_closed(s) and self._msc_exact_observed(s)
        )

    def _evening_boost_note_qualifying_sunset(
        self, s: SolarState, d: Decision, *, completed: bool,
    ) -> None:
        """Record the first half only during confirmed automatic export closure."""
        admission = self._evening_boost_reentry
        prior = admission.qualifying_split_sunset_proof
        admission.qualifying_split_sunset_proof = None
        if (
            not completed or admission.phase != "qualifying"
            or not self._evening_boost_split_closed(s, d)
        ):
            return
        now_ts = datetime.now().timestamp()
        obs = self._evening_boost_sun_observation(s, now_ts)
        if obs is None or obs.context != admission.context or obs.context.sun_above_horizon:
            return
        old_setting = obs.context.next_sunset_ts
        day = obs.context.local_day
        day_start = datetime.combine(day, time.min, tzinfo=self._tz)
        next_day_start = datetime.combine(day + timedelta(days=1), time.min, tzinfo=self._tz)
        if not (
            old_setting is not None and day_start.timestamp() <= old_setting < next_day_start.timestamp()
            and 0 < old_setting - obs.changed_at_ts <= _EVENING_BOOST_MAX_REPORT_GAP_SECONDS
            and now_ts - old_setting <= _EVENING_BOOST_MAX_REPORT_GAP_SECONDS
        ):
            return
        if prior is not None and (
            prior.context != obs.context or prior.changed_at_ts != obs.changed_at_ts
            or prior.reported_at_ts > obs.reported_at_ts
        ):
            return
        # After the scheduled instant, keep only a matching report proved before
        # it. A delayed old-setting report cannot seed new rollover proof.
        admission.qualifying_split_sunset_proof = obs if obs.evaluated_at_ts < old_setting else prior

    def _evening_boost_reentry_evidence(self, s: SolarState, now_ts: float) -> Optional[float]:
        inputs = s.hvac_solar_inputs
        if (
            not inputs.live_snapshot or self._manual_mode_override
            or not s.sigenergy_mode_observed
            or s.sigenergy_mode != self.cfg.automated_option
            or not s.ha_control_enabled or not s.ha_control_switch_available
            or s.ha_control_switch_state != "on"
            or s.load_power_trusted is not True
            or s.sunrise_observation_trusted is not True
        ):
            return None
        # A persistent mode helper proves current ownership through its live
        # read, not periodic value changes. Device reports retain their age cap.
        for observation, expected, persistent_helper in (
            (inputs.control_mode, self.cfg.automated_option,
             str(self.cfg.sigenergy_mode_select).startswith("input_select.")),
            (inputs.remote_ems_control, "on", False),
        ):
            stamp = observation.observed_at_ts
            if not (
                observation.available and observation.fresh
                and observation.value == expected
                and isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
                and math.isfinite(stamp) and 0.0 <= now_ts - stamp
                and (persistent_helper or
                     now_ts - stamp <= self.cfg.hvac_solar_data_max_age_seconds)
            ):
                return None
        observation = inputs.load_power
        try:
            stamp = float(observation.observed_at_ts)
            value = float(observation.value)
            sunrise = float(s.next_sunrise_ts)
        except (TypeError, ValueError, OverflowError):
            return None
        if not (
            observation.available and observation.fresh
            and math.isfinite(stamp) and math.isfinite(value) and value >= 0.0
            and math.isfinite(sunrise) and sunrise > now_ts
            and math.isclose(value, s.load_kw, rel_tol=1e-9, abs_tol=1e-9)
            and 0.0 <= now_ts - stamp <= _EVENING_BOOST_MAX_REPORT_GAP_SECONDS
        ):
            return None
        return stamp

    def _evening_boost_reentry_allowed(
        self, s: SolarState, *, candidate: bool, now_ts: float,
    ) -> bool:
        """Withhold acquisition only; no failed eligibility may retain permission."""
        now_mono = monotonic()
        if not math.isfinite(now_mono):
            self._reset_evening_boost_reentry("untrusted_reentry_evidence")
            return False
        previous_clock = self._evening_boost_last_clock
        self._evening_boost_last_clock = (now_ts, now_mono)
        if previous_clock is not None and (
            now_ts < previous_clock[0] or now_mono < previous_clock[1]
        ):
            # A proved local clock correction invalidates the old timestamp
            # epoch. Do not seed a replacement on this tick; the next good
            # observation must begin a full, new qualification interval.
            self._reset_evening_boost_reentry("clock_regressed")
            self._evening_boost_report_high_water = None
            return False
        if not candidate:
            self._reset_evening_boost_reentry("boost_not_selected_or_safety_gate_failed")
            return False
        stamp = self._evening_boost_reentry_evidence(s, now_ts)
        if stamp is None:
            self._reset_evening_boost_reentry("untrusted_reentry_evidence")
            return False
        if (
            self._evening_boost_report_high_water is not None
            and stamp < self._evening_boost_report_high_water
        ):
            self._reset_evening_boost_reentry("load_report_regressed")
            return False
        self._evening_boost_report_high_water = stamp
        context = self._evening_boost_reentry_context(s, now_ts)
        admission = self._evening_boost_reentry
        split_sunset = False
        if admission.phase != "closed":
            report_gap = (
                stamp - admission.last_report_ts > _EVENING_BOOST_MAX_REPORT_GAP_SECONDS
                or now_mono - admission.last_report_monotonic > _EVENING_BOOST_MAX_REPORT_GAP_SECONDS
            )
            if (
                not report_gap and context != admission.context
                and self._evening_boost_natural_sunset(s, now_ts)
            ):
                # Adopt the new horizon only at decision time. Dispatch still
                # requires the new context and rejects old decisions by generation.
                admission.context = context
                admission.generation += 1
                admission.reason = "verified_natural_sunset_continuation"
            if not report_gap and context != admission.context:
                split_sunset = self._evening_boost_qualifying_split_sunset(s, now_ts)
                if split_sunset:
                    admission.context = context
                    admission.generation += 1
                    admission.qualifying_split_sunset_proof = None
            if report_gap or context != admission.context:
                self._reset_evening_boost_reentry("context_changed_or_report_gap")
                admission = self._evening_boost_reentry
        if admission.phase == "closed":
            admission.phase = "qualifying"
            admission.reason = "qualifying_fresh_reports"
            admission.first_report_ts = admission.last_report_ts = stamp
            admission.started_monotonic = admission.last_report_monotonic = now_mono
            admission.last_evaluated_monotonic = now_mono
            admission.last_wall_ts = now_ts
            admission.context = context
            return False
        advancing = stamp > admission.last_report_ts
        if advancing:
            admission.last_report_ts = stamp
            admission.last_report_monotonic = now_mono
        admission.last_evaluated_monotonic = now_mono
        admission.last_wall_ts = now_ts
        if split_sunset:
            admission.reason = _EVENING_BOOST_SPLIT_SUNSET_REASON
            return False
        if admission.phase == "admitted":
            return True
        if (
            advancing
            and now_mono - admission.started_monotonic >= _EVENING_BOOST_REENTRY_SECONDS
            and stamp - admission.first_report_ts >= _EVENING_BOOST_REENTRY_SECONDS
        ):
            if self._msc_transition is not None and not self._msc_transition_observed(s):
                admission.reason = "awaiting_existing_msc_settlement"
                return False
            admission.phase = "admitted"
            admission.reason = "qualified_admission_not_physical_settlement"
            return True
        admission.reason = "qualifying_fresh_reports" if advancing else "waiting_for_new_load_report"
        return False

    def _evening_boost_reentry_diagnostics(self) -> dict[str, Any]:
        admission = self._evening_boost_reentry
        return {
            "evening_boost_reentry_state": admission.phase,
            "evening_boost_reentry_reason": admission.reason,
            "evening_boost_reentry_generation": admission.generation,
            "evening_boost_reentry_elapsed_seconds": (
                admission.last_evaluated_monotonic - admission.started_monotonic
                if admission.started_monotonic is not None else 0.0
            ),
            "evening_boost_reentry_report_span_seconds": (
                admission.last_report_ts - admission.first_report_ts
                if admission.first_report_ts is not None else 0.0
            ),
        }

    def _evening_boost_reentry_dispatch_current(self, s: SolarState, d: Decision) -> bool:
        admission = self._evening_boost_reentry
        now_ts, now_mono = datetime.now().timestamp(), monotonic()
        stamp = self._evening_boost_reentry_evidence(s, now_ts)
        return bool(
            admission.phase == "admitted"
            and d.trace_gates.get("evening_boost_reentry_allowed")
            and d.trace_values.get("evening_boost_reentry_generation") == admission.generation
            and stamp is not None and stamp == admission.last_report_ts
            and self._evening_boost_reentry_context(s, now_ts) == admission.context
            and math.isfinite(now_mono)
            and now_ts >= admission.last_wall_ts
            and now_mono >= admission.last_evaluated_monotonic
            and 0.0 <= now_mono - admission.last_report_monotonic <= _EVENING_BOOST_MAX_REPORT_GAP_SECONDS
        )

    def _finish_evening_boost_reentry_application(
        self, s: SolarState, d: Decision, result: object,
    ) -> bool:
        """Retain admission only through real automatic completion/pending closure."""
        verified_pending = bool(
            isinstance(result, _ActuatorApplicationResult)
            and result.transition_pending and result.automatic_transition_pending
            and not result.fallback_attempted
        )
        verified_completion = bool(
            isinstance(result, _ActuatorApplicationResult) and result.succeeded
            and result.automatic_application_completed and not result.fallback_attempted
        )
        if not (
            (verified_completion or verified_pending)
            and (
                self._evening_boost_reentry.reason != _EVENING_BOOST_SPLIT_SUNSET_REASON
                or (verified_completion and self._evening_boost_split_closed(s, d))
            )
            and d.trace_gates.get("evening_boost_reentry_candidate")
            and self._evening_boost_reentry_evidence(s, datetime.now().timestamp()) is not None
        ):
            self._reset_evening_boost_reentry("application_not_verified_or_owner_changed")
            d.trace_gates["evening_boost_reentry_application_retained"] = False
            d.trace_values["evening_boost_reentry_after_application_state"] = "closed"
            return False
        admission = self._evening_boost_reentry
        # Pending settlement may retain ordinary qualification, but only a real
        # completed Boost application can anchor the sunset exception.
        self._evening_boost_note_qualifying_sunset(s, d, completed=verified_completion)
        previous_proof = admission.applied_sunset_proof
        admission.applied_sunset_proof = None
        if (
            verified_completion and admission.phase == "admitted"
            and d.export_intent == BATTERY_EXPORT and d.evening_export_boost_active
            and d.trace_values.get("battery_export_final_owner") == "evening_export_boost"
        ):
            proof = self._evening_boost_sun_observation(s, datetime.now().timestamp())
            if (
                proof is not None and proof.context == admission.context
                and proof.context.sun_above_horizon
                and proof.reported_at_ts < proof.context.next_sunset_ts
            ):
                if proof.evaluated_at_ts < proof.context.next_sunset_ts:
                    admission.applied_sunset_proof = proof
                elif previous_proof is not None and previous_proof.context == proof.context:
                    # A completed cycle can still carry the last above-horizon
                    # report as the clock crosses sunset. Keep the earlier proof.
                    admission.applied_sunset_proof = previous_proof
        d.trace_gates["evening_boost_reentry_application_retained"] = True
        d.trace_values["evening_boost_reentry_after_application_state"] = self._evening_boost_reentry.phase
        return verified_pending

    def _evening_export_boost_active(self, s: SolarState, now_ts: float,
                                      productive_solar_end_ts, sunrise_soc_target, bat_fill_need_kwh) -> bool:
        cfg = self.cfg
        if not cfg.evening_boost_enabled:
            return False
        if productive_solar_end_ts is None or now_ts < productive_solar_end_ts:
            return False
        productive_day = datetime.fromtimestamp(
            productive_solar_end_ts,
            tz=self._tz,
        ).date()
        midnight = datetime.combine(
            productive_day + timedelta(days=1),
            time.min,
            tzinfo=self._tz,
        ).timestamp()
        if now_ts >= midnight:
            return False

        overnight_covered = s.battery_soc > (sunrise_soc_target + 10)
        tomorrow_forecast_meets_minimum = (
            s.forecast_tomorrow_kwh >= cfg.evening_boost_min_tomorrow_forecast_kwh
        )
        tomorrow_will_refill = (
            s.forecast_tomorrow_kwh >= bat_fill_need_kwh * cfg.evening_boost_forecast_safety
        )
        # Check no high FIT forecast overnight
        now_day = datetime.fromtimestamp(now_ts, tz=self._tz).date()
        tomorrow_6am = datetime.combine(
            now_day + timedelta(days=1),
            time(hour=6),
            tzinfo=self._tz,
        ).timestamp()
        no_high_fit = True
        for f in s.feedin_forecast_entries:
            if not isinstance(f, dict):
                continue
            try:
                ts = self._parse_ts(forecast_entry_time(f, cfg.price_forecast_time_key))
                price = forecast_entry_value(f, cfg.feedin_forecast_value_key)
                if price is None:
                    continue
                if ts and now_ts <= ts <= tomorrow_6am and price >= cfg.export_threshold_medium:
                    no_high_fit = False
                    break
            except Exception:
                pass
        return no_high_fit and overnight_covered and tomorrow_forecast_meets_minimum and tomorrow_will_refill

    def _solar_surplus_bypass(self, s: SolarState, morning_slow_charge_active: bool,
                               cap: float, pv_surplus: float,
                               previously_active: bool = False) -> bool:
        cfg = self.cfg
        if not cfg.solar_surplus_bypass_enabled or morning_slow_charge_active:
            return False
        # Aggregate energy and detailed timing are proved by the caller.  This
        # helper retains only the locked measured-surplus hysteresis and its
        # compatibility signature; legacy capacity multipliers no longer grant or
        # withhold Solar Surplus ownership.
        del s, cap
        threshold_kw = 0.2 if previously_active else 0.5
        return pv_surplus > threshold_kw

    def _solar_dip_evidence(self, s: SolarState, now_ts: float) -> Optional[tuple[float, float]]:
        """Strict live evidence for a continuation-only PV permission hold."""
        inputs = s.hvac_solar_inputs
        if (
            not inputs.live_snapshot or self._manual_mode_override
            or self._msc_transition is not None
            or not s.sigenergy_mode_observed
            or s.sigenergy_mode != self.cfg.automated_option
            or not s.ems_mode_observed or s.current_ems_mode != MODE_MAX_SELF
            or not s.ha_control_enabled or not s.ha_control_switch_available
            or s.ha_control_switch_state != "on"
        ):
            return None
        for observation, expected, persistent_helper in (
            (inputs.control_mode, self.cfg.automated_option,
             str(self.cfg.sigenergy_mode_select).startswith("input_select.")),
            (inputs.observed_ems_mode, MODE_MAX_SELF, False),
            (inputs.remote_ems_control, "on", False),
        ):
            try:
                stamp = _solar_surplus_finite_number("report", observation.observed_at_ts)
            except ValueError:
                return None
            if not (
                observation.available and observation.fresh and observation.value == expected
                and 0.0 <= now_ts - stamp
                and (persistent_helper or now_ts - stamp <= self.cfg.hvac_solar_data_max_age_seconds)
            ):
                return None
        observations = (
            inputs.pv_power, inputs.load_power, inputs.battery_power,
            inputs.grid_import_power, inputs.grid_export_power,
        )
        try:
            values = tuple(_solar_surplus_finite_number("flow", item.value) for item in observations)
            stamps = tuple(_solar_surplus_finite_number("report", item.observed_at_ts) for item in observations)
        except ValueError:
            return None
        if not (
            all(item.available and item.fresh for item in observations)
            and all(0.0 <= now_ts - stamp < _SOLAR_SURPLUS_DIP_HOLD_SECONDS for stamp in stamps)
            and max(stamps) - min(stamps) <= _DERIVED_POWER_FLOW_MAX_SKEW_SECONDS
            and all(values[index] >= 0.0 for index in (0, 1, 3, 4))
            and values[2] >= -0.1 and values[3] <= 0.1
        ):
            return None
        return stamps[0], stamps[1]

    def _solar_dip_ceiling_observed(self, s: SolarState) -> bool:
        """A hold cannot reopen a closed or independently reduced ceiling."""
        if self._last_decision is None:
            return False
        try:
            observed = _solar_surplus_finite_number("export", s.current_export_limit)
            report = s.hvac_solar_inputs.observed_export_limit
            reported = _solar_surplus_finite_number("export report", report.value)
            stamp = _solar_surplus_finite_number("export report time", report.observed_at_ts)
        except ValueError:
            return False
        return bool(
            self._last_decision.export_limit > 0.01
            and observed > 0.01 and reported > 0.01
            and min(observed, reported) >= self._last_decision.export_limit - 0.01
            and 0.0 <= datetime.now().timestamp() - stamp <= self.cfg.hvac_solar_data_max_age_seconds
        )

    def _commit_solar_dip_proof(self, s: SolarState, d: Decision, result: object) -> None:
        """Renew only from advancing measured evidence after real apply success."""
        now_ts = datetime.now().timestamp()
        evidence = self._solar_dip_evidence(s, now_ts)
        if not (
            isinstance(result, _ActuatorApplicationResult) and result.succeeded
            and d.solar_surplus_policy_active and evidence is not None
            and not d.trace_gates.get("solar_surplus_dip_clock_regressed")
        ):
            self._solar_dip_proof = None
            return
        if d.trace_gates.get("solar_surplus_strong_measured_proof"):
            if self._solar_dip_high_water is None or all(
                new > old for new, old in zip(evidence, self._solar_dip_high_water)
            ):
                self._solar_dip_proof = evidence
                self._solar_dip_high_water = evidence

    def _solar_dip_wait_seconds(self, now_ts: float) -> Optional[float]:
        deadline = getattr(self, "_solar_dip_recheck_at", None)
        if deadline is None:
            return None
        remaining = deadline - now_ts
        if remaining <= 0.0:
            # A failed/raised apply may have cleared proof and restored the old
            # decision while its actuator ceiling remains open. Re-evaluate at
            # expiry, then at bounded intervals until a successful non-held tick
            # or an operator takeover clears this obligation. Never busy-spin.
            self._solar_dip_recheck_at = now_ts + _DEBOUNCE_SECONDS
            return 0.0
        return remaining

    def _solar_dip_dispatch_current(self, s: SolarState) -> bool:
        now_ts = datetime.now().timestamp()
        return bool(
            self._solar_dip_proof is not None
            and min(self._solar_dip_proof) <= now_ts
            < min(self._solar_dip_proof) + _SOLAR_SURPLUS_DIP_HOLD_SECONDS
            and self._solar_dip_evidence(s, now_ts) is not None
            and self._solar_dip_ceiling_observed(s)
        )

    def _battery_full_safeguard_block(
        self,
        s: SolarState,
        now_ts: float,
        sunset_ts: float,
        bat_fill_need_kwh: float,
        is_evening_or_night: bool,
        *,
        detailed_forecast_trusted: bool | None = None,
        detailed_periods: Optional[list[tuple[float, float]]] = None,
    ) -> bool:
        cfg = self.cfg
        if not cfg.battery_full_safeguard_enabled or is_evening_or_night:
            return False
        if bat_fill_need_kwh <= 0:
            return False
        target_ts = sunset_ts - cfg.battery_full_hours_before_sunset * 3600
        if now_ts >= target_ts:
            return True

        # Forecast check
        ns_total = 0.0
        max_charge_kw = s.ess_max_charge_kw if 0 < s.ess_max_charge_kw < 999 else cfg.ess_charge_limit_value
        if detailed_forecast_trusted is not False and detailed_periods is not None:
            for f_ts, pv_kw in detailed_periods:
                if now_ts <= f_ts < target_ts:
                    net = max(pv_kw - s.load_kw, 0.0)
                    usable = min(net, max_charge_kw) * cfg.solcast_forecast_period_hours
                    ns_total += usable
        elif detailed_forecast_trusted is not False:
            for f in s.solcast_detailed:
                if not isinstance(f, dict):
                    continue
                try:
                    f_ts = self._parse_ts(f.get("period_start", ""))
                    pv_kw = float(f.get("pv_estimate", 0))
                    if (
                        f_ts
                        and math.isfinite(f_ts)
                        and math.isfinite(pv_kw)
                        and now_ts <= f_ts < target_ts
                    ):
                        net = max(pv_kw - s.load_kw, 0.0)
                        usable = min(net, max_charge_kw) * cfg.solcast_forecast_period_hours
                        ns_total += usable
                except Exception:
                    pass
        return (ns_total * cfg.battery_full_forecast_multiplier) < bat_fill_need_kwh

    def _export_blocked_for_forecast(
        self,
        s: SolarState,
        pv_surplus: float,
        is_evening_or_night: bool,
        bat_fill_need_kwh: float,
        hours_to_sunset: float,
        close_to_sunset: bool,
        *,
        load_power_trusted: bool | None = None,
        forecast_remaining_trusted: bool,
    ) -> bool:
        cfg = self.cfg
        if s.battery_soc >= cfg.export_guard_relax_soc or close_to_sunset:
            return False
        if not is_evening_or_night and load_power_trusted is False:
            return True
        allow_full = (
            s.battery_soc >= cfg.max_battery_soc
            and not is_evening_or_night
            and pv_surplus > cfg.min_grid_transfer_kw
        )
        if is_evening_or_night or allow_full:
            return False
        if not forecast_remaining_trusted:
            return True
        if s.forecast_remaining_kwh == 0:
            return False
        est_load = s.load_kw * hours_to_sunset
        net_fc = s.forecast_remaining_kwh - est_load
        return net_fc < bat_fill_need_kwh * cfg.forecast_safety_export

    def _export_forecast_guard(self, s: SolarState, sunrise_fill_need_kwh: float,
                                is_evening_or_night: bool, evening_boost: bool,
                                close_to_sunset: bool, *,
                                forecast_remaining_trusted: bool) -> bool:
        cfg = self.cfg
        if s.battery_soc >= cfg.export_guard_relax_soc or close_to_sunset:
            return False
        if is_evening_or_night:
            floor = cfg.evening_aggressive_floor if evening_boost else cfg.min_export_target_soc
            return s.battery_soc < floor
        if sunrise_fill_need_kwh <= 0:
            return False
        if not forecast_remaining_trusted:
            return True
        required = sunrise_fill_need_kwh * cfg.forecast_safety_export
        return s.forecast_remaining_kwh < required

    def _export_tier_limit(
        self,
        s: SolarState,
        spike: bool,
        solar_override: bool,
        pv_safeguard: bool,
        boost: bool,
        surplus_bypass: bool,
        *,
        feedin_price_trusted: bool | None = None,
        battery_soc_floor: float | None = None,
    ) -> float:
        cfg = self.cfg
        fit = s.feedin_price
        bsoc = s.battery_soc
        below_boost_floor = bsoc < cfg.evening_aggressive_floor
        below_target = bsoc < (cfg.min_export_target_soc if battery_soc_floor is None else battery_soc_floor)

        if feedin_price_trusted is None:
            try:
                feedin_price_trusted = math.isfinite(float(fit))
            except (TypeError, ValueError, OverflowError):
                feedin_price_trusted = False
        if not feedin_price_trusted:
            return 0.0

        if spike:
            return cfg.export_limit_high
        if solar_override:
            return cfg.export_limit_high
        evening_boost_below_ordinary_tier = bool(
            boost
            and not below_boost_floor
            and fit >= cfg.evening_boost_min_feedin_price
            and fit < cfg.export_threshold_low
            and not self._manual_mode_override
            and s.sigenergy_mode_observed
            and str(s.sigenergy_mode or "") == str(cfg.automated_option)
        )
        if evening_boost_below_ordinary_tier:
            return cfg.export_limit_low
        # Cheap-FiT full-battery export is owned exclusively by the verified
        # 100% top-off Maximum Self Consumption path in _decide().
        if fit < cfg.export_threshold_low:
            return 0.0
        if fit >= cfg.export_threshold_high:
            return cfg.export_limit_high
        if fit >= cfg.export_threshold_medium:
            if pv_safeguard:
                return 0.0
            frac = (fit - cfg.export_threshold_medium) / (cfg.export_threshold_high - cfg.export_threshold_medium)
            return cfg.export_limit_medium + frac * (cfg.export_limit_high - cfg.export_limit_medium)
        # low tier
        if boost and not below_boost_floor:
            frac = (fit - cfg.export_threshold_low) / max(cfg.export_threshold_medium - cfg.export_threshold_low, 0.001)
            return cfg.export_limit_low + frac * (cfg.export_limit_medium - cfg.export_limit_low)
        if (below_target or pv_safeguard) and not surplus_bypass:
            return 0.0
        frac = (fit - cfg.export_threshold_low) / max(cfg.export_threshold_medium - cfg.export_threshold_low, 0.001)
        return cfg.export_limit_low + frac * (cfg.export_limit_medium - cfg.export_limit_low)

    def _desired_export_limit(self, s: SolarState, spike: bool, solar_override: bool,
                               export_blocked: bool, forecast_guard: bool,
                               export_min_soc: float, positive_fit_override: bool,
                               surplus_bypass: bool, evening_boost: bool,
                               morning_dump: bool, morning_dump_limit: float,
                               battery_full_safeguard_block: bool,
                               tier_limit: float, hours_to_sunrise: float,
                               cap: float, pv_surplus: float,
                               is_evening_or_night: bool,
                               morning_slow_charge_active: bool,
                               within_morning_grace: bool,
                               feedin_price_trusted: bool | None = None,
                               measured_pv_surplus: float | None = None, *,
                               forecast_tomorrow_trusted: bool,
                               battery_soc_floor: float | None = None,
                               independent_policy_only: bool = False,
                               solar_dip_hold: bool = False) -> float:
        cfg = self.cfg
        fit_cents = s.feedin_price_cents
        bsoc = s.battery_soc

        if measured_pv_surplus is None:
            measured_pv_surplus = max(s.pv_kw - s.load_kw, 0.0)
        else:
            measured_pv_surplus = max(float(measured_pv_surplus), 0.0)

        def choice(limit_kw: float, source: str) -> _DesiredExportLimit:
            return _DesiredExportLimit(
                self._bound_grid_export_request_kw(s, limit_kw),
                source,
            )

        if feedin_price_trusted is None:
            try:
                fit = float(s.feedin_price)
            except (TypeError, ValueError, OverflowError):
                fit = float("nan")
            feedin_price_trusted = bool(
                math.isfinite(fit)
                and (fit != -999.0 or s.feedin_is_negative)
            )
        if not feedin_price_trusted:
            return choice(0.0, "closed_untrusted_fit")
        if fit_cents < 1:
            return choice(0.0, "closed_fit_below_minimum")

        high_price = s.feedin_price >= cfg.export_threshold_high

        if (
            battery_full_safeguard_block
            and not morning_slow_charge_active
            and not (high_price or spike)
        ):
            return choice(0.0, "closed_battery_full_safeguard")

        effective_export_floor = cfg.evening_aggressive_floor if evening_boost else cfg.min_export_target_soc
        if battery_soc_floor is not None:
            effective_export_floor = battery_soc_floor

        # No PV surplus during daytime → no export
        if (
            pv_surplus == 0
            and not is_evening_or_night
            and not high_price
            and not spike
            and not evening_boost
            and not (surplus_bypass and solar_dip_hold)
        ):
            return choice(0.0, "closed_no_daytime_pv")

        if morning_dump:
            return choice(morning_dump_limit, "morning_dump")

        if s.price_is_negative or s.feedin_is_negative:
            return choice(0.0, "closed_negative_price")

        if (bsoc < effective_export_floor and not within_morning_grace
                and not morning_slow_charge_active and not surplus_bypass):
            return choice(0.0, "closed_below_export_floor")

        if (
            (export_blocked or forecast_guard)
            and not surplus_bypass
            and not morning_slow_charge_active
        ):
            return choice(0.0, "closed_forecast_guard")

        poor_tomorrow_forecast = (
            not is_evening_or_night
            and (
                not forecast_tomorrow_trusted
                or s.forecast_tomorrow_kwh < cap * cfg.forecast_safety_charging
            )
        )

        bypass_min_soc = high_price or spike or surplus_bypass or positive_fit_override
        if not bypass_min_soc and bsoc <= export_min_soc and not morning_slow_charge_active:
            return choice(0.0, "closed_below_min_soc")

        # When near the export floor, never allow battery-backed export on bypass paths.
        # Keep export limited to measured PV excess so empty batteries cannot sustain large export.
        def cap_near_floor_to_pv(limit_value: float) -> float:
            if limit_value <= 0:
                return 0.0
            if bypass_min_soc and bsoc <= (export_min_soc + 0.05):
                return min(limit_value, measured_pv_surplus)
            return limit_value

        def cap_full_battery_poor_tomorrow(limit_value: float) -> float:
            if limit_value <= 0:
                return 0.0
            if bsoc >= 99 and poor_tomorrow_forecast:
                return min(limit_value, measured_pv_surplus)
            return limit_value

        # Morning slow charge: keep the battery charge rate deliberately limited,
        # but let Maximum Self Consumption balance real PV surplus naturally.
        # The export setting is a ceiling, not a commanded discharge target.
        if morning_slow_charge_active:
            ceiling, _authoritative_cap_kw = self._bounded_pv_only_high_ceiling(s)
            if ceiling <= 0.01:
                return choice(0.0, "morning_slow_pv_closed")
            return choice(ceiling, "morning_slow_pv_high")

        if (high_price or spike) and not independent_policy_only:
            cap_val = min(tier_limit, cfg.export_limit_high)
            if spike and cfg.export_spike_full_power:
                cap_val = max(tier_limit, cfg.cap_total_import)
            limit = min(cap_val, s.ess_max_discharge_kw)
            limit = cap_near_floor_to_pv(limit)
            limit = cap_full_battery_poor_tomorrow(limit)
            return choice(
                max(cfg.min_grid_transfer_kw, round(limit, 1)) if limit > 0 else 0.0,
                "high_price_or_spike",
            )

        if positive_fit_override and not independent_policy_only:
            eff_tier = tier_limit if tier_limit > 0 else cfg.export_limit_low
            limit = min(eff_tier, s.ess_max_discharge_kw)
            limit = cap_near_floor_to_pv(limit)
            limit = cap_full_battery_poor_tomorrow(limit)
            return choice(
                max(cfg.min_grid_transfer_kw, round(limit, 1)) if limit > 0 else 0.0,
                "positive_fit_override",
            )

        # Solar Surplus has its own 1c/kWh minimum, enforced by the common fail-closed
        # check above.  Do not reuse ordinary tier thresholds for this PV-only policy.
        if surplus_bypass:
            ceiling, _authoritative_cap_kw = self._bounded_pv_only_high_ceiling(s)
            if solar_dip_hold and self._last_decision is not None:
                ceiling = min(ceiling, self._last_decision.export_limit, s.current_export_limit)
            if ceiling <= 0.01:
                return choice(0.0, "solar_surplus_pv_closed")
            return choice(ceiling, "solar_surplus_pv_high")

        if tier_limit <= 0:
            return choice(0.0, "closed_tier")

        # Scale by SoC headroom
        diff = bsoc - export_min_soc
        span = max(self._export_soc_span_dynamic(s, hours_to_sunrise, is_evening_or_night, cap), 0.1)
        scale_soc = max(0.0, min(1.0, diff / span))

        if solar_override:
            override_cap = min(
                measured_pv_surplus,
                cfg.export_limit_high,
                tier_limit,
            )
            limit = min(override_cap, s.ess_max_discharge_kw)
            return choice(round(limit, 1) if limit > 0 else 0.0, "solar_override")

        hours = max(hours_to_sunrise, 0.01)
        discharge_window = max(cfg.export_discharge_window_hours, 1.0)
        hours_div = min(hours, discharge_window)
        headroom_kwh = (diff / 100) * cap
        safe_kw_base = headroom_kwh / max(hours_div, 1.0)
        boost_fac = min(1.5, 1 + (tier_limit / max(cfg.export_limit_high, 1.0)) * 0.3)
        safe_kw = safe_kw_base * boost_fac
        safe_cap = min(safe_kw, tier_limit)
        raw_limit = tier_limit * scale_soc * 0.9
        final_limit = min(raw_limit, safe_cap)
        limit = min(final_limit, s.ess_max_discharge_kw)

        # PV surplus cap during normal daytime
        if not is_evening_or_night and not high_price and not spike:
            if bsoc >= 99:
                limit = min(limit, pv_surplus)
            else:
                max_charge = cfg.target_battery_charge
                charge_priority = 0 if surplus_bypass else (max_charge if bsoc < 98 else 0)
                pv_surplus_net = max(measured_pv_surplus - charge_priority, 0.0)
                limit = min(limit, pv_surplus_net)

        limit = cap_near_floor_to_pv(limit)
        limit = cap_full_battery_poor_tomorrow(limit)

        if limit <= 0:
            return choice(0.0, "closed_ordinary")
        if limit < cfg.min_grid_transfer_kw:
            return choice(cfg.min_grid_transfer_kw, "ordinary_tier")
        return choice(round(limit, 1), "ordinary_tier")

    def _desired_import_limit(self, s: SolarState, morning_dump_active: bool,
                               demand_window_active: bool, standby_holdoff_active: bool,
                               import_price_trusted: bool,
                               feedin_price_trusted: bool, feedin_price_ok: bool,
                               pv_surplus: float, *,
                               battery_soc_trusted: bool,
                               battery_capacity_trusted: bool) -> float:
        cfg = self.cfg
        if morning_dump_active or demand_window_active:
            return 0.0
        if standby_holdoff_active:
            return 0.0

        # Negative price → full import
        if s.price_is_negative and s.current_price <= cfg.import_threshold_low:
            rated = s.ess_max_charge_kw
            if s.current_price <= cfg.import_threshold_high:
                return min(cfg.import_limit_high, rated)
            if s.current_price <= cfg.import_threshold_medium:
                return min(cfg.import_limit_medium, rated)
            return min(cfg.import_limit_low, rated)

        if not import_price_trusted:
            return 0.0

        # Positive FIT → block import
        if feedin_price_ok:
            return 0.0

        # Price too high or battery at max
        if s.current_price > cfg.max_price_threshold:
            return 0.0

        if not battery_soc_trusted or not battery_capacity_trusted:
            return 0.0

        # Battery full for topup
        if s.battery_soc >= cfg.daytime_topup_max_soc:
            return 0.0

        # PV sufficient
        if pv_surplus >= cfg.target_battery_charge:
            return 0.0

        if not feedin_price_trusted:
            return 0.0

        # Cheap top-up
        if s.current_price <= cfg.max_price_threshold:
            return min(cfg.target_battery_charge, s.ess_max_charge_kw, cfg.cap_total_import)

        return 0.0

    def _desired_ems_mode(self, s: SolarState, morning_dump: bool, standby_holdoff: bool,
                           export_solar_override: bool, desired_export: float,
                           export_intent: str, desired_import: float,
                           sunrise_soc_target: float, within_morning_grace: bool,
                           *, import_price_trusted: bool,
                           feedin_price_trusted: bool,
                           battery_soc_trusted: bool,
                           battery_capacity_trusted: bool,
                           forecast_remaining_trusted: bool | None = None,
                           demand_window_import_blocked: bool) -> str:
        cfg = self.cfg
        bsoc = s.battery_soc
        currently_charging = s.current_ems_mode in CHARGE_MODES

        def _charge_mode():
            if within_morning_grace and s.pv_kw < s.load_kw * 0.5:
                return MODE_MAX_SELF
            return MODE_CMD_CHARGE_PV

        if morning_dump:
            # Active Dump keeps import closed; blocked export must not fall
            # through to a lower-priority charging mode.
            return (
                MODE_CMD_DISCHARGE_PV
                if export_intent == BATTERY_EXPORT and desired_export > 0.01
                else MODE_MAX_SELF
            )
        if demand_window_import_blocked:
            return (
                MODE_CMD_DISCHARGE_PV
                if export_intent == BATTERY_EXPORT and desired_export > 0.01
                else MODE_MAX_SELF
            )
        if standby_holdoff and desired_export == 0:
            # Use stored floor from holdoff entry to avoid drift from forecast updates
            holdoff_discharge_floor = self._holdoff_entry_floor or (sunrise_soc_target + cfg.soc_hysteresis)
            return MODE_MAX_SELF if bsoc < holdoff_discharge_floor else MODE_CMD_DISCHARGE_PV
        if desired_import > 0 and not s.price_is_negative:
            return _charge_mode()
        if (
            export_solar_override
            and export_intent == BATTERY_EXPORT
            and desired_export > 0.01
        ):
            return MODE_CMD_DISCHARGE_PV
        if s.price_is_negative and s.current_price <= cfg.import_threshold_low:
            return MODE_CMD_CHARGE_GRID
        if s.feedin_is_negative:
            return MODE_MAX_SELF
        if export_intent == BATTERY_EXPORT and desired_export > 0.01:
            return MODE_CMD_DISCHARGE_PV
        # Cheap import conditions
        grid_limit_base = self._grid_limit_base(
            s,
            standby_holdoff,
            import_price_trusted=import_price_trusted,
            feedin_price_trusted=feedin_price_trusted,
            battery_soc_trusted=battery_soc_trusted,
            battery_capacity_trusted=battery_capacity_trusted,
            forecast_remaining_trusted=forecast_remaining_trusted,
        )
        if (grid_limit_base > 0
                and s.feedin_price < cfg.export_threshold_low - cfg.price_hysteresis
                and bsoc < cfg.max_battery_soc - cfg.soc_hysteresis):
            return _charge_mode()
        if (currently_charging and grid_limit_base > 0
                and s.feedin_price < cfg.export_threshold_low + cfg.price_hysteresis
                and bsoc < cfg.max_battery_soc):
            return _charge_mode()
        return MODE_MAX_SELF

    def _grid_limit_base(
        self,
        s: SolarState,
        standby_holdoff_active: bool,
        *,
        import_price_trusted: bool,
        feedin_price_trusted: bool,
        battery_soc_trusted: bool,
        battery_capacity_trusted: bool,
        forecast_remaining_trusted: bool | None = None,
    ) -> float:
        """Determines base import limit before adjustments."""
        cfg = self.cfg
        price = s.current_price
        fit = s.feedin_price
        bsoc = s.battery_soc

        spike_low_soc = s.price_spike_active and bsoc < cfg.export_spike_min_soc
        if s.demand_window_active or not bool(s.demand_window_observed):
            return 0.0
        if price <= cfg.import_threshold_high and s.price_is_actual:
            return min(cfg.import_limit_high, s.ess_max_charge_kw)
        if price <= cfg.import_threshold_medium and s.price_is_actual:
            return min(cfg.import_limit_medium, s.ess_max_charge_kw)
        if price <= cfg.import_threshold_low and s.price_is_actual:
            return min(cfg.import_limit_low, s.ess_max_charge_kw)
        if not import_price_trusted:
            return 0.0
        if standby_holdoff_active:
            return 0.0
        if spike_low_soc:
            return 0.0
        if fit >= cfg.export_threshold_low:
            return 0.0
        if not feedin_price_trusted:
            return 0.0
        if not battery_soc_trusted or not battery_capacity_trusted:
            return 0.0
        forecast_remaining_kwh = (
            0.0
            if forecast_remaining_trusted is False
            else s.forecast_remaining_kwh
        )
        # Cheap topup
        if (price <= cfg.max_price_threshold
                and bsoc < cfg.daytime_topup_max_soc
                and forecast_remaining_kwh < s.battery_capacity_kwh * cfg.forecast_safety_charging):
            surplus = max(s.pv_kw - s.load_kw, 0.0)
            if surplus < cfg.target_battery_charge:
                return min(cfg.target_battery_charge, cfg.cap_total_import)
        return 0.0

    def _negative_price_curtailment_active(self, s: SolarState) -> bool:
        return (
            s.demand_window_observed
            and not s.demand_window_active
            and s.price_is_negative
            and s.current_price <= self.cfg.import_threshold_low
        )

    def _desired_pv_max_power(self, s: SolarState, standby_holdoff: bool,
                               morning_dump: bool, morning_slow_charge: bool,
                               desired_export: float) -> float:
        cfg = self.cfg
        cover_load = min(s.load_kw * 1.2, cfg.pv_max_power_normal)
        cover_load = max(round(cover_load, 0), 0.1)

        if self._negative_price_curtailment_active(s):
            return 0.1
        if standby_holdoff and desired_export == 0:
            return max(cover_load, 0.1)
        if morning_dump:
            return cfg.pv_max_power_normal
        if morning_slow_charge:
            # Never cap PV potential during morning slow-charge. Capping based on
            # measured PV can lock the inverter into a low-production equilibrium.
            return cfg.pv_max_power_normal
        return cfg.pv_max_power_normal

    def _desired_ess_charge_limit(self, s: SolarState, desired_import: float,
                                   morning_slow_charge: bool, desired_export: float,
                                   pv_surplus: float, *,
                                    morning_slow_charge_relief_active: bool = False,
                                    morning_slow_physical_target_kw: Optional[float] = None) -> float:
        cfg = self.cfg
        hw_charge, _ = self.get_power_caps_kw(s)
        normal_request = max(0.0, float(cfg.ess_charge_limit_value))
        if desired_import > 0:
            return self._bound_ess_request_kw(desired_import, hw_charge)
        if morning_slow_charge:
            if morning_slow_charge_relief_active:
                return self._bound_ess_request_kw(normal_request, hw_charge)
            if morning_slow_physical_target_kw is not None:
                return self._bound_ess_request_kw(
                    morning_slow_physical_target_kw, hw_charge,
                )
            slow = cfg.morning_slow_charge_rate_kw
            # Keep true slow-charge behavior; avoid charge spikes that collapse export.
            return self._bound_ess_request_kw(slow, hw_charge)
        return self._bound_ess_request_kw(normal_request, hw_charge)

    def _desired_ess_discharge_limit(self, s: SolarState, standby_holdoff: bool,
                                      positive_fit_owns_live_battery_export: bool,
                                      evening_boost: bool, *,
                                      allow_negative_price_curtailment: bool = True) -> float:
        cfg = self.cfg
        _, hw_discharge = self.get_power_caps_kw(s)
        normal_request = max(0.0, float(cfg.ess_discharge_limit_value))
        bounded_normal_request = self._bound_ess_request_kw(
            normal_request,
            hw_discharge,
        )
        if allow_negative_price_curtailment and self._negative_price_curtailment_active(s):
            return self._bound_ess_request_kw(0.01, hw_discharge)
        if positive_fit_owns_live_battery_export and s.battery_soc <= cfg.battery_export_min_soc_low:
            if evening_boost and s.battery_soc >= cfg.evening_aggressive_floor:
                return self._bound_ess_request_kw(hw_discharge, hw_discharge)
            return self._bound_ess_request_kw(0.01, hw_discharge)
        if positive_fit_owns_live_battery_export:
            requested_kw = hw_discharge if cfg.allow_positive_fit_battery_discharging else 0.01
            return self._bound_ess_request_kw(requested_kw, hw_discharge)
        return bounded_normal_request

    def _export_soc_span_dynamic(self, s: SolarState, hours_to_sunrise: float,
                                  is_evening_or_night: bool, cap: float) -> float:
        if is_evening_or_night:
            span = (hours_to_sunrise * s.load_kw / max(cap, 0.1)) * 100
            return max(4.0, min(span, 25.0))
        return self.cfg.export_soc_span_day

    def _battery_eta(self, s: SolarState, battery_power_kw: float) -> str:
        return format_battery_eta(s, battery_power_kw)

    def _export_reason(self, s: SolarState, spike: bool, solar_override: bool,
                        morning_dump: bool, export_blocked: bool, forecast_guard: bool,
                        is_evening_or_night: bool, export_min_soc: float,
                        pv_safeguard: bool, tier_limit: float, morning_slow_charge: bool,
                        surplus_bypass: bool, evening_boost: bool, safeguard: bool,
                        desired_export: float,
                        positive_fit_override: bool, *,
                        battery_export_owner: str = "none") -> str:
        return format_export_reason(
            self.cfg, s,
            spike=spike,
            solar_override=solar_override,
            morning_dump=morning_dump,
            export_blocked=export_blocked,
            forecast_guard=forecast_guard,
            is_evening_or_night=is_evening_or_night,
            export_min_soc=export_min_soc,
            pv_safeguard=pv_safeguard,
            tier_limit=tier_limit,
            morning_slow_charge=morning_slow_charge,
            surplus_bypass=surplus_bypass,
            evening_boost=evening_boost,
            safeguard=safeguard,
            desired_export=desired_export,
            battery_export_owner=battery_export_owner,
        )

    def _import_reason(self, s: SolarState, morning_dump: bool, standby_holdoff: bool,
                        sunrise_soc_target: float, desired_import: float,
                        pv_surplus: float, *,
                        demand_window_import_blocked: bool) -> str:
        return format_import_reason(
            self.cfg, s,
            morning_dump=morning_dump,
            standby_holdoff=standby_holdoff,
            sunrise_soc_target=sunrise_soc_target,
            desired_import=desired_import,
            pv_surplus=pv_surplus,
            demand_window_import_blocked=demand_window_import_blocked,
        )

    @staticmethod
    def _parse_ts(value) -> Optional[float]:
        if not value:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            pass
        try:
            s = str(value).replace("Z", "+00:00")
            return datetime.fromisoformat(s).timestamp()
        except Exception:
            return None
