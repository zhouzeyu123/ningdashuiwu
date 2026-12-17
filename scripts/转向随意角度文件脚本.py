# -*- coding: utf-8 -*-
"""
X30机器狗相对转向控制 · 1003方案（含精细化微调）
================================================================
用户需求：
  1. 相对累加转向：每次基于当前朝向再转 N°（连转四次-90回到原位）。
  2. 右转就是真右转，不能被脚本转成左转(180-度数)。
  3. 每次转完更新状态，确认没有回弹。
  4. 精细化：360°转一圈误差15°太大，要更准。

误差来源与精细化思路：
  1003 单次到位容差 ±3~5°（导航栈判"到点"的固有阈值，1003自己突破不了，
  在容差内直接判成功不转）。连转四段90°，偏差同向累加可达~15°。
  精细化方案：1003粗调（转到±5°内、航向已锁定不回弹）+ Type=2慢速角速度
  微调补差。1003把大方向锁死后，剩余小偏差用Type=2开环补转，单次可压到±2°。
  微调有回弹风险（小角度下风险低），故加回弹检测：微调前读两次Yaw，跳变则
  放弃微调、保留1003落点，避免越调越乱。可用 --no-fine 关闭。

设计要点：
  - 1003 的 AngleYaw 是绝对地图航向，相对转向在上位机换算：
        目标绝对航向 = normalize(当前Yaw + 相对角度)
    因 1003 转完的 Yaw 不回弹，每次直接读当前 Yaw 当基准，不需本地文件记忆。
  - 不对相对角度本身归一化（-270°会变成+90°导致方向反），只对结果归一化。
  - 转完用 转向前后的 Yaw 差校验实际转向方向，符号一致才算真右转/真左转。
  - 不强制进踏步态：实测 1003 在力控站立态能正常转。仅微调时才需踏步态。
"""

import os
import argparse
import math
import socket
import struct
import time
import xml.etree.ElementTree as ET
from typing import Optional

# ==================== 基础配置 ====================
HOST = os.environ.get("ROBOT_HOST", "192.168.1.106")
PORT = int(os.environ.get("ROBOT_PORT", "30000"))
SYNC_WORD = (0xEB, 0x90, 0xEB, 0x90)
MSG_SEQ = 1

TURN_DEG = 90.0          # 默认相对转向角度（度），正=左转，负=右转
NAV_TIMEOUT = 60         # 1003 响应超时（秒）
ARRIVE_TOLERANCE_DEG = 3.0   # 1003 到位容差（度），小于此值视为已在目标方向

# ---- 精细化微调参数 ----
FINE_ENABLE = True           # 默认开启微调（--no-fine 关闭）
FINE_TOLERANCE_DEG = 2.0     # 微调目标：偏差小于此值即停（度）
FINE_SPEED = 0.10            # 微调角速度 rad/s（慢速防过冲，协议范围[0,0.45]）
FINE_CMD_PERIOD = 0.20       # 微调指令周期 秒（5Hz，符合3~5Hz）
FINE_MAX_RETRY = 2           # 微调最多循环次数
YAW_STABLE_THRESHOLD_DEG = 1.0  # 读两次Yaw判定"无回弹"的阈值（度）

# ---- 位置修正参数 ----
POS_CORRECT_ENABLE = True    # 默认开启位置修正（--no-pos-correct 关闭）
POS_TOLERANCE_M = 0.08       # 位置偏移阈值（米），超过则用1003拉回基准点

# 1003 默认路径属性
DEFAULT_MAPID = "1"
DEFAULT_GAIT = "0"
DEFAULT_SPEED = "1"
DEFAULT_MANNER = "0"
DEFAULT_OBSMODE = "0"
DEFAULT_NAVMODE = "1"
DEFAULT_TERRAIN = "0"
DEFAULT_POSTURE = "0"

# 1002 运动状态码
MOTION_STATE = {
    0: "趴下", 1: "正在起立", 2: "初始站立", 3: "力控站立",
    4: "踏步", 5: "正在趴下", 6: "软急停", 7: "摔倒", 16: "RL",
}

