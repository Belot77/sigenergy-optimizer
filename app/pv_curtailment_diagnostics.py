"""Derive visibility-only PV curtailment details for decision traces."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PvCurtailmentDiagnostics:
    normal_pv_max_limit_kw: float
    current_pv_max_limit_kw: float
    desired_pv_max_limit_kw: float
    measured_pv_surplus_kw: float
    estimated_pv_surplus_kw: float
    hidden_pv_surplus_kw: float
    pv_cap_active: bool
    pv_cap_reason: str
    hidden_pv_possible: bool
    pv_surplus_trusted_for_export: bool
    curtailment_diagnostic_reason: str


def diagnose_pv_curtailment(
    *,
    configured_pv_max_kw: float | None,
    observed_pv_max_kw: float | None,
    requested_pv_max_kw: float,
    measured_surplus_kw: float,
    estimated_surplus_kw: float,
    standby_holdoff_active: bool,
    min_grid_transfer_kw: float,
) -> PvCurtailmentDiagnostics:
    """Describe PV caps and surplus without granting export permission."""
    normal_pv_max_limit_kw = max(float(configured_pv_max_kw or 0.0), 0.0)
    current_pv_max_limit_kw = float(
        observed_pv_max_kw if observed_pv_max_kw is not None else normal_pv_max_limit_kw
    )
    desired_pv_max_limit_kw = float(requested_pv_max_kw)
    measured_pv_surplus_kw = max(float(measured_surplus_kw), 0.0)
    estimated_pv_surplus_kw = max(float(estimated_surplus_kw), 0.0)
    hidden_pv_surplus_kw = max(estimated_pv_surplus_kw - measured_pv_surplus_kw, 0.0)

    pv_cap_active = False
    pv_cap_reason = "none"
    if standby_holdoff_active:
        pv_cap_active = True
        pv_cap_reason = "standby_holdoff_active"
    elif current_pv_max_limit_kw + 0.05 < normal_pv_max_limit_kw:
        pv_cap_active = True
        pv_cap_reason = "current_pv_max_below_normal"
    elif desired_pv_max_limit_kw + 0.05 < normal_pv_max_limit_kw:
        pv_cap_active = True
        pv_cap_reason = "desired_pv_max_below_normal"

    hidden_pv_possible = bool(
        hidden_pv_surplus_kw >= 0.2
        and estimated_pv_surplus_kw >= min_grid_transfer_kw
        and pv_cap_active
    )
    pv_surplus_trusted_for_export = bool(measured_pv_surplus_kw >= min_grid_transfer_kw)
    if hidden_pv_possible:
        curtailment_diagnostic_reason = (
            "Possible hidden PV: estimated surplus exceeds measured surplus while PV may be capped. "
            "Value Gate uses measured surplus only; estimated hidden PV is diagnostic and does not bypass battery protection."
        )
    elif hidden_pv_surplus_kw >= 0.2:
        curtailment_diagnostic_reason = (
            "Estimated surplus exceeds measured surplus, but PV cap is not evident. "
            "Surplus not proven; Value Gate uses measured surplus only."
        )
    else:
        curtailment_diagnostic_reason = (
            "No possible hidden PV detected. Value Gate uses measured surplus only."
        )

    return PvCurtailmentDiagnostics(
        normal_pv_max_limit_kw=normal_pv_max_limit_kw,
        current_pv_max_limit_kw=current_pv_max_limit_kw,
        desired_pv_max_limit_kw=desired_pv_max_limit_kw,
        measured_pv_surplus_kw=measured_pv_surplus_kw,
        estimated_pv_surplus_kw=estimated_pv_surplus_kw,
        hidden_pv_surplus_kw=hidden_pv_surplus_kw,
        pv_cap_active=pv_cap_active,
        pv_cap_reason=pv_cap_reason,
        hidden_pv_possible=hidden_pv_possible,
        pv_surplus_trusted_for_export=pv_surplus_trusted_for_export,
        curtailment_diagnostic_reason=curtailment_diagnostic_reason,
    )
