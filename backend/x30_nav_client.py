# -*- coding: utf-8 -*-
"""X30 TCP/XML client helpers.

The default web path still uses status query and dry-run navigation. The
navigation helper in this module is only called when the API request explicitly
sets dryRun=false and the backend safety checks pass.
"""

from __future__ import annotations

import math
import re
import socket
import struct
import time
import xml.etree.ElementTree as ET
from typing import Any

DEFAULT_HOST = "192.168.1.106"
DEFAULT_PORT = 30000
DEFAULT_TIMEOUT = 10
GOAL_CONNECT_TIMEOUT = 2.0

# Existing project scripts that have been used with the robot use EB 90 EB 90.
# Some protocol documents mention EB 91 EB 90; keep this constant easy to
# change if a field test proves the hardware expects the documented variant.
SYNC_WORD = (0xEB, 0x90, 0xEB, 0x90)
HEADER_FMT = "<BBBBHHq"
HEADER_SIZE = 16
DEFAULT_SEQ = 100

NAV_TARGET_FIELDS = (
    "Value",
    "MapID",
    "PosX",
    "PosY",
    "PosZ",
    "AngleYaw",
    "PointInfo",
    "Gait",
    "Speed",
    "Manner",
    "ObsMode",
    "NavMode",
    "Terrain",
    "Posture",
)
NAV_TARGET_DEFAULTS = {
    "Value": 100,
    "PointInfo": 0,
    "Gait": 0,
    "Speed": 1,
    "Manner": 0,
    "ObsMode": 0,
    "NavMode": 1,
    "Terrain": 0,
    "Posture": 0,
}


def now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def build_request_xml(msg_type: int | str, command: str = "1", items: dict[str, Any] | None = None) -> str:
    root = ET.Element("PatrolDevice")
    ET.SubElement(root, "Type").text = str(msg_type)
    ET.SubElement(root, "Command").text = str(command)
    ET.SubElement(root, "Time").text = now_str()
    items_node = ET.SubElement(root, "Items")
    for key, value in (items or {}).items():
        ET.SubElement(items_node, str(key)).text = "" if value is None else str(value)

    raw = ET.tostring(root, encoding="utf-8").decode("utf-8")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + raw.replace("><", ">\n<")


def build_packet(xml_str: str, seq: int = DEFAULT_SEQ) -> bytes:
    payload = xml_str.encode("utf-8")
    if len(payload) > 0xFFFF:
        raise ValueError("XML payload is too large for X30 protocol header")
    header = struct.pack(HEADER_FMT, *SYNC_WORD, len(payload), int(seq), 0)
    return header + payload


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("X30 导航目标请求超时")
    return remaining


def recv_exact(sock: socket.socket, size: int, *, deadline: float | None = None) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        if deadline is not None:
            sock.settimeout(_remaining(deadline))
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("connection closed before full response was received")
        chunks.append(chunk)
        remaining -= len(chunk)
    if deadline is not None:
        _remaining(deadline)
    return b"".join(chunks)


def send_xml_request(
    host: str,
    port: int,
    xml_str: str,
    timeout: float = DEFAULT_TIMEOUT,
    seq: int = DEFAULT_SEQ,
    before_send=None,
    *, goal_deadline: float | None = None,
) -> str:
    packet = build_packet(xml_str, seq=seq)
    # A long navigation reply budget must not allow a late connection to
    # dispatch an old goal. Other command types keep their per-I/O timeouts.
    send_by = None
    if goal_deadline is not None:
        send_by = min(goal_deadline, time.monotonic() + GOAL_CONNECT_TIMEOUT)
        timeout = _remaining(send_by)
    with socket.create_connection((host, int(port)), timeout=timeout) as sock:
        if send_by is None:
            sock.settimeout(timeout)
        else:
            _remaining(send_by)
        if before_send is not None:
            before_send()
        if send_by is not None:
            sock.settimeout(_remaining(send_by))
        sock.sendall(packet)

        header = recv_exact(sock, HEADER_SIZE, deadline=goal_deadline)
        sync0, sync1, sync2, sync3, payload_len, _seq, _reserved = struct.unpack(HEADER_FMT, header)
        if (sync0, sync1, sync2, sync3) != SYNC_WORD:
            got = " ".join(f"{byte:02X}" for byte in (sync0, sync1, sync2, sync3))
            expected = " ".join(f"{byte:02X}" for byte in SYNC_WORD)
            raise ValueError(f"invalid X30 response sync word: got {got}, expected {expected}")

        payload = recv_exact(sock, payload_len, deadline=goal_deadline) if payload_len > 0 else b""
        return payload.decode("utf-8", errors="replace")


