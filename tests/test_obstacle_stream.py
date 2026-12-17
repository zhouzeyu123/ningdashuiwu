"""Offline ROS 1 fixtures. Run python -m unittest discover -s tests -p test_obstacle_stream.py."""

import math
import struct
import unittest
from unittest.mock import MagicMock, patch
import xmlrpc.client

from backend import obstacle_stream as cloud


HOST = "192.0.2.25"  # Documentation address. Every connection factory is mocked.
MD5 = "1158d486dd51d683ce2f1be655c3c181"


def block(value):
    if isinstance(value, str):
        value = value.encode()
    return struct.pack("<I", len(value)) + value


def handshake(kind="sensor_msgs/PointCloud2", md5=MD5):
    return block(block("type=" + kind) + block("md5sum=" + md5) + block("callerid=/publisher"))


def frame(frame_id="map", points=((1., -2., -100.), (3., 4., 100.)), *, big=False,
          rows=1, padding=0, stamp_ns=250_000_000, kind=7, z_offset=8, step=None, row=None):
    body = frame_id == "base_link"
    header = struct.pack("<III", 42, 123, stamp_ns) + block(frame_id)
    names = [("x", 0), ("y", 4), ("z", z_offset)]
    if body:
        names.extend([("rgb", 12), ("slope", 16), ("accessibility", 20)])
    width = len(points) // rows
    header += struct.pack("<III", rows, width, len(names))
    for name, offset in names:
        header += block(name) + struct.pack("<IBI", offset, kind, 1)
    stride = 24 if body else 16
    raw = bytearray()
    for i, xyz in enumerate(points, 1):
        raw.extend(struct.pack(">fff" if big else "<fff", *xyz))
        raw.extend(bytes(stride - 12))
        if i % width == 0:
            raw.extend(bytes(padding))
    header += struct.pack("<BIII", big, stride if step is None else step,
                          stride * width + padding if row is None else row, len(raw))
    return header + raw + b"\x01"


class FakeSocket:
    def __init__(self, data):
        self.data = data
        self.sent = []
        self.closed = False
        self.timeouts = []

    def recv_into(self, view):
        n = min(7, len(view), len(self.data))  # Force fragmented size prefixes and payloads.
        view[:n] = self.data[:n]
        self.data = self.data[n:]
        return n

    def sendall(self, data):
        self.sent.append(data)

    def settimeout(self, value):
        self.timeouts.append(value)

    def close(self):
        self.closed = True


