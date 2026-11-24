"""Pure, fail-closed clock-only policy shared with the local health command."""
from datetime import datetime, timedelta
import math
import re
from zoneinfo import ZoneInfo

VERSION = 1
TZ = ZoneInfo('America/Argentina/Buenos_Aires')
BOUNDS = {'drift_tolerance_seconds': (10, 300), 'max_read_seconds': (1, 10),
          'reference_error_seconds': (0.1, 2), 'reference_max_age_seconds': (60, 3600),
          'schedule_guard_seconds': (300, 1800), 'max_repair_seconds': (90, 90),
          'max_jump_seconds': (60, 3600)}


class Deferred(Exception):
    """Public reason code, never raw transport text."""


def validate_policy(value: dict) -> dict:
    if not isinstance(value, dict) or set(value) - set(BOUNDS) - {'_basis'} or not set(BOUNDS) <= set(value):
        raise Deferred('invalid_policy')
    for key, (low, high) in BOUNDS.items():
        x = value[key]
        if type(x) not in (int, float) or not math.isfinite(x) or not low <= x <= high:
            raise Deferred('invalid_policy')
    if value['max_jump_seconds'] <= value['drift_tolerance_seconds']:
        raise Deferred('invalid_policy')
    return value


def quiet_window(schedules: list[dict], observation: dict, policy: dict,
                 now: datetime | None = None) -> None:
    """Actual weekday starts, both jump directions and conservative queued runtime.

    Unsupported calendars defer. Check the entire jump, plus margins and bounded
    transaction time. Never assume a disabled station has no physical schedule.
    """
    p = validate_policy(policy)
    current = datetime.fromisoformat(observation['controller_local'])
    now = now or datetime.now(TZ)
    low, high = observation['drift_seconds_bounds']
    if current.utcoffset() != now.utcoffset() or current.date() != now.date() or max(abs(low), abs(high)) > p['max_jump_seconds']:
        raise Deferred('date_change_or_large_jump')
    guard = timedelta(seconds=p['schedule_guard_seconds'])
    lower = min(current, now) - guard
    upper = max(current, now) + guard + timedelta(seconds=p['max_repair_seconds'])
    if lower.date() != upper.date():
        raise Deferred('midnight_guard')
    total_minutes = 0
    if not schedules or len(schedules) > 8:
        raise Deferred('schedule_inventory_invalid')
    for s in schedules:
        if not isinstance(s, dict) or set(s) != {'duration','starts','frequency','days','period','synchro'}:
            raise Deferred('schedule_invalid')
        duration, starts, days = s['duration'], s['starts'], s['days']
        # Read-only accepts zero duration on unused physical stations. No write
        # validation is relaxed: scheduled writes still require 1..199 minutes.
        if type(duration) is not int or not 0 <= duration <= 199:
            raise Deferred('schedule_invalid')
        if not isinstance(starts, list) or len(starts)>6 or any(not isinstance(t,str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]0',t) for t in starts):
            raise Deferred('schedule_invalid')
        if not isinstance(days,list) or any(type(d) is not int or not 0 <= d <= 6 for d in days):
            raise Deferred('schedule_invalid')
        if starts and s['frequency'] != 'custom':
            raise Deferred('schedule_calendar_not_proven')
        total_minutes += duration * 2 * len(starts)
    runtime = timedelta(minutes=total_minutes)
    lookback = math.ceil(runtime.total_seconds()/86400) + 1
    for s in schedules:
        if not s['duration']:
            continue
        for offset in range(-lookback, 1):
            day = now.date() + timedelta(days=offset)
            if (day.weekday()+1)%7 not in s['days']:
                continue
            for start in s['starts']:
                event = datetime.fromisoformat(f'{day.isoformat()}T{start}').replace(tzinfo=TZ)
                if event <= upper and event + runtime >= lower:
                    raise Deferred('scheduled_run_or_clock_jump_guard')


def reference_guard(evidence: dict, p: dict, now: datetime) -> None:
    """Client disciplined-time attestation; the bridge host's clock must agree within bounded age/error."""
    if not isinstance(evidence, dict) or set(evidence) != {'unix', 'error_seconds'}:
        raise Deferred('reference_invalid')
    stamp, error = evidence['unix'], evidence['error_seconds']
    if any(type(x) not in (int,float) or not math.isfinite(x) for x in (stamp,error)):
        raise Deferred('reference_invalid')
    age = now.timestamp() - stamp
    if not 0 <= error <= p['reference_error_seconds'] or not -p['max_read_seconds'] <= age <= 30:
        raise Deferred('reference_stale_or_host_clock_disagrees')