def parse_items(xml_content: str) -> dict[str, str]:
    root = ET.fromstring(xml_content)
    items = root.find("Items")
    if items is None:
        return {}
    return {child.tag: (child.text or "") for child in list(items)}


def _pick(items: dict[str, str], *names: str) -> str | None:
    lower = {key.lower(): value for key, value in items.items()}
    for name in names:
        if name in items:
            return items[name]
        value = lower.get(name.lower())
        if value is not None:
            return value
    return None


def _to_float(value: str | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _to_int(value: str | None) -> int | None:
    number = _to_float(value)
    return int(number) if number is not None and number.is_integer() else None


def normalize_nav_target(target: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for field in NAV_TARGET_FIELDS:
        if field in target:
            normalized[field] = target[field]
        elif field in NAV_TARGET_DEFAULTS:
            normalized[field] = NAV_TARGET_DEFAULTS[field]
        else:
            raise ValueError(f"missing navigation target field: {field}")
    return normalized


def _nav_numbers(items: dict[str, str]) -> dict[str, int | None]:
    """Keep invalid values distinct from absent optional fields, without float rounding."""
    values: dict[str, int | None] = {}
    for key, raw in items.items():
        name = key.lower().replace("_", "")
        text = str(raw).strip()
        if name in values or not re.fullmatch(r"[+-]?[0-9]{1,10}", text):
            values[name] = None
        else:
            values[name] = int(text)
    return values


def parse_nav_result(items: dict[str, str]) -> dict[str, Any]:
    """Decode the documented Result and older firmware's ErrorCode independently."""
    values = _nav_numbers(items)
    result = values.get("result")
    error_code = values.get("errorcode")
    error_status = values.get("errorstatus")
    legacy = {0: "success", 1: "failed", 2: "cancelled"}.get(error_code, "unknown")
    outcome = legacy
    if "result" in values:
        outcome = {1: "success", 2: "failed", 3: "cancelled"}.get(result, "unknown")
        if "errorcode" in values and outcome != legacy:
            outcome = "unknown"
    # The existing X30 scripts also define (ErrorCode=0, ErrorStatus=8960) as completed.
    completed = error_code == 0 and error_status == 8960
    if outcome == "success" and values.get("errorstatus", 0) != 0 and not completed:
        outcome = "unknown"
    return {
        "errorCode": error_code,
        "errorStatus": error_status,
        "result": result,
        "outcome": outcome,
        "cancelled": outcome == "cancelled",
        "ok": outcome == "success",
    }


def parse_error_result(items: dict[str, str]) -> dict[str, Any]:
    error_code = _to_int(_pick(items, "ErrorCode", "error_code"))
    return {
        "errorCode": error_code,
        "ok": error_code == 0 if error_code is not None else False,
    }


def query_robot_status(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    xml = build_request_xml("1002")
    raw_xml = send_xml_request(host, port, xml, timeout=timeout, seq=DEFAULT_SEQ)
    items = parse_items(raw_xml)
    return {
        "rawXml": raw_xml,
        "items": items,
    }


def initialize_localization(
    pose: dict[str, Any],
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Send Type=2101 Command=1 to initialize robot localization."""
    items = {
        "PosX": pose["PosX"],
        "PosY": pose["PosY"],
        "PosZ": pose.get("PosZ", 0.0),
        "Yaw": pose["Yaw"],
    }
    xml = build_request_xml("2101", command="1", items=items)
    raw_xml = send_xml_request(host, port, xml, timeout=timeout, seq=DEFAULT_SEQ)
    response_items = parse_items(raw_xml)
    parsed = parse_error_result(response_items)
    return {
        "rawXml": raw_xml,
        "items": response_items,
        "errorCode": parsed["errorCode"],
        "ok": parsed["ok"],
    }


def send_motion_control(
    command: int,
    value: Any = -1,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = DEFAULT_TIMEOUT,
    *, before_send=None,
) -> dict[str, Any]:
    """Send Type=2 motion-control command to the robot."""
    xml = build_request_xml("2", command=str(int(command)), items={"Value": value})
    raw_xml = send_xml_request(host, port, xml, timeout=timeout, seq=DEFAULT_SEQ, before_send=before_send)
    items = parse_items(raw_xml)
    parsed = parse_error_result(items)
    return {
        "rawXml": raw_xml,
        "items": items,
        "errorCode": parsed["errorCode"],
        "ok": parsed["ok"],
    }


def _nav_request(
    msg_type: str, host: str, port: int, timeout: float, items: dict[str, Any] | None = None,
    *, before_send=None, goal_deadline: float | None = None,
) -> dict[str, Any]:
    xml = build_request_xml(msg_type, command="1", items=items)
    options = {"before_send": before_send} if before_send is not None else {}
    if goal_deadline is not None:
        options["goal_deadline"] = goal_deadline
    raw = send_xml_request(host, port, xml, timeout=timeout, seq=DEFAULT_SEQ, **options)
    root = ET.fromstring(raw)
    types = root.findall("Type")
    if len(types) != 1 or len(types[0]) or (types[0].text or "").strip() != msg_type:
        raise ValueError(f"导航回包类型不匹配，预期 Type={msg_type}")
    if msg_type != "1004":
        commands = root.findall("Command")
        if (len(commands) > 1 or (commands and (commands[0].text or "").strip() != "1")
                or len(root.findall("Items")) > 1):
            raise ValueError(f"导航回包结构异常，Type={msg_type}")
    fields = {}
    for child in root.findall("Items/*"):
        if msg_type != "1004" and (child.tag in fields or len(child)):
            raise ValueError(f"导航回包字段重复或格式异常，Type={msg_type}，字段 {child.tag}")
        fields[child.tag] = child.text or ""
    return {"rawXml": raw, "items": fields}


def query_nav_task(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Type 1007. Only a recognized, error-free idle response permits a new task."""
    response = _nav_request("1007", host, port, timeout)
    values = _nav_numbers(response["items"])
    # DeepRoboticsLab/robotserver_sdk include/types.h: TaskStatusResult.value
    # identifies the last goal. It remains nonzero after a cancel or completion.
    state = values.get("navtaskstate")
    if "navtaskstate" not in values and "value" in values and "errorcode" in values:
        state = values.get("status")
    point_id = values.get("value", 0)
    ok = (
        state in (0, 1)
        and values.get("status", state) == state
        and values.get("errorcode", 0) in (0, state)
        and values.get("errorstatus", 0) == 0
        and point_id is not None and 0 <= point_id <= 2**31 - 1
    )
    return {**response, "ok": ok, "idle": ok and state == 0, "state": state if ok else None}


def query_obstacle(host=DEFAULT_HOST, port=DEFAULT_PORT, timeout=0.6):
    """2002 describes the planned path only. Missing data must not imply a clear path."""
    items = _nav_request("2002", host, port, timeout)["items"]
    values = _nav_numbers(items)
    if (values.get("obsstate") not in (0, 1) or values.get("errorcode", 0) != 0
            or values.get("errorstatus", 0) != 0):
        raise ValueError("机器狗未返回有效的路径障碍状态")
    return bool(values["obsstate"])


def cancel_navigation(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Type 1004 acknowledges the request only. It does not confirm the robot has stopped."""
    return _nav_request("1004", host, port, timeout)


def send_nav_goal(
    target: dict[str, Any],
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = DEFAULT_TIMEOUT,
    *, before_send=None,
) -> dict[str, Any]:
    """Send one goal. Its timeout covers connection, write and all reply fragments."""
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("X30 导航超时必须是有限正数")
    deadline = time.monotonic() + timeout
    response = _nav_request("1003", host, port, timeout, normalize_nav_target(target),
                            before_send=before_send, goal_deadline=deadline)
    result = {**response, **parse_nav_result(response["items"])}
    _remaining(deadline)
    return result


def summarize_robot_status(items: dict[str, str]) -> dict[str, Any]:
    return {
        "motionState": _to_int(_pick(items, "MotionState", "RobotBasicState", "BasicState")),
        "posX": _to_float(_pick(items, "PosX", "pos_x")),
        "posY": _to_float(_pick(items, "PosY", "pos_y")),
        "posZ": _to_float(_pick(items, "PosZ", "pos_z")),
        "yaw": _to_float(_pick(items, "Yaw", "AngleYaw", "yaw")),
        "electricity": _to_int(_pick(items, "Electricity", "BatteryLevel", "battery_level", "Power", "SOC")),
        "location": _to_int(_pick(items, "Location", "LocationStatus", "location_status")),
        "motorState": _to_int(_pick(items, "MotorState", "motor_state")),
        "chargeState": _to_int(_pick(items, "ChargeState", "charge_state")),
        "controlMode": _to_int(_pick(items, "ControlMode", "control_mode")),
        "onDockState": _to_int(_pick(items, "OnDockState", "on_dock_state")),
    }
