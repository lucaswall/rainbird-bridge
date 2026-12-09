"""Rain Bird garden bridge: the only connection to the ESP-RZXe controller.

- Polls zone state, rain delay and rain sensor every 60 s and publishes them to Home Assistant
  over MQTT discovery; HA's switches and rain-delay number come back as commands.
- Keeps a cached read of the controller's programs, seasonal % and WiFi for the site, refreshed
  every 30 minutes and after every write.
- Serves the site and, to loopback callers only, the raw engine API the workspace skill, the
  watering automation and the clock check use (`web.py`).
- Every controller call, from any of these, goes through one lock, so the module never sees two
  requests from this house at once. The Rain Bird phone app is the only other client; a
  collision with it is a "busy" answer, never a write.
"""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
import json
import logging
import logging.handlers
import os
from pathlib import Path
import signal
import tempfile
import time
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from pyrainbird.async_client import create_controller

from . import mqtt as ha_mqtt
from . import summary
from .config import Config, load_env
from .garden import Cached, run_cli, weather_days
from .engine import Engine, LockAcquireTimeout, OwnedLock, SerializedController
from .model import MODEL, TIMEZONE, ZONES, BridgeError
from .transport import passive_neighbor, transport_cause

POLL_SECONDS = 60
CONFIG_REFRESH_SECONDS = 1800
HEARTBEAT_SECONDS = 600
OFFLINE_AFTER_FAILURES = 3      # three missed polls (~3 min) before HA shows the entities unavailable
RUN_MINUTES = 6                 # default run for a zone switched on in HA (HA's previous default); HA can change it
SNAPSHOTS_KEPT = 100
EVENTS_KEPT = 200
CONNECT_BACKOFF = [15, 30, 60, 120, 300]
TZ = ZoneInfo(TIMEZONE)

log = logging.getLogger('rainbird-bridge')


