"""Offline engine tests: no sockets, credentials or production filesystem."""
import asyncio
from copy import deepcopy
from datetime import date, time
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

from rainbird_bridge.engine import Engine, OwnedLock, SerializedController
from rainbird_bridge.model import BridgeError, decode_zone, patch_schedule, validate_schedule, zone_id

class Guard:
    """The service's guard: once the controller is gone, queued and in-flight requests stop."""
    def __init__(self):
        self.active = True

    def guard(self):
        if not self.active:
            raise BridgeError("unavailable", "Controller not connected")

    def revoke(self):
        self.active = False


SCHEDULE = {"duration": 10, "starts": ["06:00"], "frequency": "custom", "days": [0, 2, 4], "period": 0, "synchro": 0}


class Controller:
    def __init__(self):
        self.schedule = deepcopy(SCHEDULE)
        self.active = set()
        self.adjust, self.delay = 100, 0
        self.calls = []
        self.clock_date, self.clock_time = date(2026, 11, 23), time(12)

    async def get_schedule_command(self, zone):
        s = self.schedule
        return {"zoneInfo": {zone: {"duration": s["duration"], "startTime": [int(t[:2])*60+int(t[3:]) for t in s["starts"]],
            "frequency": {"custom": 0, "cyclic": 1, "odd": 2, "even": 3}[s["frequency"]],
            "daysOfWeekMask": sum(1 << d for d in s["days"]), "period": s["period"], "synchro": s["synchro"]}}}

    async def set_zone_schedule(self, zone, duration, starts, frequency, days, period, synchro):
        self.calls.append(("schedule", zone))
        self.schedule = {"duration": int(duration.total_seconds()/60), "starts": [t.strftime("%H:%M") for t in starts],
            "frequency": {0:"custom",1:"cyclic",2:"odd",3:"even"}[frequency], "days": sorted(days), "period":period,"synchro":synchro}

    async def get_zone_states(self): return types.SimpleNamespace(active_set=self.active.copy())
    async def get_available_stations(self): return types.SimpleNamespace(active_set={1,2,3,4})
    async def get_rain_sensor_state(self): return False
    async def get_rain_delay(self): return self.delay
    async def set_rain_delay(self, value): self.delay = value
    async def water_budget(self, program): return types.SimpleNamespace(program=program, adjust=self.adjust)
    async def set_water_budget(self, program, value): self.calls.append(("budget", program, value)); self.adjust = value
    async def irrigate_zone(self, zone, minutes): self.calls.append(("start",zone,minutes)); self.active={zone}
    async def stop_irrigation(self): self.calls.append(("stop_all",)); self.active.clear()
    async def get_current_date(self): return self.clock_date
    async def get_current_time(self): return self.clock_time
    async def set_current_date(self, value): self.clock_date=value
    async def set_current_time(self, value): self.clock_time=value


class ValidationTest(unittest.TestCase):
    def test_bounds(self):
        for bad in [True, 0, 200, 2.5, "5"]:
            with self.assertRaises(BridgeError): validate_schedule({**SCHEDULE,"duration":bad})
        for bad in [["06:05"], ["24:00"], ["6:00"], ["06:00"]*7]:
            with self.assertRaises(BridgeError): validate_schedule({**SCHEDULE,"starts":bad})

    def test_frequencies_preserve_phase(self):
        for f in ["custom","odd","even","cyclic"]:
            current = {**SCHEDULE,"frequency":f,"period":4,"synchro":3}
            result = patch_schedule(current,{"duration":20})
            self.assertEqual(result,{**current,"duration":20})
        with self.assertRaises(BridgeError): validate_schedule({**SCHEDULE,"frequency":"cyclic","period":15})

    def test_frequency_change_requires_explicit_calendar(self):
        odd={**SCHEDULE,"frequency":"odd","period":4,"synchro":2}
        for patch_value in [{"frequency":"custom"},{"frequency":"cyclic"},{"frequency":"cyclic","period":4}]:
            with self.assertRaises(BridgeError):patch_schedule(odd,patch_value)
        self.assertEqual(patch_schedule(odd,{"frequency":"custom","days":[1]})["days"],[1])
        self.assertEqual(patch_schedule(odd,{"frequency":"cyclic","period":3,"synchro":1})["period"],3)

    def test_disabled_and_unsupported(self):
        for value in [4,"4",True,0]:
            with self.assertRaises(BridgeError): zone_id(value)
        with self.assertRaises(BridgeError): decode_zone({},1)
        self.assertEqual(zone_id("Back"),1)


class EngineTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.raw=Controller(); self.lock=OwnedLock(); self.saved=[]
        async def save(value): self.saved.append(deepcopy(value))
        self.proxy=SerializedController(self.raw,self.lock)
        self.engine=Engine(self.proxy,self.lock,lambda:{1,2,3},save)

    async def preview(self,target="schedule",**kw):
        result=await self.engine.execute({"action":"preview","target":target,"zone":1,**kw})
        self.assertTrue(result["ok"],result)
        return result["plan"]["token"]

    async def apply(self,token): return await self.engine.execute({"action":"apply","token":token})

    async def test_snapshot_then_minimal_write_roundtrip(self):
        token=await self.preview(patch={"duration":15})
        self.assertFalse(self.raw.calls)
        result=await self.apply(token)
        self.assertEqual(result["outcome"],"controller_confirmed")
        self.assertEqual(self.saved[0]["before"],SCHEDULE)
        self.assertEqual(self.raw.calls,[("schedule",1)])
        self.assertEqual((await self.apply(token))["error"]["code"],"expired_preview")

    async def test_conflict_and_disabled(self):
        token=await self.preview(patch={"duration":15}); self.raw.schedule["duration"]=11
        self.assertEqual((await self.apply(token))["error"]["code"],"conflict")
        self.assertFalse(self.raw.calls)
        result=await self.engine.execute({"action":"start","zone":4,"minutes":1})
        self.assertEqual(result["error"]["code"],"disabled_zone")

    async def test_storage_failure_prevents_write(self):
        self.engine.save=AsyncMock(side_effect=OSError("secret"))
        token=await self.preview(patch={"duration":15}); result=await self.apply(token)
        self.assertFalse(result["ok"]);self.assertFalse(self.raw.calls);self.assertNotIn("secret",str(result))

    async def test_timeout_never_retries_start(self):
        self.raw.irrigate_zone=AsyncMock(side_effect=TimeoutError)
        result=await self.engine.execute({"action":"start","zone":1,"minutes":5})
        self.assertEqual(result["outcome"],"unknown");self.raw.irrigate_zone.assert_awaited_once()

    async def test_global_stop_and_state_confirmation(self):
        self.raw.active={1,3}
        with patch("rainbird_bridge.engine.asyncio.sleep",new=AsyncMock()):
            result=await self.engine.execute({"action":"stop_all"})
        self.assertEqual(result["scope"],"all");self.assertEqual(self.raw.calls,[("stop_all",)])
        self.assertEqual(result["physical_flow"],"unknown")

    async def test_seasonal_controller_wide(self):
        token=await self.preview("seasonal",value=80);result=await self.apply(token)
        self.assertTrue(result["ok"]);self.assertEqual(self.raw.calls,[("budget",255,80)])

    async def test_partial_clock_write(self):
        token=await self.preview("clock",value="sync")
        self.raw.set_current_time=AsyncMock(side_effect=TimeoutError)
        result=await self.apply(token)
        self.assertEqual(result["completed"],["date"]);self.assertEqual(result["outcome"],"unknown")

    async def test_readback_mismatch(self):
        token=await self.preview(patch={"duration":15})
        self.raw.set_zone_schedule=AsyncMock()
        result=await self.apply(token)
        self.assertEqual(result["outcome"],"readback_mismatch")
        self.raw.set_zone_schedule.assert_awaited_once()

    async def test_no_restart_active_zone(self):
        self.raw.active={1}
        result=await self.engine.execute({"action":"start","zone":1,"minutes":2})
        self.assertEqual(result["error"]["code"],"already_running");self.assertFalse(self.raw.calls)

    async def test_concurrency_native_poll_service_bridge(self):
        events=[]
        async def native_poll():
            async with self.lock:
                events.append("poll-start")
                await self.proxy.get_zone_states()
                await asyncio.sleep(.01)
                events.append("poll-end")
        async def service():
            await self.proxy.stop_irrigation();events.append("service")
        await asyncio.gather(native_poll(),service(),self.engine.execute({"action":"status"}))
        self.assertEqual(events[:2],["poll-start","poll-end"])

    async def test_cancel_releases_lock(self):
        async def waiting():
            async with self.lock: await asyncio.sleep(20)
        task=asyncio.create_task(waiting());await asyncio.sleep(0);task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        async with self.lock: self.assertEqual(self.lock.depth,1)

    async def test_disable_during_start_read(self):
        enabled={1,2,3};self.engine.enabled=lambda:enabled
        async def read():
            enabled.remove(1)
            return types.SimpleNamespace(active_set=set())
        self.raw.get_zone_states=read
        result=await self.engine.execute({"action":"start","zone":1,"minutes":1})
        self.assertEqual(result["error"]["code"],"disabled_zone");self.assertFalse(self.raw.calls)

    async def test_disable_during_snapshot(self):
        enabled={1,2,3};self.engine.enabled=lambda:enabled
        token=await self.preview(patch={"duration":15})
        async def save(snapshot): enabled.remove(1)
        self.engine.save=save
        result=await self.apply(token)
        self.assertEqual(result["error"]["code"],"disabled_zone")
        self.assertFalse(result["write_submitted"]);self.assertFalse(self.raw.calls)
        self.assertEqual(result["snapshot"],token)

    async def test_queued_generation_revoked(self):
        generation=Guard();self.proxy.guard=generation.guard;self.engine.guard=generation.guard
        async with self.lock:
            task=asyncio.create_task(self.engine.execute({"action":"start","zone":1,"minutes":1}))
            await asyncio.sleep(0);generation.revoke()
        result=await task
        self.assertEqual(result["error"]["code"],"unavailable");self.assertFalse(self.raw.calls)

    async def test_inflight_read_revocation_blocks_write(self):
        generation=Guard();self.proxy.guard=generation.guard;self.engine.guard=generation.guard
        async def read():
            generation.revoke()
            return types.SimpleNamespace(active_set=set())
        self.raw.get_zone_states=read
        result=await self.engine.execute({"action":"start","zone":1,"minutes":1})
        self.assertEqual(result["error"]["code"],"unavailable");self.assertFalse(self.raw.calls)

    async def test_unexpected_after_write_truthful(self):
        token=await self.preview("clock",value="sync")
        original=self.engine.read_target
        calls=0
        async def malformed(target,zone=None):
            nonlocal calls
            calls+=1
            return await original(target,zone) if calls==1 else {"local":"malformed"}
        self.engine.read_target=malformed
        result=await self.apply(token)
        self.assertEqual(result["outcome"],"unknown");self.assertTrue(result["write_submitted"])
        self.assertEqual(result["snapshot"],token);self.assertEqual(result["completed"],["date","clock"])

    async def test_midnight_does_not_submit_wrong_time(self):
        from datetime import datetime
        token=await self.preview("clock",value="sync")
        self.raw.set_current_time=AsyncMock()
        txmodule=sys.modules["rainbird_bridge.engine"]
        # Call apply_write under a real transaction context to isolate the midnight boundary.
        from rainbird_bridge.lifecycle import TRANSACTION,Transaction
        tx=Transaction(lambda:None);tx.snapshot=token
        context=TRANSACTION.set(tx)
        plan=self.engine.plans[token]
        try:
            with patch.object(txmodule,"datetime") as dt:
                dt.now.side_effect=[datetime(2026,11,23,23,59,59),datetime(2026,11,24,0,0,0)]
                with self.assertRaises(BridgeError) as caught:
                    await self.engine.apply_write(plan)
                self.assertEqual(caught.exception.code,"clock_midnight")
            self.raw.set_current_time.assert_not_awaited();self.assertEqual(tx.completed,["date"])
        finally:TRANSACTION.reset(context)

    async def test_outer_deadline_preserves_snapshot_and_submission(self):
        token=await self.preview("seasonal",value=80)
        async def slow_write(program,value):await asyncio.sleep(10)
        self.raw.set_water_budget=slow_write
        real_timeout=asyncio.timeout
        def short_timeout(seconds):return real_timeout(.02 if seconds==90 else seconds)
        with patch("rainbird_bridge.engine.asyncio.timeout",side_effect=short_timeout):
            result=await self.apply(token)
        self.assertEqual(result["outcome"],"unknown")
        self.assertTrue(result["write_submitted"]);self.assertEqual(result["snapshot"],token)
        self.assertEqual(result["completed"],[])

    async def test_manual_bound(self):
        for value in [0,101,True,1.2]:
            result=await self.engine.execute({"action":"start","zone":1,"minutes":value})
            self.assertEqual(result["error"]["code"],"validation")


if __name__ == "__main__": unittest.main()
