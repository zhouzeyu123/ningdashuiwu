# -*- coding: UTF-8 -*-
# 1003.py - X30机器狗单点导航任务下发
# 协议对应：Type=1003 下发导航任务，Command=1

import os
import socket
import struct
import sys
import xml.etree.ElementTree as ET
import time

# ==================== 核心配置区 ====================
HOST = os.environ.get("ROBOT_HOST", "192.168.1.106")   # 机器狗IP，与1002保持一致
PORT = int(os.environ.get("ROBOT_PORT", "30000"))              # 机器狗TCP服务端口

# 导航目标点配置：第0张地图，第1个点
NAV_TARGET = {
    "Value": "1",          # 目标点编号：第1个点
    "MapID": "1",          # 所属栅格地图：第0张地图
    "PosX": "-6.7259331",         # 目标X坐标（米，请根据实际场景修改）
    "PosY": "18.972008",         # 目标Y坐标（米，请根据实际场景修改）
    "PosZ": "0.34025633",         # 目标Z坐标（米）
    "AngleYaw": "1.1529523",     # 目标朝向（弧度，0为初始航向）
    "PointInfo": "0",      # 目标点类型：0=过渡点 1=任务点 2=站立点 3=充电点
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

def build_nav_xml(config: dict) -> str:
    """构造1003导航请求XML报文"""
    root = ET.Element("PatrolDevice")
    ET.SubElement(root, "Type").text = "1003"
    ET.SubElement(root, "Command").text = "1"
    ET.SubElement(root, "Time").text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    
    items_node = ET.SubElement(root, "Items")
    for key, value in config.items():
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
        sock.settimeout(60)  # 导航超时设为60秒，可根据路程调整
        print(f"正在连接机器狗 {HOST}:{PORT} ...")
        sock.connect((HOST, PORT))
        print("✅ 连接成功")

        # 构造并发送导航指令
        request_xml = build_nav_xml(NAV_TARGET)
        packet = build_x30_packet(request_xml)
        print("\n📤 下发导航请求：")
        print(request_xml)
        print("-" * 45)
        
        sock.sendall(packet)
        print("⏳ 指令已下发，机器人自动切换导航模式，等待任务执行完成...")
        print("  （协议规定：任务执行完毕后才会返回响应，请耐心等待）")

        # 接收执行结果
        resp_data = sock.recv(4096)
        if not resp_data:
            print("\n❌ 未收到响应数据")
            return

        # 解析并打印结果
        result = parse_nav_response(resp_data)
        print("\n" + "=" * 45)
        print("           导航任务执行结果")
        print("=" * 45)
        print(f"目标点编号: {result['point_id']}")
        print(f"执行结果: {result['code_msg']}")
        print(f"状态详情: {result['status_msg']}")
        
        if not result["ok"]:
            print(f"\n原始响应: {result.get('raw_xml', '')}")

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
