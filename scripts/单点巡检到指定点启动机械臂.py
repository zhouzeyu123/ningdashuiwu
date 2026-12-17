# -*- coding: UTF-8 -*-
# 1003.py - X30机器狗单点导航任务下发
# 协议对应：Type=1003 下发导航任务，Command=1

import math
import os
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
import time

# ==================== 核心配置区 ====================
HOST = os.environ.get("ROBOT_HOST", "192.168.1.106")   # 机器狗IP，与1002保持一致
PORT = int(os.environ.get("ROBOT_PORT", "30000"))              # 机器狗TCP服务端口
NAV_TIMEOUT = 600         # 等待导航结果的最长时间（秒）
MAX_DWELL_SECONDS = 10 * 60  # 到达任务点后的最长停留时间（秒）
ARM_START_DELAY = 40.0    # 底层驱动实际启动后至少等待40秒
RETREAT_METERS = 1.0      # 按压任务结束后倒退距离（米）
RETREAT_TIMEOUT = 120     # 倒退导航响应超时（秒）
ARM_WORKSPACE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "press_button"))
ARM_HARDWARE_SCRIPT = os.path.join(ARM_WORKSPACE, "start_panel_hardware.py")
ARM_PRESS_SCRIPT = os.path.join(ARM_WORKSPACE, "start_yellow_middle_press.py")
ARM_RETURN_GUARD_SCRIPT = os.path.join(ARM_WORKSPACE, "arm_return_guard.py")
ARM_PRESS_STOP_TIMEOUT = 90.0  # 留出上层取消、等待反馈及安全返回的时间
ARM_START_MARKER = "/tmp/alicia_m_panel_hardware_start.marker"

# 导航目标点配置：第0张地图，第1个点
NAV_TARGET = {
    "Value": "1",          # 目标点编号：第1个点
    "MapID": "0",          # 所属栅格地图：第0张地图
    "PosX": "1.2893803",         # 1002状态查询得到的当前位置（米）
    "PosY": "0.49868125",        # 1002状态查询得到的当前位置（米）
    "PosZ": "0.44960824",        # 1002状态查询得到的当前位置（米）
    "AngleYaw": "-1.4749765",    # 1002状态查询得到的当前航向（弧度）
    "PointInfo": "1",      # 目标点类型：0=过渡点 1=任务点 2=站立点 3=充电点
    "DwellTime": "600",    # 本地停留时间（秒），不发送给机器狗
    "Gait": "0",         
#行走步态 = 0
#复杂路面越障步态 = 1
#斜坡/防滑步态 = 2
#感知楼梯步态 = 4
#累积帧楼梯步态 = 6
#累积帧45°楼梯步态 = 7
#L行走步态 = 100
#山地步态 = 101
#L楼梯步态 = 102

    "Speed": "1",          # 速度等级：0=正常 1=低速 2=高速
    "Manner": "0",         # 运动方式：0=前进行走 1=倒退行走
    "ObsMode": "0",        # 避障开关：0=开启导航避障 1=关闭
    "NavMode": "1",        # 导航方式：0=直线导航 1=自主导航
    "Terrain": "0",        # 地形图模式：0=实心地面（常规水泥/平地）
#实心地面模式 = 0
#镂空地面模式 = 1
#无踢面楼梯模式 = 2
#累积帧模式 = 3
    "Posture": "0",        # 身体高度：0=正常高度 1=匍匐高度
}

# 协议头固定参数（与1002协议完全对齐）
SYNC_WORD = (0xeb, 0x90, 0xeb, 0x90)
MSG_SEQ = 1               # 报文序列号

# ==================== 错误码映射表 ====================
ERROR_CODE = {
    0: "导航任务执行成功",
    1: "导航任务执行失败",
    2: "导航任务被取消"
}

