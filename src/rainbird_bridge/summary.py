"""What Home Assistant shows beyond the switches: status, next watering, the week, the reasoning.

Pure: built from the controller cache, the live poll, the automation's state and policy, and the
weather cache. `ha_payloads()` returns {topic: payload} for the sensors `mqtt.discovery()` declares.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from typing import Any

from .model import ZONES

ORDER = (1, 3, 2)  # watering order: Back, Side, Front
DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
HA_STATE_MAX = 250  # HA truncates states over 255 characters
SKIPPED = ('skipped', 'delay_already_active', 'delay_pending')
DAILY_TEXT = {'water': 'Watering as programmed', 'skipped': 'Skipped with a one-day rain delay',
              'delay_already_active': 'A rain delay was already set', 'missed': 'The check did not run in time',
              'paused_manual_change': 'Paused: schedule changed by hand', 'paused_seasonal': 'Paused: seasonal % not 100',
              'delay_pending': 'Setting a rain delay'}
REASON_TEXT = {'not_a_watering_day': 'Not a watering day.', 'no_rain': 'No meaningful rain forecast or fallen.',
               'frost': 'Frost forecast during the watering window.',
               'rain_forecast': 'Enough rain is forecast, and the lawn can wait until the next watering.',
               'recent_rain': 'Enough rain fell in the last 24 hours, and the lawn can wait.',
               'lawn_needs_water_before_next_watering': 'Rain is possible, but the lawn cannot wait for it.',
               'no_next_watering_to_wait_for': 'No later watering to wait for.',
               'forecast_too_short_to_prove_skip_is_safe': 'The forecast does not reach the next watering.'}


def weekday(day: date) -> int:
    return (day.weekday() + 1) % 7


def clock(minutes: int) -> str:
    return f'{minutes // 60:02}:{minutes % 60:02}'


def minutes_of(text: str) -> int:
    h, m = text.split(':')
    return int(h) * 60 + int(m)


def runs_on(schedules: dict, day: date) -> list[tuple[int, int, int]]:
    """(start, end, zone) of every programmed run on that date, Back/Side/Front only."""
    out = []
    for zone in ORDER:
        record = schedules.get(str(zone)) or {}
        if not record.get('starts'):
            continue
        if record.get('frequency') == 'custom' and weekday(day) not in record.get('days', []):
            continue
        for start in record['starts']:
            out.append((minutes_of(start), minutes_of(start) + record['duration'], zone))
    return sorted(out)


def next_watering(schedules: dict | None, now: datetime, delay: int) -> datetime | None:
    """The next programmed start after now that a rain delay of `delay` days does not skip."""
    if not schedules:
        return None
    for offset in range(15):
        day = now.date() + timedelta(days=offset)
        if offset < delay:
            continue
        for start, _, _ in runs_on(schedules, day):
            at = datetime.combine(day, datetime.min.time(), now.tzinfo) + timedelta(minutes=start)
            if at > now:
                return at
    return None


def describe(schedules: dict | None) -> dict[str, Any]:
    if not schedules:
        return {'text': 'No controller read yet', 'zones': [], 'days': []}
    zones, days, starts, ends = [], set(), [], []
    for zone in ORDER:
        record = schedules.get(str(zone)) or {}
        if not record.get('starts'):
            zones.append({'name': ZONES[zone].title(), 'starts': [], 'minutes': 0})
            continue
        days |= set(record['days']) if record.get('frequency') == 'custom' else set(range(7))
        zones.append({'name': ZONES[zone].title(), 'starts': record['starts'], 'minutes': record['duration']})
        starts += [minutes_of(s) for s in record['starts']]
        ends += [minutes_of(s) + record['duration'] for s in record['starts']]
    if not starts:
        return {'text': 'No watering programmed', 'zones': zones, 'days': []}
    pulses = max(len(z['starts']) for z in zones)
    minutes = max(z['minutes'] for z in zones)
    day_names = [DAYS[d] for d in sorted(days, key=lambda d: (d + 6) % 7)]
    per = f'{pulses} × {minutes} min' if pulses > 1 else f'{minutes} min'
    return {'text': ', '.join(day_names) + ' · ' + per, 'days': day_names, 'zones': zones,
            'first_start': clock(min(starts)), 'last_end': clock(max(ends)),
            'minutes_per_day': pulses * minutes}


def week(schedules: dict | None, weather_days: list[dict], daily_log: dict, now: datetime, delay: int) -> list[dict]:
    """Today and the next six days: watering times, outcome so far, forecast."""
    by_date = {d['date']: d for d in weather_days}
    rows = []
    for offset in range(7):
        day = now.date() + timedelta(days=offset)
        runs = runs_on(schedules or {}, day)
        w = by_date.get(day.isoformat(), {})
        logged = (daily_log or {}).get(day.isoformat()) or {}
        if not runs:
            status = ''
        elif offset < delay or logged.get('outcome') in SKIPPED:
            status = 'Skipped · rain delay'
        else:
            status = f'{clock(runs[0][0])}–{clock(max(r[1] for r in runs))}'
        rows.append({'date': day.isoformat(), 'day': 'Today' if offset == 0 else DAYS[weekday(day)],
                     'waters': bool(runs), 'status': status,
                     'rain_mm': w.get('rain_mm'), 'probability_pct': w.get('probability_pct'),
                     'et0_mm': w.get('et0_mm'), 'temp_max_c': w.get('temp_max_c')})
    return rows


def plan_name(option: dict) -> str:
    days = ', '.join(DAYS[d] for d in sorted(option.get('days') or [], key=lambda d: (d + 6) % 7)) or 'No watering'
    if not option.get('days'):
        return days
    cycles, duration = option.get('cycles'), option.get('duration')
    return f'{days} · {cycles} × {duration} min' if cycles and cycles > 1 else f'{days} · {duration} min'


def ha_payloads(*, base: str, now: datetime, reachable: bool, live: dict, schedules: dict | None,
                automation: dict | None, policy: dict | None, weather_days: list[dict], busy: str | None,
                run_minutes: int) -> dict[str, str]:
    """{topic: payload} for every HA sensor; attributes are JSON."""
    out: dict[str, str] = {}
    delay = live.get('delay') or 0
    active = [ZONES[z].title() for z in live.get('active', []) if z in ZONES]
    mode = (automation or {}).get('mode')
    if not reachable:
        status = 'Controller not answering'
    elif active:
        status = 'Watering · ' + ', '.join(active)
    elif delay:
        status = f'Rain delay · {delay} day' + ('s' if delay > 1 else '')
    elif busy:
        status = busy[0].upper() + busy[1:] + '…'
    elif automation is not None and mode != 'live':
        status = 'Automation paused'
    else:
        status = 'Idle'
    out[f'{base}/status/state'] = status
    out[f'{base}/status/attributes'] = json.dumps({'active_zones': active, 'rain_delay_days': delay,
                                                  'rain_sensor': live.get('sensor'), 'last_poll': live.get('at'),
                                                  'busy': busy})
    nxt = next_watering(schedules, now, delay)
    out[f'{base}/next/state'] = nxt.isoformat() if nxt else 'None'
    info = describe(schedules)
    out[f'{base}/schedule/state'] = info['text'][:HA_STATE_MAX]
    out[f'{base}/schedule/attributes'] = json.dumps({
        **{k: v for k, v in info.items() if k != 'text'},
        'week': week(schedules, weather_days, (automation or {}).get('daily_log', {}), now, delay)})
    out[f'{base}/run_minutes/state'] = str(run_minutes)
    if automation is None:
        return out
    faults = automation.get('faults') or {}
    out[f'{base}/automation/state'] = 'ON' if mode == 'live' else 'OFF'
    out[f'{base}/automation/attributes'] = json.dumps({
        'mode': mode, 'paused_reason': automation.get('paused_reason'), 'faults': sorted(faults),
        'fault_details': {k: v.get('detail') for k, v in faults.items()},
        'last_run': (automation.get('last_run') or {}).get('at'), 'week_planned': automation.get('week')})
    plan = automation.get('plan') or {}
    why = plan.get('why') or {}
    chosen = next((o for o in why.get('options', []) if o.get('id') == plan.get('id')), {})
    rationale = plan.get('rationale') or 'No weekly plan yet.'
    out[f'{base}/reason/state'] = rationale[:HA_STATE_MAX]
    review = plan.get('review') or {}
    out[f'{base}/reason/attributes'] = json.dumps({
        'rationale': rationale, 'plan': plan_name(plan) if plan else None,
        'reviewed_by_ai': review.get('status') == 'reviewed', 'decided_at': plan.get('decided_at'),
        'applied': plan.get('status') == 'applied',
        'lawn_short_at_plan_start_mm': why.get('start_deficit_mm', plan.get('deficit_mm')),
        'mm_per_watering_day': plan.get('depth_mm_per_day'), 'minutes_per_week': plan.get('weekly_minutes'),
        'projected_stress_mm_days': chosen.get('stress_mm'), 'wasted_mm': chosen.get('waste_mm'),
        'week_end_short_mm': chosen.get('end_deficit_mm'),
        'forecast_et0_mm': round(sum(d.get('et0_mm', 0) for d in why.get('forecast', [])), 1) if why else None,
        'forecast_rain_mm': round(sum(d.get('rain_mm', 0) for d in why.get('forecast', [])), 1) if why else None,
        'alternatives': [plan_name(o) for o in why.get('options', [])[:4] if o.get('id') != plan.get('id')][:3]})
    estimate = automation.get('estimate') or {}
    out[f'{base}/lawn/state'] = str(estimate.get('deficit_mm', 'None'))
    out[f'{base}/lawn/attributes'] = json.dumps({
        'trigger_mm': (policy or {}).get('trigger_mm'), 'storage_mm': (policy or {}).get('storage_mm'),
        'refill_mm': (policy or {}).get('refill_mm'), 'estimated_at': estimate.get('at'),
        'starting_assumption': bool(estimate.get('prior'))})
    daily = automation.get('daily') or {}
    decision = daily.get('decision') or {}
    text = DAILY_TEXT.get(daily.get('outcome'), 'No check yet')
    if daily.get('outcome') == 'water' and decision.get('reason') == 'not_a_watering_day':
        text = 'Not a watering day'
    out[f'{base}/rain_check/state'] = text
    out[f'{base}/rain_check/attributes'] = json.dumps({
        'date': daily.get('date'), 'why': REASON_TEXT.get(decision.get('reason'), decision.get('reason')),
        'forecast_rain_mm': decision.get('forecast_rain_mm'), 'probability_pct': decision.get('forecast_probability_pct'),
        'rain_last_24h_mm': decision.get('recent_rain_mm'), 'lawn_short_mm': decision.get('deficit_mm'),
        'short_at_next_watering_if_dry_mm': decision.get('dry_deficit_at_next_mm'),
        'coldest_4_6_c': decision.get('min_temp_c'), 'next_watering': decision.get('next_watering')})
    return out
