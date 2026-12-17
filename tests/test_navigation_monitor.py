"""Offline only. Synthetic X30 feedback and an in-memory map, no robot endpoints."""
import asyncio
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from backend import navigation_monitor as nm
from backend import x30_nav_client as nav
from backend.route_control import Step


class MonitorTests(unittest.TestCase):
    def test_inspect_saved_stops_counts_frames_not_voxels_and_keeps_order(self):
        a = dict(id=10, posX=-.4773, posY=.0316)
        b = dict(id=11, posX=.423, posY=.0507)
        sample = nm.StopSamples([a, b, a])
        for _ in range(8):
            sample.observe([(.7, .6), (.8, .55), (.8, .55)])
        self.assertIn("error", sample.snapshot())
        sample.observe([(-.9, -.45)])
        info = sample.snapshot()
        self.assertEqual(info["frames"], 9)
        self.assertEqual([p["hits"] for p in info["points"]], [1, 8, 1])
        self.assertEqual([p["id"] for p in info["points"]], [10, 11, 10])
        self.assertAlmostEqual(info["points"][0]["nearestM"], .641, places=3)
        self.assertEqual(info["points"][1]["obstacleX"], .7)

    def test_readonly_inspection_does_not_set_hazard_or_approve_motion(self):
        m = nm.Monitor("mock.invalid", 0, inspect_points=[dict(posX=0., posY=0.)])
        for _ in range(9):
            m.inspection.observe([(nm.TURN_RADIUS, 0.)])
        self.assertEqual(m.inspection.snapshot()["points"][0]["hits"], 9)
        self.assertFalse(m.hazard)
        with self.assertRaises(ValueError):
            m.require_clear()

    def test_static_guard_checks_untrusted_target_and_later_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            floor = dict(origin=[0, 0], image="map.png", width=60, height=60, resolution=.1)
            im = Image.new("L", (60, 60), 255)
            im.putpixel((43, 29), 0)
            im.save(Path(folder) / floor["image"])
            safe = {"PosX": 2, "PosY": 3}
            nm.check_targets(floor, safe, None, folder)
            with self.assertRaisesRegex(ValueError, "目标点"):
                nm.check_targets(floor, dict(safe, PosX=4), None, folder)
            plan = Step((), 0, ((1, 2, 3, 0, 0), (2, 4, 3, 0, 0)))
            with self.assertRaisesRegex(ValueError, "第 2 步"):
                nm.check_targets(floor, safe, plan, folder)

    def test_2002_explicit_feedback_only(self):
        for fields, expected in (({"ObsState": 0}, False), ({"ObsState": 1}, True),
                                 ({"ObsState": 0, "ErrorCode": 1}, None),
                                 ({"ObsState": 42}, None), ({}, None)):
            with self.subTest(fields=fields), patch.object(nav, "send_xml_request",
                    return_value=nav.build_request_xml(2002, items=fields)):
                if expected is None:
                    with self.assertRaises(ValueError):
                        nav.query_obstacle()
                else:
                    self.assertIs(nav.query_obstacle(), expected)

    @staticmethod
    def frame(monitor, stamp, *, body=((1.5, 0., 0.),), grid=((4., 4.),), path=""):
        monitor.record_body(stamp, body)
        monitor.record_map(stamp, grid)
        monitor._record("path", None, None, path)

    def warmed(self, target=None):
        m = nm.Monitor("mock.invalid", 0, target)
        for i in range(9):
            self.frame(m, 30 + i / 10)
        m.require_clear()
        return m

    def test_no_data_stale_frozen_and_desynchronized_block(self):
        with self.assertRaises(ValueError):
            nm.Monitor("mock.invalid", 0).require_clear()
        monitor = self.warmed()
        now = nm.time.monotonic()
        with patch.object(nm.time, "monotonic", return_value=now+1), self.assertRaises(ValueError):
            monitor.require_clear()
        for stamp in (30.8, 31.3):
            monitor = self.warmed()
            monitor._record("map", stamp, 1.0, "")
            with self.assertRaises(ValueError):
                monitor.require_clear()

    def test_disconnected_reader_cannot_unlock(self):
        monitor = self.warmed()
        with patch.object(nm, "CloudStream", side_effect=TimeoutError("mock")):
            monitor._reader("body")
        result = asyncio.run(monitor.prepare())
        self.assertFalse(result["perceptionReady"])
        with self.assertRaises(ValueError):
            monitor.require_clear()

    def test_original_route_reading_before_and_after_dispatch(self):
        for x, y, distance in ((-.477308, .031560, .603), (.422921, .050713, .549)):
            target = dict(PosX=x, PosY=y, AngleYaw=0.)
            with self.subTest(target=target):
                m = nm.Monitor("mock.invalid", 0, target)
                for i in range(9):
                    self.frame(m, 30+i/10, grid=((0., .4),))
                info = asyncio.run(m.prepare())
                self.assertFalse(info["obstacle"])
                self.assertEqual(info["nearestTargetM"], distance)
                self.assertIn(f"{distance:.3f}", info["warning"])
                self.assertEqual(info["reason"], "")
                m.arm()
                for i in range(10):
                    self.frame(m, 30.9+i/10, grid=((0., .4),))
                    asyncio.run(m.verify_motion())
                self.frame(m, 31.9)
                self.assertEqual(m.report()["warning"], "")

    def test_same_range_different_bearing_and_goal_yaw(self):
        # A 60.3 cm lateral reading and a 60.3 cm reading behind the robot
        # have very different implications for this asymmetric footprint.
        p = (2., 3.603)
        for yaw, blocked in ((0., False), (math.pi/2, False), (-math.pi/2, True)):
            with self.subTest(yaw=yaw):
                monitor = self.warmed(dict(PosX=2., PosY=3., AngleYaw=yaw))
                if blocked:
                    # A single transient hit does not latch until confirmed consecutively.
                    monitor.record_map(30.9, (p,))
                    self.assertIsNone(monitor.report()["obstacle"])
                    monitor.record_map(31.0, (p,))
                    monitor.record_map(31.1, (p,))
                else:
                    for i in range(nm.TARGET_CONFIRM_FRAMES):
                        monitor.record_map(30.9 + i / 10, (p,))
                info = monitor.report()
                self.assertEqual(info["nearestTargetM"], .603)
                self.assertEqual(info["obstacle"], blocked)
                if blocked:
                    self.assertEqual(info["targetConflictXY"], p)
                    with self.assertRaisesRegex(ValueError, "目标"):
                        monitor.arm()
                else:
                    monitor.arm()

    def test_invalid_goal_pose_or_missing_data_does_not_look_clear(self):
        with self.assertRaises(ValueError):
            nm.Monitor("mock.invalid", 0, dict(PosX=0., PosY=0., AngleYaw=math.nan))
        for points in ((), ((math.nan, .4),)):
            with self.assertRaises(ValueError):
                nm.footprint_reading(points)

    def test_measurement_near_a_different_stop_never_releases_a_blocked_goal(self):
        m = self.warmed(dict(PosX=2., PosY=3., AngleYaw=0.))
        near = (2., 3.35)
        overlap = (1.41, 3.25)
        m.arm()
        # Single-frame glitch clears without cancelling in-flight ObsMode=0 motion.
        self.frame(m, 30.9, grid=(near, overlap))
        asyncio.run(m.verify_motion())
        self.frame(m, 31.0, grid=(near,))
        self.assertIsNone(m.report()["targetConflictXY"])
        for i in range(nm.TARGET_CONFIRM_FRAMES):
            self.frame(m, 31.1 + i / 10, grid=(near, overlap))
        self.frame(m, 31.4)
        with self.assertRaisesRegex(ValueError, "轮廓"):
            asyncio.run(m.verify_motion())
        self.assertEqual(m.report()["targetConflictXY"], overlap)

    def test_closer_low_point_does_not_hide_body_conflict(self):
        outside = (0., .35, -.44)
        interior_low = (0., .05, -.39)
        hazard = (-.46, -.22, .068)
        m = self.warmed()
        for i in range(nm.BODY_CONFIRM_FRAMES):
            m.record_body(30.9 + i / 10, (outside, interior_low, hazard, (-.5, -.24, .085)))
        info = m.report()
        self.assertEqual(info["nearestBodyXYZ"], interior_low)
        self.assertEqual(info["bodyConflictXYZ"], hazard)
        self.assertIn("右后方", info["reason"])
        self.assertTrue(info["obstacle"])
        with self.assertRaises(ValueError):
            m.arm()

    def test_body_outside_side_rear_and_low_points_do_not_latch(self):
        for point in ((-.663, 0., .5), (-.603, 0., .03), (.46, .46, .1), (.46, .28, .08),
                      (.5, -.18, -.372), (0., .603, .2), (.36, .31, .08), (.25, -.31, -.44),
                      (-.50, .30, -.333), (.42, .30, -.433)):
            with self.subTest(point=point):
                monitor = self.warmed()
                for i in range(10):
                    self.frame(monitor, 30.9+i/10, body=(point, point))
                    monitor.require_clear()
                    if i == 0:
                        monitor.arm()
                    asyncio.run(monitor.verify_motion())
                self.assertIn('机身', monitor.report()['warning'])
                self.frame(monitor, 31.9)
                self.assertEqual(monitor.report()['warning'], "")

    def test_body_and_leg_protection_with_consecutive_confirmation(self):
        # Transient spikes (< required frames) reset on a clean frame and never cancel ObsMode=0.
        for points, limit in (
            ((-.49, .15, .08), nm.BODY_CONFIRM_FRAMES),
            ((.38, .22, .08), nm.BODY_CONFIRM_FRAMES),
            ((-.49, .15, -.345), nm.LOW_CONFIRM_FRAMES),
            ((0., 0., -.39), nm.LOW_CONFIRM_FRAMES),
        ):
            with self.subTest(points=points, limit=limit):
                monitor = self.warmed()
                monitor.arm()
                for i in range(limit - 1):
                    self.frame(monitor, 30.9 + i / 10, body=(points,))
                    asyncio.run(monitor.verify_motion())
                    self.assertFalse(monitor.report()["obstacle"])
                # Clean frame resets streak cleanly.
                self.frame(monitor, 30.9 + (limit - 1) / 10)
                asyncio.run(monitor.verify_motion())
                self.assertIsNone(monitor.report()["bodyConflictXYZ"])
                # Consecutive frames confirm genuine interior conflict.
                base = 31.0 + limit / 10
                for i in range(limit):
                    self.frame(monitor, base + i / 10, body=(points,))
                with self.assertRaisesRegex(ValueError, "轮廓"):
                    asyncio.run(monitor.verify_motion())

    def test_2002_alarm_is_independent_and_latched(self):
        m = self.warmed()
        m.arm()
        def obstacle(*args, **kwargs):
            m.stop.set()
            return True
        with patch.object(nav, "query_obstacle", obstacle):
            m._reader("path")
        self.frame(m, 30.9)
        self.assertTrue(m.report()["obstacle"])
        with self.assertRaisesRegex(ValueError, "规划路径"):
            m.require_clear()

    def test_advisory_does_not_mask_a_gap_or_frozen_clock(self):
        for source in ("map", "body", "path"):
            m = self.warmed(dict(PosX=0., PosY=0., AngleYaw=0.))
            self.frame(m, 30.9, body=((0., .603, .2),), grid=((0., .603),))
            m.arm()
            if source == "path":
                with patch.object(nm.time, "monotonic", return_value=nm.time.monotonic()+1):
                    m._record("path", None, None, "")
            else:
                m._record(source, 30.9, 1.05, "")
            with self.assertRaisesRegex(ValueError, "中断|超时|异常"):
                asyncio.run(m.verify_motion())

    def test_live_warnings_expire_and_do_not_change_a_stop(self):
        m = self.warmed(dict(PosX=0., PosY=0., AngleYaw=0.))
        m.arm()
        for i, d in enumerate((.798, .747, .696, .68, .603, .549, .8)):
            self.frame(m, 30.9+i/10, body=((0., d, .2),), grid=((0., d),))
            asyncio.run(m.verify_motion())
            self.assertEqual(bool(m.report()["warning"]), d < nm.WARNING_RADIUS)
        m.stop.set()
        with self.assertRaisesRegex(ValueError, "停止"):
            asyncio.run(m.verify_motion())
