"""robot_link.py - 机器狗实时位姿查询桥接模块。

通过 TCP 本体监控协议 (Type=1002) 查询绝影X30机器狗的实时位姿与状态,
供 main.py 的 WebSocket 路由调用, 推给前端做实时定位展示。

协议帧格式: 16 字节协议头 + XML 载荷
  协议头: <BBBBHHq  同步字4(EB 90 EB 90) + 长度2(小端) + 报文ID2 + 预留8
  载荷:   XML, 根节点 PatrolDevice, 含 Type/Command/Time/Items

协议实现与 scripts/查询本体状态脚本.py 一致, 移植自地图取点系统(已验证)。
坐标系:   frame_id=map, PosX/PosY/PosZ/Yaw 直接是 map 坐标, 前端零换算。
"""
import math
import socket
import struct
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, asdict
from typing import Optional

# 协议固定参数 (与 scripts/查询本体状态脚本.py 对齐)
SYNC_WORD = (0xEB, 0x90, 0xEB, 0x90)
MSG_SEQ = 100
HEADER_FMT = "<BBBBHHq"  # 同步字4 + 长度2 + 报文ID2 + 预留8 = 16字节
HEADER_SIZE = 16


@dataclass
class PoseData:
    """机器狗实时位姿与状态。valid=False 表示不可用(连接失败/定位丢失/坐标全0)。"""
    posX: float
    posY: float
    posZ: float
    yawRad: float
    yawDeg: float
    location: int          # 定位状态: 0正常 / 1丢失
    motionState: int       # 运动状态: 0趴下...16RL
    electricity: int       # 电量百分比
    valid: bool            # 位姿是否可信
    ts: float              # 时间戳(Unix秒)
    mapId: Optional[int] = None  # 仅保留设备上报的编号，0 也是有效地图
    grid: Optional[dict] = None  # 当前定位栅格参数，与现场地图核对
    speed: Optional[float] = None
    chargeState: Optional[int] = None
    onDockState: Optional[int] = None

    def to_json(self) -> dict:
        d = asdict(self)
        d["ts"] = round(d["ts"], 3)
        return d


def _build_status_xml() -> str:
    """构造 Type=1002 状态查询请求 XML。"""
    root = ET.Element("PatrolDevice")
    ET.SubElement(root, "Type").text = "1002"
    ET.SubElement(root, "Command").text = "1"
    ET.SubElement(root, "Time").text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    ET.SubElement(root, "Items")
    raw = ET.tostring(root, encoding="utf-8").decode("utf-8")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + raw.replace("><", ">\n<")


def _build_packet(xml_str: str) -> bytes:
    """构造完整报文: 16字节头 + XML载荷。"""
    payload = xml_str.encode("utf-8")
    header = struct.pack(HEADER_FMT, *SYNC_WORD, len(payload), MSG_SEQ, 0)
    return header + payload


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    """精确接收 size 字节, 解决 TCP 分包。"""
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("连接在接收过程中断开")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _parse_items(xml_content: str) -> dict:
    """解析响应 XML 的 Items 节点, 返回 {字段名: 值}。"""
    root = ET.fromstring(xml_content)
    if root.tag != "PatrolDevice" or root.findtext("Type", "").strip() != "1002":
        return {}
    items = root.find("Items")
    if items is None:
        return {}
    return {child.tag: (child.text or "") for child in list(items)}


def _to_float(value: Optional[str]) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _to_int(value: Optional[str]) -> Optional[int]:
    f = _to_float(value)
    return int(f) if f is not None and f.is_integer() else None


def parse_grid(items: dict) -> Optional[dict]:
    """提取 X30 状态中的完整栅格参数，不能用零补缺失的原点。"""
    fields = {key.lower(): value for key, value in items.items()}
    resolution = _to_float(fields.get("res"))
    x = _to_float(fields.get("x0"))
    y = _to_float(fields.get("y0"))
    height = _to_int(fields.get("h"))
    if resolution is None or resolution <= 0 or height is None or height <= 0 or x is None or y is None:
        return None
    return {"resolution": resolution, "origin": [x, y], "height": height}


def query_pose(host: str, port: int, timeout: float = 3.0) -> PoseData:
    """查询机器狗实时位姿。

    连接失败/超时/定位丢失时返回 valid=False 的 PoseData, 不抛异常
    (WS 路由需要稳定推送, 异常状态推给前端显示"离线")。
    """
    now = time.time()
    fail = PoseData(0, 0, 0, 0, 0, 1, -1, -1, False, now)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect((host, port))
            sock.sendall(_build_packet(_build_status_xml()))

            header = _recv_exact(sock, HEADER_SIZE)
            if len(header) < HEADER_SIZE:
                return fail
            sync0, sync1, sync2, sync3, payload_len, _seq, _reserved = \
                struct.unpack(HEADER_FMT, header)
            if (sync0, sync1, sync2, sync3) != SYNC_WORD:
                return fail

            payload = _recv_exact(sock, payload_len) if payload_len > 0 else b""
            xml_content = payload.decode("utf-8")
            items = _parse_items(xml_content)

            def pick(*names):
                lower = {k.lower(): v for k, v in items.items()}
                for n in names:
                    if n in items:
                        return items[n]
                    if n.lower() in lower:
                        return lower[n.lower()]
                return None

            pos_x = _to_float(pick("PosX", "pos_x"))
            pos_y = _to_float(pick("PosY", "pos_y"))
            pos_z = _to_float(pick("PosZ", "pos_z"))
            yaw = _to_float(pick("Yaw", "yaw", "AngleYaw"))
            location = _to_int(pick("Location", "LocationStatus", "location_status"))
            motion = _to_int(pick("MotionState", "motion_state", "RobotBasicState", "BasicState", "robot_basic_state"))
            elec = _to_int(pick("Electricity", "BatteryLevel", "battery_level", "Power", "SOC"))
            if _to_int(pick("ErrorCode", "error_code") or "0") != 0:
                return fail
            if any(v is None for v in (pos_x, pos_y, pos_z, yaw, location, motion, elec)):
                return fail
            raw_map_id = (pick("MapID", "map_id") or "").strip()
            map_id = _to_int(raw_map_id)
            if raw_map_id and map_id is None:
                return fail

            coord_all_zero = (pos_x == 0.0 and pos_y == 0.0 and pos_z == 0.0)
            valid = (location == 0) and (not coord_all_zero)

            return PoseData(
                posX=pos_x, posY=pos_y, posZ=pos_z,
                yawRad=yaw, yawDeg=math.degrees(yaw),
                location=location, motionState=motion,
                electricity=elec, valid=valid, ts=now, mapId=map_id, grid=parse_grid(items),
                speed=_to_float(pick("Speed")),
                chargeState=_to_int(pick("ChargeState", "charge_state")),
                onDockState=_to_int(pick("OnDockState", "on_dock_state")),
            )
    except (socket.timeout, ConnectionRefusedError, OSError, UnicodeDecodeError, ET.ParseError):
        return fail
