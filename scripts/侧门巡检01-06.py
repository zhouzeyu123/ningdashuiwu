
# -*- coding: utf-8 -*-
"""
X30机器狗多点巡检导航实现
核心逻辑：
1. 遍历预设的多个导航点位，逐个处理
2. 每个点位下发前，用1002协议查询机器人状态（电量、定位、运动状态等）
3. 状态检查通过后，用1003协议下发该点位的单点导航指令
4. 等待该点位导航完成（或超时），获取执行结果
5. 若为任务点，到达后按设定时间停留，再处理下一个点位
6. 支持异常处理：可选单点失败后是否继续后续点位
"""

import argparse
import socket
import struct
import time
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional
import sys
import os

# ==================== 实时日志镜像 ====================
# 巡检脚本输出同时写到这个文件，后端会 tail 它实时推给前端
_LOG_MIRROR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "logs", "patrol_live.log")
os.makedirs(os.path.dirname(_LOG_MIRROR), exist_ok=True)

class _TeeWriter:
    """同时写 stdout 和日志文件的 writer，保证实时刷新。"""
    def __init__(self, mirror_path):
        self._stdout = sys.__stdout__
        self._f = open(mirror_path, "w", encoding="utf-8", buffering=1)  # 行缓冲
    def write(self, text):
        self._stdout.write(text)
        self._f.write(text)
        self._f.flush()
        self._stdout.flush()
    def flush(self):
        self._stdout.flush()
        self._f.flush()

sys.stdout = _TeeWriter(_LOG_MIRROR)

# ==================== 基础配置（需根据实际环境修改） ====================
# 机器狗TCP连接信息
HOST = os.environ.get("ROBOT_HOST", "192.168.1.106")  # 机器狗IP，和单点导航保持一致
PORT = int(os.environ.get("ROBOT_PORT", "30000"))             # 机器狗TCP服务端口

# 协议固定参数（和1002/1003协议对齐）
SYNC_WORD = (0xEB, 0x90, 0xEB, 0x90)  # 协议头同步字，固定值
MSG_SEQ = 1                           # 报文序列号，默认1即可

# 安全检查开关（调试阶段可关闭）
REQUIRE_SAFE_STATE = False  # 是否开启导航前安全检查（电量、定位、运动状态）
MIN_BATTERY_LEVEL = 20      # 最低允许导航的电量阈值（%）