# 1003 响应错误码
NAV_ERROR_CODE = {0: "成功", 1: "失败", 2: "取消"}
NAV_ERROR_STATUS = {
    0: "无异常（默认值）", 8960: "单点巡检任务执行完成", 8962: "单点巡检任务被取消",
    41729: "运动状态异常，任务失败（软急停/摔倒）", 41730: "电量过低，任务失败",
    41731: "电机过温异常，任务失败", 41732: "正在使用充电器充电，任务失败",
    41745: "导航进程未启动，无法下发任务", 41746: "导航模块通讯异常，无法下发任务",
    41747: "定位状态持续异常（超过30s）", 41748: "地形模块状态异常",
    41761: "发送起立失败", 41762: "执行起立失败", 41763: "切换力控模式失败",
    41764: "切换行走模式失败", 41765: "趴下失败", 41766: "被软急停",
    41767: "切换步态失败", 41768: "切换导航模式失败", 41769: "切换手动模式失败",
    41770: "切换正常/匍匐身高状态失败", 41777: "切换停避障模块速度输入源失败",
    41778: "设置地形图参数失败", 41793: "当前正在执行任务，下发新任务失败",
    41794: "调度退出自主充电失败", 41795: "退出自主充电执行失败",
    41796: "调度进入自主充电失败", 41797: "进入自主充电执行失败",
    41798: "退桩后重定位失败", 41799: "开启累积帧失败", 41800: "关闭累积帧失败",
    41801: "切换地图失败", 41802: "上位机连接断开，自动停止任务",
    41803: "持续停障异常，导航失败", 41804: "导航全局规划失败",
    41805: "持续导航速度未刷新，导航失败", 41806: "自主充电流程中，下发任务失败",
    41881: "重定位失败", 41983: "进程手动重启中，停止任务",
}


# ==================== 协议工具函数 ====================
def now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def build_packet(xml_str: str) -> bytes:
    payload = xml_str.encode("utf-8")
    header = struct.pack("<BBBBHHq", *SYNC_WORD, len(payload), MSG_SEQ, 0)
    return header + payload


def build_request_xml(msg_type: str, command: str = "1",
                      value: Optional[str] = None,
                      items: Optional[dict] = None) -> str:
    root = ET.Element("PatrolDevice")
    ET.SubElement(root, "Type").text = msg_type
    ET.SubElement(root, "Command").text = command
    ET.SubElement(root, "Time").text = now_str()
    items_node = ET.SubElement(root, "Items")
    if items:
        for k, v in items.items():
            ET.SubElement(items_node, k).text = str(v)
    elif value is not None:
        ET.SubElement(items_node, "Value").text = str(value)
    raw_xml = ET.tostring(root, encoding="utf-8").decode("utf-8")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + raw_xml.replace("><", ">\n<")


def recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("socket closed while receiving data")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send_recv(sock: socket.socket, xml_str: str, timeout: int = 10) -> str:
    packet = build_packet(xml_str)
    sock.settimeout(timeout)
    sock.sendall(packet)
    header = recv_exact(sock, 16)
    sync0, sync1, sync2, sync3, payload_len, _seq, _reserved = \
        struct.unpack("<BBBBHHq", header)
    if (sync0, sync1, sync2, sync3) != SYNC_WORD:
        raise ValueError(f"invalid response sync word: "
                         f"{sync0:#x}{sync1:#x}{sync2:#x}{sync3:#x}")
    payload = recv_exact(sock, payload_len)
    return payload.decode("utf-8", errors="ignore")


def parse_items(xml_content: str) -> dict:
    root = ET.fromstring(xml_content)
    items = root.find("Items")
    if items is None:
        return {}
    return {child.tag: (child.text or "") for child in list(items)}


def query_status(sock: socket.socket) -> dict:
    xml = build_request_xml("1002")
    resp = send_recv(sock, xml)
    return parse_items(resp)


