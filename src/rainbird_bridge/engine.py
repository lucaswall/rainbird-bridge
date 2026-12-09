"""Serialized transactions on the bridge's single controller connection."""
from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
import inspect
import time as clock_time
import uuid
from zoneinfo import ZoneInfo

from . import clock_safety
from .lifecycle import MUTATIONS, TRANSACTION, Transaction
from .model import (BridgeError, FREQUENCIES, MANUAL_MAX, MODEL,
                    TIMEZONE, ZONES, decode_zone, digest, integer, patch_schedule, zone_id)

LOCK_WAIT_SECONDS = 15
DEVICE_CALL_SECONDS = 40


class LockAcquireTimeout(TimeoutError):
    """The caller did not enter the controller lock."""


class ControllerDeadlineExceeded(TimeoutError):
    """The bridge's own in-lock controller call deadline expired."""


class OwnedLock:
    """Task-reentrant lock shared by native coordinators and controller facade.

    Reentrancy is by asyncio.Task identity (not ContextVar inheritance). The poller
    and MQTT commands call facade methods; API transactions hold it across
    conflict read, snapshot, write and read-back.
    """
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.owner = None
        self.depth = 0

    async def __aenter__(self):
        task = asyncio.current_task()
        if self.owner is not task:
            try:
                async with asyncio.timeout(LOCK_WAIT_SECONDS):
                    await self.lock.acquire()
            except TimeoutError as exc:
                raise LockAcquireTimeout from exc
            self.owner = task
        self.depth += 1
        return self

    async def __aexit__(self, *_):
        self.depth -= 1
        if not self.depth:
            self.owner = None
            self.lock.release()


class SerializedController:
    """Every controller call goes through this wrapper: one lock, a 40 s deadline, write guards."""
    def __init__(self, controller, lock: OwnedLock, guard=lambda: None):
        self.raw, self.lock, self.guard = controller, lock, guard

    def __getattr__(self, name):
        method = getattr(self.raw, name)
        if not inspect.iscoroutinefunction(method):
            return method

        async def call(*args, **kwargs):
            async with self.lock:
                self.guard()
                tx = TRANSACTION.get()
                if tx:
                    tx.guard()
                    if name in MUTATIONS:
                        if tx.zone_guard:
                            tx.zone_guard()
                        tx.write_submitted = True
                deadline = asyncio.timeout(DEVICE_CALL_SECONDS)
                try:
                    async with deadline:
                        return await method(*args, **kwargs)
                except TimeoutError as exc:
                    if deadline.expired():
                        raise ControllerDeadlineExceeded from exc
                    raise
        return call


