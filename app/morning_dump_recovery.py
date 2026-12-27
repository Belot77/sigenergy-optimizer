"""Process-local timing evidence for a single Morning Dump re-entry.

Only the optimizer can authorize a new discharge. These immutable records
track an interruption and prove elapsed time without advancing on previews.
"""
from dataclasses import dataclass, replace
import math

from .models import SolarState


@dataclass(frozen=True)
class DumpAnchor:
    window: tuple[str, float, float]
    deadline: float
    identity: tuple
    provider: tuple
    completed: float


@dataclass(frozen=True)
class DumpRecovery:
    anchor: DumpAnchor
    started: float
    last_check: float
    settled: bool = False
    stable_since: float | None = None
    first_reports: tuple[float, ...] = ()
    last_reports: tuple[float, ...] = ()

    def current(self, now: float) -> bool:
        return 0 <= now - self.started <= 120 and 0 <= now - self.last_check <= 15

    def sample(self, state: SolarState, now: float, wall: float) -> "DumpRecovery | None":
        """Require 30s on both the local clock and advancing HA flow reports."""
        if not self.settled or not self.current(now):
            return None
        inputs = state.hvac_solar_inputs
        flows = (inputs.grid_import_power, inputs.grid_export_power, inputs.battery_power)
        times = tuple(f.observed_at_ts for f in flows)
        if not all(
            f.available and f.fresh and type(f.value) in (float, int) and math.isfinite(f.value)
            and t is not None and math.isfinite(t) and -5 <= wall - t <= 15
            for f, t in zip(flows, times, strict=True)
        ) or max(times) - min(times) > 5:
            return None
        if self.last_reports and any(
            not 0 <= t - last <= 15
            for t, last in zip(times, self.last_reports, strict=True)
        ):
            return None
        if any(not 0 <= f.value <= 0.2 for f in flows[:2]):
            return replace(self, last_check=now, stable_since=None, first_reports=(), last_reports=times)
        return replace(
            self, last_check=now, last_reports=times,
            stable_since=now if self.stable_since is None else self.stable_since,
            first_reports=self.first_reports or times,
        )

    def ready(self) -> bool:
        return bool(
            self.stable_since is not None and self.last_check - self.stable_since >= 30
            and self.first_reports and all(
                t - start >= 30 for t, start in zip(self.last_reports, self.first_reports, strict=True)
            )
        )
