# -*- coding: utf-8 -*-
"""
检测任务基类：所有检测脚本(积水/声觉/震动/机械臂)的公共骨架。

设计要点：
- 此入口尚无真实传感器采集实现，调用时返回未接入；
- 连不上时立即报错退出，不进入模拟模式；
- 全程向 stdout 实时打印进度(用 print+flush)，后端 stream-json 能逐行捕获；
- 检测过程带可配置耗时，满足"任务点暂停直到耗时任务完成"的需求。
"""

import os
import sys
import time
import socket
import json
from datetime import datetime


DOG_HOST = os.environ.get("ROBOT_HOST", "192.168.1.106")
DOG_PORT = int(os.environ.get("ROBOT_PORT", "30000"))


def can_reach_dog(timeout: float = 1.5) -> bool:
    """快速探测机器狗是否可达（1.5秒超时，不阻塞太久）。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect((DOG_HOST, DOG_PORT))
        return True
    except Exception:
        return False


def log(stage: str, msg: str):
    """统一日志格式：[阶段] 内容，实时刷新。"""
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{stage}] {msg}", flush=True)


def run_detection(name: str, duration: float, sensors: list, result_builder):
    """Legacy placeholder: real sensor acquisition has not been implemented."""
    log(name, "真实传感器尚未接入；未采样，未生成检测结果。")
    raise SystemExit(2)