ERROR_STATUS = {
    0: "无异常（默认值）",
    8960: "单点巡检任务执行完成",
    8962: "单点巡检任务被取消",
    41729: "运动状态异常，任务失败（软急停、摔倒）",
    41730: "电量过低，任务失败",
    41731: "电机过温异常，任务失败",
    41732: "正在使用充电器充电，任务失败",
    41745: "导航进程未启动，无法下发任务",
    41746: "导航模块通讯异常，无法下发任务",
    41747: "定位状态持续异常（超过30s）",
    41748: "地形模块状态异常",
    41761: "发送起立指令失败",
    41762: "执行起立动作失败",
    41763: "切换力控模式失败",
    41764: "切换行走模式失败",
    41765: "趴下动作失败",
    41766: "触发软急停，任务中断",
    41767: "切换步态失败",
    41768: "切换导航模式失败",
    41769: "切换手动模式失败",
    41770: "切换身体高度状态失败",
    41777: "切换停避障模块速度输入源失败",
    41778: "设置地形图参数失败",
    41793: "当前正在执行任务，下发新任务失败",
    41794: "调度退出自主充电失败",
    41795: "退出自主充电执行失败",
    41796: "调度进入自主充电失败",
    41797: "进入自主充电执行失败",
    41798: "退桩后重定位失败",
    41799: "开启累积帧模式失败",
    41800: "关闭累积帧模式失败",
    41801: "切换地图失败",
    41802: "上位机连接断开，自动停止任务",
    41803: "持续停障异常，导航失败",
    41804: "导航全局路径规划失败",
    41805: "导航速度持续未刷新，任务失败",
    41806: "自主充电流程中，禁止下发任务",
    41881: "重定位失败",
    41983: "进程手动重启中，任务停止"
}

# ==================== 协议封装函数 ====================
def build_x30_packet(xml_str: str) -> bytes:
    """构造X30标准协议报文：16字节头部 + XML数据体"""
    xml_payload = xml_str.encode("utf-8")
    # 头部结构：4字节同步字 + 2字节数据长度(小端) + 2字节报文ID(小端) + 8字节预留
    header = struct.pack(
        "<BBBBHHq",
        *SYNC_WORD,
        len(xml_payload),
        MSG_SEQ,
        0
    )
    return header + xml_payload

def build_request_xml(config: dict, msg_type: str = "1003") -> str:
    """构造1002状态查询或1003导航请求XML报文。"""
    root = ET.Element("PatrolDevice")
    ET.SubElement(root, "Type").text = msg_type
    ET.SubElement(root, "Command").text = "1"
    ET.SubElement(root, "Time").text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    
    items_node = ET.SubElement(root, "Items")
    for key, value in config.items():
        if key == "DwellTime":
            continue
        ET.SubElement(items_node, key).text = value
    
    # 格式化XML并添加声明
    raw_xml = ET.tostring(root, encoding="utf-8").decode("utf-8")
    formatted_xml = raw_xml.replace("><", ">\n<")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + formatted_xml

def parse_nav_response(raw_data: bytes) -> dict:
    """解析导航响应报文，跳过16字节头部，返回结构化结果"""
    if len(raw_data) <= 16:
        return {"ok": False, "msg": "响应报文长度不足，无效数据"}
    
    # 跳过16字节二进制协议头
    xml_content = raw_data[16:].decode("utf-8", errors="ignore")
    try:
        root = ET.fromstring(xml_content)
        items = root.find("Items")
        if items is None:
            return {"ok": False, "msg": "响应缺失Items节点", "raw": xml_content}
        
        point_id = items.findtext("Value", "未知")
        err_code = int(items.findtext("ErrorCode", "-1"))
        err_status = int(items.findtext("ErrorStatus", "-1"))
        
        return {
            "ok": err_code == 0,
            "point_id": point_id,
            "error_code": err_code,
            "code_msg": ERROR_CODE.get(err_code, "未知错误码"),
            "error_status": err_status,
            "status_msg": ERROR_STATUS.get(err_status, "未知错误状态"),
            "raw_xml": xml_content
        }
    except Exception as e:
        return {"ok": False, "msg": f"XML解析失败: {str(e)}", "raw": xml_content}


def recv_exact(sock: socket.socket, size: int) -> bytes:
    """按协议长度接收完整数据，避免 TCP 分包导致 XML 不完整。"""
    chunks = []
    while size > 0:
        chunk = sock.recv(size)
        if not chunk:
            raise ConnectionError("连接已关闭，响应报文未接收完整")
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def recv_nav_response(sock: socket.socket) -> bytes:
    """接收并校验 16 字节协议头及其声明长度的 XML 数据体。"""
    header = recv_exact(sock, 16)
    sync0, sync1, sync2, sync3, payload_len, _seq, _reserved = struct.unpack("<BBBBHHq", header)
    if (sync0, sync1, sync2, sync3) != SYNC_WORD:
        raise ValueError("导航响应同步字无效")
    return header + recv_exact(sock, payload_len)