def get_field_float(status: dict, *keys) -> Optional[float]:
    for key in keys:
        v = status.get(key)
        if v not in (None, ""):
            try:
                return float(v)
            except ValueError:
                continue
    return None


def get_yaw(sock: socket.socket) -> Optional[float]:
    """读取当前航向角 Yaw（弧度）"""
    status = query_status(sock)
    return get_field_float(status, "Yaw", "yaw", "AngleYaw")


def send_motion(sock: socket.socket, command: int, value: str) -> int:
    """下发 Type=2 运动控制指令，返回 ErrorCode（0=成功，1=失败）"""
    xml = build_request_xml("2", str(command), value)
    resp = send_recv(sock, xml)
    items = parse_items(resp)
    try:
        return int(items.get("ErrorCode", "-1"))
    except ValueError:
        return -1


# ==================== 角度工具 ====================
def deg2rad(deg: float) -> float:
    return deg * math.pi / 180.0


def rad2deg(rad: float) -> float:
    return rad * 180.0 / math.pi


def normalize_angle(delta: float) -> float:
    """归一化到 [-π, π]"""
    return (delta + math.pi) % (2 * math.pi) - math.pi


# ==================== 微调辅助：读稳定Yaw + 确保踏步 ====================
def read_yaw_stable(sock: socket.socket) -> Optional[float]:
    """
    读两次 Yaw 判定是否回弹。
    两次一致（漂移<阈值）= 无回弹，返回第二次值；
    跳变 = 回弹，返回 None（调用方应放弃依赖 Yaw 的操作）。
    """
    y1 = get_yaw(sock)
    if y1 is None:
        return None
    time.sleep(0.4)
    y2 = get_yaw(sock)
    if y2 is None:
        return None
    drift = normalize_angle(y2 - y1)
    if abs(drift) > deg2rad(YAW_STABLE_THRESHOLD_DEG):
        print(f"[回弹检测] 两次读数跳变 {rad2deg(drift):+.2f}°，判定 Yaw 回弹，"
              f"放弃依赖 Yaw 的操作")
        return None
    return y2


def ensure_stepping(sock: socket.socket) -> bool:
    """确保处于踏步态(4)/RL态(16)，Type=2微调需要。仅微调分支调用。"""
    status = query_status(sock)
    motion_str = status.get("MotionState")
    try:
        motion = int(float(motion_str)) if motion_str else -1
    except ValueError:
        motion = -1

    if motion in (4, 16):
        return True
    if motion in (6, 7):
        print(f"[STOP] 机器狗处于 {MOTION_STATE.get(motion)} 状态，禁止微调")
        return False

    print("[微调] 当前非踏步态，下发 开始运动(18) 进入踏步态 ...")
    err = send_motion(sock, 18, "-1")
    if err != 0:
        print(f"[微调] 进入踏步失败 ErrorCode={err}")
        return False
    deadline = time.time() + 8.0
    while time.time() < deadline:
        time.sleep(0.5)
        st = query_status(sock)
        m_str = st.get("MotionState")
        try:
            m = int(float(m_str)) if m_str else -1
        except ValueError:
            m = -1
        if m in (4, 16):
            time.sleep(1.0)  # 踏步稳定
            return True
    print("[微调] 等待进入踏步态超时")
    return False


def stop_rotation(sock: socket.socket) -> None:
    """发速度清零(Command=6)停止旋转"""
    try:
        send_motion(sock, 6, "-1")
    except Exception as e:
        print(f"[微调] 速度清零失败: {e}")


def stand_down(sock: socket.socket) -> None:
    """
    收尾：让机器狗停止踏步、恢复站立态。
    修复"一直踏步"问题：微调的 ensure_stepping 发了 开始运动(18) 进入踏步态，
    但微调结束只发速度清零(6)，机器狗仍原地踏步。这里补发 停止运动(14) + 站立(16)。
    协议支持跳步，踏步态下发站立(16)可直接停止踏步。
    """
    try:
        send_motion(sock, 14, "-1")   # 停止运动
        time.sleep(0.3)
        send_motion(sock, 16, "-1")   # 站立（停止踏步保持站立）
        print("[收尾] 已下发 停止运动(14)+站立(16)，停止踏步")
    except Exception as e:
        print(f"[收尾] 站立指令失败: {e}")


