"""Offline Type 1003 tests with simulated connection and packet timing."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from backend import x30_nav_client as nav


TARGET = dict(MapID=0, PosX=1., PosY=2., PosZ=0., AngleYaw=0.)


class GoalDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.
        self.events = []
        self.budgets = []
        self.connect_delay = self.send_delay = 0.
        self.sock = MagicMock()
        self.sock.__enter__.return_value = self.sock
        self.sock.recv.side_effect = self.recv
        self.sock.sendall.side_effect = self.send
        self.connect = MagicMock(side_effect=self.open_socket)
        clock = SimpleNamespace(monotonic=lambda: self.now, strftime=time.strftime, localtime=time.localtime)
        for mock in (patch.object(nav, "socket", SimpleNamespace(create_connection=self.connect)),
                     patch.object(nav, "time", clock)):
            mock.start()
            self.addCleanup(mock.stop)
        self.reply(1003, Result=1)

    def reply(self, code, **items):
        packet = nav.build_packet(nav.build_request_xml(code, items=items))
        # Network fragments split both the fixed header and XML payload.
        self.parts = iter((packet[:4], packet[4:16], packet[16:23], packet[23:]))
        self.delays = iter((.125, .125, .125, .125))

    def open_socket(self, address, timeout):
        self.events.append("connect")
        self.now += self.connect_delay
        return self.sock

    def send(self, packet):
        self.events.append("send")
        self.now += self.send_delay

    def recv(self, count):
        self.events.append("recv")
        self.budgets.append(self.sock.settimeout.call_args.args[0])
        self.now += next(self.delays)
        data = next(self.parts)
        self.assertLessEqual(len(data), count)
        return data

    def check(self):
        self.events.append("before_send")

    def test_goal_spends_one_budget_across_header_and_payload(self):
        self.connect_delay = self.send_delay = .125
        result = nav.send_nav_goal(TARGET, "mock.invalid", 123, 1., before_send=self.check)
        self.assertTrue(result["ok"])
        self.assertEqual(self.events, ["connect", "before_send", "send"] + ["recv"] * 4)
        self.assertEqual(self.budgets, [.75, .625, .5, .375])
        self.connect.assert_called_once_with(("mock.invalid", 123), timeout=1.)
        self.sock.sendall.assert_called_once()

    def test_stale_connection_never_invokes_dispatch_hook(self):
        for total, limit in ((60., 2.), (.5, .5)):
            with self.subTest(total=total):
                self.connect_delay = limit
                with self.assertRaises(TimeoutError):
                    nav.send_nav_goal(TARGET, timeout=total, before_send=self.check)
                self.assertEqual(self.connect.call_args.kwargs["timeout"], limit)
        self.assertEqual(self.events, ["connect", "connect"])
        self.sock.sendall.assert_not_called()
        self.assertEqual(self.sock.__exit__.call_count, 2)

    def test_dispatch_hook_can_cancel_or_expire_without_a_write(self):
        def cancelled():
            raise ValueError("stopped")

        def delayed():
            self.now += 1.

        with self.assertRaisesRegex(ValueError, "stopped"):
            nav.send_nav_goal(TARGET, before_send=cancelled)
        with self.assertRaises(TimeoutError):
            nav.send_nav_goal(TARGET, timeout=1., before_send=delayed)
        self.sock.sendall.assert_not_called()

    def test_partial_header_spends_the_whole_budget(self):
        with self.assertRaises(TimeoutError):
            nav.send_nav_goal(TARGET, timeout=.125)
        self.assertEqual(self.budgets, [.125])
        self.sock.sendall.assert_called_once()

    def test_failed_write_is_not_retried(self):
        self.sock.sendall.side_effect = TimeoutError("write failed")
        with self.assertRaisesRegex(TimeoutError, "write failed"):
            nav.send_nav_goal(TARGET, before_send=self.check)
        self.assertEqual(self.events, ["connect", "before_send"])
        self.sock.sendall.assert_called_once()
        self.sock.recv.assert_not_called()
        self.sock.__exit__.assert_called_once()

    def test_completed_but_late_xml_cannot_confirm_arrival(self):
        with self.assertRaises(TimeoutError):
            nav.send_nav_goal(TARGET, timeout=.5)
        self.assertEqual(self.budgets, [.5, .375, .25, .125])
        self.connect.assert_called_once()
        self.sock.sendall.assert_called_once()
        self.sock.__exit__.assert_called_once()

    def test_invalid_goal_budget_never_connects(self):
        for invalid in (0, -1, float("nan"), float("inf"), True, None):
            with self.subTest(timeout=invalid), self.assertRaises(ValueError):
                nav.send_nav_goal(TARGET, timeout=invalid)
        self.connect.assert_not_called()

    def test_cancel_and_status_retain_per_io_timeouts(self):
        self.reply(1004, Result=1)
        nav.cancel_navigation(timeout=.2)
        self.reply(1007, NavTaskState=0)
        self.assertTrue(nav.query_nav_task(timeout=.2)["idle"])
        self.assertEqual(self.budgets, [.2] * 8)
        self.assertEqual(self.sock.settimeout.call_count, 2)


if __name__ == "__main__":
    unittest.main()
