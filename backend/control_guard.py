"""Replay suppression and a short lease for held manual movement commands."""

import asyncio
from dataclasses import dataclass
import hashlib
import time


class ControlError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class ReplayCache:
    def __init__(self, ttl=60, capacity=512):
        self.ttl, self.capacity = ttl, capacity
        self.entries = {}

    async def run(self, key, body, execute):
        now = time.monotonic()
        for old_key, entry in list(self.entries.items()):
            if entry[1].done() and now - entry[2] > self.ttl:
                del self.entries[old_key]
        fingerprint = hashlib.sha256(body).digest()
        if key in self.entries:
            previous, future, _ = self.entries[key]
            if previous != fingerprint:
                raise ControlError(409, "同一请求编号不能用于不同指令")
            result = await asyncio.shield(future)
            if result is None:
                raise ControlError(503, "此指令结果未知，请先确认机器人状态")
            return result
        if len(self.entries) >= self.capacity:
            raise ControlError(429, "控制请求较多，请稍后再试")
        future = asyncio.get_running_loop().create_future()
        self.entries[key] = (fingerprint, future, now)
        try:
            result = await execute()
            future.set_result(result)
            return result
        except BaseException:
            if not future.done():
                future.set_result(None)
            raise


@dataclass
class Owner:
    key: tuple
    token: str
    deadline: float
    moving: bool


class MotionLease:
    def __init__(self, stop, valid, audit, hold_seconds=1.5):
        self.stop, self.valid, self.audit = stop, valid, audit
        self.hold_seconds = hold_seconds
        self.owner = None
        self.lock = asyncio.Lock()
        self.sequences = {}

    async def _expire(self):
        if self.owner and (time.monotonic() >= self.owner.deadline or not self.valid(self.owner.token)):
            if self.owner.moving:
                await self.stop()
                self.audit("manual_watchdog_stop")
            self.owner = None

    async def execute(self, token, client, moving, stopping, execute, sequence=None):
        async with self.lock:
            key = (hashlib.sha256(token.encode()).hexdigest(), client)
            if sequence is not None:
                now = time.monotonic()
                self.sequences = {k:v for k,v in self.sequences.items() if now-v[1] < 300}
                if sequence <= self.sequences.get(key, (0,now))[0]:
                    raise ControlError(409, "过期的运动指令已忽略")
                if key not in self.sequences and len(self.sequences) >= 512:
                    raise ControlError(429, "控制端数量过多")
                self.sequences[key] = (sequence,now)
            try:
                await self._expire()
            except Exception:
                if not stopping:
                    raise ControlError(503, "上一次运动尚未确认停止，请先停止机器人")
            if self.owner and self.owner.key != key and not stopping:
                raise ControlError(409, "另一控制端正在操作机器人")
            if moving:
                # A timeout can occur after the robot has received the command.
                self.owner = Owner(key, token, time.monotonic() + self.hold_seconds, True)
            result = await execute()
            if result.get("ok"):
                if stopping:
                    self.owner = None
                elif moving or not self.owner or not self.owner.moving:
                    self.owner = Owner(key, token,
                        time.monotonic() + (self.hold_seconds if moving else 5), moving)
            return result

    async def watch(self):
        while True:
            await asyncio.sleep(.2)
            async with self.lock:
                try:
                    await self._expire()
                except Exception:
                    # Retain the owner and retry stopping instead of granting a new lease.
                    self.audit("manual_watchdog_stop_failed")

    async def shutdown(self):
        async with self.lock:
            if self.owner and self.owner.moving:
                try:
                    await self.stop()
                    self.audit("manual_shutdown_stop")
                except Exception:
                    self.audit("manual_shutdown_stop_failed")
            self.owner = None