# ==================== 精细化微调 ====================
def fine_tune(sock: socket.socket, target_yaw: float) -> None:
    """
    Type=2 慢速角速度微调，把偏差从 ±5° 压到 ±2° 内。

    流程（每次循环）：
      1. read_yaw_stable 读两次Yaw，回弹则放弃微调（保留1003落点）
      2. 算偏差，<FINE_TOLERANCE 则完成
      3. ensure_stepping 进踏步态（Type=2轴指令需要）
      4. 开环补转偏差角度（慢速，转中不读Yaw避免被回弹误导）
      5. 转完速度清零，进入下一轮校验
    最多 FINE_MAX_RETRY 轮。
    """
    print("-" * 60)
    print(f"[精细化] 开始微调，目标 {rad2deg(target_yaw):+.1f}°，"
          f"容差 ±{FINE_TOLERANCE_DEG}°，最多 {FINE_MAX_RETRY} 次")

    for i in range(1, FINE_MAX_RETRY + 1):
        # 1. 读稳定 Yaw（含回弹检测）
        yaw = read_yaw_stable(sock)
        if yaw is None:
            print("[精细化] Yaw 回弹，放弃微调，保留 1003 落点")
            stand_down(sock)
            return

        delta = normalize_angle(target_yaw - yaw)
        print(f"[精细化] 第{i}次: 当前 Yaw {rad2deg(yaw):+.1f}°，"
              f"偏差 {rad2deg(delta):+.2f}°")

        # 2. 已在容差内，完成
        if abs(delta) < deg2rad(FINE_TOLERANCE_DEG):
            print(f"[精细化] ✅ 已在容差内，精细化完成（偏差 {rad2deg(delta):+.2f}°）")
            stand_down(sock)
            return

        # 3. 确保踏步态
        if not ensure_stepping(sock):
            print("[精细化] 无法进入踏步态，放弃微调")
            stand_down(sock)
            return

        # 4. 开环补转 delta（慢速，转中不读 Yaw）
        turn_left = delta > 0
        cmd = 3 if turn_left else 4
        direction = "左转" if turn_left else "右转"
        duration = abs(delta) / FINE_SPEED
        print(f"[精细化] {direction} 补转 {rad2deg(delta):+.2f}° "
              f"(角速度{FINE_SPEED:.2f}rad/s, {duration:.2f}s)")

        start = time.time()
        try:
            while time.time() - start < duration:
                send_motion(sock, cmd, f"{FINE_SPEED:.3f}")
                time.sleep(FINE_CMD_PERIOD)
        finally:
            stop_rotation(sock)
        time.sleep(0.5)  # 等运动稳定再进入下一轮校验

    # 循环结束，最终校验一次
    yaw = read_yaw_stable(sock)
    if yaw is not None:
        delta = normalize_angle(target_yaw - yaw)
        print(f"[精细化] 微调结束，最终偏差 {rad2deg(delta):+.2f}° "
              f"(目标{rad2deg(target_yaw):+.1f}°, 实际{rad2deg(yaw):+.1f}°)")
        if abs(delta) >= deg2rad(FINE_TOLERANCE_DEG):
            print("[精细化] ⚠️ 仍未达容差，可能 Type=2 微调受回弹影响，"
                  "可加 --no-fine 关闭微调改用纯1003")
    stand_down(sock)   # 微调全程结束，停止踏步恢复站立


