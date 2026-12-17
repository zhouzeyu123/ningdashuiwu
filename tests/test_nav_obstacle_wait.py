"""Exercise a single in-flight 1003 without starting the app or a sensor reader."""
import asyncio
from contextlib import ExitStack, contextmanager
import importlib.util
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch


@contextmanager
def offline():
    denied = Mock(side_effect=AssertionError("network disabled"))
    with ExitStack() as stack:
        for attr in ("connect", "connect_ex", "sendto"):
            stack.enter_context(patch.object(socket.socket, attr, denied))
        stack.enter_context(patch.object(socket, "getaddrinfo", denied))
        stack.enter_context(patch.object(socket, "create_connection", denied))
        yield
        denied.assert_not_called()


class ObstacleWaitTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        src = Path(__file__).resolve().parents[1] / "backend"
        (root / "backend").mkdir()
        (root / "frontend").mkdir()
        entry = root / "backend/main.py"
        shutil.copyfile(src / "main.py", entry)
        spec = importlib.util.spec_from_file_location("obstacle_wait_test_server", entry)
        cls.m = importlib.util.module_from_spec(spec)
        with offline(), patch.object(sys, "path", [str(src), *sys.path]), patch.dict(
                os.environ, MYAPP_ACCESS_DB=str(root / "access.db"), MYAPP_PUBLIC_MODE="0",
                MYAPP_LOCAL_AUTH="0", MYAPP_WATER_PRELOAD="0", ROBOT_HOST="mock.invalid",
                ROBOT_PERCEPTION_HOST="mock.invalid", ROBOT_PORT="0"):
            spec.loader.exec_module(cls.m)

    async def asyncSetUp(self):
        m = self.m
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(offline())
        guard = m.x30_navigation_guard
        self.now = 30.
        stack.enter_context(patch.object(guard, "time", SimpleNamespace(monotonic=lambda: self.now)))
        # Never enter Monitor's hardware context. Feed its real latch and freshness logic.
        self.monitor = guard.Monitor("mock.invalid", 0, "mock.invalid")
        for i in range(9):
            for name, value in dict(brake=1, velocity=2, stop_time=1., path=False,
                                    body=10.+i/10, map=10.+i/10).items():
                self.monitor.record(name, value)
        stack.enter_context(patch.object(m, "_robot_stop_epoch", 0))
        self.request = SimpleNamespace(scope={"robot_stop_epoch": m._robot_stop_epoch},
                                       is_disconnected=AsyncMock(return_value=False))
        self.finish = threading.Event()
        self.checked = asyncio.Event()
        self.reply = {"ErrorCode": "0", "ErrorStatus": "8960"}
        self.items = dict(MapID=0, PosX=1, PosY=1, PosZ=0, Yaw=0, Speed=0, Location=0,
                          ControlMode=1, Electricity=80, MotionState=3, MotorState=0,
                          ChargeState=0, OnDockState=0)
        self.send = Mock(side_effect=self.send_goal)
        self.query = AsyncMock(side_effect=self.read_status)
        self.cancel = AsyncMock(return_value={"ok": True, "sent": True, "stopped": True})
        stack.enter_context(patch.object(m.x30_nav_client, "send_nav_goal", self.send))
        stack.enter_context(patch.object(m, "_query_status_for_api", self.query))
        stack.enter_context(patch.object(m, "_cancel_active_nav", self.cancel))

    def send_goal(self, target, *args, before_send):
        before_send()
        self.monitor.record("path", True)
        if not self.finish.wait(timeout=4):
            raise AssertionError("test did not release 1003")
        return {"items": self.reply, **self.m.x30_nav_client.parse_nav_result(self.reply)}

    async def read_status(self, timeout):
        snapshot = self.items.copy()
        self.checked.set()
        return {"items": snapshot, "summary": self.m.x30_nav_client.summarize_robot_status(snapshot)}

    async def start(self):
        target = dict(MapID=0, PosX=2, PosY=1, PosZ=0, AngleYaw=0)
        self.goal = asyncio.create_task(self.m._watch_goal(target, self.request, self.monitor))
        self.addAsyncCleanup(self.release)
        await asyncio.wait_for(self.checked.wait(), 1.5)
        self.assertTrue(self.request.scope.get("nav_dispatch_started"))

    async def release(self):
        self.finish.set()
        await asyncio.gather(self.goal, return_exceptions=True)
        self.send.assert_called_once()
        self.assertFalse(self.m._nav_sending)
        self.assertIsNone(self.m._nav_handoff)

    async def expect_cancel(self):
        with self.assertRaises(ValueError):
            await asyncio.wait_for(self.goal, 1.5)
        self.cancel.assert_awaited_once()
        self.assertTrue(self.request.scope.get("nav_stop_confirmed"))

    async def test_stopped_robot_keeps_same_goal_until_two_clear_samples(self):
        self.items["Speed"] = -.049
        await self.start()
        self.checked.clear()
        self.monitor.record("path", False)
        await asyncio.wait_for(self.checked.wait(), 1.5)
        self.assertFalse(self.goal.done())
        self.assertEqual(self.m._nav_handoff["phase"], "obstacle")
        self.assertIs(self.monitor.report()["pathObstacle"], True)
        self.monitor.record("path", False)

        async def wait_for_clear():
            while self.m._nav_handoff is not None:
                await asyncio.sleep(.005)

        await asyncio.wait_for(wait_for_clear(), 1.5)
        self.assertFalse(self.goal.done())
        self.finish.set()
        result = await asyncio.wait_for(self.goal, 1.5)
        self.assertTrue(result["ok"])
        self.cancel.assert_not_awaited()

    async def test_success_while_alarm_latched_cannot_continue_route(self):
        await self.start()
        self.monitor.record("path", False)
        self.finish.set()
        with self.assertRaises(ValueError):
            await asyncio.wait_for(self.goal, 1.5)
        self.cancel.assert_not_awaited()

    async def test_native_cancel_is_terminal_without_another_cancel(self):
        self.reply = {"Result": "3"}
        await self.start()
        self.finish.set()
        result = await asyncio.wait_for(self.goal, 1.5)
        self.assertEqual(result["outcome"], "cancelled")
        self.assertFalse(result["ok"])
        self.cancel.assert_not_awaited()

    async def test_success_before_status_timeout_does_not_send_late_cancel(self):
        original = asyncio.to_thread

        async def tracked(fn, *args, **kwargs):
            if fn is self.send:
                self.worker = asyncio.current_task()
            return await original(fn, *args, **kwargs)

        async def late_status(timeout):
            self.checked.set()
            self.finish.set()
            # Make the 1003 terminal reply win the race deterministically.
            await asyncio.shield(self.worker)
            raise TimeoutError("late status")

        self.query.side_effect = late_status
        with patch.object(asyncio, "to_thread", tracked):
            await self.start()
            with self.assertRaises(ValueError):
                await asyncio.wait_for(self.goal, 1.5)
        self.cancel.assert_not_awaited()
        self.assertTrue(self.request.scope.get("nav_result_received"))

    async def test_negative_speed_at_limit_is_motion(self):
        self.items["Speed"] = -.05
        await self.start()
        await self.expect_cancel()

    async def test_motion_after_stopped_sample_cancels_same_goal(self):
        await self.start()
        self.items["Speed"] = .12
        await self.expect_cancel()
        self.assertGreaterEqual(self.query.await_count, 2)

    async def test_missing_speed_is_not_stationary(self):
        del self.items["Speed"]
        await self.start()
        await self.expect_cancel()

    async def test_localization_lost_during_alarm(self):
        self.items["Location"] = 1
        await self.start()
        await self.expect_cancel()

    async def test_lost_native_control_during_hold(self):
        await self.start()
        self.monitor.record("velocity", 1)
        await self.expect_cancel()

    async def test_feedback_expired_during_hold(self):
        await self.start()
        self.now += self.m.x30_navigation_guard.MAX_AGE + .01
        await self.expect_cancel()

    async def test_status_query_stalls_during_hold(self):
        async def stalled(timeout):
            self.checked.set()
            await asyncio.Future()

        self.query.side_effect = stalled
        await self.start()
        await self.expect_cancel()

    async def test_hold_cannot_extend_original_deadline(self):
        await self.start()
        with patch.object(self.m, "time", SimpleNamespace(monotonic=lambda: float("inf"))):
            await self.expect_cancel()

    async def test_disconnected_operator_during_hold(self):
        await self.start()
        self.request.is_disconnected.return_value = True
        await self.expect_cancel()

    async def test_manual_stop_owns_cancellation(self):
        await self.start()
        self.m._robot_stop_epoch += 1
        with self.assertRaises(ValueError):
            await asyncio.wait_for(self.goal, 1.5)
        self.cancel.assert_not_awaited()
