"""One accepted increase to an already open battery export limit."""
from __future__ import annotations

from dataclasses import dataclass
import math

from .models import BATTERY_EXPORT, Decision, SolarState


@dataclass
class DischargeConfirmation:
    request: tuple[float, float, bool]
    identity: tuple
    operator_epoch: int
    started: float
    previous_kw: float
    previous_report: float
    ems: str
    owner: str
    demand: bool
    samples: int = 0
    prior_stamp: float | None = None
    confirmed_stamp: float | None = None
    outcome: str = "pending"

    @property
    def deadline(self) -> float:
        return self.started + 6.0

    def in_time(self, now: float) -> bool:
        return self.started <= now < self.deadline

    def observe(self, value: object, stamp: float | None, *, primary: bool = False) -> None:
        """A single contradictory or untrusted observation retires the extension."""
        if self.outcome == "rejected":
            return
        try:
            kw = float(value)
        except (TypeError, ValueError, OverflowError):
            kw = math.nan
        target, sent, _ = self.request
        if stamp is not None and math.isfinite(kw):
            if (self.confirmed_stamp is None and kw == self.previous_kw
                    and self.previous_report <= stamp < sent
                    and self.prior_stamp in (None, stamp)):
                self.prior_stamp = stamp
                self.samples += 1
                return
            if (not primary and stamp > sent and abs(kw - target) <= .011
                    and (self.confirmed_stamp is None or stamp >= self.confirmed_stamp)):
                self.confirmed_stamp = stamp
                self.outcome = "confirmed"
                return
        self.outcome = "rejected"

    def matches(self, state: SolarState, decision: Decision, target: float) -> bool:
        """Re-evaluate policy separately. Never carry the old decision forward."""
        return bool(
            self.outcome == "confirmed"
            and self.confirmed_stamp is not None
            and state.ems_mode_observed and state.current_ems_mode == self.ems == decision.ems_mode
            and state.current_export_limit_observed
            and abs(state.current_export_limit - self.request[0]) <= .011
            and state.current_import_limit_observed and 0 <= state.current_import_limit <= .011
            and state.demand_window_observed and state.demand_window_active == self.demand
            and decision.export_intent == BATTERY_EXPORT
            and decision.trace_values.get("battery_export_final_owner") == self.owner
            and not decision.requires_verified_msc_before_export
            and not decision.standby_holdoff_active and decision.import_limit == 0
            and abs(target - self.request[0]) <= .001
        )
