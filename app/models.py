"""
Pydantic models for the optimizer's internal state snapshot and decision output.
These are the "variables" block from the original YAML automations, expressed as
typed Python dataclasses.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from .solar_provider_handoff import SolarProviderHandoff


@dataclass(frozen=True)
class HVACObservedValue:
    """Raw HA evidence retained separately from control-path defaults."""

    value: float | str | bool | None = None
    available: bool = False
    fresh: bool = False
    # HA report provenance used by Solar's post-command physical feedback.
    observed_at_ts: Optional[float] = None


@dataclass(frozen=True)
class HVACSolarInputContext:
    pv_power: HVACObservedValue = field(default_factory=HVACObservedValue)
    load_power: HVACObservedValue = field(default_factory=HVACObservedValue)
    battery_power: HVACObservedValue = field(default_factory=HVACObservedValue)
    grid_import_power: HVACObservedValue = field(default_factory=HVACObservedValue)
    grid_export_power: HVACObservedValue = field(default_factory=HVACObservedValue)
    solar_power_now: HVACObservedValue = field(default_factory=HVACObservedValue)
    sun_above_horizon: HVACObservedValue = field(default_factory=HVACObservedValue)
    control_mode: HVACObservedValue = field(default_factory=HVACObservedValue)
    observed_ems_mode: HVACObservedValue = field(default_factory=HVACObservedValue)
    remote_ems_control: HVACObservedValue = field(default_factory=HVACObservedValue)
    observed_export_limit: HVACObservedValue = field(default_factory=HVACObservedValue)
    # True only for evidence populated by the live HA bulk-state reader. Hand-built
    # unit states retain the legacy raw-field fallback used by decision tests.
    live_snapshot: bool = False


@dataclass(frozen=True)
class HVACSolarPermissionResult:
    state: str
    reason_code: str
    source: str
    export_constraint_active: bool
    control_mode: str
    data_fresh: bool
    measured_opportunity_kw: Optional[float]
    estimated_opportunity_kw: Optional[float]
    hidden_opportunity_kw: Optional[float]
    start_threshold_kw: float
    continue_threshold_kw: float
    battery_discharge_kw: Optional[float]
    battery_flow_source: str
    observed_ems_mode: Optional[str]
    desired_ems_mode: Optional[str]
    previous_permission: str
    desired_export_limit_kw: Optional[float]
    observed_export_limit_kw: Optional[float]
    evaluated_at: datetime
    expires_at: datetime

    def attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "reason_code": self.reason_code,
            "source": self.source,
            "scope": "solar_target_opportunity_only",
            "contract_version": "hvac_solar_permission_v2",
            "soc_policy_included": False,
            "consumer_safety_overlay_required": True,
            "controls_hvac_directly": False,
            "estimated_opportunity_usable": False,
            "estimated_opportunity_rejection_reason": "diagnostics_only",
            "export_constraint_active": self.export_constraint_active,
            "control_mode": self.control_mode,
            "data_fresh": self.data_fresh,
            "start_threshold_kw": self.start_threshold_kw,
            "continue_threshold_kw": self.continue_threshold_kw,
            "battery_flow_source": self.battery_flow_source,
            "previous_permission": self.previous_permission,
            "evaluated_at": self.evaluated_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }
        optional = {
            "measured_opportunity_kw": self.measured_opportunity_kw,
            "estimated_opportunity_kw": self.estimated_opportunity_kw,
            "hidden_opportunity_kw": self.hidden_opportunity_kw,
            "battery_discharge_kw": self.battery_discharge_kw,
            "observed_ems_mode": self.observed_ems_mode,
            "desired_ems_mode": self.desired_ems_mode,
            "desired_export_limit_kw": self.desired_export_limit_kw,
            "observed_export_limit_kw": self.observed_export_limit_kw,
        }
        attrs.update({key: value for key, value in optional.items() if value is not None})
        return attrs


@dataclass
class SolarState:
    """Live readings from SigEnergy and Solcast."""
    pv_kw: float = 0.0
    load_kw: float = 0.0
    # Live reads set PV/load trust explicitly. None preserves finite, hand-built
    # decision states used by unit-level callers as legacy observations.
    pv_power_trusted: Optional[bool] = None
    load_power_trusted: Optional[bool] = None
    # Solar Surplus combines PV and load into one instantaneous surplus value.
    # Keep the pair's timestamp coherence explicit and narrowly scoped instead
    # of treating independently fresh observations as simultaneous.
    pv_load_observations_coherent: Optional[bool] = None
    pv_load_observation_span_seconds: Optional[float] = None
    grid_import_power_kw: Optional[float] = None
    grid_export_power_kw: Optional[float] = None
    battery_power_sensor_kw: Optional[float] = None
    # Coherence of the PV/load/grid observations used only for derived battery
    # flow. The timestamp span is retained without exposing a generic framework.
    derived_power_flow_coherent: Optional[bool] = None
    derived_power_flow_span_seconds: Optional[float] = None
    battery_soc: float = 0.0
    battery_capacity_kwh: float = 10.0
    available_discharge_energy_kwh: float = 0.0
    # Live reads preserve the normalized sensor value separately from the value
    # bounded for control. None retains the legacy hand-built-state contract.
    available_discharge_energy_raw_kwh: Optional[float] = None
    available_discharge_energy_clamped_to_capacity: Optional[bool] = None
    available_discharge_energy_trust_reason: Optional[str] = None
    # Live reads set battery telemetry trust explicitly. None preserves finite,
    # hand-built decision states used by unit-level callers as legacy observations.
    battery_soc_trusted: Optional[bool] = None
    battery_capacity_trusted: Optional[bool] = None
    available_discharge_energy_trusted: Optional[bool] = None
    ess_max_discharge_kw: float = 999.0
    ess_max_charge_kw: float = 999.0

    # Grid
    current_export_limit: float = 0.0
    current_import_limit: float = 0.0
    # Live reads set these only when the finite value also has trustworthy current
    # report provenance. None means provenance was not supplied (for example by a
    # hand-built state); it is not permissive actuator proof.
    current_export_limit_observed: Optional[bool] = None
    current_import_limit_observed: Optional[bool] = None
    current_pv_max_power_limit: float = 25.0
    current_ess_charge_limit: Optional[float] = None
    current_ess_discharge_limit: Optional[float] = None
    grid_export_limit_entity_max_kw: Optional[float] = None
    ess_charge_limit_entity_max_kw: Optional[float] = None
    ess_discharge_limit_entity_max_kw: Optional[float] = None
    current_ems_mode: str = "Maximum Self Consumption"
    ems_mode_observed: bool = False
    ha_control_enabled: bool = False
    ha_control_switch_available: bool = False
    ha_control_switch_state: str = "missing"

    # Prices
    current_price: float = 1.0          # $/kWh
    current_price_cents: float = 100.0  # cents/kWh (× multiplier)
    feedin_price: float = -999.0
    feedin_price_cents: float = -999.0
    price_is_actual: bool = False
    price_is_estimated: bool = False
    price_is_negative: bool = False
    feedin_is_negative: bool = False
    price_spike_active: bool = False
    demand_window_active: bool = False
    # True means the syntactically valid ON/OFF value also has trustworthy current
    # report provenance. Active and trust remain separate so uncertainty blocks
    # import without manufacturing the wider effects of an observed ON state.
    demand_window_observed: bool = False

    # Forecasts
    forecast_remaining_kwh: float = 0.0
    forecast_today_kwh: float = 0.0
    forecast_tomorrow_kwh: float = 0.0
    forecast_remaining_observation_trusted: Optional[bool] = None
    forecast_today_observation_trusted: Optional[bool] = None
    forecast_tomorrow_observation_trusted: Optional[bool] = None
    # Calendar-date evidence for the optional Morning policy admission floor.
    morning_daily_pv_forecast_kwh: dict[str, float] = field(default_factory=dict)
    solar_power_now_kw: float = 0.0

    # Sun
    sun_elevation: float = 0.0
    next_sunrise_ts: Optional[float] = None
    next_sunset_ts: Optional[float] = None
    sun_above_horizon: bool = False
    sun_state_observation_trusted: Optional[bool] = None
    sunrise_observation_trusted: Optional[bool] = None
    sunset_observation_trusted: Optional[bool] = None
    evening_boost_sun_changed_at_ts: Optional[float] = None
    evening_boost_sun_updated_at_ts: Optional[float] = None
    hours_to_sunrise: float = 6.0
    hours_to_sunset: float = 0.0

    # Solcast detailed forecasts (list of {period_start, pv_estimate})
    solcast_detailed: list = field(default_factory=list)
    solcast_detailed_source_trusted: Optional[bool] = None
    # Process-local provenance captured before the asynchronous HA read begins.
    # Used exclusively for dynamic Solar ESS charge-ceiling authority.
    solcast_provider_polled: Optional[str] = None
    solcast_provider_next_update: Optional[str] = None
    solcast_provider_source: Optional[tuple[str, str]] = None
    solcast_provider_epoch: Optional[int] = None
    solcast_provider_continuity: bool = False
    solcast_handoff_receipt: SolarProviderHandoff | None = None
    solcast_handoff_witness_digest: str | None = None
    solcast_handoff_revision: int | None = None
    price_forecast_entries: list = field(default_factory=list)  # [{start_time, per_kwh}, ...]
    price_forecast_source_trusted: Optional[bool] = None
    feedin_forecast_entries: list = field(default_factory=list)

    # Session tracking
    daily_export_kwh: float = 0.0
    daily_import_kwh: float = 0.0
    # Ledger input keeps unavailable data distinct from the UI zero default.
    daily_import_meter_value: Optional[float] = None
    daily_load_kwh: float = 0.0
    daily_pv_kwh: float = 0.0
    daily_battery_charge_kwh: float = 0.0
    daily_battery_discharge_kwh: float = 0.0
    export_session_start_kwh: float = 0.0
    import_session_start_kwh: float = 0.0
    last_export_notification: str = "stopped"
    last_import_notification: str = "stopped"

    # Mode
    sigenergy_mode: str = "Automated"
    sigenergy_mode_observed: bool = False

    # Fresh HA evidence retained separately from control-path defaults.
    hvac_solar_inputs: HVACSolarInputContext = field(default_factory=HVACSolarInputContext)

    timestamp: datetime = field(default_factory=datetime.now)

    # Passive readback provenance, separate from legacy control values.
    current_ess_charge_limit_observation: HVACObservedValue = field(default_factory=HVACObservedValue)
    current_import_limit_observation: HVACObservedValue = field(default_factory=HVACObservedValue)


EXPORT_BLOCKED = "EXPORT_BLOCKED"
MSC_SURPLUS_CEILING = "MSC_SURPLUS_CEILING"
BATTERY_EXPORT = "BATTERY_EXPORT"


@dataclass
class Decision:
    """What the optimizer wants to do this cycle."""
    ems_mode: str = "Maximum Self Consumption"
    export_limit: float = 0.0
    import_limit: float = 0.0
    pv_max_power_limit: float = 25.0
    ess_charge_limit: float = 21.0
    ess_discharge_limit: float = 24.0
    export_intent: str = EXPORT_BLOCKED

    export_reason: str = ""
    import_reason: str = ""
    outcome_reason: str = ""

    # Derived flags (useful for UI)
    is_evening_or_night: bool = False
    morning_dump_active: bool = False
    standby_holdoff_active: bool = False
    morning_slow_charge_active: bool = False
    evening_export_boost_active: bool = False
    solar_surplus_bypass: bool = False
    # True only when final arbitration selected Solar Surplus as the decision's
    # MSC surplus-ceiling owner.  This is policy ownership, not settlement proof.
    solar_surplus_policy_active: bool = False
    pv_safeguard_active: bool = False

    # Runtime-computed (set in _decide / _apply)
    battery_eta_formatted: str = "idle"
    battery_power_kw: float = 0.0
    min_soc_to_sunrise: float = 0.0
    export_spike_active: bool = False
    sunrise_soc_target: float = 0.0
    battery_full_safeguard: bool = False
    hours_to_sunrise: float = 6.0
    battery_soc_required_to_sunrise: float = 0.0
    protected_reserve_soc: float = 0.0
    export_surplus_soc: float = 0.0
    stored_energy_value_floor: float = 0.0
    export_value_gate_would_allow: bool = False
    export_value_gate_would_block: bool = False
    export_value_gate_reason: str = ""
    needs_ha_control_switch: bool = False
    requires_verified_msc_before_export: bool = False
    trace_gates: dict[str, bool] = field(default_factory=dict)
    trace_values: dict[str, float | str | bool | None] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.now)
