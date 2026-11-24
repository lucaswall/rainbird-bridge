"""What HA is told beyond the switches: pure, from fixed inputs."""
from datetime import datetime
import json
import unittest
from zoneinfo import ZoneInfo

from rainbird_bridge import summary

TZ = ZoneInfo('America/Argentina/Buenos_Aires')
SCHED = {z: {'duration': 7, 'starts': starts, 'frequency': 'custom', 'days': [0, 3, 5], 'period': 2, 'synchro': 0}
         for z, starts in (('1', ['04:00', '04:30']), ('3', ['04:10', '04:40']), ('2', ['04:20', '04:50']))}
SCHED['4'] = {'duration': 0, 'starts': [], 'frequency': 'custom', 'days': list(range(7)), 'period': 2, 'synchro': 0}
NOW = datetime(2026, 11, 24, 10, 0, tzinfo=TZ)  # a Tuesday


class SummaryTests(unittest.TestCase):
    def test_next_watering_respects_rain_delay(self):
        self.assertEqual(summary.next_watering(SCHED, NOW, 0), datetime(2026, 11, 25, 4, 0, tzinfo=TZ))
        self.assertEqual(summary.next_watering(SCHED, NOW, 2), datetime(2026, 11, 27, 4, 0, tzinfo=TZ))
        self.assertIsNone(summary.next_watering(None, NOW, 0))

    def test_describe(self):
        info = summary.describe(SCHED)
        self.assertEqual(info['text'], 'Wed, Fri, Sun · 2 × 7 min')
        self.assertEqual((info['first_start'], info['last_end'], info['minutes_per_day']), ('04:00', '04:57', 14))
        self.assertEqual([z['name'] for z in info['zones']], ['Back', 'Side', 'Front'])
        off = {k: {**v, 'starts': []} for k, v in SCHED.items()}
        self.assertEqual(summary.describe(off)['text'], 'No watering programmed')

    def test_payloads(self):
        automation = {'mode': 'live', 'faults': {}, 'estimate': {'deficit_mm': 16.2, 'at': 'x'},
                      'daily': {'date': '2026-11-24', 'outcome': 'water', 'decision': {'reason': 'not_a_watering_day'}},
                      'daily_log': {'2026-11-24': {'outcome': 'water', 'reason': 'not_a_watering_day'},
                                    '2026-11-25': {'outcome': 'skipped'}},
                      'plan': {'id': 'a', 'days': [0, 3, 5], 'cycles': 4, 'duration': 7, 'rationale': 'Hot and dry. ' * 40,
                               'status': 'applied', 'review': {'status': 'reviewed'},
                               'why': {'forecast': [{'et0_mm': 6.5, 'rain_mm': 0}], 'options': [{'id': 'a', 'stress_mm': 5.7}]}}}
        out = summary.ha_payloads(base='b', now=NOW, reachable=True, live={'active': [3], 'delay': 0}, schedules=SCHED,
                                  automation=automation, policy={'trigger_mm': 12}, weather_days=[], busy=None, run_minutes=6)
        self.assertEqual(out['b/status/state'], 'Watering · Side')
        self.assertTrue(out['b/next/state'].startswith('2026-11-25T04:00'))
        self.assertLessEqual(len(out['b/reason/state']), 255)
        self.assertEqual(json.loads(out['b/reason/attributes'])['projected_stress_mm_days'], 5.7)
        self.assertEqual(out['b/rain_check/state'], 'Not a watering day')
        self.assertEqual(out['b/automation/state'], 'ON')
        week = json.loads(out['b/schedule/attributes'])['week']
        self.assertEqual([w['day'] for w in week][:3], ['Today', 'Wed', 'Thu'])
        self.assertEqual([w['status'] for w in week[:5]], ['', 'Skipped · rain delay', '', '04:00–04:57', ''])
        self.assertEqual(json.loads(out['b/reason/attributes'])['plan'], 'Wed, Fri, Sun · 4 × 7 min')
        down = summary.ha_payloads(base='b', now=NOW, reachable=False, live={}, schedules=None, automation=None,
                                   policy=None, weather_days=[], busy=None, run_minutes=6)
        self.assertEqual(down['b/status/state'], 'Controller not answering')
        self.assertEqual(down['b/next/state'], 'None')
        self.assertNotIn('b/reason/state', down)


if __name__ == '__main__':
    unittest.main()
