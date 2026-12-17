"""Read-only ROS 1 feedback from the X30 perception computer's safety node."""

import ipaddress
import math
import socket
import struct
import time

if __package__:
    from . import obstacle_stream as ros
else:
    import obstacle_stream as ros


_NODE = "/safety_node"
_INT32 = ("std_msgs/Int32", "da5909fbe378aeaf85e547e830cc1bb7", struct.Struct("<i"))
_FLOAT64 = ("std_msgs/Float64", "fdb28210bfa9d7c91146260178d9a584", struct.Struct("<d"))
_SOURCES = {
    "brake": ("/brake_mode_state", _INT32),
    "velocity": ("/vel_source_state", _INT32),
    "stop_time": ("/stop_t_state", _FLOAT64),
}


def _subscribe(sock, topic, message_type, md5, deadline):
    fields = (f"callerid={ros._CALLER}", f"topic={topic}", f"type={message_type}",
              f"md5sum={md5}", "tcp_nodelay=1")
    sock.settimeout(ros._remaining(deadline))
    sock.sendall(ros._block(b"".join(ros._block(f.encode("ascii")) for f in fields)))
    header = ros._Reader(ros._packet(sock, ros._MAX_HEADER, deadline))
    fields = {}
    while header.rest:
        key, separator, value = header.text(ros._MAX_HEADER).partition("=")
        if not key or not separator or key in fields:
            raise ValueError("X30 停避障反馈响应头无效")
        fields[key] = value
    expected = {"callerid": _NODE, "topic": topic, "md5sum": md5,
                "type": message_type, "latching": "0"}
    if "error" in fields or any(fields.get(k) != v for k, v in expected.items()):
        raise ValueError(f"X30 停避障反馈来源、类型或实时性不符 {topic}")


class SafetyFeedbackStream:
    """One direct subscription. No publisher registration or mode-setting calls.

    Brake returns 1 (stop) or 2 (avoid). Velocity returns 1 (handset) or
    2 (navigation). Stop time is a positive number of seconds. The caller
    decides if the operating mode is appropriate for the requested action.
    """

    def __init__(self, host, source, timeout=1.0):
        if not isinstance(host, str):
            raise ValueError("感知主机应为 IPv4 地址")
        self.host = str(ipaddress.IPv4Address(host))
        if not isinstance(source, str) or source not in _SOURCES:
            raise ValueError("未知的 X30 停避障反馈项")
        if type(timeout) not in (float, int) or not 0 < timeout <= 2**31 - 1:
            raise ValueError("X30 停避障反馈超时参数无效")
        self._source = source
        self._timeout = timeout
        self._sock = None

    def __enter__(self):
        if self._sock is not None:
            raise RuntimeError("X30 停避障反馈已连接")
        topic, (message_type, md5, _) = _SOURCES[self._source]
        deadline = time.monotonic() + self._timeout
        port = ros._topic_port(self.host, _NODE, topic, deadline)
        sock = socket.create_connection((self.host, port), timeout=ros._remaining(deadline))
        try:
            _subscribe(sock, topic, message_type, md5, deadline)
            ros._remaining(deadline)
        except BaseException:
            sock.close()
            raise
        self._sock = sock
        self._last = time.monotonic()
        return self

    def read(self):
        if self._sock is None:
            raise OSError("X30 停避障反馈未连接")
        topic, (_, _, decoder) = _SOURCES[self._source]
        # These scalar messages carry no timestamps. Do not reuse a buffered
        # frame after the reader has itself been stalled for a full timeout.
        deadline = self._last + self._timeout
        try:
            packet = ros._packet(self._sock, decoder.size, deadline)
            ros._remaining(deadline)
            if len(packet) != decoder.size:
                raise ValueError(f"X30 停避障反馈长度无效 {topic}")
            value, = decoder.unpack(packet)
            if self._source == "stop_time":
                if not math.isfinite(value) or value <= 0:
                    raise ValueError("X30 停障时间无效")
            elif value not in (1, 2):
                raise ValueError(f"X30 停避障反馈数值无效 {topic}")
            self._last = time.monotonic()
            return value
        except (ValueError, OSError):
            self.close()
            raise

    def close(self):
        if self._sock is not None:
            sock, self._sock = self._sock, None
            sock.close()

    def __exit__(self, *_):
        self.close()