def send_request(xml_str: str, timeout: int) -> bytes:
    """新建连接发送请求，并接收完整响应。"""
    with socket.create_connection((HOST, PORT), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(build_x30_packet(xml_str))
        return recv_nav_response(sock)


def driver_ready(started_after: float) -> bool:
    """确认本次启动的底层驱动已运行至少40秒。"""
    try:
        with open(ARM_START_MARKER, encoding="utf-8") as marker:
            values = dict(line.strip().split("=", 1) for line in marker if "=" in line)
        launch_started_at = float(values["started_at_sec"])
        return launch_started_at >= started_after and time.time() - launch_started_at >= ARM_START_DELAY
    except (OSError, KeyError, ValueError):
        return False


def stop_arm_script(proc: subprocess.Popen, label: str, timeout: float = 25.0) -> bool:
    """用脚本自己的Ctrl+C清理流程停止子进程。"""
    if proc is None or proc.poll() is not None:
        return True
    try:
        os.killpg(proc.pid, signal.SIGINT)
    except ProcessLookupError:
        pass  # 检查进程状态后，它可能刚好自行退出。
    except OSError as exc:
        print(f"[ARM] 无法停止{label}：{exc}；取消后退", flush=True)
        return False
    try:
        proc.wait(timeout=timeout)
        print(f"[ARM] {label} 已停止", flush=True)
        return True
    except subprocess.TimeoutExpired as exc:
        print(f"[ARM] {label} 未能确认停止：{exc}；取消后退", flush=True)
        return False


def run_arm_return_guard(mode: str, snapshot: str, nonce: str, started_at: float) -> bool:
    """仅订阅新鲜关节反馈，记录初始姿态或验证归位；不发送运动命令。"""
    command = [
        sys.executable, "-u", ARM_RETURN_GUARD_SCRIPT, mode,
        "--snapshot", snapshot, "--nonce", nonce,
        "--run-started-at", repr(started_at), "--timeout", "10",
    ]
    shell_command = (
        "set -eo pipefail; "
        "source /opt/ros/humble/setup.bash; "
        f"source {shlex.quote(os.path.join(ARM_WORKSPACE, 'install', 'setup.bash'))}; "
        f"exec {shlex.join(command)}"
    )
    try:
        result = subprocess.run(
            ["bash", "-lc", shell_command], cwd=ARM_WORKSPACE,
            check=False, timeout=15.0,
        )
        if result.returncode == 0:
            return True
        print(f"[ARM] 关节归位联锁 {mode} 未通过（退出码 {result.returncode}）；取消后退", flush=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"[ARM] 关节归位联锁 {mode} 无法完成：{exc}；取消后退", flush=True)
    return False


def run_arm_at_task_point(config: dict) -> bool:
    """按压结束后，实测机械臂归位且两个进程退出，才允许底盘后退。"""
    if config.get("PointInfo") != "1":
        return False
    try:
        requested_seconds = float(config.get("DwellTime", "0"))
    except ValueError:
        requested_seconds = 0.0
    dwell_seconds = min(max(0.0, requested_seconds), MAX_DWELL_SECONDS)
    if dwell_seconds <= 0:
        return False
    for script_path in (ARM_HARDWARE_SCRIPT, ARM_PRESS_SCRIPT, ARM_RETURN_GUARD_SCRIPT):
        if not os.path.isfile(script_path):
            print(f"[ARM] 启动脚本不存在：{script_path}", flush=True)
            return False

    print(f"[DWELL] 已到达任务点，机械臂操作最长 {dwell_seconds:g} 秒", flush=True)
    deadline = time.monotonic() + dwell_seconds
    hardware_proc = None
    press_proc = None
    press_started = False
    capture_ok = False
    return_verified = False
    cleanup_ok = False
    interrupted = False
    started_after = time.time()
    evidence_dir = tempfile.TemporaryDirectory(prefix="alicia_arm_return_")
    snapshot_path = os.path.join(evidence_dir.name, "initial_joints.json")
    nonce = uuid.uuid4().hex
    try:
        hardware_proc = subprocess.Popen(
            [sys.executable, "-u", ARM_HARDWARE_SCRIPT], cwd=ARM_WORKSPACE,
            start_new_session=True,
        )
        first_started_at = time.monotonic()
        print("[ARM] 已启动底层硬件脚本，等待驱动实际运行满40秒", flush=True)

        while time.monotonic() < deadline and hardware_proc.poll() is None:
            if (time.monotonic() - first_started_at >= ARM_START_DELAY
                    and driver_ready(started_after)):
                break
            time.sleep(0.5)

        if hardware_proc.poll() is not None:
            print(f"[ARM] 底层硬件脚本提前退出（退出码 {hardware_proc.returncode}）", flush=True)
        elif time.monotonic() >= deadline:
            print("[DWELL] 十分钟已到，第二个脚本未启动", flush=True)
        else:
            capture_ok = run_arm_return_guard("capture", snapshot_path, nonce, started_after)
            if not capture_ok:
                print("[ARM] 无法记录可信的初始关节姿态，停止本次机械臂任务并取消后退", flush=True)
            elif hardware_proc.poll() is not None or time.monotonic() >= deadline:
                print("[ARM] 初始姿态记录后驱动退出或停留到期，取消按压与后退", flush=True)
            else:
                press_proc = subprocess.Popen(
                    [sys.executable, "-u", ARM_PRESS_SCRIPT], cwd=ARM_WORKSPACE,
                    start_new_session=True,
                )
                press_started = True
                print("[ARM] 已启动黄色按钮按压脚本", flush=True)
                while time.monotonic() < deadline:
                    if press_proc.poll() is not None:
                        print(f"[ARM] 按压脚本已结束（退出码 {press_proc.returncode}），提前结束停留", flush=True)
                        break
                    if hardware_proc.poll() is not None:
                        print("[ARM] 底层硬件脚本提前退出，停止按压任务", flush=True)
                        break
                    time.sleep(0.5)
                else:
                    print("[DWELL] 十分钟已到，停止按压任务", flush=True)
    except KeyboardInterrupt:
        interrupted = True
        print("[ARM] 收到中断，停止机械臂任务并取消底盘后退", flush=True)
    except OSError as exc:
        print(f"[ARM] 启动机械臂脚本失败：{exc}", flush=True)
    finally:
        # 再次中断仍会取消后退，但不得打断两个子进程的清理。
        def record_cleanup_interrupt(_signum, _frame):
            nonlocal interrupted
            interrupted = True
            print("[ARM] 清理期间收到中断，继续停止进程并取消底盘后退", flush=True)

        previous_sigint = signal.signal(signal.SIGINT, record_cleanup_interrupt)
        press_stopped = False
        try:
            try:
                press_stopped = stop_arm_script(
                    press_proc, "黄色按钮按压脚本", timeout=ARM_PRESS_STOP_TIMEOUT)
                if (not interrupted and press_started and capture_ok and press_stopped
                        and hardware_proc is not None and hardware_proc.poll() is None):
                    return_verified = run_arm_return_guard(
                        "verify", snapshot_path, nonce, started_after)
                elif press_started and not interrupted:
                    print("[ARM] 按压未确认停止或底层反馈已不可用，无法验证归位；取消后退", flush=True)
            finally:
                # 驱动提供反馈时验证；验证失败也必须清理驱动。
                hardware_stopped = stop_arm_script(hardware_proc, "底层硬件脚本")
                cleanup_ok = press_stopped and hardware_stopped
        finally:
            signal.signal(signal.SIGINT, previous_sigint)
            evidence_dir.cleanup()

    allowed = press_started and capture_ok and return_verified and cleanup_ok and not interrupted
    if allowed:
        print("[ARM] 已确认机械臂归位静止且两个脚本退出，允许底盘后退", flush=True)
    else:
        print("[ARM] 归位或退出证据不完整，底盘保持当前位置，不执行后退", flush=True)
    return allowed


def retreat_one_meter(config: dict) -> None:
    """读取当前位置，保持当前航向，用1003直线倒退导航1米。"""
    status_raw = send_request(build_request_xml({}, "1002"), timeout=10)
    status_root = ET.fromstring(status_raw[16:].decode("utf-8"))
    items = status_root.find("Items")
    if items is None:
        raise ValueError("1002状态响应缺少Items，无法确定后退起点")
    status_code = items.findtext("ErrorCode")
    if status_code not in (None, "0"):
        raise ValueError(f"1002状态查询失败（ErrorCode={status_code}），取消后退")
    status_map = items.findtext("MapID")
    if status_map and status_map != config["MapID"]:
        raise ValueError(f"当前地图{status_map}与目标地图{config['MapID']}不同，取消后退")

    x = float(items.findtext("PosX"))
    y = float(items.findtext("PosY"))
    z = float(items.findtext("PosZ"))
    yaw = float(items.findtext("AngleYaw") or items.findtext("Yaw"))
    if not all(math.isfinite(value) for value in (x, y, z, yaw)):
        raise ValueError("1002返回的坐标或航向无效，取消后退")

    retreat_target = config.copy()
    retreat_target.update({
        "Value": "2",
        "PosX": f"{x - RETREAT_METERS * math.cos(yaw):.6f}",
        "PosY": f"{y - RETREAT_METERS * math.sin(yaw):.6f}",
        "PosZ": f"{z:.6f}",
        "AngleYaw": f"{yaw:.7f}",
        "PointInfo": "0",
        "Manner": "1",
        "NavMode": "0",
    })
    print(
        f"[RETREAT] 从({x:.3f}, {y:.3f})向后导航1米，"
        f"目标({retreat_target['PosX']}, {retreat_target['PosY']})",
        flush=True,
    )
    response = send_request(build_request_xml(retreat_target), timeout=RETREAT_TIMEOUT)
    result = parse_nav_response(response)
    if "code_msg" not in result or not result["ok"]:
        raise RuntimeError(f"后退导航失败：{result.get('msg', result.get('status_msg', '未知错误'))}")
    print("[RETREAT] 后退导航完成", flush=True)

# ==================== 主执行逻辑 ====================
def can_reach_dog(timeout=1.5):
    """探测机器狗是否可达。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((HOST, PORT))
        s.close()
        return True
    except Exception:
        return False


def main():
    print("=" * 45)
    print("       X30 机器狗单点导航任务下发")
    print("=" * 45)
    print(f"目标地图: MapID = {NAV_TARGET['MapID']}")
    print(f"目标点编号: {NAV_TARGET['Value']}")
    print(f"目标坐标: ({NAV_TARGET['PosX']}, {NAV_TARGET['PosY']}, {NAV_TARGET['PosZ']}) m")
    print(f"目标朝向: {NAV_TARGET['AngleYaw']} rad")
    print("-" * 45)

    # 机器狗不可达时报错退出
    if not can_reach_dog():
        print("❌ 未连接到机器狗(192.168.1.106:30000)，无法执行导航", flush=True)
        sys.exit(1)

    sock = None
    try:
        # 建立TCP连接
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(NAV_TIMEOUT)
        print(f"正在连接机器狗 {HOST}:{PORT} ...")
        sock.connect((HOST, PORT))
        print("✅ 连接成功")

        # 构造并发送导航指令
        request_xml = build_request_xml(NAV_TARGET)
        packet = build_x30_packet(request_xml)
        print("\n📤 下发导航请求：")
        print(request_xml)
        print("-" * 45)
        
        sock.sendall(packet)
        print("⏳ 指令已下发，机器人自动切换导航模式，等待任务执行完成...")
        print("  （协议规定：任务执行完毕后才会返回响应，请耐心等待）")

        # 接收执行结果
        resp_data = recv_nav_response(sock)

        # 解析并打印结果
        result = parse_nav_response(resp_data)
        if "code_msg" not in result:
            print(f"\n❌ 导航响应无效: {result.get('msg', '未知原因')}")
            return
        print("\n" + "=" * 45)
        print("           导航任务执行结果")
        print("=" * 45)
        print(f"目标点编号: {result['point_id']}")
        print(f"执行结果: {result['code_msg']}")
        print(f"状态详情: {result['status_msg']}")
        
        if not result["ok"]:
            print(f"\n原始响应: {result.get('raw_xml', '')}")
        else:
            # 到点后关闭导航连接，再执行机械臂任务与后退导航。
            sock.close()
            sock = None
            print("\n🔌 导航连接已关闭")
            if run_arm_at_task_point(NAV_TARGET):
                retreat_one_meter(NAV_TARGET)

    except socket.timeout:
        print("\n⏱️  等待响应超时，任务可能仍在执行或已异常中断")
    except ConnectionRefusedError:
        print("❌ 连接被拒绝，请检查机器狗IP和端口是否正确")
    except OSError as e:
        print(f"🌐 网络错误: {e}")
    except Exception as e:
        print(f"⚠️  执行异常: {e}")
    finally:
        if sock:
            sock.close()
            print("\n🔌 连接已关闭")

if __name__ == "__main__":
    main()
