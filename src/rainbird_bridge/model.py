"""Strict ESP-RZXe configuration contract; pure, no network."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

MODEL = "ESP-RZXe"
ZONES = {1: "back", 2: "front", 3: "side"}
TIMEZONE = "America/Argentina/Buenos_Aires"
# Manufacturer manual: 1..199 min scheduled, cyclic 1..14. Public pyrainbird
# 6.10.0 model metadata: max_manual_run_seconds=6000. Not HA's 1440 selector.
MANUAL_MAX = 100
SCHEDULE_MAX = 199
FIELDS = {"duration", "starts", "frequency", "days", "period", "synchro"}
FREQUENCIES = {"custom": 0, "cyclic": 1, "odd": 2, "even": 3}


class BridgeError(Exception):
    """Public, secret-free failure with explicit outcome."""

    def __init__(self, code: str, message: str, outcome: str = "not_sent", **details: Any):
        super().__init__(message)
        self.code, self.message, self.outcome, self.details = code, message, outcome, details

    def result(self) -> dict:
        return {"ok": False, "error": {"code": self.code, "message": self.message},
                "outcome": self.outcome, **self.details}


def integer(value: Any, low: int, high: int, field: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise BridgeError("validation", f"{field} must be an integer {low}..{high}")
    return value


def zone_id(value: Any) -> int:
    if isinstance(value, str):
        value = next((n for n, name in ZONES.items() if value.lower() == name), value)
    if type(value) is not int or value not in ZONES:
        raise BridgeError("disabled_zone", "Only enabled Back(1), Front(2), Side(3) are writable; zone 4 stays disabled")
    return value


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_schedule(value: dict) -> dict:
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise BridgeError("validation", "Schedule requires exactly duration, starts, frequency, days, period, synchro")
    value = dict(value)
    integer(value["duration"], 1, SCHEDULE_MAX, "duration")
    starts = value["starts"]
    if not isinstance(starts, list) or len(starts) > 6:
        raise BridgeError("validation", "At most six starts required")
    for start in starts:
        if not isinstance(start, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]0", start):
            raise BridgeError("validation", "Starts must be exact HH:MM at ten-minute resolution; never rounded")
    if len(set(starts)) != len(starts):
        raise BridgeError("validation", "Duplicate starts are not accepted")
    if not isinstance(value["frequency"], str) or value["frequency"] not in FREQUENCIES:
        raise BridgeError("validation", "Frequency must be custom, odd, even or cyclic")
    days = value["days"]
    if not isinstance(days, list) or any(type(d) is not int for d in days) or len(set(days)) != len(days):
        raise BridgeError("validation", "Days must be unique integers Sunday=0 through Saturday=6")
    for day in days:
        integer(day, 0, 6, "day")
    value["days"] = sorted(days)
    # Preserve inactive fields, rather than normalizing them away on unrelated edits.
    integer(value["period"], 0, 14, "period")
    integer(value["synchro"], 0, 127, "synchro")
    if value["frequency"] == "cyclic":
        integer(value["period"], 1, 14, "cyclic period")
        integer(value["synchro"], 0, value["period"] - 1, "cyclic synchro")
    return value


def patch_schedule(before: dict, patch: dict) -> dict:
    if not isinstance(patch, dict) or not patch or set(patch) - FIELDS:
        raise BridgeError("validation", "Patch must contain known schedule fields only")
    frequency = patch.get("frequency", before["frequency"])
    if frequency != before["frequency"]:
        required = {"days"} if frequency == "custom" else {"period", "synchro"} if frequency == "cyclic" else set()
        if not required <= patch.keys():
            raise BridgeError("validation", "Frequency changes require explicit days (custom), or period and synchro (cyclic)")
    return validate_schedule({**before, **patch})


def decode_zone(raw: dict, zone: int) -> dict:
    """Decode the raw get_schedule_command result; avoid lossy ZoneSchedule normalization."""
    try:
        row = raw["zoneInfo"][zone]
        starts = row["startTime"]
        if any(type(t) is not int or not 0 <= t < 1440 or t % 10 for t in starts):
            raise ValueError("unrepresentable starts")
        return {"duration": row["duration"], "starts": [f"{t//60:02}:{t%60:02}" for t in starts],
                "frequency": next(k for k, v in FREQUENCIES.items() if v == row["frequency"]),
                "days": [n for n in range(7) if row["daysOfWeekMask"] & (1 << n)],
                "period": row["period"], "synchro": row["synchro"]}
    except (KeyError, TypeError, ValueError, StopIteration) as exc:
        raise BridgeError("unsupported_response", "Controller did not return an exact LCR zone schedule") from exc
