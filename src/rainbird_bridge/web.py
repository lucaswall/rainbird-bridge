"""HTTP surface: the site (`/`, `/site/*`) and, to loopback callers only, the raw engine API.

Writes from the site go through the same engine and lock as everything else. Setup changes that
belong to the watering automation (pause, resume, re-plan, policy) and the clock check run the
automation's or the client's own CLI, so each keeps owning its state.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from importlib import resources
import json
import logging
from typing import Any
from urllib.parse import urlparse

from aiohttp import web

from .garden import Cached, run_cli, stamp, tail, weather_days
from .guard import HostGuard, origin_matches_host
from .model import MANUAL_MAX, ZONES, BridgeError

MAX_BODY = 8192
LOG_LINES_MAX = 2000
CLOCK_TIMEOUT = 180
LOOPBACK = {'127.0.0.1', '::1'}
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

log = logging.getLogger('rainbird-bridge')


def reply(ok: bool, message: str, status: int = 200, **extra: Any) -> web.Response:
    return web.json_response({'ok': ok, 'message': message, **extra}, status=status)


def build_app(bridge) -> web.Application:
    cfg = bridge.cfg
    extra = list(cfg.extra_hosts)
    if cfg.site_url and urlparse(cfg.site_url).hostname:
        extra.append(urlparse(cfg.site_url).hostname)
    hosts = HostGuard(extra)
    files = Cached()
    page = resources.files('rainbird_bridge').joinpath('page.html').read_bytes()
    setup_lock = asyncio.Lock()  # one automation/clock CLI run at a time
    running: dict[str, str | None] = {'action': None}

    @web.middleware
    async def protect(request: web.Request, handler):
        if request.path == '/api':
            if request.remote not in LOOPBACK:
                return web.json_response(BridgeError('forbidden', 'The engine API is local to this host').result(), status=403)
            return await handler(request)
        if not hosts.allows(request.host):
            log.warning('site: refused Host %r', (request.host or '')[:80])
            return web.Response(status=403, text='unknown host')
        origin = request.headers.get('Origin')
        if request.method == 'POST' and origin is not None and not origin_matches_host(origin, request.host):
            log.warning('site: refused cross-origin POST from %r', origin[:80])
            return reply(False, 'cross-origin request refused', 403)
        return await handler(request)

    async def body(request: web.Request) -> dict[str, Any]:
        raw = await request.content.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise BridgeError('validation', f'Body exceeds {MAX_BODY} bytes')
        if not raw.strip():
            return {}
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise BridgeError('validation', 'Request must be an object')
        return payload

    def automation() -> dict[str, Any] | None:
        return files.load(cfg.automation_state)

    def paused_or_absent() -> bool:
        state = automation()
        return state is None or state.get('mode') != 'live'

    # --- pages and reads ------------------------------------------------------------------------

    async def index(request: web.Request) -> web.Response:
        return web.Response(body=page, content_type='text/html', charset='utf-8',
                            headers={'Cache-Control': 'no-store', 'Content-Security-Policy': CSP,
                                     'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer'})

    async def health(request: web.Request) -> web.Response:
        return web.json_response(bridge.health())

    async def live(request: web.Request) -> web.Response:
        state = automation() or {}
        plan = state.get('plan') or {}
        return web.json_response({
            'now': datetime.now(bridge.started_at.tzinfo).isoformat(timespec='seconds'),
            'health': bridge.health(), 'live': bridge.live,
            'schedules': bridge.cache.get('schedules'), 'seasonal': bridge.cache.get('seasonal'),
            'clock': bridge.cache.get('clock'), 'wifi': bridge.cache.get('wifi'), 'busy': running['action'],
            'automation': None if not state else {
                'mode': state.get('mode'), 'paused_reason': state.get('paused_reason'),
                'plan': {k: plan.get(k) for k in ('id', 'status', 'week', 'days', 'schedules', 'applied_at')} if plan else None,
                'daily': state.get('daily'), 'faults': state.get('faults') or {},
                'estimate': state.get('estimate'), 'last_run': state.get('last_run'),
                'skips': state.get('skips') or {}}})

    async def garden(request: web.Request) -> web.Response:
        weather = files.load(cfg.weather_cache)
        return web.json_response({
            'automation': automation(), 'automation_updated': stamp(cfg.automation_state),
            'policy': files.load(cfg.automation_policy),
            'weather': weather_days(weather), 'weather_fetched_at': (weather or {}).get('fetched_at'),
            'features': {'automation': cfg.automation_state is not None, 'setup': cfg.automation_cli is not None,
                         'clock': cfg.client_cli is not None, 'weather': cfg.weather_cache is not None}})

    async def logs(request: web.Request) -> web.Response:
        sources = {'bridge': cfg.log_file, 'automation': cfg.automation_log, 'client': cfg.client_log}
        source = request.query.get('source', 'bridge')
        if source not in sources:
            return reply(False, 'unknown log', 400)
        try:
            lines = max(1, min(LOG_LINES_MAX, int(request.query.get('lines', '400'))))
        except ValueError:
            lines = 400
        rows = tail(sources[source], lines)
        return web.json_response({'source': source, 'available': rows is not None, 'lines': rows or [],
                                  'modified': stamp(sources[source])})

    async def debug(request: web.Request) -> web.Response:
        snaps = []
        if cfg.snapshots.exists():
            for path in sorted(cfg.snapshots.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:20]:
                snap = files.load(path) or {}
                snaps.append({'token': path.stem, 'at': stamp(path), 'target': snap.get('target'),
                              'zone': snap.get('zone'), 'before': snap.get('before'), 'after': snap.get('after')})
        return web.json_response({
            'health': bridge.health(), 'live': bridge.live, 'cache': bridge.cache,
            'events': list(bridge.events)[::-1],
            'lock_held': bridge.lock.lock.locked(), 'mqtt': {'connected': bridge.mqtt.connected,
                                                             'state': bridge.mqtt.last_reason,
                                                             'retained': bridge.mqtt.retained},
            'config': {'controller': cfg.host, 'controller_mac': cfg.controller_mac, 'listen': f'{cfg.http_bind}:{cfg.http_port}',
                       'mqtt_broker': f'{cfg.mqtt_host}:{cfg.mqtt_port}', 'mqtt_user': cfg.mqtt_user,
                       'state_dir': str(cfg.state_dir), 'log': str(cfg.log_file),
                       'automation_state': str(cfg.automation_state), 'automation_cli': str(cfg.automation_cli),
                       'client_cli': str(cfg.client_cli)},
            'snapshots': snaps})

    # --- writes ---------------------------------------------------------------------------------

    async def run_zone(request: web.Request) -> web.Response:
        data = await body(request)
        zone, minutes = data.get('zone'), data.get('minutes')
        if zone not in ZONES or type(minutes) is not int or not 1 <= minutes <= MANUAL_MAX:
            return reply(False, f'choose a zone and 1-{MANUAL_MAX} minutes', 400)
        result = await bridge.execute({'action': 'start', 'zone': zone, 'minutes': minutes}, 'site')
        return reply(bool(result.get('ok')), (f'{ZONES[zone].title()} running for {minutes} min' if result.get('ok')
                                              else 'not started: ' + result.get('error', {}).get('message', '?')), result=result)

    async def stop(request: web.Request) -> web.Response:
        result = await bridge.execute({'action': 'stop_all'}, 'site')
        return reply(bool(result.get('ok')), 'all zones stopped' if result.get('ok')
                     else 'stop not confirmed: ' + result.get('error', {}).get('message', '?'), result=result)

    async def rain_delay(request: web.Request) -> web.Response:
        days = (await body(request)).get('days')
        if type(days) is not int or not 0 <= days <= 14:
            return reply(False, 'rain delay is 0-14 days', 400)
        result = await bridge.set_delay(days, 'site')
        text = ('rain delay cleared' if days == 0 else f'rain delay set to {days} day{"s" * (days > 1)}')
        return reply(bool(result.get('ok')), text if result.get('ok') else
                     'not set: ' + result.get('error', {}).get('message', '?'), result=result)

    async def refresh(request: web.Request) -> web.Response:
        await bridge.read_config()
        return reply(True, 'controller read again', cache=bridge.cache)

    async def schedule_preview(request: web.Request) -> web.Response:
        if not paused_or_absent():
            return reply(False, 'pause the automation first: it owns the schedule while it is live', 409)
        data = await body(request)
        result = await bridge.execute({'action': 'preview', 'target': 'schedule', 'zone': data.get('zone'),
                                       'patch': data.get('schedule')}, 'site')
        return reply(bool(result.get('ok')), 'review the change, then apply' if result.get('ok')
                     else result.get('error', {}).get('message', '?'), result=result)

    async def schedule_apply(request: web.Request) -> web.Response:
        if not paused_or_absent():
            return reply(False, 'pause the automation first: it owns the schedule while it is live', 409)
        result = await bridge.execute({'action': 'apply', 'token': (await body(request)).get('token')}, 'site')
        return reply(bool(result.get('ok')), 'schedule written and read back' if result.get('ok')
                     else 'not confirmed: ' + result.get('error', {}).get('message', '?'), result=result)

    async def setup(name: str, program, *args: str, timeout: float | None = None) -> web.Response:
        if program is None:
            return reply(False, 'not configured on this bridge', 404)
        if setup_lock.locked():
            return reply(False, f'busy: {running["action"]} is still running', 409)
        async with setup_lock:
            running['action'] = name
            try:
                kwargs = {'timeout': timeout} if timeout else {}
                outcome = await run_cli(program, *args, **kwargs)
            finally:
                running['action'] = None
        bridge.event('site', name, {'ok': outcome['ok'], 'outcome': 'done' if outcome['ok'] else 'failed'})
        if name.startswith('clock'):
            bridge.cache['clock'] = {'value': outcome.get('result'), 'at': datetime.now(bridge.started_at.tzinfo).isoformat(timespec='seconds')}
        bridge.config_stale = True
        bridge.refresh.set()
        return web.json_response({'ok': outcome['ok'], 'message': name + (' done' if outcome['ok'] else ' failed'), **outcome})

    async def automation_action(request: web.Request) -> web.Response:
        action = request.match_info['action']
        if action == 'pause':
            reason = str((await body(request)).get('reason') or 'paused from the site')[:200]
            return await setup('pause', cfg.automation_cli, 'pause', '--reason', reason)
        if action == 'resume':
            return await setup('resume and re-plan', cfg.automation_cli, 'resume')
        if action == 'replan':
            return await setup('re-plan this week', cfg.automation_cli, 'weekly')
        return reply(False, 'unknown action', 404)

    async def policy(request: web.Request) -> web.Response:
        changes = (await body(request)).get('changes')
        if not isinstance(changes, dict) or not changes:
            return reply(False, 'nothing to change', 400)
        return await setup('policy change', cfg.automation_cli, 'policy-set', '--json', json.dumps(changes))

    async def clock(request: web.Request) -> web.Response:
        action = request.match_info['action']
        if action not in ('check', 'sync'):
            return reply(False, 'unknown action', 404)
        return await setup(f'clock {action}', cfg.client_cli, 'clock-check' if action == 'check' else 'clock-repair',
                           timeout=CLOCK_TIMEOUT)

    async def api(request: web.Request) -> web.Response:
        try:
            result = await bridge.execute(await body(request), 'api')
        except BridgeError as exc:
            result = exc.result()
        except ValueError:
            result = BridgeError('validation', 'Invalid JSON request').result()
        return web.json_response(result)

    def safe(handler):
        """A malformed body is a 400 with a reason, never a stack trace."""
        async def wrapped(request: web.Request) -> web.Response:
            try:
                return await handler(request)
            except BridgeError as exc:
                return reply(False, exc.message, 400)
            except ValueError:
                return reply(False, 'invalid JSON', 400)
        return wrapped

    app = web.Application(middlewares=[protect], client_max_size=MAX_BODY)
    app.router.add_get('/', index)
    app.router.add_get('/health', health)
    app.router.add_post('/api', api)
    app.router.add_get('/site/live', live)
    app.router.add_get('/site/garden', garden)
    app.router.add_get('/site/log', logs)
    app.router.add_get('/site/debug', debug)
    for path, handler in (('/site/run', run_zone), ('/site/stop', stop), ('/site/rain-delay', rain_delay),
                          ('/site/refresh', refresh), ('/site/schedule/preview', schedule_preview),
                          ('/site/schedule/apply', schedule_apply), ('/site/automation/{action}', automation_action),
                          ('/site/policy', policy), ('/site/clock/{action}', clock)):
        app.router.add_post(path, safe(handler))
    return app