# ==================== 位置修正 ====================
def correct_position(sock: socket.socket, base_pos: tuple, target_yaw: float) -> None:
    """
    位置修正：检测转向+微调后的位置偏移，超阈值则用1003拉回基准点。

    流程：
      1. 读当前位置，算与 base_pos 的平面距离
      2. 距离 < POS_TOLERANCE_M：无需修正
      3. 距离 ≥ 阈值：下发1003，坐标=base_pos，AngleYaw=target_yaw，把机器狗拉回原点
         （用1003而非Type=2平移，因1003是导航栈规划路径，到位即停、稳定）
    base_pos = (pos_x, pos_y, pos_z)
    """
    print("-" * 60)
    print("[位置修正] 检测位置偏移 ...")

    status = query_status(sock)
    cur_x = get_field_float(status, "PosX")
    cur_y = get_field_float(status, "PosY")
    cur_z = get_field_float(status, "PosZ")
    if None in (cur_x, cur_y, cur_z):
        print("[位置修正] 无法读取当前位置，跳过")
        return

    base_x, base_y, base_z = base_pos
    dx = cur_x - base_x
    dy = cur_y - base_y
    dz = cur_z - base_z
    dist = math.sqrt(dx * dx + dy * dy + dz * dz)

    print(f"[位置修正] 基准点({base_x:.3f},{base_y:.3f},{base_z:.3f}) -> "
          f"当前({cur_x:.3f},{cur_y:.3f},{cur_z:.3f})  "
          f"偏移 {dist*100:.1f}cm (阈值 {POS_TOLERANCE_M*100:.0f}cm)")

    if dist < POS_TOLERANCE_M:
        print("[位置修正] ✅ 偏移在阈值内，无需修正")
        return

    print(f"[位置修正] 偏移超阈值，下发1003拉回基准点（保持目标航向 {rad2deg(target_yaw):+.1f}°）...")
    nav_items = {
        "Value": "0", "MapID": DEFAULT_MAPID,
        "PosX": f"{base_x:.6f}", "PosY": f"{base_y:.6f}", "PosZ": f"{base_z:.6f}",
        "AngleYaw": f"{target_yaw:.6f}", "PointInfo": "2",
        "Gait": DEFAULT_GAIT, "Speed": DEFAULT_SPEED, "Manner": DEFAULT_MANNER,
        "ObsMode": DEFAULT_OBSMODE, "NavMode": DEFAULT_NAVMODE,
        "Terrain": DEFAULT_TERRAIN, "Posture": DEFAULT_POSTURE,
    }
    request_xml = build_request_xml("1003", "1", items=nav_items)
    try:
        resp_xml = send_recv(sock, request_xml, timeout=NAV_TIMEOUT)
    except socket.timeout:
        print("[位置修正] ⚠️ 1003响应超时，位置可能未修正")
        return

    items = parse_items(resp_xml)
    try:
        err_code = int(items.get("ErrorCode", "-1"))
    except ValueError:
        err_code = -1
    if err_code != 0:
        try:
            err_status = int(items.get("ErrorStatus", "-1"))
        except ValueError:
            err_status = -1
        print(f"[位置修正] ⚠️ 1003失败 ErrorCode={err_code} "
              f"ErrorStatus={err_status}，位置可能未修正")
        return

    # 复核修正结果
    time.sleep(0.5)
    st = query_status(sock)
    nx = get_field_float(st, "PosX")
    ny = get_field_float(st, "PosY")
    nz = get_field_float(st, "PosZ")
    if None not in (nx, ny, nz):
        remain = math.sqrt((nx - base_x) ** 2 + (ny - base_y) ** 2 + (nz - base_z) ** 2)
        print(f"[位置修正] ✅ 已拉回，剩余偏移 {remain*100:.1f}cm")


