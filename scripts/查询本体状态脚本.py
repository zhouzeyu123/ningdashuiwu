# -*- coding: utf-8 -*-
"""查询 X30 机器狗本体状态。

只执行一次 1002 状态查询。连不上机器狗时立即报错退出，不进入模拟模式。
"""

import math
import os
import socket
import struct
import time
import xml.etree.ElementTree as ET
from typing import Dict

HOST = os.environ.get("ROBOT_HOST", "192.168.1.106")
PORT = 30000
SYNC_WORD = (0xEB, 0x90, 0xEB, 0x90)
MSG_SEQ = 100


def build_packet(xml_str: str) -> bytes:
    payload = xml_str.encode("utf-8")
    header = struct.pack("<BBBBHHq", *SYNC_WORD, len(payload), MSG_SEQ, 0)
    return header + payload


def recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("连接已断开，未收到完整响应")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def build_status_xml() -> str:
    root = ET.Element("PatrolDevice")
    ET.SubElement(root, "Type").text = "1002"
    ET.SubElement(root, "Command").text = "1"
    ET.SubElement(root, "Time").text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    ET.SubElement(root, "Items")
    raw = ET.tostring(root, encoding="utf-8").decode("utf-8")
    return "<?xml version='1.0' encoding='utf-8'?>\n" + raw.replace("><", ">\n<")


def send_status_request(host: str, port: int, timeout: int = 10) -> str:
    xml = build_status_xml()
    packet = build_packet(xml)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        print(f"[STATUS] 正在连接机器狗 {host}:{port} ...", flush=True)
        sock.connect((host, port))
        local_ip, local_port = sock.getsockname()
        print(f"状态详情: 本机源地址 {local_ip}:{local_port}，正在查询 X30 状态 (1002)", flush=True)
        sock.sendall(packet)

        header = recv_exact(sock, 16)
        sync0, sync1, sync2, sync3, payload_len, _seq, _reserved = struct.unpack("<BBBBHHq", header)
        if (sync0, sync1, sync2, sync3) != SYNC_WORD:
            raise ValueError("响应协议头同步字不正确")

        payload = recv_exact(sock, payload_len)
        return payload.decode("utf-8")


def parse_items(xml_text: str) -> Dict[str, str]:
    root = ET.fromstring(xml_text)
    if root.tag != "PatrolDevice" or root.findtext("Type", "").strip() != "1002":
        raise ValueError("未收到 X30 的 1002 状态响应")
    items = root.find("Items")
    if items is None or not len(items):
        raise ValueError("1002 响应缺少状态字段 (Items)")
    return {child.tag: (child.text or "").strip() for child in items}


def pick(items: Dict[str, str], *names: str, default: str = "未知") -> str:
    lower = {k.lower(): v for k, v in items.items()}
    for name in names:
        if name in items:
            return items[name]
        if name.lower() in lower:
            return lower[name.lower()]
    return default


def has_valid_pose(items: Dict[str, str]) -> bool:
    def number(*names: str, default: str = "未知") -> float:
        try:
            value = float(pick(items, *names, default=default))
        except ValueError:
            raise ValueError(f"缺少或无法解析 {names[0]}") from None
        if not math.isfinite(value):
            raise ValueError(f"{names[0]} 不是有限数值")
        return value

    if number("ErrorCode", "error_code", default="0") != 0:
        raise ValueError("机器狗返回错误，请核对 ErrorCode")
    location = number("Location", "LocationStatus", "location_status")
    x = number("PosX", "pos_x")
    y = number("PosY", "pos_y")
    z = number("PosZ", "pos_z")
    number("Yaw", "AngleYaw")
    number("MotionState", "motion_state", "RobotBasicState", "BasicState", "robot_basic_state")
    number("Electricity", "BatteryLevel", "battery_level", "Power", "SOC")
    return location == 0 and (x, y, z) != (0, 0, 0)


def print_summary(items: Dict[str, str]) -> None:
    print("=" * 45, flush=True)
    print("X30 本体状态查询结果", flush=True)
    print("=" * 45, flush=True)
    print(f"电量: {pick(items, 'Electricity', 'BatteryLevel', 'battery_level', 'Power', 'SOC')}", flush=True)
    print(f"电压: {pick(items, 'Voltage', 'voltage')}", flush=True)
    print(f"运动状态: {pick(items, 'MotionState', 'motion_state', 'RobotBasicState', 'BasicState', 'robot_basic_state')}", flush=True)
    print(f"控制模式: {pick(items, 'ControlMode', 'control_mode')}", flush=True)
    print(f"定位状态: {pick(items, 'Location', 'LocationStatus', 'location_status')}", flush=True)
    map_id = pick(items, "MapID", "map_id", default="") or "未上报"
    print(f"状态详情: 机器狗上报的地图编号 MapID={map_id}", flush=True)
    print(
        "当前坐标: "
        f"({pick(items, 'PosX', 'pos_x')}, {pick(items, 'PosY', 'pos_y')}, {pick(items, 'PosZ', 'pos_z')})",
        flush=True,
    )
    print(f"当前航向: {pick(items, 'Yaw', 'AngleYaw')}", flush=True)
    print(f"步态: {pick(items, 'Gait', 'RobotGaitState', 'robot_gait_state', 'GaitState')}", flush=True)
    print(f"ErrorCode: {pick(items, 'ErrorCode', 'error_code')} | ErrorStatus: {pick(items, 'ErrorStatus')}", flush=True)
    print("-" * 45, flush=True)


def main() -> int:
    try:
        port = int(os.environ.get("ROBOT_PORT", PORT))
        if not 1 <= port <= 65535:
            raise ValueError("ROBOT_PORT 应在 1 到 65535 之间")
        raw_xml = send_status_request(HOST, port)
        items = parse_items(raw_xml)
        print_summary(items)
        if has_valid_pose(items):
            print("状态详情: 状态查询完成，定位正常", flush=True)
        else:
            print("状态详情: 已收到 1002 回复，定位丢失或坐标全零，当前位姿不可用", flush=True)
        return 0
    except OSError as exc:
        print(f"状态详情: 无法连接或读取机器狗 {HOST}:{port}，{exc}", flush=True)
        print("状态详情: 请核对本机源地址、现场网络和代理路由。仅 TCP 接通无法确认机器狗在线。", flush=True)
        return 1
    except (ValueError, ET.ParseError) as exc:
        print(f"状态详情: 状态查询失败，{exc}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
