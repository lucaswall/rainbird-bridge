"""Home Assistant over MQTT discovery: the garden sprinkler entities.

Entity ids are pinned with `default_entity_id` (HA 2026.4 dropped `object_id`) to the ones the
native HA integration used, so dashboards kept working through the move to this bridge. Every
entity is available only while the bridge is connected to the broker AND the controller
answered its last polls.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import paho.mqtt.client as mqtt

from .model import MODEL, ZONES

BASE = 'rainbird/garden'
AVAILABILITY = BASE + '/availability'  # bridge process; the broker publishes "offline" as its will
CONTROLLER = BASE + '/controller'      # "online" while the controller answers polls
ENTITY_IDS = {1: 'switch.garden_back_sprinkler', 2: 'switch.garden_front_sprinkler',
              3: 'switch.garden_side_sprinkler'}

log = logging.getLogger('rainbird-bridge')


def zone_topic(zone: int, leaf: str) -> str:
    return f'{BASE}/zone/{zone}/{leaf}'


def device(controller_mac: str) -> dict[str, Any]:
    return {'identifiers': ['rainbird_' + controller_mac.replace(':', '')], 'name': 'Garden Sprinklers',
            'manufacturer': 'Rain Bird', 'model': MODEL, 'suggested_area': 'Garden',
            'connections': [['mac', controller_mac]]}


def discovery(controller_mac: str, site_url: str | None = None, automation: bool = False) -> list[tuple[str, dict[str, Any]]]:
    dev = device(controller_mac)
    if site_url:
        dev['configuration_url'] = site_url
    common = {'availability': [{'topic': AVAILABILITY}, {'topic': CONTROLLER}],
              'availability_mode': 'all', 'device': dev}
    docs = []
    for zone in sorted(ZONES):
        docs.append((f'homeassistant/switch/rainbird_garden_zone{zone}/config', {
            'name': f'{ZONES[zone].title()} sprinkler', 'unique_id': f'rainbird_garden_zone{zone}',
            'default_entity_id': ENTITY_IDS[zone], 'icon': 'mdi:sprinkler-variant',
            'state_topic': zone_topic(zone, 'state'), 'command_topic': zone_topic(zone, 'set'),
            'payload_on': 'ON', 'payload_off': 'OFF', **common}))
    docs.append(('homeassistant/number/rainbird_garden_rain_delay/config', {
        'name': 'Rain delay', 'unique_id': 'rainbird_garden_rain_delay',
        'default_entity_id': 'number.garden_sprinklers_rain_delay', 'icon': 'mdi:water-off',
        'state_topic': BASE + '/rain_delay/state', 'command_topic': BASE + '/rain_delay/set',
        'min': 0, 'max': 14, 'step': 1, 'mode': 'box', 'unit_of_measurement': 'd', **common}))
    docs.append(('homeassistant/binary_sensor/rainbird_garden_rain_sensor/config', {
        'name': 'Rain sensor', 'unique_id': 'rainbird_garden_rain_sensor',
        'default_entity_id': 'binary_sensor.garden_sprinklers_rainsensor', 'device_class': 'moisture',
        'state_topic': BASE + '/rain_sensor/state', 'payload_on': 'ON', 'payload_off': 'OFF', **common}))
    # What the dashboard shows beyond the switches; payloads come from summary.ha_payloads().
    bridge_only = {'availability': [{'topic': AVAILABILITY}], 'device': dev}
    def sensor(key, name, entity, icon, attributes=True, **extra):
        docs.append((f'homeassistant/sensor/rainbird_garden_{key}/config', {
            'name': name, 'unique_id': f'rainbird_garden_{key}', 'default_entity_id': entity, 'icon': icon,
            'state_topic': f'{BASE}/{key}/state', **({'json_attributes_topic': f'{BASE}/{key}/attributes'} if attributes else {}),
            **bridge_only, **extra}))
    sensor('status', 'Status', 'sensor.garden_sprinklers_status', 'mdi:sprinkler-variant')
    sensor('next', 'Next watering', 'sensor.garden_sprinklers_next_watering', 'mdi:clock-outline',
           attributes=False, device_class='timestamp')
    sensor('schedule', 'Schedule', 'sensor.garden_sprinklers_schedule', 'mdi:calendar-week')
    docs.append(('homeassistant/number/rainbird_garden_run_minutes/config', {
        'name': 'Run time', 'unique_id': 'rainbird_garden_run_minutes', 'default_entity_id': 'number.garden_sprinklers_run_minutes',
        'icon': 'mdi:timer-outline', 'state_topic': BASE + '/run_minutes/state', 'command_topic': BASE + '/run_minutes/set',
        'min': 1, 'max': 60, 'step': 1, 'mode': 'box', 'unit_of_measurement': 'min', 'entity_category': 'config', **bridge_only}))
    if automation:
        sensor('reason', 'Why this schedule', 'sensor.garden_sprinklers_plan_reason', 'mdi:head-lightbulb-outline')
        sensor('lawn', 'Lawn water deficit', 'sensor.garden_sprinklers_lawn_water', 'mdi:water-percent',
               unit_of_measurement='mm', state_class='measurement', suggested_display_precision=1)
        sensor('rain_check', 'Rain check', 'sensor.garden_sprinklers_rain_check', 'mdi:weather-pouring')
        docs.append(('homeassistant/switch/rainbird_garden_automation/config', {
            'name': 'Automation', 'unique_id': 'rainbird_garden_automation', 'default_entity_id': 'switch.garden_sprinklers_automation',
            'icon': 'mdi:robot-outline', 'state_topic': BASE + '/automation/state', 'command_topic': BASE + '/automation/set',
            'json_attributes_topic': BASE + '/automation/attributes', 'payload_on': 'ON', 'payload_off': 'OFF',
            'entity_category': 'config', **bridge_only}))  # config: HA's HomeKit bridge skips it, so no Siri "turn off" pauses it
        docs.append(('homeassistant/button/rainbird_garden_replan/config', {
            'name': 'Re-plan this week', 'unique_id': 'rainbird_garden_replan', 'default_entity_id': 'button.garden_sprinklers_replan',
            'icon': 'mdi:calendar-refresh', 'command_topic': BASE + '/replan/press', 'payload_press': 'PRESS', **bridge_only}))
    return docs


class Publisher:
    """paho client on its own thread; commands are handed to the asyncio loop."""

    def __init__(self, host: str, port: int, user: str, password: str, on_command,
                 controller_mac: str, site_url: str | None = None, automation: bool = False):
        self.host, self.port = host, port
        self.on_command = on_command
        self.controller_mac, self.site_url, self.automation = controller_mac, site_url, automation
        self.loop: asyncio.AbstractEventLoop | None = None
        self.connected = False
        self.since: float | None = None
        self.last_reason = 'not started'
        self.retained: dict[str, str] = {}
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='rainbird-bridge')
        self.client.username_pw_set(user, password)
        self.client.will_set(AVAILABILITY, 'offline', qos=1, retain=True)
        self.client.reconnect_delay_set(min_delay=5, max_delay=60)
        self.client.on_connect = self._connected
        self.client.on_disconnect = self._disconnected
        self.client.on_message = self._message

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.client.connect_async(self.host, self.port, keepalive=60)
        self.client.loop_start()

    def stop(self) -> None:
        if self.connected:
            self.client.publish(AVAILABILITY, 'offline', qos=1, retain=True).wait_for_publish(5)
        self.client.disconnect()
        self.client.loop_stop()

    def publish(self, topic: str, value: str) -> None:
        """Retained state; republished on every (re)connect, sent only when it changed."""
        if self.retained.get(topic) == value:
            return
        self.retained[topic] = value
        if self.connected:
            self.client.publish(topic, value, qos=1, retain=True)

    def _connected(self, client, userdata, flags, reason, properties) -> None:
        if reason.is_failure:
            self.last_reason = str(reason)
            log.warning('mqtt connect refused: %s', reason)
            return
        self.connected, self.last_reason = True, 'connected'
        self.since = time.time()
        for topic, payload in discovery(self.controller_mac, self.site_url, self.automation):
            client.publish(topic, json.dumps(payload), qos=1, retain=True)
        client.publish(AVAILABILITY, 'online', qos=1, retain=True)
        for topic, value in self.retained.items():
            client.publish(topic, value, qos=1, retain=True)
        client.subscribe([(zone_topic(z, 'set'), 1) for z in ZONES] + [(BASE + '/rain_delay/set', 1), (BASE + '/run_minutes/set', 1)]
                         + ([(BASE + '/automation/set', 1), (BASE + '/replan/press', 1)] if self.automation else []))
        log.info('mqtt connected; discovery published')

    def _disconnected(self, client, userdata, flags, reason, properties) -> None:
        self.connected, self.last_reason, self.since = False, str(reason), time.time()
        (log.warning if reason.is_failure else log.info)('mqtt disconnected: %s', reason)  # our own stop is not a fault

    def _message(self, client, userdata, message) -> None:
        payload = message.payload.decode(errors='replace').strip()
        parts = message.topic.split('/')
        if self.loop is None:
            return
        if parts[2] == 'zone':
            command = ('zone', int(parts[3]), payload)
        elif parts[2] in ('rain_delay', 'run_minutes', 'automation', 'replan'):
            command = (parts[2], None, payload)
        else:
            return
        asyncio.run_coroutine_threadsafe(self.on_command(*command), self.loop)