class StreamTest(unittest.TestCase):
    def setUp(self):
        http_patch = patch.object(cloud.http.client, "HTTPConnection")
        tcp_patch = patch.object(cloud.socket, "create_connection")
        self.http = http_patch.start()
        self.addCleanup(http_patch.stop)
        self.connect = tcp_patch.start()
        self.addCleanup(tcp_patch.stop)
        self.sock = self.connect.return_value = FakeSocket(handshake())
        self.advertise()

    def advertise(self, uri="http://host:44167/", protocol=("TCPROS", "localhost", 50397)):
        self.connections = [MagicMock(), MagicMock()]
        for conn, value in zip(self.connections, (uri, protocol)):
            response = conn.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = xmlrpc.client.dumps(([1, "ok", value],), methodresponse=True).encode()
        self.http.side_effect = self.connections

    def test_stream_discovery_subscription_and_successive_frames(self):
        self.sock.data += block(frame()) + block(frame("/map", rows=2, padding=4, big=True))
        with cloud.CloudStream(HOST, "map") as stream:
            for _ in range(2):
                self.assertEqual(stream.read(), (123.25, ((1., -2.), (3., 4.))))
        self.assertTrue(self.sock.closed)
        self.assertEqual([call.args for call in self.http.call_args_list], [(HOST, 11311), (HOST, 44167)])
        self.assertEqual(self.connect.call_args.args, ((HOST, 50397),))
        for call in [*self.http.call_args_list, self.connect.call_args]:
            self.assertTrue(0 < call.kwargs["timeout"] <= 1.0)
        self.assertTrue(all(0 < t <= 1.0 for t in self.sock.timeouts))
        topic = "/move_base/local_costmap/stvl_obstacle_layer/voxel_grid"
        for conn, method, args in zip(self.connections, ("lookupNode", "requestTopic"),
                                      (("/move_base",), (topic, [["TCPROS"]]))):
            values, called = xmlrpc.client.loads(conn.request.call_args.args[2])
            self.assertEqual((called, values[1:]), (method, args))
            conn.close.assert_called_once()
        (request,) = self.sock.sent
        self.assertEqual(struct.unpack_from("<I", request)[0], len(request) - 4)
        for item in ("topic=" + topic, "md5sum=" + MD5, "type=sensor_msgs/PointCloud2"):
            self.assertIn(block(item), request)

    def test_body_layout_and_finite_values(self):
        self.advertise("http://" + HOST + ":44167/", ("TCPROS", HOST, 50397))
        values = [(2, 5, 0), (math.nan, 1, 0), (2, math.inf, 0), (1, 1, -math.inf), (2, 5, 8)]
        self.sock.data += block(frame("base_link", values)) * 2
        with cloud.CloudStream(HOST, "body", timeout=.5) as stream:
            self.assertEqual(stream.read(), (123.25, ((2., 5.), (2., 5.))))
            self.assertEqual(stream.read(include_z=True), (123.25, ((2., 5., 0.), (2., 5., 8.))))
        self.assertIn(b"/transfer_receiver", self.connections[0].request.call_args.args[2])
        self.assertIn(b"topic=/deeprobotics_local_height_map_mid360/obstacle_pointcloud_pub", self.sock.sent[0])

    def test_reject_untrusted_discovery_before_tcp(self):
        for uri in ("http://other:80/", "http://host@elsewhere:80/", "https://host:80/", "http://host:0/"):
            self.advertise(uri)
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                with cloud.CloudStream(HOST, "map"):
                    self.fail()
        for protocol in (("TCPROS", "other", 123), ("TCPROS", HOST, 65536), ("UDPROS", HOST, 123)):
            self.advertise(protocol=protocol)
            with self.subTest(protocol=protocol), self.assertRaises(ValueError):
                with cloud.CloudStream(HOST, "map"):
                    self.fail()
        self.connect.assert_not_called()

    def test_bad_handshake_and_truncated_frame_close_socket(self):
        for data in (handshake("other"), handshake(md5="bad"), block(block("error=unavailable")),
                     struct.pack("<I", 2**32 - 1), handshake() + struct.pack("<I", 2**32 - 1),
                     handshake() + block(frame())[:-4]):
            self.advertise()
            sock = self.connect.return_value = FakeSocket(data)
            with self.subTest(length=len(data)), self.assertRaises((ValueError, ConnectionError)):
                with cloud.CloudStream(HOST, "body") as stream:
                    stream.read()
            self.assertTrue(sock.closed)

    def test_deadline_includes_fragmented_reads(self):
        self.sock.data += block(frame())
        with cloud.CloudStream(HOST, "map", timeout=.5) as stream:
            with patch.object(cloud.time, "monotonic", side_effect=[1., 1.1, 1.2, 1.6]):
                with self.assertRaises(TimeoutError):
                    stream.read()
            self.assertTrue(self.sock.closed)

    def test_discovery_timeout_closes_http_and_never_starts_tcp(self):
        conn = self.connections[0]
        conn.getresponse.side_effect = TimeoutError("offline timeout")
        with self.assertRaises(TimeoutError):
            with cloud.CloudStream(HOST, "map", timeout=.5):
                self.fail()
        conn.close.assert_called_once()
        self.connect.assert_not_called()

    def test_invalid_messages(self):
        for data in (frame("base_link"), frame(points=()), frame(points=((math.nan, 0, 0),)),
                     frame(stamp_ns=10**9), frame(kind=8), frame(z_offset=7),
                     frame(step=9), frame(row=24), frame()[:-1], frame() + b"x"):
            with self.subTest(length=len(data)), self.assertRaises(ValueError):
                cloud._decode(data, "map")

    def test_no_connection_on_bad_options(self):
        for args in ((HOST, "other"), ("http://other", "map"), (HOST, "map", 0), (HOST, "body", math.inf)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                cloud.CloudStream(*args)
        self.connect.assert_not_called()
        self.http.assert_not_called()