# ==================== 相对转向主流程 ====================
def turn_relative(sock: socket.socket, turn_rad: float, fine: bool,
                  pos_correct: bool) -> bool:
    """相对转向：基于当前 Yaw 再转 turn_rad 弧度。"""

    # 1. 读当前状态
    status = query_status(sock)
    pos_x = get_field_float(status, "PosX")
    pos_y = get_field_float(status, "PosY")
    pos_z = get_field_float(status, "PosZ")
    base_yaw = get_field_float(status, "Yaw")

    if None in (pos_x, pos_y, pos_z) or base_yaw is None:
        print("[错误] 无法读取当前位置或航向，终止转向")
        return False

    # 记录基准位置（转向前），供位置修正使用
    base_pos = (pos_x, pos_y, pos_z)

    # 2. 目标绝对航向 = 当前Yaw + 相对角度，归一化给1003
    target_yaw = normalize_angle(base_yaw + turn_rad)
    direction = "左转" if turn_rad > 0 else "右转"

    print("=" * 60)
    print(f"指令: {direction} {abs(rad2deg(turn_rad)):.1f}°（相对当前朝向）")
    print(f"转向前 Yaw: {rad2deg(base_yaw):+.1f}°")
    print(f"目标绝对 Yaw: {rad2deg(target_yaw):+.1f}°")
    print(f"位置(原地不动): X={pos_x:.3f} Y={pos_y:.3f} Z={pos_z:.3f}")
    print(f"精细化微调: {'开启' if fine else '关闭'}")
    print("=" * 60)

    # 3. 预检：相对角度过小不转向
    if abs(turn_rad) < deg2rad(ARRIVE_TOLERANCE_DEG):
        print(f"[跳过] 相对角度 {rad2deg(turn_rad):+.1f}° 小于容差，不转向")
        return True

    # 4. 构造1003原地转向任务
    nav_items = {
        "Value": "0", "MapID": DEFAULT_MAPID,
        "PosX": f"{pos_x:.6f}", "PosY": f"{pos_y:.6f}", "PosZ": f"{pos_z:.6f}",
        "AngleYaw": f"{target_yaw:.6f}", "PointInfo": "2",
        "Gait": DEFAULT_GAIT, "Speed": DEFAULT_SPEED, "Manner": DEFAULT_MANNER,
        "ObsMode": DEFAULT_OBSMODE, "NavMode": DEFAULT_NAVMODE,
        "Terrain": DEFAULT_TERRAIN, "Posture": DEFAULT_POSTURE,
    }
    request_xml = build_request_xml("1003", "1", items=nav_items)
    print("[下发] 1003 原地转向任务（粗调）...")
    print(request_xml)
    print("-" * 60)
    print("⏳ 等待机器人执行...")

    # 5. 发送并等待响应
    try:
        resp_xml = send_recv(sock, request_xml, timeout=NAV_TIMEOUT)
    except socket.timeout:
        print(f"[超时] {NAV_TIMEOUT}s 内未收到 1003 响应")
        return False

    items = parse_items(resp_xml)
    try:
        err_code = int(items.get("ErrorCode", "-1"))
    except ValueError:
        err_code = -1
    try:
        err_status = int(items.get("ErrorStatus", "-1"))
    except ValueError:
        err_status = -1

    code_msg = NAV_ERROR_CODE.get(err_code, f"未知错误码: {err_code}")
    status_msg = NAV_ERROR_STATUS.get(err_status, f"未知状态码: {err_status}")
    print(f"[响应] ErrorCode={err_code} ({code_msg}) | ErrorStatus={err_status} ({status_msg})")

    if err_code != 0:
        print(f"[失败] 原始响应: {resp_xml}")
        if err_status == 41793:
            print("       提示：当前正在执行其它任务，请先用 1004 取消后再转向。")
        return False

    # 6. 精细化微调（可选）：把 ±5° 压到 ±2°
    if fine:
        fine_tune(sock, target_yaw)

    # 7. 最终校验：方向 + 锁定
    verify_turn(sock, base_yaw, turn_rad, target_yaw)

    # 8. 收尾：确保停止踏步恢复站立（微调会进踏步态，这里兜底防止一直踏步）
    if fine:
        stand_down(sock)

    # 9. 位置修正：转向+微调会带平移，超阈值则用1003拉回基准点（保持目标航向）
    if pos_correct:
        correct_position(sock, base_pos, target_yaw)
    return True


