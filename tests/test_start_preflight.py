"""Offline dispatch checks with a simulated 10 Hz body and local map."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend import navigation_monitor as nm


CLEAR = (1.4, 0., 0.)
LOW = (.5, -.18, -.372)
LEG = (.36, .22, .08)
# Map 110, P1. Tests of the final footprint do not model clearance in a turn.
TARGET = {"PosX": -.4773083365, "PosY": .0315596431, "AngleYaw": 0.}
VOXEL = (0., .40)  # 0.603 m from P1
CLEAR_MAP = (2., 1.)


class StartPreflightTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Never enter the monitor context or start ROS/TCP reader threads.
        self.m = nm.Monitor("mock.invalid", 0, TARGET)
        self.now = 0.
        self.next_point = CLEAR
        self.next_voxel = CLEAR_MAP
        self.cancelled = False
        self.verify = AsyncMock()
        # Replace the module bindings only, leaving the event loop clock intact.
        clock = patch.object(nm, "time", SimpleNamespace(monotonic=lambda: self.now))
        ticks = patch.object(nm, "asyncio", SimpleNamespace(sleep=self.next_frame, wait_for=asyncio.wait_for,
                                                            TimeoutError=asyncio.TimeoutError))
        send = patch.object(nm.x30_nav_client, "send_nav_goal")
        for replacement in (clock, ticks, send):
            replacement.start()
            self.addCleanup(replacement.stop)
        self.addCleanup(nm.x30_nav_client.send_nav_goal.assert_not_called)

    def frame(self, point=CLEAR, voxel=CLEAR_MAP, *, path_alarm="", map_offset=0.):
        self.now += .1
        stamp = 30. + self.now
        self.m.pose = (self.now, -.884, .345)
        self.m._record("path", None, None, path_alarm)
        self.m.record_map(stamp + map_offset, (voxel,))
        self.m.record_body(stamp, (point,))

    async def next_frame(self, delay):
        # Resume at the next sensor frame, including simulated scheduling delay.
        self.assertLess(self.now, nm.START_WINDOW + 3., "preflight never terminated")
        self.frame(self.next_point, self.next_voxel)

    async def prepare(self):
        return await self.m.prepare_for_dispatch(self.verify, lambda: self.cancelled)

    async def test_advisories_during_final_read_do_not_repeat_verification(self):
        def read_status():
            self.frame(LOW, VOXEL)
            self.frame(LOW, VOXEL)

        self.verify.side_effect = read_status
        info = await self.prepare()
        self.verify.assert_awaited_once()
        self.assertEqual(info["bodyFrames"], nm.MIN_CLOUD_FRAMES + 2)
        self.assertTrue(info["perceptionReady"])
        self.assertIs(info["obstacle"], False)
        self.assertEqual(info["reason"], "")
        self.assertIn("机身", info["warning"])
        self.assertIn("0.603", info["warning"])
        self.m.arm()

    async def test_continuous_outside_returns_warn_without_waiting_for_empty_frames(self):
        self.next_point = LOW
        self.next_voxel = VOXEL
        info = await self.prepare()
        self.assertEqual(info["bodyFrames"], nm.MIN_CLOUD_FRAMES)
        self.assertEqual(info["nearestBodyXYZ"], LOW)
        self.assertEqual(info["nearestTargetM"], .603)
        self.assertIsNone(info["bodyConflictXYZ"])
        self.assertIsNone(info["targetConflictXY"])
        self.assertIn("机身", info["warning"])
        self.assertIn("目标", info["warning"])
        self.assertEqual(info["reason"], "")
        self.m.arm()
        for _ in range(10):
            self.frame(LOW, VOXEL)
            await self.m.verify_motion()
        self.verify.assert_awaited_once()

    async def test_read_only_check_does_not_arm_with_complete_feedback(self):
        self.next_point = LOW
        self.next_voxel = VOXEL
        info = await self.m.prepare()
        self.assertTrue(info["perceptionReady"])
        self.assertEqual(info["bodyFrames"], nm.MIN_CLOUD_FRAMES)
        self.assertIn("0.603", info["warning"])
        self.verify.assert_not_awaited()
        self.assertFalse(self.m.armed)

    def test_check_includes_stop_observations_after_first_nine_frames(self):
        sample = nm.StopSamples([dict(id=1,posX=0.,posY=0.), dict(id=2,posX=3.,posY=0.)])
        for _ in range(9):
            sample.observe([(5., 0.)])
        early = sample.snapshot()
        sample.observe([(3., 0.), (3.1, 0.)])
        late = sample.snapshot()
        self.assertEqual(early["points"][1]["hits"], 0)
        self.assertEqual(late["frames"], 10)
        self.assertEqual([s["hits"] for s in late["points"]], [0, 1])

    async def test_same_range_inside_rear_of_target_still_blocks(self):
        inside = (TARGET["PosX"] - .603, TARGET["PosY"])
        # One transient glitch followed by clean frames does not reject dispatch.
        self.frame(LOW, inside)
        self.frame()
        info = await self.prepare()
        self.assertFalse(info["obstacle"])
        self.verify.assert_awaited_once()
        # Consecutive occupancy inside the target footprint blocks dispatch.
        m2 = nm.Monitor("mock.invalid", 0, TARGET)
        self.m = m2
        self.verify.reset_mock()
        for _ in range(nm.TARGET_CONFIRM_FRAMES):
            self.frame(LOW, inside)
        info = await self.prepare()
        self.assertEqual(info["nearestTargetM"], .603)
        self.assertEqual(info["targetConflictXY"], inside)
        self.assertTrue(info["obstacle"])
        self.verify.assert_not_awaited()
        with self.assertRaisesRegex(ValueError, "目标"):
            self.m.require_clear()

    async def test_low_return_inside_leg_guard_blocks(self):
        # Old +0.05 flank (y=0.31) no longer triggers interception.
        old_flank = (.36, .31, LOW[2])
        self.next_point = old_flank
        info = await self.prepare()
        self.assertFalse(info["obstacle"])
        self.assertIsNone(info["bodyConflictXYZ"])
        self.verify.assert_awaited_once()
        # Consecutive low points inside the core footprint confirm and block.
        inside = (.36, .22, LOW[2])
        self.m = nm.Monitor("mock.invalid", 0, TARGET)
        self.next_point = CLEAR
        self.verify.reset_mock()
        for _ in range(nm.LOW_CONFIRM_FRAMES):
            self.frame(inside, VOXEL)
        info = await self.prepare()
        self.assertEqual(info["bodyConflictXYZ"], inside)
        self.assertTrue(info["obstacle"])
        self.verify.assert_not_awaited()
        with self.assertRaisesRegex(ValueError, "机身"):
            self.m.require_clear()

    async def test_path_alarm_during_last_read_is_not_masked_by_advisories(self):
        def read_status():
            self.frame(LOW, VOXEL, path_alarm="规划路径报警")
            self.frame()

        self.verify.side_effect = read_status
        info = await self.prepare()
        self.verify.assert_awaited_once()
        self.assertTrue(info["obstacle"])
        self.assertEqual(info["reason"], "规划路径报警")
        with self.assertRaisesRegex(ValueError, "规划路径报警"):
            self.m.require_clear()

    async def test_cancel_during_final_read_blocks_dispatch(self):
        self.verify.side_effect = lambda: setattr(self, "cancelled", True)
        with self.assertRaisesRegex(ValueError, "取消"):
            await self.prepare()
        self.verify.assert_awaited_once()
        self.assertFalse(self.m.armed)

    async def test_final_read_timeout_stays_closed(self):
        self.verify.side_effect = asyncio.TimeoutError()
        with self.assertRaisesRegex(ValueError, "复核超时"):
            await self.prepare()
        self.assertFalse(self.m.armed)

    async def test_obstacle_during_final_read_latches_even_after_clear_frame(self):
        def read_status():
            for _ in range(nm.BODY_CONFIRM_FRAMES):
                self.frame(LEG)
            self.frame()

        self.verify.side_effect = read_status
        info = await self.prepare()
        self.assertTrue(info["obstacle"])
        self.assertEqual(info["nearestBodyXYZ"], LEG)
        self.assertTrue(info["reason"])
        self.verify.assert_awaited_once()
        with self.assertRaises(ValueError):
            self.m.require_clear()

    async def test_cloud_timeout_during_final_read_blocks(self):
        self.verify.side_effect = lambda: setattr(self, "now", self.now + nm.MAX_AGE + .01)
        info = await self.prepare()
        self.verify.assert_awaited_once()
        self.assertFalse(info["perceptionReady"])
        with self.assertRaisesRegex(ValueError, "超时"):
            self.m.require_clear()

    async def test_cloud_skew_blocks_before_final_read(self):
        for _ in range(nm.MIN_CLOUD_FRAMES):
            self.frame(LOW, VOXEL, map_offset=nm.MAX_SKEW + .01)
        info = await self.prepare()
        self.assertFalse(info["perceptionReady"])
        self.verify.assert_not_awaited()
        with self.assertRaisesRegex(ValueError, "时间不一致"):
            self.m.require_clear()

    def test_advisories_do_not_skip_initial_sample_count(self):
        for _ in range(nm.MIN_CLOUD_FRAMES - 1):
            self.frame(LOW, VOXEL)
        info = self.m.report()
        self.assertFalse(info["perceptionReady"])
        self.assertIsNone(info["obstacle"])
        with self.assertRaises(ValueError):
            self.m.require_clear()
        self.frame(LOW, VOXEL)
        self.m.require_clear()
