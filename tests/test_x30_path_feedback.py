"""Deterministic 2002 timing and failure cases using simulated feedback."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree.ElementTree import ParseError

from backend import x30_navigation_guard as guard


class PathFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.
        self.monitor = guard.Monitor("mock.invalid", 0, "mock.invalid")
        clock = patch.object(guard, "time", SimpleNamespace(monotonic=lambda: self.now))
        clock.start()
        self.addCleanup(clock.stop)
        query = patch.object(guard.x30_nav_client, "query_obstacle")
        self.query = query.start()
        self.addCleanup(query.stop)
        for name in ("send_nav_goal", "cancel_navigation", "send_motion_control"):
            cmd = patch.object(guard.x30_nav_client, name)
            control = cmd.start()
            self.addCleanup(cmd.stop)
            self.addCleanup(control.assert_not_called)

    def warm(self, armed=True):
        for n in range(9):
            for source, value in (("brake", 1), ("velocity", 2), ("stop_time", 1.),
                                  ("body", n/10), ("map", n/10), ("path", False)):
                self.monitor.record(source, value)
        if armed:
            self.monitor.arm()

    def test_short_transient_recovers_in_same_freshness_window(self):
        self.warm()
        self.now = .15
        calls = []

        def reply(host, port, timeout):
            self.assertTrue(guard._PATH_IO.locked())
            self.assertLessEqual(self.now + timeout, guard.MAX_AGE)
            calls.append(timeout)
            if len(calls) == 1:
                self.now += timeout
                raise TimeoutError("one delayed reply")
            self.now += .025
            return False

        self.query.side_effect = reply
        self.assertTrue(self.monitor._poll_path(self.now))
        self.assertEqual(len(calls), 2)
        self.assertAlmostEqual(calls[0] + calls[1], .40)
        self.assertEqual(self.monitor.samples["path"].count, 10)
        self.monitor.arm()
        info = self.monitor.report()["pathFeedback"]
        self.assertEqual((info["source"], info["attempts"], info["retries"]), ("X30/2002", 2, 1))
        self.assertEqual((info["intervalMs"], info["elapsedMs"], info["ageMs"]), (475., 325., 0.))
        self.assertEqual(info["errorType"], "TimeoutError")

    def test_late_retry_cannot_revalidate_previous_reading(self):
        self.warm()
        self.now = .18
        prev = self.monitor.samples["path"]

        def reply(host, port, timeout):
            if self.query.call_count == 1:
                self.now += .04
                raise ConnectionResetError()
            self.assertAlmostEqual(timeout, .33)
            self.now = .551
            return False

        self.query.side_effect = reply
        self.assertFalse(self.monitor._poll_path(self.now))
        self.assertIs(self.monitor.samples["path"], prev)
        report = self.monitor.report()
        self.assertEqual((report["faultSource"], report["faultKind"]), ("path", "feedback_gap"))
        self.assertFalse(report["perceptionReady"])
        self.assertIsNone(report["pathObstacle"])
        with self.assertRaises(ValueError):
            self.monitor.arm()

    def test_absolute_deadline_during_blocked_read_and_after_return(self):
        self.warm()

        def reply(host, port, timeout):
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, .5)
            self.now = .501
            info = self.monitor.report()
            self.assertIs(info["pathFeedback"]["pending"], True)
            self.assertEqual(info["pathFeedback"]["elapsedMs"], 501.)
            self.assertEqual(info["faultKind"], "deadline")
            return False

        self.query.side_effect = reply
        self.assertFalse(self.monitor._poll_path(self.now))
        self.assertEqual(self.query.call_count, 1)
        self.assertEqual(self.monitor.samples["path"].count, 9)
        self.assertEqual(self.monitor.report()["faultKind"], "deadline")

    def test_reader_does_not_issue_a_stale_request(self):
        self.warm()
        self.now = guard.MAX_AGE + .01
        self.monitor._reader("path")
        self.query.assert_not_called()
        self.assertEqual(self.monitor.report()["faultKind"], "feedback_gap")

    def test_busy_local_reader_cannot_start_a_second_request(self):
        with patch.object(guard, "_PATH_IO") as gate:
            gate.acquire.return_value = False
            self.monitor._reader("path")
        self.assertEqual(self.monitor.report()["faultKind"], "local_busy")
        self.query.assert_not_called()

    def test_alarm_or_invalid_reply_never_retried(self):
        for value, kind in [(True, None), (0, "invalid"), (None, "invalid"),
                            (ValueError(), "invalid"), (ParseError(), "invalid"),
                            (ConnectionError("short response"), "read_error"),
                            (RuntimeError(), "read_error")]:
            with self.subTest(value=value):
                m = guard.Monitor("mock.invalid", 0, "mock.invalid")
                self.query.reset_mock()
                self.query.side_effect = [value, False]
                m._reader("path")
                self.query.assert_called_once()
                self.assertEqual(m.report()["faultKind"], kind)
                self.assertIs(m.path_alarm, value is True)
                with self.assertRaises(ValueError):
                    m.arm()

    def test_exactly_one_retry_and_alarming_retry_is_latched(self):
        for second in (True, TimeoutError(), ConnectionResetError()):
            with self.subTest(second=second):
                m = guard.Monitor("mock.invalid", 0, "mock.invalid")
                self.query.reset_mock()
                self.query.side_effect = [TimeoutError(), second, False]
                m._reader("path")
                self.assertEqual(self.query.call_count, 2)
                info = m.report()
                if second is True:
                    self.assertIs(info["pathObstacle"], True)
                else:
                    self.assertEqual(info["faultKind"], "timeout" if isinstance(second, TimeoutError) else "read_error")
                with self.assertRaises(ValueError):
                    m.arm()

    def test_cancellation_or_expiration_during_error_stops_retry(self):
        for cancelled in (True, False):
            with self.subTest(cancelled=cancelled):
                m = guard.Monitor("mock.invalid", 0, "mock.invalid")
                self.query.reset_mock()
                def fail(host, port, timeout):
                    if cancelled:
                        m.stop.set()
                    else:
                        self.now += .501
                    raise TimeoutError()
                self.query.side_effect = fail
                m._reader("path")
                self.query.assert_called_once()
                self.assertFalse(m.report()["perceptionReady"])
                self.assertNotIn("path", m.samples)

    def test_start_to_start_schedule_accounts_for_request_duration(self):
        def reply(*args, **kwargs):
            self.now += .05
            return self.query.call_count == 2

        self.query.side_effect = reply
        with patch.object(self.monitor.stop, "wait") as wait:
            self.monitor._reader("path")
        wait.assert_called_once()
        self.assertAlmostEqual(wait.call_args.args[0], guard.PATH_PERIOD - .05)
        self.assertLess(guard.PATH_PERIOD, .2)
        self.assertTrue(self.monitor.path_alarm)

    def test_late_alarm_stays_visible_even_after_a_retry_timeout(self):
        self.warm()
        def reply(*args, **kwargs):
            if self.query.call_count == 1:
                self.now = .2
                raise TimeoutError()
            self.now = .501
            return True

        self.query.side_effect = reply
        self.assertFalse(self.monitor._poll_path(self.now))
        report = self.monitor.report()
        self.assertIs(report["pathObstacle"], True)
        self.assertEqual(report["faultKind"], "deadline")
        with self.assertRaisesRegex(ValueError, "规划路径"):
            self.monitor.arm()

    def test_expired_feedback_in_last_stationary_check_prevents_dispatch(self):
        self.warm()
        async def verify():
            self.now = guard.MAX_AGE
            self.monitor._reader("path")

        state = asyncio.run(self.monitor.prepare_for_dispatch(verify, lambda: False))
        self.assertTrue(state["reason"])
        self.assertEqual(state["faultKind"], "feedback_gap")
        with self.assertRaises(ValueError):
            self.monitor.arm()
        self.query.assert_not_called()

    def test_invalid_response_during_recheck_does_not_reuse_the_previous_clear(self):
        self.warm()
        prev = self.monitor.samples["path"]
        self.query.side_effect = [ConnectionAbortedError(), ParseError("malformed"), False]
        self.assertFalse(self.monitor._poll_path(self.now))
        self.assertEqual(self.query.call_count, 2)
        self.assertIs(self.monitor.samples["path"], prev)
        self.assertEqual(self.monitor.report()["faultKind"], "invalid")
        with self.assertRaises(ValueError):
            self.monitor.require_clear()

    def test_preflight_alarm_cannot_be_cleared_by_following_reads(self):
        self.warm(armed=False)
        m = self.monitor
        m.record("path", True)
        with self.assertRaisesRegex(ValueError, "规划路径"):
            m.arm()
        for _ in range(3):
            m.record("path", False)
        info = m.report()
        self.assertIs(info["pathBlockedNow"], False)
        self.assertIs(info["pathObstacle"], True)
        self.assertEqual(info["pathAlarmSeq"], 1)
        with self.assertRaisesRegex(ValueError, "规划路径"):
            m.arm()
        self.assertFalse(m._poll_path(self.now))
        self.query.assert_not_called()

    def test_in_flight_reader_keeps_polling_and_requires_two_new_clears(self):
        self.warm()
        m = self.monitor
        self.query.side_effect = [True, True, False, True, False, False]
        # Inspect between polls, without sleeping or letting the reader send
        # commands. The normal post-read wait ends the simulated subscription.
        reports = []

        def wait(_):
            reports.append(m.report())
            if len(reports) == 6:
                m.stop.set()

        with patch.object(m.stop, "wait", side_effect=wait):
            m._reader("path")
        self.assertEqual(self.query.call_count, 6)
        self.assertEqual([r["pathSampleSeq"] for r in reports], list(range(10, 16)))
        self.assertEqual([r["pathBlockedNow"] for r in reports], [True, True, False, True, False, False])
        self.assertEqual([r["pathObstacle"] for r in reports], [True, True, True, True, True, False])
        self.assertEqual([r["pathClearCount"] for r in reports], [0, 0, 1, 0, 1, 2])
        self.assertEqual([r["pathAlarmSeq"] for r in reports], [1, 1, 1, 2, 2, 2])
        self.assertEqual(reports[-1]["reason"], "")
        self.assertIsNone(m.report()["pathBlockedNow"])

    def test_reports_cannot_manufacture_a_clear_or_hide_an_event(self):
        self.warm()
        m = self.monitor
        m.record("path", True)
        m.record("path", False)
        for _ in range(5):
            self.assertEqual(m.report()["pathClearCount"], 1)
            with self.assertRaisesRegex(ValueError, "规划路径"):
                asyncio.run(m.verify_motion())
        m.record("path", False)
        asyncio.run(m.verify_motion())
        seq = m.report()["pathAlarmSeq"]
        for value in [True, False, False]:
            m.record("path", value)
        self.assertIs(m.report()["pathObstacle"], False)
        self.assertEqual(m.report()["pathAlarmSeq"], seq + 1)

    def test_fault_stays_latched_through_a_would_be_recovery(self):
        for fault in ("invalid", "mode", "stale"):
            with self.subTest(fault=fault):
                self.monitor = guard.Monitor("mock.invalid", 0, "mock.invalid")
                self.warm()
                m = self.monitor
                m.record("path", True)
                m.record("path", False)
                if fault == "invalid":
                    m.record("path", 0)
                elif fault == "mode":
                    m.record("velocity", 1)
                else:
                    self.now += guard.MAX_AGE
                for _ in range(3):
                    m.record("path", False)
                info = m.report()
                self.assertTrue(info["faultKind"])
                self.assertIsNone(info["pathBlockedNow"])
                self.assertEqual(info["pathClearCount"], 0)
                self.assertIs(info["pathObstacle"], True)
                self.assertFalse(info["perceptionReady"])
                with self.assertRaises(ValueError):
                    asyncio.run(m.verify_motion())

    def test_transient_then_one_fresh_clear_counts_only_once(self):
        self.warm()
        m = self.monitor
        self.query.side_effect = [True, TimeoutError(), False, False]
        self.assertTrue(m._poll_path(self.now))
        self.assertTrue(m._poll_path(self.now))
        self.assertIs(m.report()["pathObstacle"], True)
        self.assertEqual(m.report()["pathClearCount"], 1)
        self.assertTrue(m._poll_path(self.now))
        self.assertIs(m.report()["pathObstacle"], False)
        self.assertEqual(m.report()["pathClearCount"], 2)
