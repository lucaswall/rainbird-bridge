"""Per-request transaction context: what a request submitted, for honest outcomes."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass
class Transaction:
    """Per-request outcome and dispatch guard, never shared between queued tasks."""
    guard: object
    zone_guard: object = None
    write_submitted: bool = False
    snapshot: str | None = None
    completed: list = field(default_factory=list)

    def metadata(self) -> dict:
        return {"write_submitted": self.write_submitted, "snapshot": self.snapshot,
                "completed": self.completed.copy()}


TRANSACTION = ContextVar("rainbird_transaction", default=None)
MUTATIONS = {"irrigate_zone", "stop_irrigation", "set_zone_schedule", "set_water_budget",
             "set_rain_delay", "set_current_date", "set_current_time", "set_program", "test_zone", "advance_zone"}
