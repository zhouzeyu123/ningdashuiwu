"""Offline tests for the X30's three scalar safety feedback channels."""

import math
import struct
import unittest
from unittest.mock import MagicMock, patch

from backend import x30_safety_feedback as feedback


HOST = "192.0.2.105"
INT = ("std_msgs/Int32", "da5909fbe378aeaf85e547e830cc1bb7")
FLOAT = ("std_msgs/Float64", "fdb28210bfa9d7c91146260178d9a584")


def block(data):
    return struct.pack("<I", len(data)) + data


def header(topic="/brake_mode_state", kind=INT, *, extra=(), **overrides):
    fields = dict(callerid="/safety_node", topic=topic, type=kind[0], md5sum=kind[1], latching="0")
    fields.update(overrides)
    return block(b"".join(block(f"{k}={v}".encode()) for k, v in [*fields.items(), *extra]
                          if v is not None))


class SafetyFeedbackTest(unittest.TestCase):
    def setUp(self):
        for obj, name in ((feedback.ros, "_rpc"), (feedback.socket, "create_connection")):
            p = patch.object(obj, name)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)

    def wire(self, data):
        self._rpc.side_effect = [f"http://{HOST}:41001/", ("TCPROS", HOST, 41002)]
        sock = self.create_connection.return_value = MagicMock()
        wire = bytearray(data)

        def recv(view):
            n = min(3, len(wire), len(view))
            view[:n] = wire[:n]
            del wire[:n]
            return n

        sock.recv_into.side_effect = recv
        return sock

    def test_exact_status_topics_and_scalar_decoding(self):
        for source, topic, kind, fmt, values in (
            ("brake", "/brake_mode_state", INT, "<i", (1, 2)),
            ("velocity", "/vel_source_state", INT, "<i", (2, 1)),
            ("stop_time", "/stop_t_state", FLOAT, "<d", (1.0, 0.75)),
        ):
            with self.subTest(source=source):
                self._rpc.reset_mock()
                sock = self.wire(header(topic, kind) + b"".join(block(struct.pack(fmt, x)) for x in values))
                with feedback.SafetyFeedbackStream(HOST, source) as reader:
                    for expected in values:
                        got = reader.read()
                        self.assertEqual(got, expected)
                        self.assertIs(type(got), type(expected))
                sock.close.assert_called_once()
                self.assertEqual([r.args[:4] for r in self._rpc.call_args_list], [
                    (HOST, 11311, "lookupNode", ("/safety_node",)),
                    (HOST, 41001, "requestTopic", (topic, [["TCPROS"]]))])
                self.assertEqual(self.create_connection.call_args.args, ((HOST, 41002),))
                sock.sendall.assert_called_once()
                request = sock.sendall.call_args.args[0]
                self.assertIn(block(b"topic=" + topic.encode()), request)
                self.assertIn(block(b"md5sum=" + kind[1].encode()), request)
                self.assertIn(block(b"type=" + kind[0].encode()), request)
                with self.assertRaises(OSError):
                    reader.read()

    def test_no_setters_and_no_bad_inputs(self):
        for source in ("/brake_mode", "/vel_source", "/stop_t", "other", None, []):
            with self.assertRaises(ValueError):
                feedback.SafetyFeedbackStream(HOST, source)
        for host in ("http://host", "example.org", "1.2.3.4:5", None, 0):
            with self.assertRaises(ValueError):
                feedback.SafetyFeedbackStream(host, "brake")
        for seconds in (0, -1, math.inf, math.nan, "1", True):
            with self.assertRaises(ValueError):
                feedback.SafetyFeedbackStream(HOST, "brake", seconds)
        self._rpc.assert_not_called()
        self.create_connection.assert_not_called()

    def test_reject_redirects(self):
        for replies in (["http://192.0.2.88:41001/"],
                        [f"http://{HOST}:41001/", ("TCPROS", "192.0.2.88", 41002)]):
            self._rpc.side_effect = replies
            with self.assertRaises(ValueError), feedback.SafetyFeedbackStream(HOST, "brake"):
                self.fail()
        self.create_connection.assert_not_called()

    def test_reject_wrong_publisher_topic_type_and_latched_or_invalid_headers(self):
        for packet in (header(callerid="/other"), header(topic="/brake_mode"), header(topic=None),
                       header(type="std_msgs/Int64"), header(md5sum="*"), header(latching="1"),
                       header(latching=None), header(error="denied"), header(extra=(("topic", "/brake_mode_state"),)),
                       block(b"bad header"), struct.pack("<I", 70000)):
            sock = self.wire(packet)
            with self.assertRaises(ValueError), feedback.SafetyFeedbackStream(HOST, "brake"):
                self.fail()
            sock.close.assert_called_once()

    def test_bad_values_close_without_using_following_packet(self):
        for source, topic, kind, fmt, bad in (
            ("brake", "/brake_mode_state", INT, "<i", (0, -1, 3)),
            ("velocity", "/vel_source_state", INT, "<i", (0, -1, 3)),
            ("stop_time", "/stop_t_state", FLOAT, "<d", (0., -1., math.inf, -math.inf, math.nan)),
        ):
            for value in bad:
                sock = self.wire(header(topic, kind) + block(struct.pack(fmt, value)) + block(struct.pack(fmt, 1)))
                with feedback.SafetyFeedbackStream(HOST, source) as reader:
                    with self.assertRaises(ValueError):
                        reader.read()
                    sock.close.assert_called_once()
                    with self.assertRaises(OSError):
                        reader.read()

    def test_bad_size_or_short_read_closes_stream(self):
        for packet in (block(b""), block(b"x"), block(b"12345"), block(b"1234")[:-1]):
            sock = self.wire(header() + packet)
            with feedback.SafetyFeedbackStream(HOST, "brake") as reader:
                with self.assertRaises((ValueError, ConnectionError)):
                    reader.read()
                sock.close.assert_called_once()

    def test_timeout_rejects_buffered_feedback(self):
        sock = self.wire(header() + block(struct.pack("<i", 1)))
        with patch.object(feedback.time, "monotonic", return_value=1.) as clock:
            with feedback.SafetyFeedbackStream(HOST, "brake", timeout=.5) as reader:
                clock.return_value = 1.6
                with self.assertRaises(TimeoutError):
                    reader.read()
                sock.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
