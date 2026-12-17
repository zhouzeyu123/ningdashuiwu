"""Read-only, direct ROS 1 PointCloud2 subscription. No ROS installation or node registration."""

import http.client
import math
import re
import socket
import struct
import time
from urllib.parse import urlsplit
import xmlrpc.client
from xml.parsers.expat import ExpatError


_SOURCES = {
    "map": ("/move_base", "/move_base/local_costmap/stvl_obstacle_layer/voxel_grid", "map"),
    "body": ("/transfer_receiver", "/deeprobotics_local_height_map_mid360/obstacle_pointcloud_pub", "base_link"),
}
_CALLER = "/inspection_cloud_reader"
_TYPE = "sensor_msgs/PointCloud2"
_MD5 = "1158d486dd51d683ce2f1be655c3c181"
_MAX_HEADER = 64 * 1024
_MAX_MESSAGE = 8 * 1024 * 1024
_MAX_POINTS = 200_000
_U32 = struct.Struct("<I")


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("ROS 点云请求超时")
    return left


def _rpc(host, port, method, args, deadline):
    # Connect only to the configured host. Do not follow redirects or resolve advertised aliases.
    body = xmlrpc.client.dumps((_CALLER, *args), methodname=method).encode("utf-8")
    conn = http.client.HTTPConnection(host, port, timeout=_remaining(deadline))
    try:
        conn.request("POST", "/", body, {"Content-Type": "text/xml", "Connection": "close"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise OSError(f"ROS {method} HTTP {response.status}")
            data = response.read(_MAX_HEADER + 1)
            if len(data) > _MAX_HEADER:
                raise ValueError("ROS XMLRPC 响应过长")
        _remaining(deadline)
        (result,), _ = xmlrpc.client.loads(data)
    except http.client.HTTPException as exc:
        raise OSError(f"ROS {method} HTTP 响应异常") from exc
    except (xmlrpc.client.Error, ExpatError) as exc:
        raise ValueError(f"ROS {method} XMLRPC 响应异常") from exc
    finally:
        conn.close()
    if not isinstance(result, (list, tuple)) or len(result) != 3 or result[0] != 1:
        raise ValueError(f"ROS {method} 未成功")
    return result[2]


def _port(host, advertised, port):
    if not isinstance(advertised, str) or advertised.lower() not in (host.lower(), "host", "localhost"):
        raise ValueError("ROS 返回的主机地址与配置不一致")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("ROS 返回的端口无效")
    return port


def _topic_port(host, node, topic, deadline):
    uri = _rpc(host, 11311, "lookupNode", (node,), deadline)
    if not isinstance(uri, str):
        raise ValueError("ROS 节点地址无效")
    parsed = urlsplit(uri)
    if (parsed.scheme != "http" or parsed.username is not None or parsed.query or parsed.fragment
            or parsed.path not in ("", "/", "/RPC2")):
        raise ValueError("ROS 节点地址无效")
    port = _port(host, parsed.hostname, parsed.port)
    result = _rpc(host, port, "requestTopic", (topic, [["TCPROS"]]), deadline)
    if not isinstance(result, (list, tuple)) or len(result) != 3 or result[0] != "TCPROS":
        raise ValueError("ROS 未提供 TCPROS 话题")
    return _port(host, result[1], result[2])


def _block(data):
    return _U32.pack(len(data)) + data


def _receive(sock, count, deadline):
    data = bytearray(count)
    view = memoryview(data)
    while view:
        sock.settimeout(_remaining(deadline))
        n = sock.recv_into(view)
        if not n:
            raise ConnectionError("ROS 点云连接中断")
        view = view[n:]
    return data


def _packet(sock, limit, deadline):
    size = _U32.unpack(_receive(sock, 4, deadline))[0]
    if not 0 < size <= limit:
        raise ValueError("ROS 消息长度无效")
    return _receive(sock, size, deadline)


class _Reader:
    def __init__(self, data):
        self.rest = memoryview(data)

    def take(self, count):
        if count > len(self.rest):
            raise ValueError("ROS 消息截断")
        value, self.rest = self.rest[:count], self.rest[count:]
        return value

    def uint(self):
        return _U32.unpack(self.take(4))[0]

    def text(self, limit=256):
        size = self.uint()
        if not 0 < size <= limit:
            raise ValueError("ROS 字段长度无效")
        return bytes(self.take(size)).decode("utf-8")

    def flag(self):
        value = self.take(1)[0]
        if value not in (0, 1):
            raise ValueError("ROS 布尔值无效")
        return value


def _subscribe(sock, topic, deadline):
    fields = (f"callerid={_CALLER}", f"topic={topic}", f"type={_TYPE}", f"md5sum={_MD5}", "tcp_nodelay=1")
    sock.settimeout(_remaining(deadline))
    sock.sendall(_block(b"".join(_block(field.encode("ascii")) for field in fields)))
    header = _Reader(_packet(sock, _MAX_HEADER, deadline))
    values = {}
    while header.rest:
        key, sep, value = header.text(_MAX_HEADER).partition("=")
        if not key or not sep or key in values:
            raise ValueError("TCPROS 响应头无效")
        values[key] = value
    if ("error" in values or values.get("type") != _TYPE or values.get("md5sum") != _MD5
            or values.get("topic", topic) != topic):
        raise ValueError("TCPROS 话题或 PointCloud2 类型不匹配")


def _decode(data, expected_frame, *, include_z=False):
    reader = _Reader(data)
    _, seconds, nanos = struct.unpack("<III", reader.take(12))
    if nanos >= 1_000_000_000 or reader.text() not in (expected_frame, "/" + expected_frame):
        raise ValueError("点云时间戳或坐标系无效")
    height, width, count = reader.uint(), reader.uint(), reader.uint()
    if not 0 < width * height <= _MAX_POINTS or not 3 <= count <= 64:
        raise ValueError("空点云或点云规模无效")
    fields = {}
    for _ in range(count):
        name, offset = reader.text(), reader.uint()
        kind, size = reader.take(1)[0], reader.uint()
        if name in fields or not 1 <= kind <= 8 or not size:
            raise ValueError("点云字段无效")
        fields[name] = offset, kind, size
    # Both supported publishers use FLOAT32 XYZ. Metadata is little-endian even for big-endian data.
    if any(fields.get(name) != (offset, 7, 1) for name, offset in zip("xyz", (0, 4, 8))):
        raise ValueError("点云缺少预期的 FLOAT32 XYZ 字段")
    xyz = struct.Struct(">fff" if reader.flag() else "<fff")
    step, row, length = reader.uint(), reader.uint(), reader.uint()
    sizes = (0, 1, 1, 2, 2, 4, 4, 4, 8)
    if (step < xyz.size or row < step * width or length != height * row
            or any(offset + sizes[kind] * n > step for offset, kind, n in fields.values())):
        raise ValueError("点云字段偏移、步长或数据长度无效")
    raw = reader.take(length)
    reader.flag()  # is_dense is advisory. Check all coordinates even when true.
    if reader.rest:
        raise ValueError("点云包含额外数据")
    points = []
    for y in range(height):
        for offset in range(y * row, y * row + width * step, step):
            x, y_coord, z = xyz.unpack_from(raw, offset)
            if math.isfinite(x) and math.isfinite(y_coord) and math.isfinite(z):
                points.append((x, y_coord, z) if include_z else (x, y_coord))
    if not points:
        raise ValueError("点云无有效坐标")
    return seconds + nanos / 1e9, tuple(points)


class CloudStream:
    """Return ROS seconds and points, either XY or XYZ in the publisher's frame."""

    def __init__(self, host, source, timeout=1.0):
        if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", host):
            raise ValueError("点云主机地址无效")
        if source not in _SOURCES:
            raise ValueError("点云源只能为 map 或 body")
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("点云超时参数无效")
        self.host, self.timeout = host, timeout
        self.node, self.topic, self.frame = _SOURCES[source]
        self._sock = None

    def __enter__(self):
        if self._sock is not None:
            raise RuntimeError("点云流已连接")
        deadline = time.monotonic() + self.timeout
        port = _topic_port(self.host, self.node, self.topic, deadline)
        self._sock = socket.create_connection((self.host, port), timeout=_remaining(deadline))
        try:
            _subscribe(self._sock, self.topic, deadline)
        except BaseException:
            self.close()
            raise
        return self

    def read(self, *, include_z=False):
        if self._sock is None:
            raise OSError("点云流未连接")
        try:
            data = _packet(self._sock, _MAX_MESSAGE, time.monotonic() + self.timeout)
        except (ValueError, OSError):
            self.close()  # A partial frame cannot be resumed safely.
            raise
        return _decode(data, self.frame, include_z=include_z)

    def close(self):
        if self._sock is not None:
            sock, self._sock = self._sock, None
            sock.close()

    def __exit__(self, *_):
        self.close()
