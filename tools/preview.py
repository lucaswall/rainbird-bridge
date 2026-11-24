#!/usr/bin/env python3
"""Serve the site against a fake controller and screenshot it, for design work.

No controller, broker or automation CLI is touched: the controller and MQTT are fakes, and the
automation's state, policy and weather files (paths from `.env`, if set) are only read. Setup
actions are disabled. Screenshots land in preview/ (gitignored).

    make preview                 # screenshots, then exit
    .venv/bin/python tools/preview.py --serve   # keep serving on http://127.0.0.1:8193/
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tests')]

from aiohttp import web  # noqa: E402

import test_engine as fakes  # noqa: E402
from rainbird_bridge import service  # noqa: E402
from rainbird_bridge.config import Config, load_env  # noqa: E402
from rainbird_bridge.web import build_app  # noqa: E402

PORT = 8193
OUT = ROOT / 'preview'


class Publisher:
    def __init__(self, *args, **kwargs):
        self.connected, self.last_reason, self.retained = True, 'connected', {}

    def publish(self, topic, value):
        self.retained[topic] = value


def config() -> Config:
    env = load_env(ROOT / '.env')
    path = lambda key: Path(env[key]).expanduser() if env.get(key) else None  # noqa: E731
    return Config(host='192.0.2.20', password='-', controller_mac='00:00:5e:00:53:01', mqtt_host='192.0.2.30',
                  mqtt_port=1883, mqtt_user='rainbird', mqtt_password='-', state_dir=OUT / 'state',
                  log_file=path('RAINBIRD_LOG_FILE') or OUT / 'bridge.log', http_bind='127.0.0.1', http_port=PORT,
                  automation_state=path('RAINBIRD_AUTOMATION_STATE'), automation_policy=path('RAINBIRD_AUTOMATION_POLICY'),
                  automation_log=path('RAINBIRD_AUTOMATION_LOG'), weather_cache=path('RAINBIRD_WEATHER_CACHE'),
                  client_log=path('RAINBIRD_CLIENT_LOG'))


def fake_bridge(cfg: Config) -> service.Bridge:
    bridge = service.Bridge(cfg)
    bridge.controller.raw = fakes.Controller()
    bridge.connected, bridge.firmware, bridge.polls = True, '2.9', 42
    now = datetime.now(service.TZ).isoformat(timespec='seconds')
    bridge.last_ok = datetime.now(service.TZ)
    bridge.live = {'active': [], 'delay': 0, 'sensor': False, 'at': now}
    state = json.loads(cfg.automation_state.read_text()) if cfg.automation_state and cfg.automation_state.exists() else {}
    plan = (state.get('plan') or {}).get('schedules') or {
        '1': {'duration': 7, 'starts': ['04:30', '05:00', '05:30'], 'frequency': 'custom', 'days': [3, 5], 'period': 2, 'synchro': 0},
        '2': {'duration': 7, 'starts': ['04:50', '05:20', '05:50'], 'frequency': 'custom', 'days': [3, 5], 'period': 2, 'synchro': 0},
        '3': {'duration': 7, 'starts': ['04:40', '05:10', '05:40'], 'frequency': 'custom', 'days': [3, 5], 'period': 2, 'synchro': 0}}
    schedules = {**plan, '4': {'duration': 0, 'starts': [], 'frequency': 'custom', 'days': list(range(7)), 'period': 2, 'synchro': 0}}
    bridge.cache = {'schedules': {'value': schedules, 'at': now}, 'seasonal': {'value': 100, 'at': now},
                    'wifi': {'ssid': 'garden-net', 'rssi': -61, 'ip': '192.0.2.20', 'gateway': '192.0.2.1', 'at': now},
                    'clock': {'value': {'status': 'healthy', 'drift_seconds_bounds': [-2.3, 3.7], 'read_seconds': 2.1}, 'at': now}}
    bridge.event('bridge', 'controller connected (ESP-RZXe 2.9)')
    bridge.event('home-assistant', 'start 2 6', {'ok': True, 'outcome': 'controller_confirmed'})
    bridge.event('site', 'preview rain_delay 1', {'ok': True, 'outcome': 'preview_only'})
    return bridge


async def run(serve: bool) -> None:
    with patch.object(service.ha_mqtt, 'Publisher', Publisher):
        bridge = fake_bridge(config())
    runner = web.AppRunner(build_app(bridge), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', PORT).start()
    print(f'serving http://127.0.0.1:{PORT}/')
    if serve:
        await asyncio.Event().wait()
    from playwright.async_api import async_playwright
    OUT.mkdir(exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        for name, size in (('phone', {'width': 390, 'height': 844}), ('desktop', {'width': 1280, 'height': 900})):
            page = await browser.new_page(viewport=size, device_scale_factor=2 if name == 'phone' else 1)
            errors: list[str] = []
            page.on('pageerror', lambda e, errors=errors: errors.append(str(e)))
            page.on('console', lambda m, errors=errors: errors.append(m.text) if m.type == 'error' else None)
            await page.goto(f'http://127.0.0.1:{PORT}/')
            await page.wait_for_timeout(2500)
            await page.screenshot(path=str(OUT / f'{name}.png'), full_page=True)
            for section in ('now', 'week', 'why', 'water', 'setup', 'debug'):
                el = await page.query_selector(f'#{section}')
                await el.screenshot(path=str(OUT / f'{name}-{section}.png'))
            print(name, 'errors:', errors or 'none')
        await browser.close()
    await runner.cleanup()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--serve', action='store_true')
    asyncio.run(run(parser.parse_args().serve))