def verify_turn(sock: socket.socket, base_yaw: float, turn_rad: float,
                target_yaw: float) -> None:
    """转完校验：二次读 Yaw 确认无回弹 + 验证实际转向方向。"""
    time.sleep(0.5)
    yaw1 = get_yaw(sock)
    time.sleep(1.0)
    yaw2 = get_yaw(sock)

    print("-" * 60)
    if yaw1 is None or yaw2 is None:
        print("[校验] 未能读取转后 Yaw，跳过校验")
        return

    print(f"[状态更新] 转向后 Yaw：第1次 {rad2deg(yaw1):+.1f}°，第2次 {rad2deg(yaw2):+.1f}°")

    # 锁定判定
    drift = normalize_angle(yaw2 - yaw1)
    if abs(drift) < deg2rad(YAW_STABLE_THRESHOLD_DEG):
        print(f"[锁定] ✅ 两次读数一致（漂移 {rad2deg(drift):+.2f}°），航向已锁定无回弹")
    else:
        print(f"[警告] ❌ 两次读数跳变 {rad2deg(drift):+.2f}°，定位可能丢锁/回弹")

    # 方向校验
    actual = normalize_angle(yaw2 - base_yaw)
    print(f"[方向校验] 指定 {rad2deg(turn_rad):+.1f}°，实际转了 {rad2deg(actual):+.1f}°")
    if math.copysign(1, actual) == math.copysign(1, turn_rad):
        print(f"          ✅ 方向正确（{'真左转' if turn_rad > 0 else '真右转'}）")
    else:
        print(f"          ❌ 方向相反！")

    # 到位偏差
    target_delta = normalize_angle(yaw2 - target_yaw)
    print(f"[到位] 转后 Yaw {rad2deg(yaw2):+.1f}° 与目标 {rad2deg(target_yaw):+.1f}° "
          f"偏差 {rad2deg(target_delta):+.2f}°")


# ==================== 主入口 ====================
def main() -> None:
    parser = argparse.ArgumentParser(
        description="X30机器狗相对转向（1003+精细化微调，相对累加，真右转/真左转）")
    parser.add_argument("--host", default=HOST, help="机器狗TCP IP地址")
    parser.add_argument("--port", default=PORT, type=int, help="机器狗TCP端口")
    parser.add_argument("--turn-deg", type=float, default=TURN_DEG,
                        help="相对转向角度（度）：正=左转，负=右转")
    parser.add_argument("--no-fine", action="store_true",
                        help="关闭精细化微调，仅用1003（精度±5°但无回弹风险）")
    parser.add_argument("--no-pos-correct", action="store_true",
                        help="关闭位置修正（转向后不拉回基准点）")
    args = parser.parse_args()

    turn_rad = deg2rad(args.turn_deg)
    fine = FINE_ENABLE and not args.no_fine
    pos_correct = POS_CORRECT_ENABLE and not args.no_pos_correct
    direction = "左转" if turn_rad > 0 else "右转"
    print(f"指令: {direction} {abs(args.turn_deg):.1f}° | "
          f"精细化: {'开' if fine else '关'} | 位置修正: {'开' if pos_correct else '关'}")

    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(10)
        print(f"正在连接机器狗 {args.host}:{args.port} ...")
        sock.connect((args.host, args.port))
        print("✅ 连接成功")

        ok = turn_relative(sock, turn_rad, fine, pos_correct)
        if not ok:
            raise SystemExit(1)

    except KeyboardInterrupt:
        print("\n[中断] 用户中断，停止旋转并站立 ...")
        if sock:
            stop_rotation(sock)
            stand_down(sock)
    except ConnectionRefusedError:
        print("❌ 连接被拒绝，请检查机器狗IP和端口是否正确")
        raise SystemExit(1)
    except Exception as e:
        print(f"⚠️ 执行异常: {e}")
        if sock:
            try:
                stop_rotation(sock)
                stand_down(sock)
            except Exception:
                pass
        raise SystemExit(1)
    finally:
        if sock:
            sock.close()
            print("🔌 连接已关闭")


if __name__ == "__main__":
    main()
