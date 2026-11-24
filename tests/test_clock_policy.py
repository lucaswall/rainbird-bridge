"""Clock-sync safety policy: the quiet window around programmed runs, both jump directions."""
from datetime import datetime, timedelta
import unittest
from zoneinfo import ZoneInfo

from rainbird_bridge import clock_safety as safety

TZ = ZoneInfo('America/Argentina/Buenos_Aires')
POLICY = {'drift_tolerance_seconds': 60, 'max_read_seconds': 5, 'reference_error_seconds': 1,
          'reference_max_age_seconds': 3600, 'schedule_guard_seconds': 300, 'max_repair_seconds': 90,
          'max_jump_seconds': 3600}


class QuietWindowTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 23, 16, 0, tzinfo=TZ)  # a Monday
        self.p = safety.validate_policy(dict(POLICY))

    def observation(self, seconds=-120):
        return {'controller_local': (self.now + timedelta(seconds=seconds)).isoformat(),
                'drift_seconds_bounds': [seconds - 2, seconds + 2]}

    def schedule(self, starts=None):
        return {'duration': 6, 'starts': starts or ['04:00'], 'days': [0, 1, 3, 5],
                'frequency': 'custom', 'period': 2, 'synchro': 0}

    def quiet(self, schedules, observation, now=None):
        safety.quiet_window(schedules, observation, self.p, now or self.now)

    def test_policy_fail_closed(self):
        for value in (False, 0, 1000, float('nan'), '60'):
            with self.assertRaises(safety.Deferred):
                safety.validate_policy({**POLICY, 'drift_tolerance_seconds': value})
        with self.assertRaises(safety.Deferred):
            safety.validate_policy({**POLICY, 'unknown': 1})

    def test_safe_window_and_bidirectional_crossings(self):
        self.quiet([self.schedule()], self.observation())
        for seconds in (-1200, 1200):
            with self.subTest(seconds=seconds):
                start = '15:50' if seconds < 0 else '16:10'
                with self.assertRaisesRegex(safety.Deferred, 'scheduled_run'):
                    self.quiet([self.schedule([start])], self.observation(seconds))
        with self.assertRaisesRegex(safety.Deferred, 'scheduled_run'):
            self.quiet([self.schedule(['16:00'])], self.observation())

    def test_schedule_runtime_and_actual_weekday(self):
        with self.assertRaisesRegex(safety.Deferred, 'scheduled_run'):
            self.quiet([self.schedule(['15:50'])], self.observation())
        s = self.schedule(['16:00'])
        s['days'] = [2]  # Tuesday, today is Monday
        self.quiet([s], self.observation())

    def test_midnight_large_jump_unsupported_calendar(self):
        with self.assertRaises(safety.Deferred):
            self.quiet([self.schedule()], self.observation(-4000))
        s = self.schedule()
        s['frequency'] = 'cyclic'
        with self.assertRaisesRegex(safety.Deferred, 'calendar'):
            self.quiet([s], self.observation())
        with self.assertRaises(safety.Deferred):
            self.quiet([self.schedule()], self.observation(), self.now.replace(hour=0, minute=1))


if __name__ == '__main__':
    unittest.main()
