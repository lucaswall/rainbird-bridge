"""Guarded clock sync uses existing lock/preview/snapshot, no live IO."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import unittest
from unittest.mock import AsyncMock, patch

import test_engine as base
from rainbird_bridge.model import TIMEZONE
from zoneinfo import ZoneInfo


# The clock policy the workspace client sends with every guarded sync (its config/clock-health.json).
POLICY = {'drift_tolerance_seconds': 60, 'max_read_seconds': 5, 'reference_error_seconds': 1,
          'reference_max_age_seconds': 3600, 'schedule_guard_seconds': 300, 'max_repair_seconds': 90,
          'max_jump_seconds': 3600}


class GuardedClockTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base.EngineTest.setUp(self)
        self.now = datetime(2026, 11, 23, 16, 0, 0, tzinfo=ZoneInfo(TIMEZONE))
        self.raw.clock_date = self.now.date()
        self.raw.clock_time = (self.now-timedelta(minutes=2)).time()
        self.raw.schedule.update(duration=6, starts=['04:00'], days=[0,1,3,5])
        self.policy = dict(POLICY)
        self.dt = patch('rainbird_bridge.engine.datetime', wraps=datetime).start()
        self.dt.now.return_value = self.now
        self.addCleanup(patch.stopall)
        self.raw.set_current_date = AsyncMock(side_effect=self.set_date)
        self.raw.set_current_time = AsyncMock(side_effect=self.set_time)

    async def set_date(self, value): self.raw.clock_date = value
    async def set_time(self, value): self.raw.clock_time = value

    def guard(self):
        return {'version':1, 'policy':deepcopy(self.policy),
                'reference':{'unix':self.now.timestamp(), 'error_seconds':0.1}}

    async def guarded_preview(self):
        return await self.engine.execute({'action':'preview','target':'clock','value':'sync','clock_guard':self.guard()})

    async def guarded_apply(self, preview):
        return await self.engine.execute({'action':'apply','token':preview['plan']['token'],
                                         'clock_reference':self.guard()['reference']})

    async def test_available_four_readonly_never_writable(self):
        result = await self.engine.execute({'action':'read','target':'all_schedules'})
        self.assertTrue(result['ok']); self.assertEqual(set(result['value']), {'1','2','3','4'})
        result = await self.engine.execute({'action':'preview','target':'schedule','zone':4,'patch':{'duration':5}})
        self.assertFalse(result['ok']); self.assertEqual(result['error']['code'],'disabled_zone')
        self.assertFalse(self.raw.calls)
        caps = await self.engine.execute({'action':'capabilities'})
        self.assertEqual(caps['guarded_clock_sync_version'],1)

    async def test_guarded_clock_success_snapshot_and_readback(self):
        preview = await self.guarded_preview(); self.assertTrue(preview['ok'],preview)
        self.raw.set_current_time.assert_not_awaited()
        result = await self.guarded_apply(preview)
        self.assertTrue(result['ok'],result); self.assertEqual(result['outcome'],'controller_confirmed')
        self.assertEqual(len(self.saved),1)
        self.raw.set_current_date.assert_awaited_once(); self.raw.set_current_time.assert_awaited_once()
        self.assertFalse(self.raw.calls)

    async def test_active_between_preview_apply_blocks_under_lock(self):
        p = await self.guarded_preview(); self.raw.active={4}
        result = await self.guarded_apply(p)
        self.assertEqual(result['error']['code'],'clock_safety_deferred')
        self.raw.set_current_date.assert_not_awaited()

    async def test_schedule_changed_after_preview_blocks_jump_both_directions(self):
        for ahead in (False,True):
            self.raw.schedule['starts']=['04:00']
            self.raw.clock_time=(self.now+timedelta(minutes=2 if ahead else -2)).time()
            p=await self.guarded_preview(); self.assertTrue(p['ok'],p)
            self.raw.schedule['starts']=['16:00']
            result=await self.guarded_apply(p)
            self.assertEqual(result['error']['code'],'clock_safety_deferred')
        self.raw.set_current_date.assert_not_awaited()

    async def test_snapshot_await_cannot_open_stale_safe_window(self):
        p=await self.guarded_preview()
        async def save(value): self.raw.active={1}
        self.engine.save=save
        result=await self.guarded_apply(p)
        self.assertFalse(result['ok']); self.raw.set_current_date.assert_not_awaited()

    async def test_unknown_calendar_and_unreadable_station4_defer(self):
        self.raw.schedule['frequency']='cyclic'; self.raw.schedule['period']=2
        self.assertFalse((await self.guarded_preview())['ok'])
        self.raw.schedule['frequency']='custom'
        original=self.raw.get_schedule_command
        async def read(zone):
            if zone==4: raise ValueError('private transport data')
            return await original(zone)
        self.raw.get_schedule_command=read
        result=await self.guarded_preview()
        self.assertFalse(result['ok']); self.assertNotIn('private transport',str(result))
        self.raw.set_current_date.assert_not_awaited()

    async def test_stale_reference_and_invalid_policy(self):
        for value in (self.now.timestamp()-60, self.now.timestamp()+60, float('nan')):
            g=self.guard();g['reference']['unix']=value
            result=await self.engine.execute({'action':'preview','target':'clock','value':'sync','clock_guard':g})
            self.assertFalse(result['ok'])
        g=self.guard();g['policy']['drift_tolerance_seconds']=False
        result=await self.engine.execute({'action':'preview','target':'clock','value':'sync','clock_guard':g})
        self.assertFalse(result['ok']);self.raw.set_current_date.assert_not_awaited()

    async def test_ambiguous_write_once_and_partial_active_after_date(self):
        p=await self.guarded_preview()
        async def date_write(value): self.raw.clock_date=value; self.raw.active={3}
        self.raw.set_current_date.side_effect=date_write
        result=await self.guarded_apply(p)
        self.assertFalse(result['ok']);self.assertEqual(result['outcome'],'unknown')
        self.raw.set_current_date.assert_awaited_once();self.raw.set_current_time.assert_not_awaited()
        self.assertEqual((await self.guarded_apply(p))['error']['code'],'expired_preview')

    async def test_high_latency_and_reference_loss_fail_closed(self):
        with patch('rainbird_bridge.engine.clock_time.monotonic', side_effect=[0, 21]):
            result=await self.guarded_preview()
        self.assertFalse(result['ok']); self.raw.set_current_date.assert_not_awaited()
        p=await self.guarded_preview()
        result=await self.engine.execute({'action':'apply','token':p['plan']['token']})
        self.assertFalse(result['ok']); self.raw.set_current_date.assert_not_awaited()

    async def test_zone4_schedule_blocks_even_when_disabled(self):
        original=self.raw.get_schedule_command
        async def read(zone):
            value=await original(zone)
            if zone==4: value['zoneInfo'][zone]['startTime']=[960]
            return value
        self.raw.get_schedule_command=read
        result=await self.guarded_preview()
        self.assertEqual(result['error']['code'],'clock_safety_deferred')
        self.raw.set_current_date.assert_not_awaited()

    async def test_clock_steps_during_date_and_active_read_never_dispatch_time(self):
        # Exact review reproduction: safe at16:00, then jump back into15:00 start.
        self.raw.schedule['starts']=['15:00']
        for during in ('date', 'active_read'):
            for jump, monotonic_jump in ((-3600, 0), (3600, 0), (6, 6)):
                with self.subTest(during=during, jump=jump):
                    self.dt.now.return_value=self.now
                    self.raw.clock_time=(self.now-timedelta(minutes=2)).time()
                    self.raw.set_current_date.reset_mock()
                    self.raw.set_current_time.reset_mock()
                    date_written=False
                    mono=[100.0]
                    async def set_date(value):
                        nonlocal date_written
                        self.raw.clock_date=value; date_written=True
                        if during=='date':
                            self.dt.now.return_value=self.now+timedelta(seconds=jump)
                            mono[0]+=monotonic_jump
                    async def state():
                        if date_written and during=='active_read':
                            self.dt.now.return_value=self.now+timedelta(seconds=jump)
                            mono[0]+=monotonic_jump
                        return base.types.SimpleNamespace(active_set=set())
                    self.raw.set_current_date.side_effect=set_date
                    self.raw.get_zone_states=state
                    with patch('rainbird_bridge.engine.clock_time.monotonic', side_effect=lambda:mono[0]):
                        p=await self.guarded_preview();self.assertTrue(p['ok'],p)
                        result=await self.guarded_apply(p)
                    self.assertFalse(result['ok'],result)
                    self.assertEqual(result['outcome'],'unknown')
                    self.assertEqual(result['error']['message'],'clock_step_or_dispatch_latency')
                    self.assertTrue(result['write_submitted'])
                    self.assertEqual(result['completed'],['date'])
                    self.assertEqual(result['snapshot'],p['plan']['token'])
                    self.raw.set_current_date.assert_awaited_once()
                    self.raw.set_current_time.assert_not_awaited()
                    self.assertEqual((await self.guarded_apply(p))['error']['code'],'expired_preview')

    async def test_snapshot_clock_step_cannot_reset_anchor(self):
        for jump in (-3600, 25):
            self.dt.now.return_value=self.now
            p=await self.guarded_preview();self.assertTrue(p['ok'],p)
            async def save(value):
                self.dt.now.return_value=self.now+timedelta(seconds=jump)
            self.engine.save=save
            result=await self.guarded_apply(p)
            self.assertFalse(result['ok'])
            self.assertEqual(result['outcome'],'not_sent')
            self.assertFalse(result['write_submitted'])
            self.assertEqual(result['error']['message'],'clock_step_or_dispatch_latency')
            self.raw.set_current_date.assert_not_awaited()
            self.raw.set_current_time.assert_not_awaited()

    async def test_native_command_waits_for_whole_guard_and_write(self):
        p=await self.guarded_preview(); entered=asyncio.Event();release=asyncio.Event()
        original=self.raw.get_schedule_command
        async def read(zone):
            entered.set();await release.wait();return await original(zone)
        self.raw.get_schedule_command=read
        task=asyncio.create_task(self.guarded_apply(p));await entered.wait()
        native=asyncio.create_task(self.proxy.irrigate_zone(1,1));await asyncio.sleep(0)
        self.assertFalse(native.done());release.set()
        result=await task;self.assertTrue(result['ok'],result)
        await native;self.assertEqual(self.raw.calls,[('start',1,1)])


if __name__=='__main__': unittest.main()
