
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
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional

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

# ==================== 检测脚本配置 ====================
# 本脚本所在目录（自动定位，便于引用同目录下的检测脚本）
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# 积水检测脚本路径（停留10s的任务点调用）
WATER_DETECT_SCRIPT = os.path.join(_SCRIPT_DIR, "积水检测.py")
WATER_DETECT_TIMEOUT = 90

# 机械臂任务：到点后启动底层驱动，驱动启动满 50 秒后执行黄色按钮按压。
ARM_WORKSPACE = os.path.abspath(os.path.join(_SCRIPT_DIR, "..", "press_button"))
ARM_HARDWARE_SCRIPT = os.path.join(
    ARM_WORKSPACE, "scripts", "start_panel_hardware.py")
ARM_PRESS_SCRIPT = os.path.join(
    ARM_WORKSPACE, "scripts", "start_yellow_middle_press.py")
ARM_PRESS_START_DELAY = 50.0
ARM_DWELL_SECONDS = 150

# ==================== 导航路线配置（核心！需替换为实际点位） ====================
# 巡检路线：列表中每个字典对应一个1003单点导航的参数
# 可根据实际地图添加/删除/修改点位，字段含义和1003协议一致
ROUTE_POINTS: List[Dict[str, str]] = [
    {
        "Name": "巡检点1",          # 点位名称（自定义，便于识别）
        "Value": "01",              # 目标点编号（自定义，和MapID配合）
        "MapID": "0",              # 所属栅格地图ID（和机器人地图配置一致）
        "PosX": "-6.7674932",       # 目标X坐标（米，从地图导出）
        "PosY": "15.75375",    # 目标Y坐标（米，从地图导出）
        "PosZ": "0.29996729",      # 目标Z坐标（米，从地图导出）
        "AngleYaw": "1.1885235",# 目标朝向（弧度，0为初始航向）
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
        "Name": "巡检点2任务点1积水检测1",          # 点位名称（自定义，便于识别）
        "Value": "02",              # 目标点编号（自定义，和MapID配合）
        "MapID": "0",              # 所属栅格地图ID（和机器人地图配置一致）
        "PosX": "-6.8970919",       # 目标X坐标（米，从地图导出）
        "PosY": "18.68301",    # 目标Y坐标（米，从地图导出）
        "PosZ": "0.34219185",      # 目标Z坐标（米，从地图导出）
        "AngleYaw": "-0.45714182",# 目标朝向（弧度，0为初始航向）
        "PointInfo": "1",          # 点位类型：0=过渡点 1=任务点 2=站立点 3=充电点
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
        "Name": "巡检点3停留观察",          
        "Value": "03",
        "MapID": "0",
       "PosX": "-6.0990872",       # 示例坐标，需替换为实际值
        "PosY": "20.687235",
        "PosZ": "0.39438292",
        "AngleYaw": "-0.42146677",
        "PointInfo": "1",
        "DwellTime": "20",         # 到达后停留30秒
        "Gait": "0",
        "Speed": "1",
        "Manner": "0",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
    # 可继续添加更多点位...
	{
        "Name": "巡检点3.5任务点2.5检测2.5",          
        "Value": "03.5",
        "MapID": "0",
        "PosX": "-7.1733899",       # 示例坐标，需替换为实际值
        "PosY": "24.105976",
        "PosZ": "0.46559471",
        "AngleYaw": "1.1977943",
        "PointInfo": "1",
        "DwellTime": "20",         # 到达后停留30秒
        "Gait": "0",
        "Speed": "1",
        "Manner": "0",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
    {
        "Name": "巡检点4",          
        "Value": "04",
        "MapID": "0",
        "PosX": "-9.6094551",       # 示例坐标，需替换为实际值
        "PosY": "21.863092",
        "PosZ": "0.32832459",
        "AngleYaw": "-2.6741662",
        "PointInfo": "0",
        "DwellTime": "30",         # 到达后停留30秒
        "Gait": "0",
        "Speed": "1",
        "Manner": "0",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
   
     {
        "Name": "巡检点5任务点3积水检测2",          
        "Value": "05",
        "MapID": "0",
        "PosX": "-11.641571",       # 示例坐标，需替换为实际值
        "PosY": "19.711258",
        "PosZ": "0.24684134",
        "AngleYaw": "2.7610528",
        "PointInfo": "1",
        "DwellTime": "10",         # 到达后停留30秒
        "Gait": "0",
        "Speed": "1",
        "Manner": "0",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
    #{
    #    "Name": "巡检点4.5任务点2.5机械臂操作",          
    #   "Value": "04.5",
    #    "MapID": "0",
    #    "PosX": "-11.282822",       # 示例坐标，需替换为实际值
    #    "PosY": "16.388723",
    #    "PosZ": "0.18404433",
    #    "AngleYaw": "-1.9767447",
    #    "PointInfo": "1",
    #    "DwellTime": "150",        # 到达后停留150秒并执行机械臂按键任务
    #    "Gait": "0",
    #    "Speed": "1",
    #    "Manner": "0",
    #    "ObsMode": "0",
    #    "NavMode": "1",
    #    "Terrain": "0",
    #    "Posture": "0",
    #},
    {
        "Name": "巡检点6",          
        "Value": "06",
        "MapID": "0",
        "PosX": "-10.876648",       # 示例坐标，需替换为实际值
        "PosY": "17.045759",
        "PosZ": "0.24293619",
        "AngleYaw": "-0.40416095",
        "PointInfo": "0",
        "DwellTime": "30",         # 到达后停留10秒
        "Gait": "0",
        "Speed": "1",
        "Manner": "0",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
    {
        "Name": "巡检点7",          
        "Value": "07",
        "MapID": "0",
        "PosX": "-9.6072922",       # 示例坐标，需替换为实际值
        "PosY": "16.892786",
        "PosZ": "0.24917409",
        "AngleYaw": "-0.38156179",
        "PointInfo": "0",
        "DwellTime": "30",         # 到达后停留10秒
        "Gait": "4",
        "Speed": "1",
        "Manner": "4",
        "ObsMode": "0",
        "NavMode": "1",
        "Terrain": "0",
        "Posture": "0",
    },
    
    {
        "Name": "巡检点9",          
        "Value": "08",
        "MapID": "0",
        "PosX": "-6.7674932",       # 目标X坐标（米，从地图导出）
        "PosY": "15.75375",    # 目标Y坐标（米，从地图导出）
        "PosZ": "0.29996729",      # 目标Z坐标（米，从地图导出）
        "AngleYaw": "1.1885235",# 目标朝向（弧度，0为初始航向）
        "PointInfo": "0",
        "DwellTime": "30",         # 到达后停留10秒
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
            if key in {"Name", "DwellTime"}:  # 自定义字段，不加入XML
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


def pick_detect_script(dwell_seconds: float) -> Optional[str]:
    """
    根据任务点停留时间选择对应的检测脚本路径
    停留 10 秒的任务点执行积水检测。
    :param dwell_seconds: 停留秒数
    :return: 检测脚本绝对路径，无匹配规则则返回None（表示不做检测）
    """
    if int(round(dwell_seconds)) != 10:
        return None
    script_path = WATER_DETECT_SCRIPT
    if not os.path.isfile(script_path):
        print(f"[DETECT] 检测脚本不存在，跳过检测: {script_path}")
        return None
    return script_path


def run_detection(dwell_seconds: float, name: str, point_label: str = "") -> bool:
    """
    启动并运行对应检测脚本，等待其自然结束（或超时强杀）后返回
    要求：在停留时间内启动好检测脚本，检测结束后关闭检测脚本
    检测结果通过子进程标准输出送到巡检页面。
    :param dwell_seconds: 路线指定的停留秒数
    :param name: 任务点名称（用于日志）
    :return: True=检测脚本正常退出，False=超时或异常退出
    """
    # 1) 选择检测脚本
    script_path = pick_detect_script(dwell_seconds)
    if script_path is None:
        print(f"[DETECT] {name} 停留 {dwell_seconds:g}s 无对应检测任务，仅停留等待")
        time.sleep(dwell_seconds)
        print(f"[DWELL] {name} 停留完成", flush=True)
        return True

    detect_name = os.path.basename(script_path)
    label = point_label or name
    dwell_started_at = time.time()
    print(f"[DETECT] {label} {name} 启动检测: {detect_name}（停留 {dwell_seconds:g}s）", flush=True)

    env = os.environ.copy()
    env["MYAPP_DETECT_POINT"] = label
    env["MYAPP_DETECT_POINT_NAME"] = name
    env["MYAPP_DETECT_RUN_ID"] = f"{label}_{int(time.time() * 1000)}"

    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", script_path],
            cwd=_SCRIPT_DIR,
            stdout=None,   # 继承本进程 stdout
            stderr=None,   # 继承本进程 stderr
            env=env,
        )
    except Exception as exc:
        print(f"[DETECT] 启动 {detect_name} 失败: {exc}")
        time.sleep(dwell_seconds)  # 启动失败也按停留时间等待，保持节奏
        return False

    hard_timeout = WATER_DETECT_TIMEOUT
    deadline = time.time() + hard_timeout
    while True:
        rc = proc.poll()
        if rc is not None:
            break
        if time.time() >= deadline:
            print(f"[DETECT] {label} {detect_name} 运行超过 {hard_timeout}s，强制关闭", flush=True)
            _terminate_proc(proc, detect_name)
            break
        time.sleep(0.2)

    # 检测脚本可能很快结束（积水推理通常不到1秒），
    # 但任务点必须满足 DwellTime；检测耗时计入停留时间。
    remaining_dwell = max(0.0, float(dwell_seconds) - (time.time() - dwell_started_at))
    if remaining_dwell > 0:
        print(f"[DWELL] {label} 检测已完成，继续原地停留 {remaining_dwell:.1f}s", flush=True)
        time.sleep(remaining_dwell)

    rc = proc.returncode
    if rc == 0:
        print(f"[DETECT] {label} {detect_name} 检测完成并已退出（退出码0）", flush=True)
        return True
    if rc is None:
        print(f"[DETECT] {label} {detect_name} 被强制终止", flush=True)
        return False
    print(f"[DETECT] {label} {detect_name} 异常退出（退出码 {rc}）", flush=True)
    return False


def _terminate_proc(proc: subprocess.Popen, tag: str) -> None:
    """
    安全关闭子进程：先 SIGTERM，等待退出；仍不退出则 SIGKILL
    """
    if proc.poll() is not None:
        return
    try:
        proc.terminate()  # SIGTERM，让脚本走 finally 清理音频流/摄像头
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
        return
    except Exception:
        print(f"[DETECT] {tag} 10s 内未响应 SIGTERM，发送 SIGKILL")
    try:
        proc.kill()  # SIGKILL
        proc.wait(timeout=5)
    except Exception:
        pass


def _interrupt_process_group(proc: Optional[subprocess.Popen], tag: str) -> None:
    """向独立进程组发送 Ctrl+C，让机械臂脚本执行自身的安全清理。"""
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGINT)
        proc.wait(timeout=25)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        print(f"[ARM] {tag} 未能及时优雅退出，执行后备终止", flush=True)
        _terminate_proc(proc, tag)


def run_arm_button_operation(
        dwell_seconds: float, name: str, point_label: str) -> bool:
    """在一次任务点停留内依次启动底层驱动和黄色按钮按压任务。"""
    dwell_started_at = time.monotonic()
    dwell_deadline = dwell_started_at + float(dwell_seconds)
    hardware_proc: Optional[subprocess.Popen] = None
    press_proc: Optional[subprocess.Popen] = None
    success = False
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["ALICIA_PANEL_SKIP_BUILD"] = "1"

    print(
        f"[ARM] {point_label} {name} 启动底层硬件；"
        f"{ARM_PRESS_START_DELAY:g}s 后启动黄色按钮按压任务",
        flush=True,
    )
    try:
        hardware_proc = subprocess.Popen(
            [sys.executable, "-u", ARM_HARDWARE_SCRIPT],
            cwd=ARM_WORKSPACE,
            stdout=None,
            stderr=None,
            env=env,
            start_new_session=True,
        )

        # 以第一个脚本的启动时刻计时；期间持续检查它是否异常退出。
        press_start_at = dwell_started_at + ARM_PRESS_START_DELAY
        while time.monotonic() < press_start_at:
            if hardware_proc.poll() is not None:
                print(
                    f"[ARM] 底层硬件脚本提前退出（退出码 {hardware_proc.returncode}）",
                    flush=True,
                )
                raise RuntimeError("底层硬件脚本在50秒初始化期内退出")
            time.sleep(min(0.5, press_start_at - time.monotonic()))

        print(f"[ARM] {point_label} 已等待 50s，启动黄色按钮按压", flush=True)
        press_proc = subprocess.Popen(
            [sys.executable, "-u", ARM_PRESS_SCRIPT],
            cwd=ARM_WORKSPACE,
            stdout=None,
            stderr=None,
            env=env,
            start_new_session=True,
        )

        # 按压任务必须在本点剩余停留时间内完成。
        while press_proc.poll() is None and time.monotonic() < dwell_deadline:
            if hardware_proc.poll() is not None:
                print("[ARM] 按压期间底层驱动异常退出", flush=True)
                break
            time.sleep(0.5)
        if press_proc.poll() is None:
            print("[ARM] 到达150s停留上限，停止按压任务", flush=True)
        else:
            success = press_proc.returncode == 0
            print(
                f"[ARM] 黄色按钮按压任务结束（退出码 {press_proc.returncode}）",
                flush=True,
            )
    except Exception as exc:
        print(f"[ARM] 机械臂任务启动或运行失败: {exc}", flush=True)
    finally:
        # 先停上层动作，再停底层驱动，保持既有脚本规定的安全顺序。
        _interrupt_process_group(press_proc, "黄色按钮按压任务")
        _interrupt_process_group(hardware_proc, "底层硬件驱动")
        remaining = max(0.0, dwell_deadline - time.monotonic())
        if remaining > 0:
            print(f"[DWELL] {point_label} 继续原地停留 {remaining:.1f}s", flush=True)
            time.sleep(remaining)

    result = {
        "task": "机械臂操作",
        "point": point_label,
        "point_name": name,
        "status": "normal" if success else "error",
        "conclusion": "黄色按钮按压完成" if success else "黄色按钮按压未成功完成",
    }
    print(f"RESULT {json.dumps(result, ensure_ascii=False)}", flush=True)
    return success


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

    # 遍历所有导航点位，逐个处理
    task_point_index = 0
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

        # 第四步：任务点停留（仅PointInfo=1且导航成功时生效）
        # 按路线停留，并在指定点执行积水检测或机械臂任务。
        dwell_seconds = get_dwell_seconds(point)
        if result["ok"] and dwell_seconds > 0:
            task_point_index += 1
            print(f"[DWELL] {name} 导航成功，进入任务点停留 {dwell_seconds:g}s...")
            try:
                # 检测点编号只统计 PointInfo=1，与前端真实任务进度 T1-Tn 一致。
                point_label = f"T{task_point_index}"
                if int(round(dwell_seconds)) == ARM_DWELL_SECONDS:
                    run_arm_button_operation(dwell_seconds, name, point_label)
                else:
                    run_detection(dwell_seconds, name, point_label=point_label)
            except Exception as exc:
                print(f"[DETECT] {name} 检测过程异常: {exc}")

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