# ==================== 导航路线配置（核心！需替换为实际点位） ====================
# 巡检路线：列表中每个字典对应一个1003单点导航的参数
# 可根据实际地图添加/删除/修改点位，字段含义和1003协议一致
ROUTE_POINTS: List[Dict[str, str]] = [
     {
        "Name": "巡检点01第一个点",          # 点位名称（自定义，便于识别）
        "Value": "01",              # 目标点编号（自定义，和MapID配合）
        "MapID": "0",              # 所属栅格地图ID（和机器人地图配置一致）
        "PosX": "26.072475",       # 目标X坐标（米，从地图导出）
        "PosY": "-20.210972",    # 目标Y坐标（米，从地图导出）
        "PosZ": "-0.68468565",      # 目标Z坐标（米，从地图导出）
        "AngleYaw": "1.0581725",# 目标朝向（弧度，0为初始航向）
        "PointInfo": "0",          # 点位类型：0=过渡点 1=任务点 2=站立点 3=充电点
        "DwellTime": "10",         # 仅任务点生效：到达后停留时间（秒）
        "Gait": "0",               # 导航步态（7/100=L行走步态，适配常规平地）
        "Speed": "1",              # 速度等级：0=正常 1=低速 2=高速
        "Manner": "0",             # 运动方式：0=前进 1=倒退
        "ObsMode": "0",            # 避障开关：0=开启 1=关闭
        "NavMode": "1",            # 导航方式：0=直线 1=自主
        "Terrain": "0",            # 地形图模式：0=实心地面（常规平地）
        "Posture": "0",            # 身体高度：0=正常 1=匍匐
    },
    {
        "Name": "巡检点01.5",          # 点位名称（自定义，便于识别）
        "Value": "01.5",              # 目标点编号（自定义，和MapID配合）
        "MapID": "0",              # 所属栅格地图ID（和机器人地图配置一致）
        "PosX": "27.457472",       # 目标X坐标（米，从地图导出）
        "PosY": "-17.726187",    # 目标Y坐标（米，从地图导出）
        "PosZ": "-0.63475317",      # 目标Z坐标（米，从地图导出）
        "AngleYaw": "1.1363347",# 目标朝向（弧度，0为初始航向）
        "PointInfo": "0",          # 点位类型：0=过渡点 1=任务点 2=站立点 3=充电点
        "DwellTime": "10",         # 仅任务点生效：到达后停留时间（秒）
        "Gait": "0",               # 导航步态（7/100=L行走步态，适配常规平地）
        "Speed": "1",              # 速度等级：0=正常 1=低速 2=高速
        "Manner": "0",             # 运动方式：0=前进 1=倒退
        "ObsMode": "0",            # 避障开关：0=开启 1=关闭
        "NavMode": "1",            # 导航方式：0=直线 1=自主
        "Terrain": "0",            # 地形图模式：0=实心地面（常规平地）
        "Posture": "0",            # 身体高度：0=正常 1=匍匐
    },
    {
        "Name": "巡检点02第一个放电声音检测点20s",          # 点位名称（自定义，便于识别）
        "Value": "02",              # 目标点编号（自定义，和MapID配合）
        "MapID": "0",              # 所属栅格地图ID（和机器人地图配置一致）
        "PosX": "28.463509",       # 目标X坐标（米，从地图导出）
        "PosY": "-15.008567",    # 目标Y坐标（米，从地图导出）
        "PosZ": "-0.044543955",      # 目标Z坐标（米，从地图导出）
        "AngleYaw": "1.0775359",# 目标朝向（弧度，0为初始航向）
        "PointInfo": "1",          # 点位类型：0=过渡点 1=任务点 2=站立点 3=充电点
        "DwellTime": "20",         # 仅任务点生效：到达后停留时间（秒）
        "Gait": "4",               # 导航步态（7/100=L行走步态，适配常规平地）
        "Speed": "1",              # 速度等级：0=正常 1=低速 2=高速
        "Manner": "0",             # 运动方式：0=前进 1=倒退
        "ObsMode": "0",            # 避障开关：0=开启 1=关闭
        "NavMode": "1",            # 导航方式：0=直线 1=自主
        "Terrain": "0",            # 地形图模式：0=实心地面（常规平地）
        "Posture": "0",            # 身体高度：0=正常 1=匍匐
    },
    {
        "Name": "巡检点03积水检测点10s",          # 第二个导航点位
        "Value": "03",
        "MapID": "0",
        "PosX": "33.306232",       # 示例坐标，需替换为实际值
        "PosY": "-16.611805",
        "PosZ": "1.1015444",
        "AngleYaw": "-0.40946507",
        "PointInfo": "1",
        "TaskScript": "积水检测.py",  # 任务点到达后执行此检测脚本
        "DwellTime": "10",         # 到达后停留10秒
        "Gait": "4",
        "Speed": "1",
        "Manner": "0",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
    {
        "Name": "巡检点03.5过渡点",          # 第二个导航点位
        "Value": "03.5",
        "MapID": "0",
        "PosX": "33.076214",       # 示例坐标，需替换为实际值
        "PosY": "-16.553059",
        "PosZ": "1.0656869",
        "AngleYaw": "2.7186217",
        "PointInfo": "0",
        "DwellTime": "20",         # 到达后停留10秒
        "Gait": "4",
        "Speed": "1",
        "Manner": "0",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
    # 可继续添加更多点位...
    {
        "Name": "巡检点04停留观察",          # 第三个导航点位
        "Value": "04",
        "MapID": "0",
        "PosX": "28.317326",       # 示例坐标，需替换为实际值
        "PosY": "-14.242918",
        "PosZ": "-0.059210885",
        "AngleYaw": "2.663379",
        "PointInfo": "1",
        "DwellTime": "20",         # 到达后停留20秒
        "Gait": "4",
        "Speed": "1",
        "Manner": "0",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
    {
        "Name": "巡检点04.5",          # 第三个导航点位
        "Value": "04.5",
        "MapID": "0",
        "PosX": "28.217596",       # 示例坐标，需替换为实际值
        "PosY": "-14.859894",
        "PosZ": "-0.032383628",
        "AngleYaw": "-1.9945866",
        "PointInfo": "0",
        "DwellTime": "20",         # 到达后停留10秒
        "Gait": "4",
        "Speed": "1",
        "Manner": "0",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
     {
        "Name": "巡检点05",          # 第四个导航点位
        "Value": "05",
        "MapID": "0",
        "PosX": "26.856747",       # 示例坐标，需替换为实际值
        "PosY": "-18.119591",
        "PosZ": "-0.64929235",
        "AngleYaw": "-1.9960332",
        "PointInfo": "0",
        "DwellTime": "10",         # 到达后停留10秒
        "Gait": "4",
        "Speed": "1",
        "Manner": "0",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
     {
        "Name": "巡检点06",          # 第四个导航点位
        "Value": "06",
        "MapID": "0",
        "PosX": "25.974203",       # 示例坐标，需替换为实际值
        "PosY": "-20.607508",
        "PosZ": "-0.68322569",
        "AngleYaw": "-2.0762479",
        "PointInfo": "0",
        "DwellTime": "10",         # 到达后停留10秒
        "Gait": "0",
        "Speed": "1",
        "Manner": "0",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
]

# ==================== 错误码映射（和1003协议一致） ====================
ERROR_CODE = {
    0: "导航任务执行成功",
    1: "导航任务执行失败",
    2: "导航任务被取消",
}

ERROR_STATUS = {
    0: "无异常",
    8960: "单点巡检任务执行完成",
    8962: "单点巡检任务被取消",
    41729: "运动状态异常，任务失败（软急停/摔倒）",
    41730: "电量过低，任务失败",
    41731: "电机过温异常，任务失败",
    41732: "正在使用充电器充电，任务失败",
    41745: "导航进程未启动，无法下发任务",
    41746: "导航模块通信异常，无法下发任务",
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
    41799: "开启累积帧模式失败",
    41800: "关闭累积帧模式失败",
    41801: "切换地图失败",
    41802: "上位机连接断开，自动停止任务",
    41803: "持续停障异常，导航失败",
    41804: "导航全局路径规划失败",
    41805: "导航速度持续未刷新，任务失败",
    41806: "自主充电流程中，禁止下发任务",
    41881: "重定位失败",
    41983: "进程手动重启中，任务停止",
}

# ==================== 工具函数 ====================
def infer_task_script(point: Dict[str, str]) -> str:
    """根据新版路线的点位名称/停留时间推断检测脚本。"""
    task_script = str(point.get("TaskScript", "") or "").strip()
    if task_script:
        return task_script

    name = str(point.get("Name", "") or "")
    if "积水" in name:
        return "积水检测.py"
    return ""


def run_task_script(point):
    """
    在任务点执行对应的检测脚本。
    巡检脚本会在此"暂停"，等检测脚本跑完（进程退出）再继续下一个点位。
    检测脚本的 stdout 会实时透传到本进程的输出，方便后端 stream-json 捕获。
    """
    import subprocess, os
    task_script = infer_task_script(point)
    name = point.get("Name", "")
    if not task_script:
        # 没配检测脚本，只按 DwellTime 停留
        dwell = get_dwell_seconds(point)
        if dwell > 0:
            print(f"[DWELL] {name} 是任务点，停留 {dwell:g} 秒...")
            time.sleep(dwell)
            print(f"[DWELL] {name} 停留完成", flush=True)
        return True

    script_dir = os.path.dirname(os.path.abspath(__file__))
    script_path = os.path.join(script_dir, task_script)
    if not os.path.exists(script_path):
        print(f"[TASK] ⚠️ 检测脚本不存在: {script_path}，跳过检测")
        return False

    print(f"[TASK] ⏸ 巡检暂停，在 {name} 执行检测任务: {task_script}", flush=True)
    print("-" * 50, flush=True)
    try:
        dwell = get_dwell_seconds(point)
        point_value = str(point.get("Value", "")).strip()
        point_label = f"T{point_value}" if point_value else name
        env = os.environ.copy()
        env["MYAPP_DETECT_POINT"] = point_label
        env["MYAPP_DETECT_POINT_NAME"] = name or point_label
        env["MYAPP_DETECT_RUN_ID"] = f"{point_label}_{int(time.time() * 1000)}"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        # 逐行实时读取检测脚本输出，同时写入巡检日志镜像文件
        proc = subprocess.Popen(
            [sys.executable, "-u", script_path],  # -u 禁用缓冲，实时输出
            cwd=script_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
        )
        # 逐行读检测脚本输出，print 会同时写 stdout 和日志镜像文件
        for line in iter(proc.stdout.readline, b''):
            text = line.decode("utf-8", errors="ignore").rstrip("\n")
            if text:
                print(text, flush=True)
        proc.wait(timeout=max(120, int(dwell) + 60))
        ok = proc.returncode == 0
        print("-" * 50, flush=True)
        print(f"[TASK] {'✅' if ok else '⚠️'} 检测任务 {task_script} 完成 (退出码 {proc.returncode})，巡检继续", flush=True)
        return ok
    except subprocess.TimeoutExpired:
        proc.kill()
        print(f"[TASK] ⚠️ 检测任务 {task_script} 超时(120秒)，强制结束，巡检继续")
        return False
    except Exception as e:
        print(f"[TASK] ⚠️ 检测任务 {task_script} 执行异常: {e}，巡检继续")
        return False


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

def now_str() -> str:
    """获取当前时间字符串（用于协议Time字段）"""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def build_packet(xml_str: str) -> bytes:
    """
    构造X30标准协议报文
    :param xml_str: 协议XML数据体
    :return: 完整的二进制报文（16字节头部 + XML体）
    """
    # XML体转字节流
    payload = xml_str.encode("utf-8")
    # 构造16字节协议头：4字节同步字 + 2字节数据长度(小端) + 2字节报文ID + 8字节预留
    header = struct.pack("<BBBBHHq", *SYNC_WORD, len(payload), MSG_SEQ, 0)
    # 头部 + 数据体 = 完整报文
    return header + payload


def build_request_xml(msg_type: str, command: str = "1", items: Optional[Dict[str, str]] = None) -> str:
    """
    构造协议请求的XML字符串
    :param msg_type: 协议类型（1002=状态查询，1003=导航下发）
    :param command: 指令码（默认1）
    :param items: 点位参数字典（1003协议用）
    :return: 格式化的XML字符串
    """
    # 根节点
    root = ET.Element("PatrolDevice")
    ET.SubElement(root, "Type").text = msg_type  # 协议类型
    ET.SubElement(root, "Command").text = command  # 指令码
    ET.SubElement(root, "Time").text = now_str()  # 当前时间
    items_node = ET.SubElement(root, "Items")  # 参数节点

    # 填充点位参数（过滤掉自定义的Name/DwellTime，仅保留1003协议需要的字段）
    if items:
        for key, value in items.items():
            if key in {"Name", "DwellTime", "TaskScript"}:  # 自定义字段，不加入XML
                continue
            ET.SubElement(items_node, key).text = str(value)

    # 格式化XML（便于阅读）
    raw_xml = ET.tostring(root, encoding="utf-8").decode("utf-8")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + raw_xml.replace("><", ">\n<")


def recv_exact(sock: socket.socket, size: int) -> bytes:
    """
    精确接收指定长度的字节数据（解决socket.recv可能分段接收的问题）
    :param sock: TCP套接字
    :param size: 需要接收的字节数
    :return: 完整的字节数据
    """
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:  # 连接断开
            raise ConnectionError("socket closed while receiving data")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send_xml_request(host: str, port: int, xml_str: str, timeout: int) -> str:
    """
    发送XML请求并接收响应
    :param host: 机器狗IP
    :param port: 机器狗端口
    :param xml_str: 构造好的XML请求
    :param timeout: 超时时间（秒）
    :return: 响应的XML字符串
    """
    # 构造二进制报文
    packet = build_packet(xml_str)
    # 创建TCP连接并发送数据
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)  # 设置超时
        sock.connect((host, port))  # 连接机器狗
        sock.sendall(packet)  # 发送完整报文

        # 接收16字节协议头
        header = recv_exact(sock, 16)
        # 解析协议头：同步字、数据长度、报文ID、预留字段
        sync0, sync1, sync2, sync3, payload_len, _seq, _reserved = struct.unpack("<BBBBHHq", header)
        # 校验同步字（防止接收错误数据）
        if (sync0, sync1, sync2, sync3) != SYNC_WORD:
            raise ValueError("invalid response sync word")

        # 接收XML数据体（按协议头中的长度接收）
        payload = recv_exact(sock, payload_len)
        # 字节转字符串（忽略编码错误）
        return payload.decode("utf-8", errors="ignore")


def parse_items(xml_content: str) -> Dict[str, str]:
    """
    解析响应XML中的Items节点，提取键值对
    :param xml_content: 响应的XML字符串
    :return: Items节点下的参数字典
    """
    root = ET.fromstring(xml_content)
    items = root.find("Items")
    if items is None:
        return {}
    # 遍历Items下的所有子节点，返回{节点名: 节点值}
    return {child.tag: (child.text or "") for child in list(items)}


def query_status(host: str, port: int, timeout: int = 10) -> Dict[str, str]:
    """
    用1002协议查询机器人当前状态
    :param host: 机器狗IP
    :param port: 机器狗端口
    :param timeout: 超时时间
    :return: 机器人状态字典（包含电量、定位、运动状态等）
    """
    # 构造1002协议的XML请求
    xml = build_request_xml("1002")
    # 发送请求并接收响应
    response_xml = send_xml_request(host, port, xml, timeout=timeout)
    # 解析响应中的状态参数
    status = parse_items(response_xml)
    status["_raw_xml"] = response_xml  # 保留原始XML，便于调试
    return status


def parse_int(value: Optional[str]) -> Optional[int]:
    """
    安全转换字符串为整数（处理空值/非数字）
    :param value: 待转换的字符串
    :return: 整数，失败则返回None
    """
    if value is None or value == "":
        return None
    try:
        return int(float(value))  # 先转浮点再转整数，兼容小数形式的数字（如"20.0"）
    except ValueError:
        return None


def pick_first(status: Dict[str, str], names: List[str]) -> Optional[str]:
    """
    从状态字典中按别名列表获取第一个存在的字段值（兼容不同固件的字段名大小写/别名）
    :param status: 状态字典
    :param names: 字段别名列表（如["BatteryLevel", "battery_level", "SOC"]）
    :return: 第一个匹配到的字段值，无则返回None
    """
    # 构建小写映射（兼容大小写）
    lower_map = {key.lower(): value for key, value in status.items()}
    # 先查原名字，再查小写名字
    for name in names:
        if name in status:
            return status[name]
        if name.lower() in lower_map:
            return lower_map[name.lower()]
    return None


def summarize_status(status: Dict[str, str]) -> str:
    """
    格式化机器人状态，只保留关键信息（便于打印）
    :param status: 状态字典
    :return: 格式化的状态字符串
    """
    if not status:
        return "未解析到 Items 字段"

    # 关注的关键状态字段（电量、运动状态、定位、坐标等）
    interesting_names = [
        "BatteryLevel", "battery_level", "Power", "SOC",  # 电量相关
        "Voltage", "Current",                             # 电压/电流
        "RobotBasicState", "BasicState", "robot_basic_state",  # 基础运动状态
        "ControlMode", "control_mode",                    # 控制模式
        "Gait", "RobotGaitState", "robot_gait_state",     # 步态状态
        "LocationStatus", "location_status",              # 定位状态
        "PosX", "PosY", "PosZ", "AngleYaw", "Yaw",        # 位置/朝向
        "ErrorCode", "ErrorStatus",                       # 错误码
    ]

    # 提取关键字段的键值对
    parts = []
    for name in interesting_names:
        value = pick_first(status, [name])
        if value is not None:
            parts.append(f"{name}={value}")

    # 有关键字段则拼接，否则返回所有非预留字段
    if parts:
        return " | ".join(parts)
    compact = {k: v for k, v in status.items() if not k.startswith("_")}
    return str(compact)


def check_status_before_nav(status: Dict[str, str]) -> bool:
    """
    导航前安全检查（仅当REQUIRE_SAFE_STATE=True时生效）
    :param status: 机器人状态字典
    :return: True=检查通过，False=检查失败
    """
    if not REQUIRE_SAFE_STATE:  # 关闭安全检查时直接通过
        return True

    # 1. 电量检查
    battery = parse_int(pick_first(status, ["BatteryLevel", "battery_level", "SOC", "Power"]))
    if battery is not None and battery < MIN_BATTERY_LEVEL:
        print(f"[SAFETY] 电量过低: {battery}% < {MIN_BATTERY_LEVEL}%")
        return False

    # 2. 基础运动状态检查（0/5/6为异常状态，不允许导航）
    basic_state = parse_int(pick_first(status, ["RobotBasicState", "BasicState", "robot_basic_state"]))
    if basic_state in {0, 5, 6}:
        print(f"[SAFETY] 本体运动状态不允许导航: basic_state={basic_state}")
        return False

    # 3. 定位状态检查（1=定位丢失）
    location_status = parse_int(pick_first(status, ["LocationStatus", "location_status"]))
    if location_status == 1:
        print("[SAFETY] 定位丢失，禁止下发导航")
        return False

    # 所有检查通过
    return True


def send_nav_point(host: str, port: int, point: Dict[str, str], timeout: int) -> Dict[str, object]:
    """
    下发单个点位的1003导航指令，并返回执行结果
    :param host: 机器狗IP
    :param port: 机器狗端口
    :param point: 点位参数字典
    :param timeout: 导航超时时间（秒）
    :return: 导航结果字典（包含是否成功、错误码、状态信息等）
    """
    # 构造1003协议的XML请求
    xml = build_request_xml("1003", items=point)
    # 发送请求并接收响应
    response_xml = send_xml_request(host, port, xml, timeout=timeout)
    # 解析响应参数
    items = parse_items(response_xml)

    # 提取错误码和状态码
    err_code = parse_int(items.get("ErrorCode"))
    err_status = parse_int(items.get("ErrorStatus"))

    # 构造结果字典
    return {
        "ok": err_code == 0,  # True=导航成功
        "point_id": items.get("Value", point.get("Value", "")),  # 点位编号
        "error_code": err_code,  # 错误码
        "code_msg": ERROR_CODE.get(err_code, f"未知错误码: {err_code}"),  # 错误码说明
        "error_status": err_status,  # 状态码
        "status_msg": ERROR_STATUS.get(err_status, f"未知状态码: {err_status}"),  # 状态码说明
        "raw_xml": response_xml,  # 原始响应XML（便于调试）
    }


def get_dwell_seconds(point: Dict[str, str]) -> float:
    """
    获取点位的停留时间（仅任务点(PointInfo=1)生效）
    :param point: 点位参数字典
    :return: 停留秒数（浮点数）
    """
    # 非任务点直接返回0
    point_info = str(point.get("PointInfo", "0"))
    if point_info != "1":
        return 0.0

    # 解析停留时间（兼容非数字的情况）
    try:
        dwell_seconds = float(point.get("DwellTime", "0"))
    except ValueError:
        dwell_seconds = 0.0

    # 确保停留时间非负
    return max(0.0, dwell_seconds)


def run_route(host: str, port: int, nav_timeout: int, status_timeout: int, continue_on_fail: bool) -> bool:
    """
    执行多点导航主流程
    :param host: 机器狗IP
    :param port: 机器狗端口
    :param nav_timeout: 单个点位导航超时时间（秒）
    :param status_timeout: 状态查询超时时间（秒）
    :param continue_on_fail: 单点失败后是否继续后续点位
    :return: True=全程执行完成，False=中途失败终止
    """
    # 打印任务基本信息
    print("=" * 70)
    print("X30 多点巡检导航任务启动")
    print(f"目标机器狗: {host}:{port}")
    print(f"巡检点数量: {len(ROUTE_POINTS)}")
    print("=" * 70)

    # 机器狗不可达时立即停止
    if not can_reach_dog():
        print(f"❌ 未连接到机器狗 {host}:{port}，巡检任务已停止")
        return False

    # 遍历所有导航点位，逐个处理
    for index, point in enumerate(ROUTE_POINTS, start=1):
        # 提取点位名称（便于日志识别）
        name = point.get("Name", f"点位{index}")
        print()
        print(f"[{index}/{len(ROUTE_POINTS)}] 准备处理点位: {name} (编号={point.get('Value')}, 地图={point.get('MapID')})")

        # 第一步：查询机器人当前状态（1002协议）
        try:
            status = query_status(host, port, timeout=status_timeout)
            print("[1002] 导航前机器人状态:")
            print("       " + summarize_status(status))  # 打印关键状态
        except Exception as exc:
            # 状态查询失败的处理
            print(f"[1002] 状态查询失败: {exc}")
            if not continue_on_fail:  # 不允许失败继续，则终止任务
                return False
            status = {}  # 空状态，后续检查跳过

        # 第二步：安全检查（电量、定位、运动状态）
        if not check_status_before_nav(status):
            print("[STOP] 安全检查未通过，终止多点导航任务")
            return False

        # 第三步：下发1003单点导航指令，并等待执行结果
        print("[1003] 下发单点导航指令，等待机器人执行完成...")
        try:
            # 发送导航指令并接收结果
            result = send_nav_point(host, port, point, timeout=nav_timeout)
        except socket.timeout:
            # 导航超时（机器人未返回响应）
            print(f"[1003] 等待 {name} 响应超时，终止后续点位下发")
            return False
        except Exception as exc:
            # 导航指令下发/解析异常
            print(f"[1003] {name} 导航指令处理异常: {exc}")
            if not continue_on_fail:  # 不允许失败继续，终止任务
                return False
            continue  # 跳过当前点，处理下一个

        # 打印导航结果
        print(f"[1003] {name} 导航结果: {result['code_msg']} | {result['status_msg']}")

        # 导航失败的处理
        if not result["ok"]:
            print("[1003] 原始响应XML:")
            print(result["raw_xml"])  # 打印原始XML，便于调试
            if not continue_on_fail:  # 不允许失败继续，终止任务
                print("[STOP] 当前点位导航失败，终止后续点位下发")
                return False

        # 第四步：任务点执行检测脚本（仅PointInfo=1且导航成功时生效）
        point_info = str(point.get("PointInfo", "0"))
        if result["ok"] and point_info == "1":
            # 巡检暂停，执行检测任务脚本，跑完后再继续下一个点位
            run_task_script(point)
        elif result["ok"] and get_dwell_seconds(point) > 0:
            # 非任务点但有DwellTime(如站立点)，简单停留
            dwell_seconds = get_dwell_seconds(point)
            print(f"[DWELL] {name} 停留 {dwell_seconds:g} 秒...")
            time.sleep(dwell_seconds)

        # 点位间短暂延迟（避免指令下发过快）
        time.sleep(0.5)

    # 所有点位处理完成
    print()
    print("=" * 70)
    print("多点导航任务全部执行完成！")
    print("=" * 70)
    return True


def main() -> None:
    """
    程序入口：解析命令行参数，启动多点导航
    命令行参数说明：
    --host: 机器狗IP（默认192.168.1.106）
    --port: 机器狗端口（默认30000）
    --nav-timeout: 单个点位导航超时（默认600秒）
    --status-timeout: 状态查询超时（默认10秒）
    --continue-on-fail: 单点失败后是否继续（默认否）
    """
    # 解析命令行参数
    parser = argparse.ArgumentParser(description="X30机器狗多点巡检导航程序")
    parser.add_argument("--host", default=HOST, help="机器狗TCP IP地址")
    parser.add_argument("--port", default=PORT, type=int, help="机器狗TCP端口")
    parser.add_argument("--nav-timeout", default=600, type=int, help="单个点位导航超时时间（秒）")
    parser.add_argument("--status-timeout", default=10, type=int, help="1002状态查询超时时间（秒）")
    parser.add_argument("--continue-on-fail", action="store_true", help="单个点位失败后是否继续后续点位")
    args = parser.parse_args()

    # 执行多点导航
    ok = run_route(
        host=args.host,
        port=args.port,
        nav_timeout=args.nav_timeout,
        status_timeout=args.status_timeout,
        continue_on_fail=args.continue_on_fail,
    )
    # 程序退出码：0=成功，1=失败
    raise SystemExit(0 if ok else 1)


# 程序启动入口
if __name__ == "__main__":
    main()
