"""Service and site tests: fake controller and MQTT publisher; no broker, controller or credentials."""
import asyncio
import errno
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from pyrainbird.exceptions import RainbirdConnectionError

import test_engine as base
from rainbird_bridge import guard
from rainbird_bridge import engine
from rainbird_bridge import mqtt as ha_mqtt
from rainbird_bridge import service
from rainbird_bridge.config import Config, load_env
from rainbird_bridge.web import build_app

TMP = Path(tempfile.mkdtemp(prefix='rainbird-bridge-test-'))
MAC = '00:00:5e:00:53:01'  # RFC 7042 documentation MAC


def config(**extra) -> Config:
    return Config(host='controller.invalid', password='x', controller_mac=MAC, mqtt_host='broker.invalid',
                  mqtt_port=1883, mqtt_user='u', mqtt_password='p', state_dir=TMP / 'state',
                  log_file=TMP / 'bridge.log', **extra)


class FakePublisher:
    def __init__(self, *args, **kwargs):
        self.published, self.connected, self.last_reason, self.retained = {}, True, 'connected', {}

    def publish(self, topic, value):
        self.published[topic] = value


class PureTests(unittest.TestCase):
    def test_entity_ids_match_the_old_integration(self):
        docs = dict(ha_mqtt.discovery(MAC, 'http://bridge.example/'))
        ids = {d['default_entity_id'] for d in docs.values()}
        self.assertLessEqual({'switch.garden_back_sprinkler', 'switch.garden_front_sprinkler',
                              'switch.garden_side_sprinkler', 'number.garden_sprinklers_rain_delay',
                              'binary_sensor.garden_sprinklers_rainsensor'}, ids)
        self.assertNotIn('switch.garden_sprinklers_automation', ids)
        for doc in docs.values():
            self.assertEqual(doc['device']['configuration_url'], 'http://bridge.example/')
            if doc['default_entity_id'].startswith(('switch.garden_b', 'switch.garden_f', 'switch.garden_s', 'number.garden_sprinklers_rain')):
                self.assertEqual({a['topic'] for a in doc['availability']}, {ha_mqtt.AVAILABILITY, ha_mqtt.CONTROLLER})
        with_automation = {d['default_entity_id'] for d in dict(ha_mqtt.discovery(MAC, automation=True)).values()}
        self.assertLessEqual({'switch.garden_sprinklers_automation', 'button.garden_sprinklers_replan',
                              'sensor.garden_sprinklers_plan_reason', 'sensor.garden_sprinklers_lawn_water',
                              'sensor.garden_sprinklers_rain_check'}, with_automation)
        self.assertNotIn('homeassistant/switch/rainbird_garden_zone4/config', docs)

    def test_load_env_and_config(self):
        path = TMP / 'env'
        path.write_text(f'# c\nRAINBIRD_HOST="controller.invalid"\nexport RAINBIRD_PASSWORD=pw\n'
                        f'RAINBIRD_CONTROLLER_MAC={MAC.upper()}\nRAINBIRD_MQTT_HOST=b\nRAINBIRD_MQTT_PORT=1883\n'
                        'RAINBIRD_MQTT_USER=u\nRAINBIRD_MQTT_PASSWORD=p\nRAINBIRD_EXTRA_HOSTS=a.ts.net, b\nBAD\n')
        with patch.dict('os.environ', {}, clear=True):
            cfg = Config.from_env(load_env(path))
        self.assertEqual((cfg.host, cfg.password, cfg.controller_mac), ('controller.invalid', 'pw', MAC))
        self.assertEqual(cfg.extra_hosts, ('a.ts.net', 'b'))
        self.assertIsNone(cfg.automation_state)

    def test_host_guard(self):
        own = {'192.0.2.10', 'fd00::10'}
        for host in ('server', 'server:8093', 'server.local', 'SERVER.lan:8093', '192.0.2.10:8093', '[fd00::10]:8093',
                     'localhost', '127.0.0.1:8093', 'server.tail.ts.net'):
            self.assertTrue(guard.host_is_ours(host, 'server', own, ['server.tail.ts.net']), host)
        for host in (None, '', 'evil.example', 'server.example.com', 'server.box', '192.0.2.11', '[fd00::11]', 'serverx.local'):
            self.assertFalse(guard.host_is_ours(host, 'server', own, ['server.tail.ts.net']), host)
        self.assertTrue(guard.origin_matches_host('http://server.local:8093', 'server.local:8093'))
        self.assertFalse(guard.origin_matches_host('http://evil.example', 'server.local:8093'))


class SiteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patch.object(service.ha_mqtt, 'Publisher', FakePublisher).start()
        patch.object(guard.HostGuard, 'allows', lambda self, host: host in ('127.0.0.1', 'server.local')).start()
        self.addCleanup(patch.stopall)
        self.state = TMP / 'automation.json'
        self.state.write_text(json.dumps({'schema': 2, 'mode': 'live', 'faults': {}, 'plan': {'id': 'x', 'status': 'applied'}}))
        self.bridge = service.Bridge(config(automation_state=self.state))
        self.raw = base.Controller()
        self.bridge.controller.raw = self.raw
        self.bridge.connected = True
        self.client = TestClient(TestServer(build_app(self.bridge)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def call(self, method, path, host='server.local', origin=None, remote=None, **kw):
        headers = {'Host': host}
        if origin:
            headers['Origin'] = origin
        return await self.client.request(method, path, headers=headers, **kw)

    async def test_unknown_host_and_cross_origin_refused(self):
        self.assertEqual((await self.call('GET', '/site/live', host='evil.example')).status, 403)
        r = await self.call('POST', '/site/stop', origin='http://evil.example')
        self.assertEqual(r.status, 403)
        self.assertNotIn(('stop_all',), self.raw.calls)

    async def test_raw_api_is_loopback_only(self):
        with patch('aiohttp.web_request.BaseRequest.remote', new_callable=lambda: property(lambda self: '192.0.2.50')):
            r = await self.call('POST', '/api', json={'action': 'status'})
        self.assertEqual(r.status, 403)
        r = await self.call('POST', '/api', host='127.0.0.1', json={'action': 'status'})
        self.assertTrue((await r.json())['ok'])

    async def test_page_and_reads(self):
        page = await self.call('GET', '/')
        self.assertIn("default-src 'none'", page.headers['Content-Security-Policy'])
        self.assertIn('Garden sprinklers', await page.text())
        live = await (await self.call('GET', '/site/live')).json()
        self.assertEqual(live['automation']['mode'], 'live')
        garden = await (await self.call('GET', '/site/garden')).json()
        self.assertFalse(garden['features']['setup'])
        logs = await (await self.call('GET', '/site/log?source=automation')).json()
        self.assertFalse(logs['available'])
        self.assertEqual((await self.call('GET', '/site/log?source=../../etc')).status, 400)

    async def test_writes_go_through_the_engine(self):
        r = await (await self.call('POST', '/site/run', origin='http://server.local', json={'zone': 2, 'minutes': 3})).json()
        self.assertTrue(r['ok'])
        self.assertIn(('start', 2, 3), self.raw.calls)
        r = await (await self.call('POST', '/site/run', json={'zone': 4, 'minutes': 3})).json()
        self.assertFalse(r['ok'])
        r = await (await self.call('POST', '/site/rain-delay', json={'days': 2})).json()
        self.assertTrue(r['ok'])
        self.assertEqual(self.raw.delay, 2)
        self.assertEqual((await self.call('POST', '/site/rain-delay', data=b'{')).status, 400)
        events = await (await self.call('GET', '/site/debug')).json()
        self.assertTrue(any(e['kind'] == 'site' for e in events['events']))

    async def test_hand_schedule_only_while_automation_paused(self):
        body = {'zone': 1, 'schedule': {'duration': 5, 'starts': ['05:00'], 'frequency': 'custom', 'days': [1]}}
        self.assertEqual((await self.call('POST', '/site/schedule/preview', json=body)).status, 409)
        self.state.write_text(json.dumps({'schema': 2, 'mode': 'paused', 'faults': {}}))
        await asyncio.sleep(0.01)
        preview = await (await self.call('POST', '/site/schedule/preview', json=body)).json()
        self.assertTrue(preview['ok'], preview)
        applied = await (await self.call('POST', '/site/schedule/apply', json={'token': preview['result']['plan']['token']})).json()
        self.assertTrue(applied['ok'], applied)
        self.assertEqual(self.raw.schedule['starts'], ['05:00'])

    async def test_setup_without_automation_is_not_configured(self):
        r = await self.call('POST', '/site/automation/replan')
        self.assertEqual(r.status, 404)


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patch.object(service.ha_mqtt, 'Publisher', FakePublisher).start()
        self.addCleanup(patch.stopall)
        self.bridge = service.Bridge(config())
        self.raw = base.Controller()
        self.bridge.controller.raw = self.raw
        self.bridge.connected = True

    async def test_ha_commands_go_through_the_engine(self):
        await self.bridge.command('zone', 2, 'ON')
        self.assertIn(('start', 2, service.RUN_MINUTES), self.raw.calls)
        await self.bridge.command('zone', 2, 'OFF')
        self.assertIn(('stop_all',), self.raw.calls)
        await self.bridge.command('rain_delay', None, '3')
        self.assertEqual(self.raw.delay, 3)
        await self.bridge.command('rain_delay', None, 'abc')
        self.assertEqual(self.raw.delay, 3)

    async def test_ha_run_length_and_automation_commands(self):
        await self.bridge.command('run_minutes', None, '9')
        self.assertEqual(self.bridge.settings['run_minutes'], 9)
        self.assertEqual(service.Bridge(config()).settings['run_minutes'], 9)  # persisted
        await self.bridge.command('zone', 1, 'ON')
        self.assertIn(('start', 1, 9), self.raw.calls)
        await self.bridge.command('run_minutes', None, '500')
        self.assertEqual(self.bridge.settings['run_minutes'], 9)
        outcome = await self.bridge.run_setup('pause', None, 'pause')
        self.assertEqual(outcome['status'], 404)  # no automation configured on this bridge

    async def test_poll_publishes_and_goes_offline_after_repeated_failures(self):
        self.raw.active = {3}
        task = asyncio.create_task(self.bridge.poll())
        await asyncio.sleep(0.05)
        published = self.bridge.mqtt.published
        self.assertEqual(published[ha_mqtt.zone_topic(3, 'state')], 'ON')
        self.assertEqual(published[ha_mqtt.CONTROLLER], 'online')
        self.assertIn('schedules', self.bridge.cache)

        async def broken():
            raise ConnectionError('controller gone')
        self.raw.get_zone_states = broken
        for _ in range(service.OFFLINE_AFTER_FAILURES):
            self.bridge.refresh.set()
            await asyncio.sleep(0.05)
        task.cancel()
        self.assertEqual(published[ha_mqtt.CONTROLLER], 'offline')
        self.assertFalse(self.bridge.health()['controller']['reachable'])

    async def test_lock_contention_does_not_count_as_controller_failure(self):
        await self.bridge.lock.lock.acquire()
        try:
            with patch.object(engine, 'LOCK_WAIT_SECONDS', 0):
                await self.bridge.poll_once()
        finally:
            self.bridge.lock.lock.release()
        self.assertEqual(self.bridge.failures, 0)
        self.assertEqual(self.raw.calls, [])
        self.assertIsNone(self.bridge.last_error)

    async def test_controller_deadline_and_bare_device_timeout_count(self):
        async def slow():
            await asyncio.sleep(10)

        self.raw.get_zone_states = slow
        with patch.object(engine, 'DEVICE_CALL_SECONDS', 0):
            await self.bridge.poll_once()
        self.assertEqual((self.bridge.failures, self.bridge.last_error), (1, 'poll: ControllerDeadlineExceeded'))

        async def upstream_timeout():
            raise TimeoutError('private diagnostic detail')

        self.raw.get_zone_states = upstream_timeout
        await self.bridge.poll_once()
        self.assertEqual((self.bridge.failures, self.bridge.last_error), (2, 'poll: TimeoutError'))

    async def test_transport_outage_and_recovery_capture_only_redacted_evidence(self):
        read = self.raw.get_zone_states

        async def broken():
            try:
                raise OSError(errno.EHOSTUNREACH, 'private diagnostic detail', 'https://private.invalid')
            except OSError as exc:
                raise RainbirdConnectionError('another private detail') from exc

        self.raw.get_zone_states = broken
        neighbor = AsyncMock(side_effect=['unresolved', 'expected_mac_match'])
        with patch.object(service, 'passive_neighbor', neighbor), self.assertLogs(service.log, 'INFO') as logs:
            for _ in range(service.OFFLINE_AFTER_FAILURES + 1):
                await self.bridge.poll_once()
            self.assertFalse(self.bridge.reachable)
            self.assertEqual(self.bridge.mqtt.published[ha_mqtt.CONTROLLER], 'offline')
            self.raw.get_zone_states = read
            await self.bridge.poll_once()
        self.assertEqual(neighbor.await_count, 2)
        self.assertEqual(self.bridge.mqtt.published[ha_mqtt.CONTROLLER], 'online')
        self.assertTrue(self.bridge.reachable)
        self.assertIsNone(self.bridge.outage_cause)
        evidence = '\n'.join(logs.output) + json.dumps(list(self.bridge.events))
        for expected in ['RainbirdConnectionError', 'EHOSTUNREACH', 'unresolved', 'expected_mac_match']:
            self.assertIn(expected, evidence)
        for forbidden in ['private', self.bridge.cfg.host, self.bridge.cfg.controller_mac]:
            self.assertNotIn(forbidden, evidence)

    async def test_unconnected_controller_is_unavailable_not_a_crash(self):
        bridge = service.Bridge(config())
        result = await bridge.engine.execute({'action': 'status'})
        self.assertEqual(result['error']['code'], 'unavailable')


if __name__ == '__main__':
    unittest.main()
