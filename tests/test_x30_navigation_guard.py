"""Offline checks for factory safety telemetry and navigation handoff."""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from backend import x30_navigation_guard as guard


def feed(m, n, mode=1):
    for key, value in dict(brake=mode, velocity=2, stop_time=1., path=False,
                           body=30.+n/10, map=30.+n/10).items():
        m.record(key, value)


def warm(mode=1):
    monitor = guard.Monitor("mock.invalid", 0, "mock.invalid")
    for i in range(9):
        feed(monitor, i, mode)
    return monitor


class FactoryMonitorTests(unittest.TestCase):
    def test_fresh_reports_in_both_native_modes(self):
        for mode in (1, 2):
            m = warm(mode)
            m.arm()
            report = m.report()
            self.assertEqual(report["safetySource"], "x30")
            self.assertEqual(report["brakeMode"], mode)
            self.assertEqual(report["stopTime"], 1.)
            self.assertEqual(report["velocitySource"], 2)
            self.assertIs(report["pathObstacle"], False)
            self.assertIs(report["perceptionReady"], True)
            self.assertNotIn("bodyConflictXYZ", report)

    def test_ignores_coordinates_in_both_heartbeat_streams(self):
        # Recorded one-frame returns, with valid timestamps and no X30 alert.
        for channel, points in [('body', ((.38,.30,-.373),(-.50,.30,-.305))),
                                ('map', ((-.477,.032),(.423,.051)))]:
            m = warm()
            stamps = iter((30.9, 31.0))
            with patch.object(guard, "CloudStream") as stream:
                reader = stream.return_value.__enter__.return_value
                reader.read.side_effect = lambda: (next(stamps), points)
                with patch.object(m.stop, "is_set", side_effect=[False, False, True]):
                    m._reader(channel)
            self.assertEqual(m.samples[channel].count, 11)
            m.require_clear()

    def test_missing_feedback_never_approves(self):
        for missing in guard.LABELS:
            m = warm()
            del m.samples[missing]
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                m.arm()
        with self.assertRaises(ValueError):
            with guard.Monitor("mock.invalid", 0, ""):
                self.fail("unpaired host")

    def test_fault_and_alarm_latch_despite_new_messages(self):
        for source, value in (('path', True), ('path', None), ('path', 0), ('brake', 0),
                              ('brake', True), ('velocity', 1), ('stop_time', 0),
                              ('stop_time', float("nan")), ('map', 30.8), ('body', 31.5)):
            with self.subTest(source=source, value=value):
                m = warm()
                m.arm()
                m.record(source, value)
                feed(m, 9)
                with self.assertRaises(ValueError):
                    asyncio.run(m.verify_motion())
                if source == 'path' and value is True:
                    self.assertTrue(m.report()["pathObstacle"])
                else:
                    self.assertFalse(m.report()["perceptionReady"])

    def test_sensor_time_skew_stale_and_shutdown(self):
        m = warm()
        m.record("body", 31.3)
        with self.assertRaisesRegex(ValueError, "时间不一致"):
            m.arm()
        clock = SimpleNamespace(monotonic=lambda: 1.)
        with patch.object(guard, "time", clock):
            m = warm()
            clock.monotonic = lambda: 1. + guard.MAX_AGE + .01
            with self.assertRaisesRegex(ValueError, "超时"):
                m.arm()
        m = warm()
        m.stop.set()
        with self.assertRaises(ValueError):
            m.arm()

    def test_alarm_or_manual_cancel_at_final_check(self):
        m = warm()
        verify = AsyncMock(side_effect=lambda: m.record("path", True))
        info = asyncio.run(m.prepare_for_dispatch(verify, lambda: False))
        self.assertTrue(info["obstacle"])
        with self.assertRaises(ValueError):
            m.arm()
        m = warm()
        verify = AsyncMock()
        with self.assertRaisesRegex(ValueError, "取消"):
            asyncio.run(m.prepare_for_dispatch(verify, lambda: True))
        verify.assert_not_awaited()

    def test_no_approval_after_network_loss(self):
        m = warm()
        with patch.object(guard, "SafetyFeedbackStream", side_effect=TimeoutError("offline")):
            m._reader("brake")
        with self.assertRaisesRegex(ValueError, "不可用"):
            m.arm()