def setup_logging(path: Path) -> None:
    logging.Formatter.converter = time.gmtime
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.WatchedFileHandler(path)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s', datefmt='%Y-%m-%dT%H:%M:%SZ'))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def write_atomic(path: Path, value: Any) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.tmp_')
    with os.fdopen(fd, 'w') as f:
        json.dump(value, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class Unconnected:
    """Stands in for the controller until the first successful connect."""

    def __getattr__(self, name):
        raise BridgeError('unavailable', 'Controller not connected yet')


class Bridge:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lock = OwnedLock()
        self.controller = SerializedController(Unconnected(), self.lock, self.guard)
        self.engine = Engine(self.controller, self.lock, lambda: set(ZONES), self.save,
                             guard=self.guard, controller_id=cfg.controller_mac)
        self.session: aiohttp.ClientSession | None = None
        self.connected = False
        self.started_at = datetime.now(TZ)
        self.firmware: str | None = None
        self.last_ok: datetime | None = None
        self.failures = 0
        self.polls = 0
        self.last_error: str | None = None
        self.outage_cause: dict[str, str] | None = None
        self.live: dict[str, Any] = {}
        self.cache: dict[str, Any] = {}
        self.events: deque[dict[str, Any]] = deque(maxlen=EVENTS_KEPT)
        self.refresh = asyncio.Event()
        self.config_stale = True
        self.files = Cached()
        self.setup_lock = asyncio.Lock()  # one automation/clock CLI run at a time, from the site or HA
        self.running: str | None = None
        self.summary_error: str | None = None
        self.settings = self._load_settings()
        self.mqtt = ha_mqtt.Publisher(cfg.mqtt_host, cfg.mqtt_port, cfg.mqtt_user, cfg.mqtt_password,
                                      self.command, cfg.controller_mac, cfg.site_url,
                                      automation=cfg.automation_state is not None)

    def _load_settings(self) -> dict[str, Any]:
        try:
            value = json.loads((self.cfg.state_dir / 'settings.json').read_text())
        except (OSError, ValueError):
            value = {}
        minutes = value.get('run_minutes')
        return {'run_minutes': minutes if type(minutes) is int and 1 <= minutes <= 60 else RUN_MINUTES}

    def _save_settings(self) -> None:
        self.cfg.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_atomic(self.cfg.state_dir / 'settings.json', self.settings)

    def publish_summary(self) -> None:
        """Status, next watering, week and reasoning for HA; unchanged values are not re-sent."""
        try:
            payloads = summary.ha_payloads(
                base=ha_mqtt.BASE, now=datetime.now(TZ), reachable=self.reachable, live=self.live,
                schedules=(self.cache.get('schedules') or {}).get('value'),
                automation=self.files.load(self.cfg.automation_state),
                policy=self.files.load(self.cfg.automation_policy),
                weather_days=weather_days(self.files.load(self.cfg.weather_cache)),
                busy=self.running, run_minutes=self.settings['run_minutes'])
        except Exception as exc:  # a malformed automation file must not stop the poller
            error = f'{type(exc).__name__}: {exc}'
            if error != self.summary_error:  # once per distinct error, not every poll
                log.warning('summary for HA not built: %s', error)
            self.summary_error = error
            return
        self.summary_error = None
        for topic, value in payloads.items():
            self.mqtt.publish(topic, value)

    async def run_setup(self, name: str, program: Path | None, *args: str, timeout: float | None = None) -> dict[str, Any]:
        """Run the automation's or the client's CLI once (site or HA); one at a time."""
        if program is None:
            return {'ok': False, 'rc': None, 'error': 'not configured on this bridge', 'status': 404}
        if self.setup_lock.locked():
            return {'ok': False, 'rc': None, 'error': f'busy: {self.running} is still running', 'status': 409}
        async with self.setup_lock:
            self.running = name
            self.publish_summary()
            try:
                outcome = await run_cli(program, *args, **({'timeout': timeout} if timeout else {}))
            finally:
                self.running = None
        self.event('setup', name, {'ok': outcome['ok'], 'outcome': 'done' if outcome['ok'] else 'failed'})
        log.info('%s %s', name, 'done' if outcome['ok'] else 'failed: ' + str(outcome.get('error'))[-200:])
        if name.startswith('clock'):
            self.cache['clock'] = {'value': outcome.get('result'), 'at': datetime.now(TZ).isoformat(timespec='seconds')}
        self.config_stale = True
        self.refresh.set()
        return outcome

    def guard(self) -> None:
        if not self.connected:
            raise BridgeError('unavailable', 'Controller not connected')

    def event(self, kind: str, detail: str, result: dict[str, Any] | None = None) -> None:
        """A notable thing for the site's debug view: commands, writes, failures."""
        self.events.append({'at': datetime.now(TZ).isoformat(timespec='seconds'), 'kind': kind,
                            'detail': detail, 'ok': None if result is None else bool(result.get('ok')),
                            'outcome': None if result is None else result.get('outcome'),
                            'code': None if result is None else result.get('error', {}).get('code')})

    async def execute(self, request: dict[str, Any], origin: str) -> dict[str, Any]:
        """Run one engine request and remember what it did; writes refresh HA and the cache."""
        result = await self.engine.execute(request)
        action = request.get('action')
        if action in {'apply', 'start', 'stop_all'}:
            self.config_stale = True
            self.refresh.set()
        if action in {'apply', 'start', 'stop_all', 'preview'} or not result.get('ok'):
            what = ' '.join(str(request.get(k)) for k in ('action', 'target', 'zone', 'minutes', 'value')
                            if request.get(k) is not None)
            self.event(origin, what, result)
        if not result.get('ok'):
            # Never log request bodies, settings or raw exceptions.
            log.warning('%s outcome=%s code=%s', origin, result.get('outcome'), result.get('error', {}).get('code'))
        return result

    # --- controller ---------------------------------------------------------------------------

    async def connect(self) -> None:
        """Probe the controller and confirm it is the garden ESP-RZXe before using it."""
        attempt = 0
        while not self.connected:
            try:
                if self.session is None:
                    self.session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=1))
                raw = await asyncio.wait_for(create_controller(self.session, self.cfg.host, self.cfg.password), 60)
                model = await asyncio.wait_for(raw.get_model_and_version(), 30)
                wifi = await asyncio.wait_for(raw.get_wifi_params(), 30)
                if model.model_name != MODEL or (wifi.mac_address or '').lower() != self.cfg.controller_mac:
                    raise BridgeError('incompatible', 'unexpected controller model or MAC')
                self.controller.raw = raw
                self.connected = True
                self.firmware = f'{model.major}.{model.minor}'
                self.cache['wifi'] = self._wifi(wifi)
                log.info('controller connected: %s %s', model.model_name, self.firmware)
                self.event('bridge', f'controller connected ({model.model_name} {self.firmware})')
                self.refresh.set()
            except Exception as exc:  # unreachable, wrong password, wrong device: keep retrying
                delay = CONNECT_BACKOFF[min(attempt, len(CONNECT_BACKOFF) - 1)]
                cause = 'incompatible' if isinstance(exc, BridgeError) and exc.code == 'incompatible' else transport_cause(exc)['type']
                self.last_error = f'connect: {cause}'
                log.warning('controller connect failed (%s); retrying in %ss', cause, delay)
                attempt += 1
                await asyncio.sleep(delay)

    @staticmethod
    def _wifi(wifi) -> dict[str, Any]:
        # Never the WiFi password the module also reports.
        return {'ssid': wifi.wifi_ssid, 'rssi': wifi.rssi, 'ip': wifi.local_ip_address,
                'gateway': wifi.local_gateway, 'at': datetime.now(TZ).isoformat(timespec='seconds')}

    async def read_config(self) -> None:
        """All four station programs, seasonal % and WiFi, for the site (not for decisions)."""
        result = await self.engine.execute({'action': 'read', 'target': 'all_schedules'})
        now = datetime.now(TZ).isoformat(timespec='seconds')
        if result.get('ok'):
            self.cache['schedules'] = {'value': result['value'], 'at': now}
        seasonal = await self.engine.execute({'action': 'read', 'target': 'seasonal'})
        if seasonal.get('ok'):
            self.cache['seasonal'] = {'value': seasonal['value'], 'at': now}
        try:
            async with self.lock:
                self.cache['wifi'] = self._wifi(await self.controller.get_wifi_params())
        except Exception:  # WiFi details are diagnostics; a failed read leaves the last one
            pass
        self.config_stale = not result.get('ok')

    async def poll_once(self) -> None:
        """Zone states, rain delay and rain sensor in one lock hold; publish what changed."""
        try:
            async with self.lock:
                active = sorted((await self.controller.get_zone_states()).active_set)
                delay = await self.controller.get_rain_delay()
                sensor = await self.controller.get_rain_sensor_state()
        except LockAcquireTimeout:
            return  # no controller request started
        except Exception as exc:
            self.failures += 1
            cause = transport_cause(exc)
            self.last_error = f'poll: {cause["type"]}'
            if self.failures == OFFLINE_AFTER_FAILURES:
                self.outage_cause = cause
                self.mqtt.publish(ha_mqtt.CONTROLLER, 'offline')
                neighbor = await passive_neighbor(self.cfg.host, self.cfg.controller_mac)
                log.warning('controller not answering (%d polls); cause=%s neighbor=%s; HA entities unavailable',
                            self.failures, cause, neighbor)
                self.event('controller', 'not answering; HA entities unavailable', {'cause': cause, 'neighbor': neighbor})
            return

        previous = self.live.get('active')
        self.live = {'active': active, 'delay': delay, 'sensor': sensor,
                     'at': datetime.now(TZ).isoformat(timespec='seconds')}
        failed_polls = self.failures
        self.failures, self.last_ok, self.last_error = 0, datetime.now(TZ), None
        self.polls += 1
        if previous is not None and previous != active:
            self.event('controller', 'zones running: ' + (', '.join(ZONES[z] for z in active if z in ZONES) or 'none'))
        for zone in ZONES:
            self.mqtt.publish(ha_mqtt.zone_topic(zone, 'state'), 'ON' if zone in active else 'OFF')
        self.mqtt.publish(ha_mqtt.BASE + '/rain_delay/state', str(delay))
        self.mqtt.publish(ha_mqtt.BASE + '/rain_sensor/state', 'ON' if sensor else 'OFF')
        self.mqtt.publish(ha_mqtt.CONTROLLER, 'online')
        if failed_polls >= OFFLINE_AFTER_FAILURES:
            neighbor = await passive_neighbor(self.cfg.host, self.cfg.controller_mac)
            log.info('controller answering again after %d failed polls; preceding_cause=%s neighbor=%s',
                     failed_polls, self.outage_cause, neighbor)
            self.event('controller', f'answering again after {failed_polls} failed polls',
                       {'cause': self.outage_cause, 'neighbor': neighbor})
            self.outage_cause = None
        stale = self.cache.get('schedules', {}).get('at')
        if self.config_stale or not stale or (
                datetime.now(TZ) - datetime.fromisoformat(stale)).total_seconds() > CONFIG_REFRESH_SECONDS:
            await self.read_config()

    async def poll(self) -> None:
        while True:
            if self.connected:
                try:
                    await self.poll_once()
                    self.publish_summary()
                except Exception as exc:
                    log.warning('poll bookkeeping failed (%s)', transport_cause(exc)['type'])
            self.refresh.clear()
            try:
                await asyncio.wait_for(self.refresh.wait(), POLL_SECONDS)
            except TimeoutError:
                pass

    async def heartbeat(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            log.info('heartbeat controller=%s polls=%d failures=%d mqtt=%s',
                     'ok' if self.reachable else 'down', self.polls, self.failures,
                     'connected' if self.mqtt.connected else 'down')

    @property
    def reachable(self) -> bool:
        return self.connected and self.failures < OFFLINE_AFTER_FAILURES

    async def save(self, snapshot: dict[str, Any]) -> None:
        """Pre-change snapshot, written before the first write of an apply."""
        folder = self.cfg.snapshots
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_atomic(folder / f'{snapshot["token"]}.json', snapshot)
        for stale in sorted(folder.glob('*.json'), key=lambda p: p.stat().st_mtime)[:-SNAPSHOTS_KEPT]:
            stale.unlink()

    # --- Home Assistant commands -----------------------------------------------------------------

    async def command(self, kind: str, zone: int | None, payload: str) -> None:
        cfg = self.cfg
        if kind == 'zone':
            request = ({'action': 'start', 'zone': zone, 'minutes': self.settings['run_minutes']} if payload == 'ON'
                       else {'action': 'stop_all'})
            result = await self.execute(request, 'home-assistant')
        elif kind == 'run_minutes':
            try:
                minutes = int(float(payload))
            except ValueError:
                return
            if 1 <= minutes <= 60:
                self.settings['run_minutes'] = minutes
                self._save_settings()
                self.publish_summary()
            return
        elif kind == 'automation':
            if payload == 'ON':
                outcome = await self.run_setup('resume and re-plan', cfg.automation_cli, 'resume')
            else:
                outcome = await self.run_setup('pause', cfg.automation_cli, 'pause', '--reason', 'paused from Home Assistant')
            self.publish_summary()
            log.info('HA command automation %s -> %s', payload, 'done' if outcome['ok'] else outcome.get('error'))
            return
        elif kind == 'replan':
            outcome = await self.run_setup('re-plan this week', cfg.automation_cli, 'weekly')
            self.publish_summary()
            log.info('HA command re-plan -> %s', 'done' if outcome['ok'] else outcome.get('error'))
            return
        else:
            try:
                days = int(float(payload))
            except ValueError:
                log.warning('ignored rain delay command %r', payload[:20])
                return
            result = await self.set_delay(days, 'home-assistant')
        log.info('HA command %s %s %s -> %s', kind, zone or '', payload, result.get('outcome'))

    async def set_delay(self, days: int, origin: str) -> dict[str, Any]:
        preview = await self.execute({'action': 'preview', 'target': 'rain_delay', 'value': days}, origin)
        if not preview.get('ok'):
            return preview
        return await self.execute({'action': 'apply', 'token': preview['plan']['token']}, origin)

    def health(self) -> dict[str, Any]:
        return {
            'ok': self.reachable and self.mqtt.connected,
            'controller': {'connected': self.connected, 'reachable': self.reachable, 'model': MODEL,
                           'firmware': self.firmware, 'controller_id': self.cfg.controller_mac,
                           'failures': self.failures, 'polls': self.polls,
                           'last_ok_at': self.last_ok.isoformat() if self.last_ok else None,
                           'last_error': self.last_error},
            'mqtt': {'connected': self.mqtt.connected, 'state': self.mqtt.last_reason},
            'started_at': self.started_at.isoformat()}


async def run(cfg: Config) -> None:
    from .web import build_app  # the site imports Bridge; keep the import one-way at module load
    from aiohttp import web

    bridge = Bridge(cfg)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    runner = web.AppRunner(build_app(bridge), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, cfg.http_bind, cfg.http_port).start()
    bridge.mqtt.start(loop)
    tasks = [asyncio.create_task(bridge.connect()), asyncio.create_task(bridge.poll()),
             asyncio.create_task(bridge.heartbeat())]
    log.info('rainbird-bridge started; site and API on %s:%s', cfg.http_bind, cfg.http_port)
    await stop.wait()
    log.info('stopping: waiting for the current controller call to finish')
    for task in tasks:
        task.cancel()
    try:
        async with asyncio.timeout(95):
            async with bridge.lock.lock:  # never cut a write in half
                pass
    except TimeoutError:
        log.warning('stopping with a controller call still running')
    bridge.mqtt.stop()
    await runner.cleanup()
    if bridge.session:
        await bridge.session.close()
    log.info('stopped')


def main() -> None:
    env = load_env(Path(os.environ.get('RAINBIRD_ENV_FILE', '.env')))
    cfg = Config.from_env(env)
    setup_logging(cfg.log_file)
    asyncio.run(run(cfg))
