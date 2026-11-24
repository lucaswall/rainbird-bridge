"""The site's window on things that live outside the bridge: the watering automation's state,
policy and log, the weather it planned with, and the workspace client's log.

All reads are read-only and tolerate a missing or half-written file (shown as unavailable, never
as an empty garden). Changes go through the automation's own CLI, so it stays the single owner of
its state and policy.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime
import json
import os
from pathlib import Path
import signal
from typing import Any

CLI_TIMEOUT = 600          # a re-plan includes a model call (90 s) and up to six controller writes
LOG_TAIL_BYTES = 256_000


class Cached:
    """A JSON file re-read only when its mtime changes."""

    def __init__(self) -> None:
        self.seen: dict[Path, tuple[float, Any]] = {}

    def load(self, path: Path | None) -> Any:
        if path is None:
            return None
        try:
            mtime = path.stat().st_mtime
            hit = self.seen.get(path)
            if hit and hit[0] == mtime:
                return hit[1]
            value = json.loads(path.read_text())
        except (OSError, ValueError):
            return self.seen.get(path, (0, None))[1] if path in self.seen else None
        self.seen[path] = (mtime, value)
        return value


def weather_days(weather: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Per-day totals from the automation's hourly weather cache: past days are model estimates."""
    if not weather:
        return []
    days: dict[str, dict[str, Any]] = defaultdict(lambda: {'et0_mm': 0.0, 'rain_mm': 0.0, 'probability_pct': 0,
                                                           'temp_min_c': None, 'temp_max_c': None, 'hours': 0,
                                                           'forecast_hours': 0})
    for h in weather.get('hours', []):
        day = days[h['start'][:10]]
        day['et0_mm'] += h['reference_et0_mm']
        day['rain_mm'] += h['precipitation_mm']
        day['probability_pct'] = max(day['probability_pct'], h.get('probability_pct') or 0)
        t = h['temperature_c']
        day['temp_min_c'] = t if day['temp_min_c'] is None else min(day['temp_min_c'], t)
        day['temp_max_c'] = t if day['temp_max_c'] is None else max(day['temp_max_c'], t)
        day['hours'] += 1
        day['forecast_hours'] += h.get('kind') == 'forecast'
    return [{'date': d, **{k: round(v, 2) if isinstance(v, float) else v for k, v in values.items()}}
            for d, values in sorted(days.items())]


def tail(path: Path | None, lines: int) -> list[str] | None:
    if path is None:
        return None
    try:
        with path.open('rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - LOG_TAIL_BYTES))
            text = f.read().decode(errors='replace')
    except OSError:
        return None
    rows = text.splitlines()
    if size > LOG_TAIL_BYTES:
        rows = rows[1:]  # the first line was cut mid-way
    return rows[-lines:]


async def run_cli(program: Path, *args: str, timeout: float = CLI_TIMEOUT) -> dict[str, Any]:
    """One bounded run of a workspace CLI; its whole process group dies on timeout.

    Returns the JSON it printed when it printed JSON. A timeout is an unknown outcome: the
    caller says so instead of claiming success or failure.
    """
    proc = await asyncio.create_subprocess_exec(
        '/usr/bin/python3', str(program), *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return {'ok': False, 'rc': None, 'outcome': 'unknown',
                'error': f'no answer within {timeout:.0f} s; it may still have taken effect'}
    text = out.decode(errors='replace').strip()
    try:
        payload = json.loads(text) if text else None
    except ValueError:
        payload = None
    return {'ok': proc.returncode == 0, 'rc': proc.returncode, 'result': payload,
            'output': None if payload is not None else text[-2000:],
            'error': err.decode(errors='replace').strip()[-2000:] or None}


def stamp(path: Path | None) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec='seconds') if path else None
    except OSError:
        return None