class Engine:
    """All device effects pass through one bounded transaction owner."""
    def __init__(self, controller, lock, enabled, save, timezone=TIMEZONE, guard=lambda: None,
                 controller_id="unknown"):
        self.controller, self.lock, self.enabled, self.save = controller, lock, enabled, save
        self.controller_id = controller_id
        self.timezone = timezone
        self.guard = guard
        self.plans = {}

    async def read_zone(self, zone: int) -> dict:
        # This installed method expects an integer despite its str annotation.
        return decode_zone(await self.controller.get_schedule_command(zone), zone)

    async def clock(self) -> dict:
        # Date/time/date brackets midnight; retry the read once, never a write. The bracket is
        # timed here, after the lock, on the same host clock the caller uses: queue time behind
        # a poll must not widen the drift uncertainty.
        for _ in range(2):
            started = clock_time.time()
            date = await self.controller.get_current_date()
            tm = await self.controller.get_current_time()
            if date == await self.controller.get_current_date():
                return {"local": datetime.combine(date, tm).isoformat(), "timezone": self.timezone,
                        "read_started": started, "read_ended": clock_time.time()}
        raise BridgeError("unstable_read", "Controller date changed during both clock reads")

    async def read_target(self, target: str, zone=None):
        if target == "schedule":
            return await self.read_zone(zone)
        if target == "seasonal":
            result = await self.controller.water_budget(0xFF)
            if result.program != 0xFF:
                raise BridgeError("unsupported_response", "Seasonal response is not controller-wide")
            return integer(result.adjust, 10, 200, "reported seasonal percent")
        if target == "rain_delay":
            return await self.controller.get_rain_delay()
        if target == "clock":
            return await self.clock()
        raise BridgeError("validation", "Unknown configuration target")

    def check_zone(self, zone) -> int:
        zone = zone_id(zone)
        if zone not in self.enabled():
            raise BridgeError("disabled_zone", "Zone entity or device is disabled or unavailable")
        return zone

    async def status(self) -> dict:
        available = sorted((await self.controller.get_available_stations()).active_set)
        active = sorted((await self.controller.get_zone_states()).active_set)
        return {"model": MODEL, "controller_id": self.controller_id, "available_zones": available,
                "zones": [{"zone": n, "name": ZONES.get(n, f"zone {n}"),
                           "enabled": n in self.enabled(), "active": n in active} for n in available],
                "active_zones": active, "rain_delay": await self.controller.get_rain_delay(),
                "rain_sensor": await self.controller.get_rain_sensor_state(),
                "physical_flow": "unknown", "remaining_runtime": None,
                "observed_at": datetime.now(ZoneInfo(self.timezone)).isoformat()}

    async def all_schedules(self) -> dict:
        """Read every physical station, including disabled station 4; never writable IDs."""
        zones = sorted((await self.controller.get_available_stations()).active_set)
        if not zones or any(type(z) is not int or not 1 <= z <= 8 for z in zones):
            raise BridgeError("unsupported_response", "Invalid physical station inventory")
        return {str(z): await self.read_zone(z) for z in zones}

    async def clock_safety_check(self, guard: dict, reference: dict) -> None:
        """Caller holds the existing owner lock throughout checks and dispatch."""
        try:
            if not isinstance(guard, dict) or set(guard) != {"version", "policy", "reference"} or type(guard["version"]) is not int or guard["version"] != clock_safety.VERSION:
                raise clock_safety.Deferred("clock_guard_invalid")
            policy = clock_safety.validate_policy(guard["policy"])
            started, mono = datetime.now(ZoneInfo(self.timezone)), clock_time.monotonic()
            clock_safety.reference_guard(reference, policy, started)
            schedules = await self.all_schedules()
            read_start = datetime.now(ZoneInfo(self.timezone))
            before = await self.clock()
            read_end = datetime.now(ZoneInfo(self.timezone))
            if (read_end - read_start).total_seconds() > policy["max_read_seconds"]:
                raise clock_safety.Deferred("clock_read_latency")
            controller = datetime.fromisoformat(before["local"]).replace(tzinfo=ZoneInfo(self.timezone))
            error = reference["error_seconds"]
            observation = {"controller_local": controller.isoformat(), "drift_seconds_bounds": [
                (controller-read_end).total_seconds()-error,
                (controller-read_start).total_seconds()+1+error]}
            clock_safety.quiet_window(list(schedules.values()), observation, policy, read_end)
            low, high = observation["drift_seconds_bounds"]
            if not (low > policy["drift_tolerance_seconds"] or high < -policy["drift_tolerance_seconds"]):
                raise clock_safety.Deferred("clock_no_longer_drifted")
            # Last awaited device read before dispatch. Poller and MQTT calls are
            # blocked by this transaction; the external phone app is not.
            if (await self.controller.get_zone_states()).active_set:
                raise clock_safety.Deferred("irrigation_active")
            end = datetime.now(ZoneInfo(self.timezone))
            elapsed = clock_time.monotonic() - mono
            if elapsed > 20 or abs((end-started).total_seconds()-elapsed) > 0.25:
                raise clock_safety.Deferred("safety_evidence_latency_or_clock_step")
            clock_safety.reference_guard(reference, policy, end)
            clock_safety.quiet_window(list(schedules.values()), observation, policy, end)
            self.guard()
        except clock_safety.Deferred as exc:
            raise BridgeError("clock_safety_deferred", str(exc)) from None

    def clock_anchor(self) -> tuple[datetime, float]:
        return datetime.now(ZoneInfo(self.timezone)), clock_time.monotonic()

    def check_clock_anchor(self, anchor: tuple[datetime, float], maximum: float) -> None:
        """Synchronous pre-dispatch guard; realtime cannot step around a quiet window."""
        wall = (datetime.now(ZoneInfo(self.timezone)) - anchor[0]).total_seconds()
        elapsed = clock_time.monotonic() - anchor[1]
        if wall < 0 or elapsed < 0 or wall > maximum or elapsed > maximum or abs(wall - elapsed) > 0.25:
            raise BridgeError("clock_safety_deferred", "clock_step_or_dispatch_latency")
        self.guard()

    async def execute(self, request: dict) -> dict:
        """Return a public error envelope; no arbitrary exception strings/secrets."""
        tx = Transaction(self.guard)
        context_token = TRANSACTION.set(tx)
        try:
            if not isinstance(request, dict):
                raise BridgeError("validation", "Request must be an object")
            async with self.lock:
                self.guard()
                async with asyncio.timeout(90):
                    result = await self._execute(request)
                    return {"ok": True, **result}
        except BridgeError as exc:
            result = exc.result()
            if tx.write_submitted:
                result["outcome"] = "unknown"
            return {**result, **tx.metadata()}
        except TimeoutError:
            return BridgeError("timeout", "Deadline elapsed; read state before any retry",
                               "unknown" if tx.write_submitted else "not_sent", **tx.metadata()).result()
        except Exception as exc:
            # Names are deliberately mapped, never serialize an exception's message.
            code = {"RainbirdAuthException": "authentication", "RainbirdDeviceBusyException": "busy",
                    "RainbirdDeviceNackError": "unsupported", "RainbirdConnectionError": "connection"}.get(type(exc).__name__, "device_error")
            return BridgeError(code, "Request failed; consult submission metadata before retry",
                               "unknown" if tx.write_submitted else "not_sent", **tx.metadata()).result()
        finally:
            TRANSACTION.reset(context_token)

    async def _execute(self, req: dict) -> dict:
        action = req.get("action")
        if not isinstance(action, str):
            raise BridgeError("validation", "Action must be a string")
        if action in {"status", "zones", "health"}:
            return {"state": await self.status(), "outcome": "observed"}
        if action == "capabilities":
            return {"model": MODEL, "manual_minutes": [1, MANUAL_MAX], "schedule_minutes": [1, 199],
                    "start_resolution_minutes": 10, "max_starts": 6, "cyclic_days": [1, 14],
                    "seasonal_percent": [10, 200], "seasonal_scope": "controller-wide",
                    "timezone": self.timezone, "flow_measurement": False, "remaining_runtime": False,
                    "module_identity": "unknown", "write_hardware_validated": False,
                    "configuration": ["schedule", "seasonal", "rain_delay", "clock"],
                    "guarded_clock_sync_version": clock_safety.VERSION,
                    "read_all_station_schedules": True}
        if action == "read":
            target = req.get("target")
            if target == "all_schedules":
                return {"target": target, "value": await self.all_schedules(), "outcome": "observed"}
            zone = zone_id(req.get("zone")) if target == "schedule" else None
            value = await self.read_target(target, zone)
            return {"target": target, "zone": zone, "value": value, "fingerprint": digest(value), "outcome": "observed"}
        if action == "preview":
            target = req.get("target")
            zone = self.check_zone(req.get("zone")) if target == "schedule" else None
            before = await self.read_target(target, zone)
            if target == "schedule":
                after = patch_schedule(before, req.get("patch"))
            elif target == "seasonal":
                after = integer(req.get("value"), 10, 200, "seasonal percent")
            elif target == "rain_delay":
                after = integer(req.get("value"), 0, 14, "rain delay")
            elif target == "clock":
                if req.get("value") != "sync":
                    raise BridgeError("validation", "Clock accepts only sync to the configured local timezone")
                after = {"sync": self.timezone}
            else:
                raise BridgeError("validation", "Unknown target")
            now = datetime.now(ZoneInfo(self.timezone))
            self.plans = {k: p for k, p in self.plans.items() if p["expires"] > now.timestamp()}
            if len(self.plans) >= 32:
                raise BridgeError("busy", "Too many outstanding previews")
            token = uuid.uuid4().hex
            plan = {"token": token, "target": target, "zone": zone, "before": before, "after": after,
                    "fingerprint": digest(before), "created": now.isoformat(), "expires": now.timestamp() + 300}
            if "clock_guard" in req:
                if target != "clock":
                    raise BridgeError("validation", "Clock guard is clock-only")
                guard = req["clock_guard"]
                await self.clock_safety_check(guard, guard.get("reference") if isinstance(guard, dict) else None)
                plan["clock_guard"] = guard
            self.plans[token] = plan
            return {"plan": plan, "outcome": "preview_only"}
        if action == "apply":
            token = req.get("token")
            if not isinstance(token, str):
                raise BridgeError("validation", "Apply token must be a string")
            plan = self.plans.pop(token, None)  # one shot, including failed/ambiguous attempts
            if not plan or plan["expires"] < datetime.now().timestamp():
                raise BridgeError("expired_preview", "Create and review a fresh preview")
            target, zone = plan["target"], plan["zone"]
            # Keep this anchor outside the persisted preview/snapshot. It spans
            # conflict reads, snapshot await, final safety validation and BOTH writes.
            clock_anchor = self.clock_anchor() if "clock_guard" in plan else None
            if zone is not None:
                self.check_zone(zone)
            before = await self.read_target(target, zone)
            if target == "clock":
                # A running clock cannot be byte-compared; detect app edits by elapsed-time drift.
                elapsed = datetime.now(ZoneInfo(self.timezone)) - datetime.fromisoformat(plan["created"])
                expected = datetime.fromisoformat(plan["before"]["local"]) + elapsed
                if abs((datetime.fromisoformat(before["local"]) - expected).total_seconds()) > 10:
                    raise BridgeError("conflict", "Controller clock changed since preview")
            elif digest(before) != plan["fingerprint"]:
                raise BridgeError("conflict", "Controller configuration changed since preview; nothing written")
            if before == plan["after"]:
                return {"outcome": "unchanged", "value": before}
            snapshot = {**plan, "controller_id": self.controller_id, "model": MODEL, "before": before}
            await self.save(snapshot)  # must complete before the first write
            tx = TRANSACTION.get()
            tx.snapshot = plan["token"]
            tx.zone_guard = (lambda: self.check_zone(zone)) if zone is not None else None
            self.guard()
            if "clock_guard" in plan:
                self.check_clock_anchor(clock_anchor, plan["clock_guard"]["policy"]["max_repair_seconds"])
                # Same original anchor survives this awaited final validation.
                await self.clock_safety_check(plan["clock_guard"], req.get("clock_reference"))
                plan["clock_apply_anchor"] = clock_anchor
                plan["clock_dispatch_anchor"] = self.clock_anchor()
                self.check_clock_anchor(clock_anchor, plan["clock_guard"]["policy"]["max_repair_seconds"])
            return await self.apply_write(plan)
        if action in {"start", "stop_all"}:
            zone = self.check_zone(req.get("zone")) if action == "start" else None
            minutes = integer(req.get("minutes"), 1, MANUAL_MAX, "minutes") if action == "start" else None
            if action == "start" and (await self.controller.get_zone_states()).active_set:
                raise BridgeError("already_running", "Irrigation is active; do not interrupt or restart it implicitly")
            tx = TRANSACTION.get()
            tx.zone_guard = (lambda: self.check_zone(zone)) if zone is not None else None
            self.guard()
            if zone is not None:
                self.check_zone(zone)
            try:
                if action == "start":
                    await self.controller.irrigate_zone(zone, minutes)
                else:
                    await self.controller.stop_irrigation()  # ALWAYS controller-wide
            except BridgeError:
                raise
            except Exception as exc:
                if type(exc).__name__ in {"RainbirdDeviceNackError", "RainbirdAuthException", "RainbirdDeviceBusyException"}:
                    code = {"RainbirdDeviceNackError": "rejected", "RainbirdAuthException": "authentication", "RainbirdDeviceBusyException": "busy"}[type(exc).__name__]
                    return BridgeError(code, "Device explicitly rejected the command", "rejected").result()
                return {"ok": False, "error": {"code": "unknown_outcome", "message": "Command outcome unknown; never resend a start blindly"},
                        "outcome": "unknown", "physical_flow": "unknown"}
            await asyncio.sleep(5)  # controller settling delay before reading state back
            try:
                active = sorted((await self.controller.get_zone_states()).active_set)
            except Exception:
                return {"ok": False, "outcome": "acknowledged_unverified", "error": {"code": "readback_failed", "message": "ACK received, state read failed"}}
            confirmed = (zone in active) if action == "start" else not active
            return {"ok": confirmed, "outcome": "controller_confirmed" if confirmed else "acknowledged_unverified",
                    "active_zones": active, "physical_flow": "unknown", "scope": "all" if action == "stop_all" else zone,
                    **({} if confirmed else {"error": {"code": "state_unconfirmed", "message": "ACK received but requested state not observed"}})}
        raise BridgeError("validation", "Unknown action")

    async def apply_write(self, plan: dict) -> dict:
        target, zone, after = plan["target"], plan["zone"], plan["after"]
        tx = TRANSACTION.get()
        completed = tx.completed
        try:
            if target == "schedule":
                await self.controller.set_zone_schedule(zone, timedelta(minutes=after["duration"]),
                    [time.fromisoformat(t) for t in after["starts"]], FREQUENCIES[after["frequency"]],
                    set(after["days"]), after["period"], after["synchro"])
            elif target == "seasonal":
                await self.controller.set_water_budget(0xFF, after)
            elif target == "rain_delay":
                await self.controller.set_rain_delay(after)
            elif target == "clock":
                if "clock_guard" in plan:
                    self.check_clock_anchor(plan["clock_apply_anchor"], plan["clock_guard"]["policy"]["max_repair_seconds"])
                    self.check_clock_anchor(plan["clock_dispatch_anchor"], plan["clock_guard"]["policy"]["max_read_seconds"])
                now = datetime.now(ZoneInfo(self.timezone)).replace(microsecond=0)
                await self.controller.set_current_date(now.date())
                completed.append("date")
                current = datetime.now(ZoneInfo(self.timezone)).replace(microsecond=0)
                if "clock_guard" in plan:
                    # The date write is same-date by policy. Recheck active state
                    # after that await too; a partial outcome stays unknown, never retry.
                    if (await self.controller.get_zone_states()).active_set:
                        raise BridgeError("clock_safety_deferred", "irrigation_active_after_date", "unknown")
                    # Neither awaited operation may move host time or consume the
                    # safe dispatch budget. Failure after date is partial/unknown.
                    self.check_clock_anchor(plan["clock_apply_anchor"], plan["clock_guard"]["policy"]["max_repair_seconds"])
                    self.check_clock_anchor(plan["clock_dispatch_anchor"], plan["clock_guard"]["policy"]["max_read_seconds"])
                    current = datetime.now(ZoneInfo(self.timezone)).replace(microsecond=0)
                if current.date() != now.date():
                    raise BridgeError("clock_midnight", "Date crossed midnight after date write; time not submitted", "unknown")
                await self.controller.set_current_time(current.time())
            completed.append(target)
        except BridgeError:
            raise
        except Exception:
            return {"ok": False, "outcome": "unknown", "completed": completed, "snapshot": plan["token"],
                    "error": {"code": "partial_or_unknown_write", "message": "Write may have partially landed; read before a new preview; no automatic retry or rollback"}}
        try:
            actual = await self.read_target(target, zone)
        except Exception:
            return {"ok": False, "outcome": "acknowledged_unverified", "snapshot": plan["token"],
                    "error": {"code": "readback_failed", "message": "ACK received but fresh configuration could not be read"}}
        if target == "clock":
            match = abs((datetime.fromisoformat(actual["local"]) - datetime.now(ZoneInfo(self.timezone)).replace(tzinfo=None)).total_seconds()) <= 5
        else:
            match = actual == after
        return {"ok": match, "outcome": "controller_confirmed" if match else "readback_mismatch", "value": actual,
                "snapshot": plan["token"], **({} if match else {"error": {"code": "readback_mismatch", "message": "Fresh value differs; no automatic rollback"}})}
