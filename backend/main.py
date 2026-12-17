# -*- coding: utf-8 -*-
"""
水务智能巡检机器人系统 -- 后端服务
FastAPI + WebSocket，调用本地 claude -p --output-format=stream-json 实现流式编排。
"""

import asyncio
import html
import json
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from functools import wraps
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from camera_source import CameraSource
from ptz_control import PTZController, PTZError
from camera_settings import configure as configure_camera

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import FileResponse, JSONResponse, Response, HTMLResponse
from fastapi.staticfiles import StaticFiles

import xfyun_iat
import robot_link
import map_waypoints
import route_control
import map_clearance
import x30_navigation_guard
# 迁移新增：开机定位 / 远程遥控 所需的 X30 TCP-XML 客户端（来自系统B，纯新增模块）
import x30_nav_client
from access_control import AccessControl, PublicBoundary, Settings
from control_guard import MotionLease, ControlError
from megaphone import Megaphone, router as megaphone_router
from acoustic_camera import AcousticCamera, live_socket as acoustic_live_socket, router as acoustic_router
from gas_monitor import GasMonitor, router as gas_monitor_router

# ==================== 配置 ====================
PROJECT_ROOT = Path(__file__).resolve().parent.parent  # /home/ubuntu/myapp
configure_camera(PROJECT_ROOT)
camera_source = CameraSource()
thermal_camera_source = CameraSource(channel=os.environ.get("MYAPP_THERMAL_CHANNEL", "201"))
ptz_controller = PTZController()
_camera_operation = asyncio.Lock()
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
FRONTEND_DIR = PROJECT_ROOT / "frontend"
LOG_DIR = PROJECT_ROOT / "logs"
OUTPUTS_DIR = PROJECT_ROOT / "outputs"
LOG_DIR.mkdir(exist_ok=True)
OUTPUTS_DIR.mkdir(exist_ok=True)
ACCESS = AccessControl(Settings.from_environment(PROJECT_ROOT))
MEGAPHONE = Megaphone(PROJECT_ROOT)
ACOUSTIC_CAMERA = AcousticCamera(PROJECT_ROOT)
GAS_MONITOR = GasMonitor(PROJECT_ROOT)
_public_report_lock = asyncio.Lock()

# 实时定位地图资源与机器狗状态查询配置
MAP_DIR = OUTPUTS_DIR / "map"
ROBOT_HOST = os.environ.get("ROBOT_HOST", "192.168.1.106")
ROBOT_PERCEPTION_HOST = os.environ.get(
    "ROBOT_PERCEPTION_HOST", "192.168.1.105" if ROBOT_HOST == x30_nav_client.DEFAULT_HOST else "")
ROBOT_PORT = int(os.environ.get("ROBOT_PORT", "30000"))
ROBOT_QUERY_INTERVAL = float(os.environ.get("ROBOT_QUERY_INTERVAL", "1.0"))
ROBOT_QUERY_TIMEOUT = float(os.environ.get("ROBOT_QUERY_TIMEOUT", "3.0"))

# ==================== 迁移新增：开机定位 / 远程遥控 配置（来自系统B，默认值与B一致） ====================
ROBOT_INIT_TIMEOUT = float(os.environ.get("ROBOT_INIT_TIMEOUT", "10.0"))
ROBOT_TELEOP_TIMEOUT = float(os.environ.get("ROBOT_TELEOP_TIMEOUT", "5.0"))
ROBOT_NAV_TIMEOUT = float(os.environ.get("ROBOT_NAV_TIMEOUT", "60.0"))
# Windows map navigation uses 10% for single goals and every route step.
# Jetson and manual controls retain their separate 20% limits.
NAV_MIN_BATTERY = 10 if os.name == "nt" else 20
NAV_PREFLIGHT_VERSION = "20261216-2"
NAV_SAMPLE_INTERVAL = .30
NAV_ARRIVAL_TIMEOUT = 4.
NAV_SETTLE_TIMEOUT = 3.
NAV_STOP_SPEED = .05
NAV_ARRIVAL_RADIUS = .35
# 与系统B完全一致的遥控命令表（Type=2）
TELEOP_COMMANDS = {
    1: {"label": "forward", "default": -1, "min": 0.0, "max": 1.50, "continuous": True},
    2: {"label": "backward", "default": -1, "min": 0.0, "max": 1.30, "continuous": True},
    3: {"label": "turn_left", "default": -1, "min": 0.0, "max": 0.45, "continuous": True},
    4: {"label": "turn_right", "default": -1, "min": 0.0, "max": 0.45, "continuous": True},
    6: {"label": "zero_speed", "default": -1, "continuous": False, "always_allow": True},
    11: {"label": "strafe_left", "default": -1, "min": 0.0, "max": 0.15, "continuous": True},
    12: {"label": "strafe_right", "default": -1, "min": 0.0, "max": 0.15, "continuous": True},
    13: {"label": "soft_estop", "default": -1, "continuous": False, "always_allow": True},
    14: {"label": "stop_motion", "default": -1, "continuous": False, "always_allow": True},
    15: {"label": "lie_down", "default": -1, "continuous": False},
    16: {"label": "stand", "default": -1, "continuous": False},
    18: {"label": "start_motion", "default": -1, "continuous": False},
    20: {"label": "gait", "default": 0, "allowed": {0, 1, 2, 4, 100, 101, 102}, "continuous": False},
}
# ==================== 迁移新增 配置结束 ====================
# 前端巡检画面默认使用 Orbbec DaBai DCW 的 RGB 视频节点。
# 如 USB 枚举顺序变化，可通过 MYAPP_CAMERA_DEVICE 覆盖而无需改代码。
CAMERA_DEVICE = os.environ.get("MYAPP_CAMERA_DEVICE", "/dev/video6")

# 巡检脚本实时输出镜像文件（脚本会同步写到这里）
PATROL_LIVE_LOG = LOG_DIR / "patrol_live.log"
LATEST_REPORT = {}
LATEST_REPORT_PDF = LOG_DIR / "latest_task_report.pdf"
_latest_camera_jpeg: bytes | None = None
_camera_frame_at = 0.0
_camera_frame_source = "none"
CAMERA_MAX_AGE = 3.0
_browser_camera_frame_id = 0
_camera_subscribers: set[asyncio.Queue] = set()
_camera_task: asyncio.Task | None = None
_camera_last_status = {
    "type": "camera_status",
    "message": "等待系统摄像头",
    "status": "connecting",
}
_water_predictor = None
_water_predictor_key = None
_water_predictor_lock = asyncio.Lock()

WATER_DETECTION_ROOT = PROJECT_ROOT / "standing_water_detection_cli_delivery_20260714" / "modules" / "standing_water_detection"
WATER_SDK_SRC = WATER_DETECTION_ROOT / "puddleseg_sdk" / "src"
WATER_DEVICE = os.environ.get("MYAPP_WATER_DEVICE", "auto")
WATER_THRESHOLD = float(os.environ.get("MYAPP_WATER_THRESHOLD", "0.5"))
WATER_ALARM_RATIO = float(os.environ.get("MYAPP_WATER_ALARM_RATIO", "0.01"))
WATER_PRELOAD = os.environ.get("MYAPP_WATER_PRELOAD", "1").strip().lower() not in {"0", "false", "no", "off"}
WATER_WARMUP_ITERS = int(os.environ.get("MYAPP_WATER_WARMUP_ITERS", "2"))
WATER_OVERLAY_FORMAT = os.environ.get("MYAPP_WATER_OVERLAY_FORMAT", "jpg").strip().lower()

# claude 子进程超时（巡检任务可能较长，给 10 分钟）
CLAUDE_TIMEOUT = 600


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _camera_task
    if ACCESS.settings.protected:
        if not ACCESS.store.has_admin():
            raise RuntimeError("请先运行 tools/manage_access.py create-user 创建管理员")
    else:
        asyncio.create_task(_preload_water_predictor())
    watcher = asyncio.create_task(_motion.watch()) if ACCESS.settings.protected else None
    try:
        GAS_MONITOR.start()
        await MEGAPHONE.start()
        yield
    finally:
        await asyncio.to_thread(GAS_MONITOR.close)
        await asyncio.gather(*(asyncio.to_thread(source.close) for source in (camera_source, thermal_camera_source, ptz_controller)))
        await MEGAPHONE.close()
        if watcher:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            await _motion.shutdown()
        if _camera_task is not None and not _camera_task.done():
            _camera_task.cancel()
            try:
                await _camera_task
            except asyncio.CancelledError:
                pass


app = FastAPI(title="水务智能巡检机器人系统", lifespan=lifespan)
app.add_middleware(PublicBoundary, access=ACCESS)
app.include_router(ACCESS.router(FRONTEND_DIR))
app.include_router(megaphone_router(MEGAPHONE, ACCESS))
app.include_router(acoustic_router(ACOUSTIC_CAMERA, ACCESS))
app.include_router(gas_monitor_router(GAS_MONITOR, ACCESS))


@app.websocket('/ws/acoustic-camera')
async def acoustic_camera_live(websocket: WebSocket):
    if not ACCESS.settings.protected:
        origin = websocket.headers.get('origin', '')
        if not websocket.client or websocket.client.host not in {'127.0.0.1', '::1'} or urlsplit(origin).hostname not in {'localhost', '127.0.0.1', '::1'}:
            await websocket.close(code=4403)
            return
    await acoustic_live_socket(websocket, ACOUSTIC_CAMERA)


@app.websocket('/ws/megaphone')
async def megaphone_audio(websocket: WebSocket):
    from megaphone import audio_socket
    await audio_socket(websocket, MEGAPHONE)

_active_job = {}
_robot_action = None
_robot_stop_epoch = 0
_nav_cancelling = False
_nav_sending = False
_nav_monitor = None
_nav_handoff = None
_sequence = route_control.Sequence()


def exclusive_robot_action(fn):
    """Reserve a robot action before the first network await; stop stays available."""
    @wraps(fn)
    async def guarded(request: Request):
        global _robot_action, _robot_stop_epoch
        try:
            payload = await request.json()
        except Exception:
            return await fn(request)
        if not isinstance(payload, dict):
            return await fn(request)
        try:
            stopping = fn.__name__ == "api_robot_teleop" and _require_int(payload, "Command", "command") in {6, 13, 14}
        except (ValueError, TypeError):
            stopping = False
        try:
            preview = _optional_bool(payload, True, "dryRun", "dry_run")
        except ValueError:
            preview = True  # The endpoint returns the validation error.
        if stopping and not preview:
            _robot_stop_epoch += 1
            _sequence.clear()
        if preview or stopping:
            return await fn(request)
        if _robot_action or _nav_cancelling or job_is_busy() or (fn.__name__ != "api_robot_teleop" and _motion.owner):
            return JSONResponse({"ok": False, "sent": False, "error": "机器人正在执行其他任务或控制操作"}, 409)
        _robot_action = fn.__name__
        if fn.__name__ != "nav_point":
            _sequence.clear()
        request.scope["robot_stop_epoch"] = _robot_stop_epoch
        try:
            return await fn(request)
        finally:
            _robot_action = None
    return guarded


def robot_action_superseded(request):
    return request.scope.get("robot_stop_epoch", _robot_stop_epoch) != _robot_stop_epoch


def cancelled_robot_action():
    return JSONResponse({"ok": False, "sent": False, "error": "操作已被后续停止指令取消"}, 409)


def browser_camera_allowed():
    return camera_source.mode != "rtsp" and (ACCESS.settings.local_auth or not ACCESS.settings.protected)


def camera_frame_is_fresh():
    return _latest_camera_jpeg is not None and time.monotonic() - _camera_frame_at <= CAMERA_MAX_AGE


async def _stop_manual_motion():
    result = await asyncio.to_thread(x30_nav_client.send_motion_control, 6, -1, ROBOT_HOST, ROBOT_PORT,
                                     min(ROBOT_TELEOP_TIMEOUT, 2))
    if not result.get("ok"):
        raise RuntimeError("robot did not confirm velocity stop")


_motion = MotionLease(_stop_manual_motion,
                      lambda token: ACCESS.is_admin(ACCESS.store.session(token)),
                      lambda action: ACCESS.store.audit("server", action, ACCESS.settings.device))


def job_is_busy():
    return bool(_active_job.get("task") and not _active_job["task"].done())


def register_job(task, state):
    _sequence.clear()
    _active_job.update(task=task,state=state)
    def finished(done):
        if _active_job.get("task") is done:
            _active_job.clear()
    task.add_done_callback(finished)


def task_is_allowed(ws):
    return not ACCESS.settings.protected or ACCESS.can_operate(ws.scope.get("access_user"))


def task_process_options():
    return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}


def task_environment(ws):
    environment = os.environ.copy()
    environment.update({"ROBOT_HOST": ROBOT_HOST, "ROBOT_PORT": str(ROBOT_PORT)})
    if ACCESS.settings.protected:
        user = ws.scope["access_user"]
        environment.update({"MYAPP_BACKEND_URL": "http://127.0.0.1:8001" if ACCESS.settings.local_auth else "http://127.0.0.1:8000",
                            "MYAPP_BACKEND_ORIGIN": ACCESS.settings.origin,
                            "MYAPP_BACKEND_HOST": urlsplit(ACCESS.settings.origin).netloc,
                            "MYAPP_BACKEND_COOKIE": f"{ACCESS.settings.cookie_name}={ws.cookies[ACCESS.settings.cookie_name]}",
                            "MYAPP_BACKEND_CSRF": user["csrf"]})
    return environment


async def terminate_task_process(proc):
    if proc is None or proc.returncode is not None:
        return
    if os.name == "nt":
        killer = await asyncio.create_subprocess_exec("taskkill", "/PID", str(proc.pid), "/T", "/F",
                                                     stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await killer.wait()
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.wait()


async def spawn_task_process(task_state, *args, **kwargs):
    """Keep ownership even if cancellation arrives while the child is being created."""
    pending = asyncio.create_task(asyncio.create_subprocess_exec(*args, **kwargs))
    try:
        proc = await asyncio.shield(pending)
    except asyncio.CancelledError:
        proc = await pending
        await terminate_task_process(proc)
        raise
    task_state["proc"] = proc
    if task_state.get("stopping") or task_state.get("client_disconnected"):
        await terminate_task_process(proc)
        raise asyncio.CancelledError()
    return proc


def format_report_score(value) -> str:
    """报告展示统一保留两位小数，原始检测数据仍保留完整精度。"""
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value)


def format_report_score_text(text: str) -> str:
    """把自然语言中的评分、分数和阈值统一格式化为两位小数。"""
    value = str(text or "")
    pattern = re.compile(
        r"((?:最低|最新|总|模型|放电)?(?:评分|分数)|判定阈值|模型阈值)"
        r"(\s*[：:=]?\s*)(-?\d+(?:\.\d+)?)"
    )
    return pattern.sub(
        lambda match: (
            f"{match.group(1)}{match.group(2)}"
            f"{format_report_score(match.group(3))}"
        ),
        value,
    )


def build_task_report_pdf(report: dict, target: Path):
    """生成最近一次任务的 PDF 报告。依赖 reportlab，缺失时在接口层返回明确错误。"""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT, TA_CENTER
    from reportlab.lib.pagesizes import A4
    from reportlab.graphics.shapes import Circle, Drawing, Line, String
    from reportlab.graphics.charts.piecharts import Pie
    from reportlab.graphics.charts.barcharts import VerticalBarChart
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import (
        HRFlowable, Image, KeepTogether, PageBreak, Paragraph,
        SimpleDocTemplate, Spacer, Table, TableStyle,
    )
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont

    def resolve_chinese_pdf_font() -> str:
        """选择可显示中文的 PDF 字体，避免 Linux/Jetson 上中文变方块。"""
        candidates = [
            os.environ.get("MYAPP_PDF_FONT", ""),
            "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
            "/mnt/c/Windows/Fonts/simhei.ttf",
            "/mnt/c/Windows/Fonts/msyh.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/opentype/adobe-source-han-sans/SourceHanSansSC-Regular.otf",
        ]
        for raw_path in candidates:
            if not raw_path:
                continue
            path = Path(raw_path)
            if not path.exists():
                continue
            font_id = f"MyAppChineseFont{abs(hash(str(path))) % 100000}"
            if font_id not in pdfmetrics.getRegisteredFontNames():
                try:
                    pdfmetrics.registerFont(TTFont(font_id, str(path)))
                except Exception:
                    continue
            return font_id
        fallback = "STSong-Light"
        if fallback not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(UnicodeCIDFont(fallback))
        return fallback

    font_name = resolve_chinese_pdf_font()

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ReportTitle",
        parent=styles["Title"],
        fontName=font_name,
        fontSize=18,
        leading=24,
        alignment=TA_LEFT,
        spaceAfter=14,
    )
    section_style = ParagraphStyle(
        "ReportSection",
        parent=styles["Heading2"],
        fontName=font_name,
        fontSize=12,
        leading=18,
        spaceBefore=10,
        spaceAfter=6,
    )
    body_style = ParagraphStyle(
        "ReportBody",
        parent=styles["BodyText"],
        fontName=font_name,
        fontSize=14,
        leading=24,
        firstLineIndent=28,
        spaceAfter=8,
    )

    def para(text, style=body_style):
        safe = html.escape(str(text or ""))
        # 中文使用宋体类字体；英文、数字和常用西文符号使用 Times-Roman。
        safe = re.sub(
            r"([A-Za-z0-9][A-Za-z0-9_./:%+\- ]*)",
            r'<font name="Times-Roman">\1</font>',
            safe,
        ).replace("\n", "<br/>")
        return Paragraph(safe, style)

    doc = SimpleDocTemplate(
        str(target),
        pagesize=A4,
        rightMargin=42,
        leftMargin=42,
        topMargin=42,
        bottomMargin=42,
        title="水务智能巡检机器人任务报告",
    )
    card_style = ParagraphStyle(
        "Card", parent=body_style, fontName=font_name, fontSize=14,
        leading=20, firstLineIndent=0, textColor=colors.HexColor("#2f292b"),
    )
    center_style = ParagraphStyle(
        "Center", parent=card_style, alignment=TA_CENTER, fontSize=12, leading=17, firstLineIndent=0,
    )
    muted_style = ParagraphStyle(
        "Muted", parent=card_style, textColor=colors.HexColor("#76686c"), fontSize=12, leading=18, firstLineIndent=0,
    )

    def info_table(rows, widths=(112, 390)):
        data = [[para(left, card_style), para(right, card_style)] for left, right in rows]
        table = Table(data, colWidths=list(widths), hAlign="LEFT")
        table.setStyle(TableStyle([
            ("BOX", (0, 0), (-1, -1), 0.8, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 9),
            ("RIGHTPADDING", (0, 0), (-1, -1), 9),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        return table

    def vector_icon(letter: str, color: str, mood: str = "happy"):
        """用矢量图形绘制拟物化徽章，不依赖系统字体中的 emoji。"""
        drawing = Drawing(24, 24)
        drawing.add(Circle(14, 9, 9, fillColor=colors.HexColor("#d8a6ae"), strokeColor=None))
        drawing.add(Circle(11, 13, 9, fillColor=colors.HexColor(color), strokeColor=colors.white, strokeWidth=1.2))
        drawing.add(Circle(8, 16, 2.2, fillColor=colors.Color(1, 1, 1, alpha=0.48), strokeColor=None))
        drawing.add(Circle(21, 20, 1.7, fillColor=colors.HexColor("#ffd45c"), strokeColor=None))
        # 两只眼睛+微笑，比字母按钮更像小红书贴纸。
        drawing.add(Circle(8.5, 14, 1.1, fillColor=colors.white, strokeColor=None))
        drawing.add(Circle(13.5, 14, 1.1, fillColor=colors.white, strokeColor=None))
        mouth_center_y = 11.7 if mood == "sad" else 9.3
        drawing.add(Line(8.5, 10.5, 11, mouth_center_y, strokeColor=colors.white, strokeWidth=1.1))
        drawing.add(Line(11, mouth_center_y, 13.5, 10.5, strokeColor=colors.white, strokeWidth=1.1))
        if mood == "sad":
            # 异常点位额外加一颗浅蓝色泪滴。
            drawing.add(Circle(15.7, 11.8, 1.3, fillColor=colors.HexColor("#bfe8ff"), strokeColor=None))
        return drawing

    def task_icon(kind: str, status: str):
        color = "#78bde8" if "积水" in str(kind) else "#ff7891"
        if status == "未完成":
            color = "#e4aa4f"
        return vector_icon("", color, mood="sad" if status == "异常" else "happy")

    def stats_visualization(statistics: dict):
        """小红书配色的正常/异常占比和异常类型对比图。"""
        drawing = Drawing(500, 155)
        normal = max(0, int(statistics.get("normal", 0)))
        abnormal = max(0, int(statistics.get("abnormal", 0)))
        if normal + abnormal == 0:
            normal = 1
        pie = Pie()
        pie.x, pie.y, pie.width, pie.height = 25, 24, 110, 110
        pie.data = [normal, abnormal]
        pie.labels = ["Normal", "Abnormal"]
        pie.slices[0].fillColor = colors.HexColor("#78c6a3")
        pie.slices[1].fillColor = colors.HexColor("#ff6b81")
        pie.slices.strokeColor = colors.white
        pie.slices.strokeWidth = 2
        pie.sideLabels = True
        drawing.add(pie)
        bar = VerticalBarChart()
        bar.x, bar.y, bar.width, bar.height = 265, 34, 190, 90
        categories = ["Water"]
        counts = [int(statistics.get("water_abnormal", 0))]
        if "audio_abnormal" in statistics:
            categories.append("Audio")
            counts.append(int(statistics["audio_abnormal"]))
        bar.data = [counts]
        bar.categoryAxis.categoryNames = categories
        bar.valueAxis.valueMin = 0
        bar.valueAxis.valueMax = max(1, abnormal)
        bar.valueAxis.valueStep = 1
        bar.bars[0].fillColor = colors.HexColor("#ff8fa3")
        bar.bars[0].strokeColor = colors.HexColor("#e74e69")
        bar.categoryAxis.labels.fontName = "Times-Roman"
        bar.valueAxis.labels.fontName = "Times-Roman"
        drawing.add(bar)
        drawing.add(String(46, 140, "Result Ratio", fontName="Times-Bold", fontSize=11, fillColor=colors.HexColor("#3d3034")))
        drawing.add(String(302, 140, "Anomaly Types", fontName="Times-Bold", fontSize=11, fillColor=colors.HexColor("#3d3034")))
        return drawing

    stats = report.get("statistics") or {}
    duration = int(report.get("duration_seconds") or 0)
    duration_text = f"{duration // 60}分{duration % 60}秒"
    story = [
        Paragraph("水务智能巡检机器人任务报告", title_style),
        HRFlowable(width="100%", thickness=2, color=colors.HexColor("#ff5c77")),
        Spacer(1, 10),
        Paragraph("一、任务档案", section_style),
        info_table([
            ("报告编号", report.get("report_id", "-") or "-"),
            ("巡检任务名称", report.get("task_name", report.get("task_label", "巡检任务"))),
            ("开始 / 结束时间", f"{report.get('started_at', '-')}  /  {report.get('ended_at', '-') }"),
            ("巡检耗时", duration_text),
            ("巡检模式", report.get("inspection_mode", "半自动")),
            ("巡检线路名称", report.get("route_name", "-") or "-"),
        ]),
        Paragraph("二、巡检总览", section_style),
    ]
    stat_cards = [
        ("总点位", stats.get("total", 0), "#fff0f3", "P", "#ff5c77"),
        ("正常", stats.get("normal", 0), "#eefaf4", "N", "#45b789"),
        ("异常", stats.get("abnormal", 0), "#fff1e8", "A", "#ff785a"),
        ("完成率", f"{stats.get('completion_rate', 0)}%", "#f8f0ff", "%", "#a76dd0"),
    ]
    cards = Table(
        [[[vector_icon(letter, color), Paragraph(f"{title}<br/><font size='16'><b>{value}</b></font>", center_style)] for title, value, _, letter, color in stat_cards]],
        colWidths=[125] * 4,
    )
    cards.setStyle(TableStyle([
        *[("BACKGROUND", (i, 0), (i, 0), colors.HexColor(bg)) for i, (_, _, bg, _, _) in enumerate(stat_cards)],
        ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#b7c9d5")),
        ("INNERGRID", (0, 0), (-1, -1), 4, colors.white),
        ("TOPPADDING", (0, 0), (-1, -1), 12),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 12),
    ]))
    story.extend([
        cards, Spacer(1, 8),
        info_table([
            ("积水异常", f"{stats.get('water_abnormal', 0)} 个"),
            *([("放电异常", f"{stats['audio_abnormal']} 个")] if "audio_abnormal" in stats else []),
            ("路线完整性", "完整完成" if stats.get("completion_rate") == 100 else "存在未完成点位或断点"),
            ("本次巡检结论", stats.get("conclusion", "待判定")),
        ]),
        Spacer(1, 8), stats_visualization(stats),
        Paragraph("巡检结果比例与异常类型对比", muted_style),
    ])
    for summary_line in [line.strip(" -") for line in str(report.get("summary") or "暂无总结。").splitlines() if line.strip() and line.strip() != "---"]:
        story.append(para(summary_line))
    story.extend([
        Paragraph("三、巡检轨迹", section_style),
        para("轨迹依据：巡检脚本路线坐标与任务点到达/检测记录。", muted_style),
    ])
    route_image = report.get("route_image")
    if route_image and Path(route_image).exists():
        story.append(Image(str(route_image), width=500, height=230, kind="proportional"))
    else:
        story.append(para("本任务未提供可绘制的路线坐标。"))

    story.extend([Spacer(1, 10), Paragraph("四、各任务点详细巡检数据", section_style)])
    point_details = report.get("point_details") or []
    if not point_details:
        story.append(para("本任务没有可列出的检测点。"))
    for point in point_details:
        status = point.get("status", "未完成")
        status_color = "#1f9d63" if status == "正常" else "#d05a3a" if status == "异常" else "#9a7424"
        header = Table([[
            [task_icon(point.get("kind", ""), status), para(f"{point.get('label')}{point.get('kind')}", card_style)],
            Paragraph(f"<font color='{status_color}'><b>{status}</b></font>", center_style),
        ]], colWidths=[410, 90])
        header_background = "#e8f7ee" if status == "正常" else "#fff0f3" if status == "异常" else "#fff7df"
        header.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(header_background)),
            ("BOX", (0, 0), (-1, -1), 0.8, colors.black),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.black),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ]))
        point_summary = format_report_score_text(point.get("summary", "暂无总结"))
        story.extend([Spacer(1, 10), header, Spacer(1, 5), para(f"点位小结：{point_summary}")])
        data = point.get("data") or {}
        metrics = []
        if data.get("puddle_percent") is not None:
            metrics.append(f"积水比例：{data.get('puddle_percent')}")
        if status == "异常" and data.get("min_score") is not None:
            metrics.append(f"最低评分：{format_report_score(data.get('min_score'))}")
        elif data.get("latest_score") is not None:
            metrics.append(f"总评分：{format_report_score(data.get('latest_score'))}")
        if data.get("event_count") is not None:
            metrics.append(f"异常事件：{data.get('event_count')} 次")
        if metrics:
            story.append(para("数据摘要：" + "；".join(metrics), muted_style))
        for image_path in point.get("image_paths", [])[:2]:
            if Path(image_path).exists():
                story.extend([Spacer(1, 4), Image(str(image_path), width=470, height=235, kind="proportional")])
    story.extend([
        Spacer(1, 16), HRFlowable(width="100%", thickness=0.8, color=colors.black),
        para(f"报告生成时间：{report.get('created_at', '')}", muted_style),
    ])
    doc.build(story)


def public_task_label(script_name: str) -> str:
    if "积水" in script_name:
        return "积水检测"
    if "状态" in script_name:
        return "机器人状态查询"
    if "震动" in script_name or "振动" in script_name:
        return "震动检测"
    if "机械臂" in script_name:
        return "机械臂操作"
    if "转向" in script_name or "转弯" in script_name:
        return "姿态调整"
    if "巡检" in script_name or "路线" in script_name or "104" in script_name or "110" in script_name:
        return "路线巡检"
    return "巡检任务"


def safe_report_filename(value: str) -> str:
    clean = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(value or "attachment")).strip("._")
    return clean[:80] or "attachment"


def _route_field(block: str, field: str) -> str:
    """从 ROUTE_POINTS 的单个字典文本中提取字符串字段。"""
    match = re.search(
        rf'["\']{re.escape(field)}["\']\s*:\s*["\']([^"\']*)["\']',
        block,
    )
    return match.group(1).strip() if match else ""


def _task_kind(task_script: str, dwell_time: str, point_name: str) -> str:
    """按脚本字段、点位名称、现场停留时间依次推断检测类型。"""
    script = (task_script or "").strip()
    name = (point_name or "").strip()
    if "积水" in script:
        return "积水检测"
    if any(key in script for key in ("震动", "振动")):
        return "震动检测"
    if "机械臂" in script:
        return "机械臂操作"

    if "积水" in name:
        return "积水检测"
    if "停留观察" in name:
        return "停留观察"
    if any(key in name for key in ("震动", "振动")):
        return "震动检测"
    if "机械臂" in name:
        return "机械臂操作"

    try:
        dwell = int(round(float(dwell_time)))
    except (TypeError, ValueError):
        dwell = 0
    # 10 秒的内部巡检点执行积水检测，保留旧积水路线的 5 秒约定。
    if dwell in (5, 10):
        return "积水检测"
    if dwell == 20:
        return "停留观察"
    return "检测任务"


def progress_points_for_script(script_name: str) -> list[dict]:
    """解析脚本 ROUTE_POINTS，只返回 PointInfo=1 的真实任务点。"""
    script_path = (SCRIPTS_DIR / (script_name or "")).resolve()
    try:
        script_path.relative_to(SCRIPTS_DIR.resolve())
    except ValueError:
        return []
    if not script_path.is_file():
        return []

    try:
        content = script_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    start_match = re.search(r"ROUTE_POINTS\b[^=\n]*=\s*\[", content)
    if not start_match:
        return []

    list_start = start_match.end() - 1
    depth = 0
    list_end = None
    for index in range(list_start, len(content)):
        char = content[index]
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                list_end = index
                break
    if list_end is None:
        return []

    body = content[list_start + 1:list_end]
    points = []
    for block_match in re.finditer(r"\{([^{}]+)\}", body, re.DOTALL):
        block = block_match.group(1)
        if _route_field(block, "PointInfo") != "1":
            continue
        point_name = _route_field(block, "Name")
        task_script = _route_field(block, "TaskScript")
        dwell_time = _route_field(block, "DwellTime")
        points.append({
            "label": f"T{len(points) + 1}",
            "kind": _task_kind(task_script, dwell_time, point_name),
            "name": point_name or f"任务点{len(points) + 1}",
        })
    return points


def route_coordinates_for_script(script_name: str) -> list[dict]:
    """读取完整路线坐标（包括过渡点），供报告轨迹图使用。"""
    script_path = (SCRIPTS_DIR / (script_name or "")).resolve()
    try:
        script_path.relative_to(SCRIPTS_DIR.resolve())
        content = script_path.read_text(encoding="utf-8", errors="ignore")
    except (ValueError, OSError):
        return []
    start_match = re.search(r"ROUTE_POINTS\b[^=\n]*=\s*\[", content)
    if not start_match:
        return []
    start = start_match.end() - 1
    depth = 0
    end = None
    for index in range(start, len(content)):
        if content[index] == "[":
            depth += 1
        elif content[index] == "]":
            depth -= 1
            if depth == 0:
                end = index
                break
    if end is None:
        return []
    route = []
    task_index = 0
    for match in re.finditer(r"\{([^{}]+)\}", content[start + 1:end], re.DOTALL):
        block = match.group(1)
        try:
            x = float(_route_field(block, "PosX"))
            y = float(_route_field(block, "PosY"))
        except (TypeError, ValueError):
            continue
        is_task = _route_field(block, "PointInfo") == "1"
        if is_task:
            task_index += 1
        route.append({
            "x": x,
            "y": y,
            "map_id": _route_field(block, "MapID"),
            "name": _route_field(block, "Name") or f"路线点{len(route) + 1}",
            "is_task": is_task,
            "label": f"T{task_index}" if is_task else "",
        })
    return route


def render_route_trace_png(script_name: str, point_statuses) -> str | None:
    """在前端真实地图底图上绘制路线、方向和任务点状态。"""
    route = route_coordinates_for_script(script_name)
    if len(route) < 2:
        return None
    try:
        from PIL import Image as PILImage, ImageDraw, ImageEnhance, ImageFont
    except Exception:
        return None
    statuses = point_statuses if isinstance(point_statuses, dict) else {
        label: "正常" for label in (point_statuses or set())
    }
    width, height = 1200, 560

    # 读取与前端相同的楼层配置和地图。
    floor = None
    try:
        config = json.loads((MAP_DIR / "floors.json").read_text("utf-8"))
        route_map_id = str(route[0].get("map_id", "0"))
        floor = next(
            (item for item in config.get("floors", []) if str(item.get("mapId")) == route_map_id),
            None,
        )
    except (OSError, json.JSONDecodeError):
        floor = None

    if floor and (MAP_DIR / str(floor.get("image", ""))).exists():
        source = PILImage.open(MAP_DIR / floor["image"]).convert("RGB")
        resolution = float(floor.get("resolution") or 1)
        origin = floor.get("origin") or [0, 0, 0]
        map_height = int(floor.get("height") or source.height)
        source_coords = [(
            (point["x"] - float(origin[0])) / resolution - 0.5,
            map_height - ((point["y"] - float(origin[1])) / resolution) - 0.5,
        ) for point in route]
        min_x, max_x = min(x for x, _ in source_coords), max(x for x, _ in source_coords)
        min_y, max_y = min(y for _, y in source_coords), max(y for _, y in source_coords)
        pad_x = max(115, (max_x - min_x) * 0.42)
        pad_y = max(90, (max_y - min_y) * 0.45)
        left, top = max(0, min_x - pad_x), max(0, min_y - pad_y)
        right, bottom = min(source.width, max_x + pad_x), min(source.height, max_y + pad_y)
        # 把裁剪区扩展为与报告图接近的横向比例，消除两侧大量空白。
        target_ratio = width / height
        crop_w, crop_h = right - left, bottom - top
        if crop_w / max(crop_h, 1) < target_ratio:
            wanted_w = crop_h * target_ratio
            center_x = (left + right) / 2
            left, right = center_x - wanted_w / 2, center_x + wanted_w / 2
            if left < 0:
                right -= left; left = 0
            if right > source.width:
                left -= right - source.width; right = source.width
        crop_box = (max(0, int(left)), max(0, int(top)), min(source.width, int(right)), min(source.height, int(bottom)))
        cropped = source.crop(crop_box)
        cropped = ImageEnhance.Contrast(cropped).enhance(0.72)
        cropped = ImageEnhance.Brightness(cropped).enhance(1.13)
        scale = min(width / cropped.width, height / cropped.height)
        resample = getattr(getattr(PILImage, "Resampling", PILImage), "LANCZOS", PILImage.BICUBIC)
        resized = cropped.resize((int(cropped.width * scale), int(cropped.height * scale)), resample)
        image = PILImage.new("RGB", (width, height), "#f7f2f3")
        offset_x, offset_y = (width - resized.width) // 2, (height - resized.height) // 2
        image.paste(resized, (offset_x, offset_y))
        coords = [(
            offset_x + (x - crop_box[0]) * scale,
            offset_y + (y - crop_box[1]) * scale,
        ) for x, y in source_coords]
    else:
        # 只在底图不可用时使用等比坐标平面图。
        margin = 80
        xs, ys = [p["x"] for p in route], [p["y"] for p in route]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        span = max(x1 - x0, y1 - y0, 1e-6)
        image = PILImage.new("RGB", (width, height), "#f7f2f3")
        coords = [(
            margin + (p["x"] - x0) / span * (width - 2 * margin),
            height - margin - (p["y"] - y0) / span * (height - 2 * margin),
        ) for p in route]

    draw = ImageDraw.Draw(image, "RGBA")
    try:
        font = ImageFont.truetype("/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc", 25)
        small_font = ImageFont.truetype("/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc", 20)
        title_font = ImageFont.truetype("/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc", 27)
    except OSError:
        font = small_font = title_font = ImageFont.load_default()

    # 白色外发光+珊瑚红路线，在灰度地图上保持清晰。
    draw.line(coords, fill="#ffffff", width=12, joint="curve")
    draw.line(coords, fill="#ff5c77", width=7, joint="curve")
    for start, end in zip(coords, coords[1:]):
        sx, sy = start; ex, ey = end
        mx, my = sx + (ex - sx) * 0.58, sy + (ey - sy) * 0.58
        angle = math.atan2(ey - sy, ex - sx)
        size = 11
        arrow = [
            (mx + math.cos(angle) * size, my + math.sin(angle) * size),
            (mx + math.cos(angle + 2.5) * size, my + math.sin(angle + 2.5) * size),
            (mx + math.cos(angle - 2.5) * size, my + math.sin(angle - 2.5) * size),
        ]
        draw.polygon(arrow, fill="#8f3041")

    for point, (px, py) in zip(route, coords):
        if point["is_task"]:
            status = statuses.get(point["label"], "未完成")
            color = "#39a96b" if status == "正常" else "#e84f63" if status == "异常" else "#e7a73c"
            draw.ellipse((px - 18, py - 18, px + 18, py + 18), fill="#ffffff", outline="#ffffff", width=2)
            draw.ellipse((px - 14, py - 14, px + 14, py + 14), fill=color, outline="#ffffff", width=2)
            label = point["label"]
            label_font = ImageFont.truetype("/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf", 16)
            box = draw.textbbox((0, 0), label, font=label_font)
            draw.text((px - (box[2] - box[0]) / 2, py - (box[3] - box[1]) / 2 - 2), label, fill="#ffffff", font=label_font)
        else:
            draw.ellipse((px - 4, py - 4, px + 4, py + 4), fill="#7c858b", outline="#ffffff", width=2)

    # 起点、终点及图例。
    endpoints = (("起点", coords[0], "#3c83d5"), ("终点", coords[-1], "#7d58b3"))
    if math.dist(coords[0], coords[-1]) < 36:
        endpoints = (("起终点", coords[0], "#7d58b3"),)
    for label, (px, py), color in endpoints:
        label_y = py - 50 if py >= 82 else py + 24
        label_x = max(32, min(width - 32, px))
        half_width = 43 if label == "起终点" else 30
        draw.rounded_rectangle((label_x - half_width, label_y, label_x + half_width, label_y + 28), 9, fill=color, outline="#ffffff", width=2)
        draw.text((label_x - half_width + 6, label_y + 1), label, fill="#ffffff", font=small_font)
    draw.rounded_rectangle((22, 18, 498, 60), 13, fill="#fffffff0", outline="#ffb2bf", width=2)
    draw.text((38, 24), "绿=正常  红=异常  橙=未完成  灰=过渡点", fill="#352b2e", font=small_font)
    target_dir = OUTPUTS_DIR / "report_routes"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}_{safe_report_filename(script_name)}.png"
    image.save(target)
    return str(target)


def progress_step_from_line(text: str, points: list[dict]) -> int | None:
    """从实际巡检日志提取已到达任务点数（1-based）。"""
    if not points:
        return None

    clean = str(text or "").strip()
    for index, point in enumerate(points, start=1):
        point_name = str(point.get("name", "")).strip()
        if not point_name or point_name not in clean:
            continue
        if "[TASK]" in clean and (
            "执行检测任务" in clean or "执行检测脚本" in clean
        ):
            return index
        if "[DWELL]" in clean and (
            "导航成功" in clean or "是任务点" in clean
        ):
            return index
        if "[DETECT]" in clean and "启动检测" in clean:
            return index

    preparing = re.search(
        r"\[\d+\s*/\s*\d+\]\s*准备处理点位:\s*(.*?)\s*\(编号=",
        clean,
    )
    if preparing:
        preparing_name = preparing.group(1).strip()
        for index, point in enumerate(points, start=1):
            if preparing_name == str(point.get("name", "")).strip():
                return index - 1
    return None


def normalize_detection_point_line(text: str, points: list[dict]) -> str:
    """根据导航任务点名称统一 RESULT 的 Tn，防止路线下标混入任务编号。"""
    prefix = "RESULT " if str(text).startswith("RESULT ") else ""
    raw = str(text)[len(prefix):]
    if not raw.startswith("{"):
        return text
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return text
    point_name = str(payload.get("point_name") or "").strip()
    if not point_name:
        return text
    for point in points:
        if point_name == str(point.get("name") or "").strip():
            payload["point"] = point["label"]
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            return prefix + encoded
    return text


def humanize_log_line(line: str) -> str | None:
    """把脚本日志转成客户可读语句，过滤 JSON、绝对路径等开发信息。"""
    clean = line.replace("[TASK]", "").strip()
    if not clean or clean.startswith("RESULT "):
        return None
    if clean.startswith("/") or "/home/" in clean:
        return None
    clean = clean.replace("python3 scripts/_runner.py", "任务").replace("python3 scripts/", "任务")
    if "任务启动" in clean:
        return "任务已启动，系统开始采集现场数据。"
    if "正在加载" in clean or "推理" in clean:
        return "检测模型已启动，正在分析采集画面。"
    if "检测完成" in clean:
        return clean
    if "叠加图" in clean:
        return "已生成检测可视化图片。"
    if "timed out" in clean or "超时" in clean:
        return "机器人连接或响应超时，任务未能继续执行。"
    if "无法连接" in clean or "不可达" in clean or "连接失败" in clean:
        return "机器人连接失败，请检查设备电源、网络和 IP 地址。"
    if "退出码" in clean:
        return "任务流程已结束，系统记录到异常退出状态。"
    return clean


def build_report_context(script_name: str, script_output: str, exit_code: int, output_lines: int) -> dict:
    """从实时日志提炼报告字段，避免 PDF 只复制原始日志。"""
    lines = [line.strip() for line in (script_output or "").splitlines() if line.strip()]
    progress_lines = []
    robot_items = []
    visual_items = []
    image_paths = []
    result_payloads = []
    detection_lines = []
    completed_dwells = {
        line[len("[DWELL] "):-len(" 停留完成")]
        for line in lines
        if line.startswith("[DWELL] ") and line.endswith(" 停留完成")
    }

    for line in lines:
        clean = line.replace("[TASK]", "").strip()
        readable = humanize_log_line(clean)
        if readable and any(key in clean for key in ("任务启动", "开始", "到达", "检测完成", "叠加图", "退出码", "失败", "异常", "超时", "不可达")):
            progress_lines.append(readable)
        if any(key in clean for key in ("电量", "运动状态", "定位状态", "当前坐标", "IP 地址", "连接")):
            robot_items.append(clean)
        if "可视化" in clean:
            visual_items.append(readable or "已生成可视化数据。")
        if clean.startswith("RESULT "):
            try:
                result_payloads.append(json.loads(clean[7:]))
            except json.JSONDecodeError:
                pass

    for payload in result_payloads:
        task = payload.get("task", "检测任务")
        point = payload.get("point", "未知点位")
        conclusion = payload.get("conclusion") or payload.get("status") or "已完成"
        outcome = "未完成" if payload.get("status") == "error" else "完成"
        progress_lines.append(f"{task}在{point}{outcome}，结论：{conclusion}")
        if task == "积水检测":
            percent = payload.get("puddle_percent")
            status = "未完成" if payload.get("status") in {"error", "review"} else "异常" if payload.get("status") == "abnormal" or payload.get("is_normal") is False else "正常"
            detail = f"{point}积水检测：{status}"
            if percent:
                detail += f"，积水比例 {percent}"
            detail += f"，结论：{conclusion}"
            detection_lines.append(detail)
        overlay_path = payload.get("overlay_path")
        if overlay_path and Path(overlay_path).exists():
            image_paths.append(overlay_path)
            visual_items.append(f"{point} 已附带积水检测可视化图片。")
        elif payload.get("overlay_url"):
            candidate = PROJECT_ROOT / payload.get("overlay_url", "").lstrip("/")
            if candidate.exists():
                image_paths.append(str(candidate))
                visual_items.append(f"{point} 已附带积水检测可视化图片。")
    if not progress_lines:
        progress_lines = [
            f"已执行{public_task_label(script_name)}。",
            "未读取到详细巡检节点，系统仅生成基础任务记录。",
        ]
    if exit_code != 0:
        progress_lines.append(f"任务异常结束，退出码 {exit_code}。")

    robot_status = "\n".join(robot_items[:6]) if robot_items else (
        "未读取到电量、坐标等状态字段。"
    )
    visual_notes = "\n".join(dict.fromkeys(visual_items[:12])) if visual_items else (
        "本次未生成图片附件。"
    )

    route_tasks = progress_points_for_script(script_name)
    payload_by_point = {
        str(payload.get("point", "")): payload for payload in result_payloads if payload.get("point")
    }
    point_details = []
    for point in route_tasks:
        payload = payload_by_point.get(point["label"])
        observed = point["kind"] == "停留观察" and point["name"] in completed_dwells
        status = "正常" if observed else "未完成"
        summary = "已按路线停留观察。" if observed else "未收到该点位的执行结果。"
        if payload:
            failed = payload.get("status") == "error"
            abnormal = payload.get("status") == "abnormal" or payload.get("is_normal") is False
            status = "未完成" if failed or payload.get("status") == "review" else "异常" if abnormal else "正常"
            summary = payload.get("conclusion") or f"{point['kind']}已完成。"
        point_details.append({
            **point,
            "status": status,
            "success": observed or (payload is not None and payload.get("status") != "error"),
            "summary": summary,
            "data": payload or {},
            "image_paths": [],
        })

    return {
        "script_name": script_name,
        "task_label": public_task_label(script_name),
        "exit_code": exit_code,
        "output_lines": output_lines,
        "progress_lines": list(dict.fromkeys(progress_lines))[:24],
        "detection_lines": list(dict.fromkeys(detection_lines))[:16],
        "robot_status": robot_status,
        "visual_notes": visual_notes,
        "image_paths": list(dict.fromkeys(image_paths)),
        "result_payloads": result_payloads,
        "point_details": point_details,
        "route_points": route_tasks,
        "log_excerpt": (script_output or "")[-3000:],
    }


def save_latest_report(context: dict, summary: str):
    """保存最近一次任务报告元数据，PDF 在接口请求时生成。"""
    global LATEST_REPORT
    LATEST_REPORT = {
        **(context or {}),
        "summary": clean_report_text(summary) or "未生成总结文本。",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    LATEST_REPORT.setdefault("device_id", ACCESS.settings.device)
    LATEST_REPORT.setdefault("report_id", datetime.now().strftime("%Y%m%d%H%M%S%f"))
    ACCESS.store.archive_report(LATEST_REPORT)
    paths = [LATEST_REPORT.get("route_image")]
    for point in LATEST_REPORT.get("point_details", []):
        paths.extend(point.get("image_paths") or [])
    for path in paths:
        if path:
            try:
                ACCESS.store.register_file(path, LATEST_REPORT["device_id"], LATEST_REPORT["report_id"])
            except ValueError:
                pass


def fallback_report_summary(context: dict) -> str:
    """Claude 不可用时，根据已解析的结构化日志生成可靠的基础总结。"""
    context = context or {}
    status = "执行完成" if context.get("exit_code") == 0 else (
        f"异常结束（退出码 {context.get('exit_code')}）"
    )
    lines = [f"{context.get('task_label', '巡检任务')}{status}。"]
    detections = context.get("detection_lines") or []
    if detections:
        lines.extend(str(item) for item in detections[:8])
    else:
        progress = context.get("progress_lines") or []
        lines.extend(str(item) for item in progress[:6])
    robot_status = str(context.get("robot_status") or "").strip()
    if robot_status and "未读取到" not in robot_status:
        lines.append(f"机器人状态：{robot_status}")
    visual_notes = str(context.get("visual_notes") or "").strip()
    if visual_notes:
        lines.append(f"检测与可视化：{visual_notes}")
    return "\n".join(dict.fromkeys(line for line in lines if line.strip()))


def minimal_report_context(script_name: str, exit_code: int, output_lines: int) -> dict:
    """构造不会失败的基础报告；详细日志尚未整理完时也能立即下载。"""
    task_label = public_task_label(script_name)
    progress = [f"已执行{task_label}。"]
    if exit_code != 0:
        progress.append(f"任务异常结束，退出码 {exit_code}。")
    return {
        "script_name": script_name,
        "task_label": task_label,
        "exit_code": exit_code,
        "output_lines": output_lines,
        "progress_lines": progress,
        "detection_lines": [],
        "robot_status": "详细状态正在整理。",
        "visual_notes": "检测结果与可视化附件正在整理。",
        "image_paths": [],
        "log_excerpt": "",
    }


def clean_report_text(text: str) -> str:
    clean = str(text or "")
    clean = clean.replace("**", "").replace("`", "")
    cleaned_lines = []
    for line in clean.splitlines():
        line = line.strip()
        while line.startswith("#"):
            line = line[1:].strip()
        if line.startswith("RESULT ") or "/home/" in line:
            continue
        cleaned_lines.append(line)
    return format_report_score_text(
        "\n".join(line for line in cleaned_lines if line).strip()
    )


# ==================== 实时日志 tail ====================
# 所有脚本通过 _runner.py 执行时会写到 logs/live_output.log
# 后端在 Claude 执行脚本期间 tail 这个文件，实现逐行实时输出
LIVE_OUTPUT_LOG = LOG_DIR / "live_output.log"


async def tail_live_log(ws: WebSocket, task_state: dict):
    """实时读取 live_output.log，逐行推给前端。
    每次启动前先清空文件，避免读到上一个脚本的残留；
    然后等待 _runner.py 写入新内容。"""
    # 先清空日志文件（删除重建，确保不读旧内容）
    try:
        if LIVE_OUTPUT_LOG.exists():
            LIVE_OUTPUT_LOG.unlink()
    except Exception:
        pass

    last_inode = None
    f = None
    try:
        # 等待 _runner.py 创建新文件
        for _ in range(100):  # 最多等20秒
            if LIVE_OUTPUT_LOG.exists():
                break
            await asyncio.sleep(0.2)

        while True:
            # 检测文件是否存在及inode是否变化
            try:
                stat = LIVE_OUTPUT_LOG.stat()
                inode = stat.st_ino
            except FileNotFoundError:
                await asyncio.sleep(0.2)
                continue

            # 文件被重建了(inode变了)，重新打开，从头读
            if inode != last_inode:
                if f:
                    f.close()
                f = open(LIVE_OUTPUT_LOG, "r", encoding="utf-8")
                last_inode = inode

            line = f.readline()
            if line:
                text = line.rstrip("\n")
                if text:
                    await ws.send_json({"type": "live_log", "text": text})
            else:
                await asyncio.sleep(0.15)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"[BACKEND] tail 异常: {e}", flush=True)
    finally:
        if f:
            f.close()


# ==================== claude 子进程流式转发 ====================
async def run_claude_stream(
    prompt: str,
    ws: WebSocket,
    task_state: dict,
    final_exit_code=None,
    final_message=None,
    final_output_lines=None,
):
    """
    启动 claude -p 子进程，逐行读取 stream-json 输出，解析后转发给前端。
    task_state 用于和 WebSocket 端点共享子进程引用，支持中途停止。
    """
    if not task_is_allowed(ws):
        await ws.send_json({"type": "error", "message": "当前账号没有任务执行权限"})
        return
    if ACCESS.settings.protected and not ACCESS.is_admin(ws.scope.get("access_user")):
        await ws.send_json({"type": "error", "message": "公网操作员可执行预定义任务，自然语言编排需要管理员权限"})
        return
    # 构造 claude 命令
    cmd = [
        "claude", "-p", prompt,
        "--output-format", "stream-json",
        "--verbose",
        "--allowed-tools", "Bash",
        "--permission-mode", "acceptEdits",
        "--add-dir", str(SCRIPTS_DIR),
    ]
    executable = shutil.which("claude")
    if os.name == "nt" and executable and Path(executable).suffix.lower() == ".cmd":
        cli = Path(executable).parent / "node_modules/@anthropic-ai/claude-code/cli.js"
        node = shutil.which("node")
        if node and cli.is_file():
            cmd = [node, str(cli), *cmd[1:]]

    # 记录启动日志
    print(f"[BACKEND] 启动 claude 子进程: {' '.join(cmd[:6])}...", flush=True)

    # 环境变量：脚本只连接真实机器狗，连接失败时由脚本报错退出
    env = task_environment(ws)

    try:
        proc = await spawn_task_process(task_state,
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(PROJECT_ROOT),  # 工作目录设为项目根，CLAUDE.md 在这里
            env=env,
            **task_process_options(),
        )
    except Exception as e:
        await ws.send_json({"type": "error", "message": f"启动 claude 失败: {e}"})
        return

    # 保存到共享状态，供停止用
    task_state["proc"] = proc
    task_state.setdefault("stopping", False)

    await ws.send_json({"type": "status", "message": "Claude 编排引擎已启动"})

    # 并发读 stdout 和 stderr
    async def read_stdout():
        current_tool = None
        while True:
            # 检测是否被停止
            if task_state.get("stopping"):
                break
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=0.5)
            except asyncio.TimeoutError:
                if proc.returncode is not None:
                    break
                continue
            if not line:
                break
            line = line.decode("utf-8", errors="ignore").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                # 非 JSON 行直接当中本输出转发
                await ws.send_json({"type": "log", "text": line})
                continue

            # 检测到 Claude 要执行 scripts/ 下的脚本时，启动实时 tail
            if event.get("type") == "assistant":
                for block in event.get("message", {}).get("content", []):
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        cmd_str = block.get("input", {}).get("command", "")
                        if "scripts/" in cmd_str and "python" in cmd_str:
                            # 启动 tail 实时读 live_output.log
                            task_state["tail_task"] = asyncio.create_task(
                                tail_live_log(ws, task_state)
                            )

            # tool_result 到达时，停止 tail（脚本已结束，Claude 拿到结果了）
            if event.get("type") == "user":
                tail = task_state.pop("tail_task", None)
                if tail:
                    tail.cancel()

            await dispatch_event(event, ws, current_tool, task_state)

    async def read_stderr():
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="ignore").strip()
            if text:
                await ws.send_json({"type": "log", "text": f"[stderr] {text}"})

    # 等待进程结束或超时
    try:
        await asyncio.wait_for(
            asyncio.gather(read_stdout(), read_stderr()),
            timeout=CLAUDE_TIMEOUT,
        )
    except asyncio.TimeoutError:
        await ws.send_json({"type": "error", "message": f"Claude 执行超时({CLAUDE_TIMEOUT}秒)"})
        await terminate_task_process(proc)
    finally:
        # 确保进程被彻底杀掉
        await terminate_task_process(proc)
        await proc.wait()
        # 取消可能残留的 tail 任务
        tail = task_state.pop("tail_task", None)
        if tail:
            tail.cancel()
        task_state["proc"] = None
        stopped = task_state.get("stopping", False) or (proc.returncode is not None and proc.returncode < 0)
        task_state["stopping"] = False
        if not task_state.get("client_disconnected"):
            exit_code = proc.returncode
            message = "任务已停止" if stopped else (
                "编排任务结束" if proc.returncode == 0 else f"进程退出码 {proc.returncode}"
            )
            if not stopped and proc.returncode == 0 and final_exit_code is not None:
                exit_code = final_exit_code
                message = final_message or ("任务结束" if final_exit_code == 0 else f"进程退出码 {final_exit_code}")
            if task_state.get("summary_mode"):
                report_context = task_state.get("report_context", {})
                summary_text = "".join(task_state.get("summary_text", [])).strip()
                if proc.returncode == 0 and summary_text:
                    # AI 总结成功时更新基础报告，但不重复弹出报告通知。
                    save_latest_report(report_context, summary_text)
                if not task_state.get("report_announced"):
                    try:
                        await ws.send_json({
                            "type": "report_ready",
                            "url": "/api/report/latest.pdf",
                            "message": "PDF报告已生成",
                        })
                        task_state["report_announced"] = True
                    except (WebSocketDisconnect, RuntimeError):
                        task_state["client_disconnected"] = True
            payload = {
                "type": "done",
                "exit_code": exit_code,
                "message": message,
            }
            if final_output_lines is not None:
                payload["output_lines"] = final_output_lines
            try:
                await ws.send_json(payload)
            except (WebSocketDisconnect, RuntimeError):
                task_state["client_disconnected"] = True
        task_state.pop("summary_mode", None)
        task_state.pop("report_announced", None)


async def dispatch_event(event: dict, ws: WebSocket, current_tool, task_state: dict):
    """解析 stream-json 事件，转发给前端。"""
    etype = event.get("type", "")

    # 过滤掉刷屏的系统心跳事件(thinking_tokens 等)
    if etype == "system":
        subtype = event.get("subtype", "")
        if subtype in ("thinking_tokens", "task_started", "task_notification"):
            return  # 这些事件太频繁，静默丢弃
        await ws.send_json({"type": "system", "message": subtype})
        return

    if etype == "assistant":
        # Claude 的回复文本
        message = event.get("message", {})
        content = message.get("content", [])
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    msg_type = "summary" if task_state.get("summary_mode") else "assistant"
                    text = block.get("text", "")
                    if task_state.get("summary_mode"):
                        task_state.setdefault("summary_text", []).append(text)
                    await ws.send_json({"type": msg_type, "text": text})
                elif block.get("type") == "tool_use":
                    # Claude 要调用工具了(比如 Bash 执行脚本)
                    tool_name = block.get("name", "")
                    tool_input = block.get("input", {})
                    cmd_str = tool_input.get("command", "")
                    await ws.send_json({
                        "type": "tool_use",
                        "tool": tool_name,
                        "command": cmd_str,
                        "message": f"▶ 执行: {cmd_str}",
                    })

    elif etype == "user":
        # tool_result 在 stream-json 里包在 type=user 的 message.content 里
        message = event.get("message", {})
        content = message.get("content", [])
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    c = block.get("content", "")
                    if isinstance(c, list):
                        texts = [x.get("text", "") for x in c if isinstance(x, dict)]
                        c = "\n".join(texts)
                    await ws.send_json({"type": "tool_result", "output": c})

    elif etype == "result":
        # 最终结果：assistant 已经显示过同样文本，这里不再重复发送
        # 只标记最终结果已生成，避免前端重复显示
        pass

    # 其它事件(如 raw)静默丢弃，避免刷屏


# ==================== 直接执行脚本（实时逐行输出）====================
# 后端直接启动脚本子进程，逐行读 stdout 实时推给前端。
# 这样不依赖 Claude 的 Bash 工具（它的 tool_result 要等脚本结束才一次性返回）。

# 固定关键词 -> 脚本映射（覆盖用户常见的说法）
DIRECT_SCRIPT_MAP = {
    "侧门巡检": "侧门巡检01-06.py",
    "开始巡检": "侧门巡检01-06.py",
    "全屋巡检": "侧门巡检01-06.py",
    "巡检一到六": "侧门巡检01-06.py",
    "巡检01": "侧门巡检01-06.py",
    "侧门一楼到二楼": "侧门一楼到二楼巡检.py",
    "一楼到二楼": "侧门一楼到二楼巡检.py",
    "上二楼": "侧门一楼到二楼巡检.py",
    "110内部": "110内部巡检.py",
    "110巡检": "110内部巡检.py",
    "内部巡检": "110内部巡检.py",
    "104巡检": "104最新的路线定义.py",
    "104路线": "104最新的路线定义.py",
    "104最新": "104最新的路线定义.py",
    "查状态": "查询本体状态脚本.py",
    "查询状态": "查询本体状态脚本.py",
    "查询机器狗": "查询本体状态脚本.py",
    "电量": "查询本体状态脚本.py",
    "本体状态": "查询本体状态脚本.py",
    "积水检测": "积水检测.py",
    "震动检测": "震动检测.py",
    "振动检测": "震动检测.py",
    "机械臂": "机械臂操作.py",
    "手臂": "机械臂操作.py",
    "转向": "转向随意角度文件脚本.py",
    "转弯": "转向随意角度文件脚本.py",
    "打印时间": "打印时间.py",
    "时间": "打印时间.py",
}


def _scan_script_keywords():
    """自动扫描 scripts 目录所有 .py 脚本，用文件名(去扩展名)作为关键词。
    这样用户新增脚本后无需改代码，只要指令里包含脚本名就能直接执行。"""
    extra = {}
    if SCRIPTS_DIR.exists():
        for f in SCRIPTS_DIR.glob("*.py"):
            if f.name.startswith("_"):
                continue  # 跳过 _detection_base.py 这类内部模块
            # 文件名去扩展名作为关键词，如 "打印时间.py" -> "打印时间"
            name_no_ext = f.stem
            extra[name_no_ext] = f.name
            # 部分中文脚本名去数字后也作为关键词
            import re
            short = re.sub(r"[0-9]+.*$", "", name_no_ext)  # "侧门巡检01-06" -> "侧门巡检"
            if short and short != name_no_ext:
                extra[short] = f.name
    return extra


# 合并：固定关键词优先，自动扫描补充
_script_keywords = dict(DIRECT_SCRIPT_MAP)
_script_keywords.update(_scan_script_keywords())


# 复合指令标志词：出现这些词说明用户要多步编排，走 Claude 而非直接执行
COMPLEX_MARKERS = ["先", "然后", "再去", "再", "接着", "之后", "同时", "和", "并", "、", "，然后", "最后"]


def match_direct_script(prompt: str):
    """检查用户指令是否匹配直接执行的脚本，返回脚本文件名或 None。
    复合指令(含"先...然后..."等)不走直接执行，交给 Claude 编排。"""
    p = prompt.lower()
    # 复合指令走 Claude 编排
    marker_count = sum(1 for m in COMPLEX_MARKERS if m in prompt)
    if marker_count >= 2:
        return None
    # 优先匹配固定关键词
    for keyword, script in _script_keywords.items():
        if keyword in p:
            return script
    return None


async def run_script_direct(script_name: str, ws: WebSocket, task_state: dict):
    """直接启动脚本子进程，逐行实时读 stdout 推给前端。"""
    if not task_is_allowed(ws):
        await ws.send_json({"type": "error", "message": "当前账号没有任务执行权限"})
        return
    script_path = SCRIPTS_DIR / script_name
    if not script_path.exists():
        await ws.send_json({"type": "error", "message": f"脚本不存在: {script_name}"})
        return

    progress_points = progress_points_for_script(script_name)
    task_state["report_started_at"] = datetime.now()
    task_state["report_task_id"] = datetime.now().strftime("%Y%m%d%H%M%S%f")
    await ws.send_json({"type": "status", "message": f"直接执行脚本: {script_name}"})
    if progress_points:
        await ws.send_json({
            "type": "task_progress",
            "phase": "start",
            "script": script_name,
            "points": progress_points,
            "step": 0,
        })
    await ws.send_json({"type": "tool_use", "tool": "Bash", "command": f"python3 scripts/{script_name}"})

    # 继承当前环境变量；脚本连接失败会直接报错退出
    env = task_environment(ws)

    try:
        proc = await spawn_task_process(task_state,
            sys.executable, "-u", str(script_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(PROJECT_ROOT),
            env=env,
            **task_process_options(),
        )
    except Exception as e:
        await ws.send_json({"type": "error", "message": f"启动脚本失败: {e}"})
        return

    task_state["proc"] = proc
    task_state.setdefault("stopping", False)
    output_lines = 0
    output_buffer = []
    max_progress_step = 0

    # 逐行实时读取并推送
    try:
        while True:
            # 检测是否被停止
            if task_state.get("stopping"):
                break
            # 用带超时的读取，避免 kill 后 readline 卡住
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=0.5)
            except asyncio.TimeoutError:
                # 超时没数据，检查进程是否还活着
                if proc.returncode is not None:
                    break
                continue
            if not line:
                break
            text = line.decode("utf-8", errors="ignore").rstrip("\n")
            if text:
                text = normalize_detection_point_line(text, progress_points)
                output_lines += 1
                output_buffer.append(text)
                if len(output_buffer) > 2400:
                    output_buffer = output_buffer[-2400:]
                try:
                    await ws.send_json({"type": "live_log", "text": text})
                    if progress_points:
                        step = progress_step_from_line(text, progress_points)
                        if step is not None and step > max_progress_step:
                            max_progress_step = step
                            await ws.send_json({
                                "type": "task_progress",
                                "phase": "step",
                                "script": script_name,
                                "points": progress_points,
                                "step": step,
                            })
                except (WebSocketDisconnect, RuntimeError):
                    task_state["client_disconnected"] = True
                    task_state["stopping"] = True
                    break
    except asyncio.CancelledError:
        await terminate_task_process(proc)
        raise
    except Exception as e:
        if not task_state.get("client_disconnected"):
            await ws.send_json({"type": "error", "message": f"读取输出异常: {e}"})

    # 确保进程被杀掉
    await terminate_task_process(proc)
    await proc.wait()
    task_state["proc"] = None
    stopped = task_state.get("stopping", False)
    task_state["stopping"] = False
    if task_state.get("client_disconnected"):
        return
    await ws.send_json({
        "type": "tool_done",
        "exit_code": proc.returncode,
        "message": "脚本已停止" if stopped else ("脚本执行完成" if proc.returncode == 0 else f"脚本退出码 {proc.returncode}"),
        "output_lines": output_lines,
    })

    if stopped and "积水" in script_name:
        await ws.send_json({
            "type": "done",
            "exit_code": proc.returncode,
            "message": "任务已停止",
            "output_lines": output_lines,
        })
        return

    await summarize_with_claude(
        script_name,
        ws,
        task_state,
        "\n".join(output_buffer),
        exit_code=proc.returncode,
        output_lines=output_lines,
        stopped=stopped,
    )
    return


async def summarize_with_claude(
    script_name: str,
    ws: WebSocket,
    task_state: dict,
    script_output: str = "",
    exit_code: int = 0,
    output_lines: int = 0,
    stopped: bool = False,
):
    """脚本跑完后，让 Claude 读脚本输出做任务汇总。"""
    task_state["summary_mode"] = True
    task_state["summary_text"] = []
    task_state["report_announced"] = False
    await ws.send_json({
        "type": "summary_start",
        "title": "任务总结",
        "message": f"正在整理 {public_task_label(script_name)} 的执行结果...",
    })

    # 先生成基础报告，再准备图像附件。
    # 前端收到 report_ready 后立即解除“等待任务报告”。
    task_state["report_context"] = minimal_report_context(script_name, exit_code, output_lines)
    task_state["report_context"]["report_id"] = task_state.get("report_task_id", datetime.now().strftime("%Y%m%d%H%M%S%f"))
    save_latest_report(
        task_state["report_context"],
        fallback_report_summary(task_state["report_context"]),
    )
    try:
        await ws.send_json({
            "type": "report_ready",
            "url": "/api/report/latest.pdf",
            "message": "PDF报告已生成",
        })
        task_state["report_announced"] = True
    except (WebSocketDisconnect, RuntimeError):
        task_state["client_disconnected"] = True
        return

    # 详细日志解析和附件生成可能较重，放在线程中，避免阻塞 WebSocket。
    try:
        detailed_context = await asyncio.wait_for(
            asyncio.to_thread(
                build_report_context,
                script_name,
                script_output,
                exit_code,
                output_lines,
            ),
            timeout=30,
        )
        ended_at = datetime.now()
        started_at = task_state.get("report_started_at") or ended_at
        point_details = detailed_context.get("point_details") or []
        for point in point_details:
            data = point.get("data") or {}
            overlay_path = data.get("overlay_path")
            if overlay_path and Path(overlay_path).exists():
                point.setdefault("image_paths", []).append(str(overlay_path))
            elif data.get("overlay_url"):
                candidate = PROJECT_ROOT / str(data["overlay_url"]).lstrip("/")
                if candidate.exists():
                    point.setdefault("image_paths", []).append(str(candidate))
        completed = [point for point in point_details if point.get("success")]
        abnormal = [point for point in completed if point.get("status") == "异常"]
        water_abnormal = sum(1 for point in abnormal if "积水" in point.get("kind", ""))
        total_points = len(point_details)
        completion_rate = round((len(completed) / total_points * 100), 1) if total_points else (100.0 if exit_code == 0 else 0.0)
        severity = (
            "严重隐患" if exit_code != 0 or len(abnormal) >= 3
            else "一般隐患" if len(abnormal) >= 2
            else "轻微隐患" if len(abnormal) == 1
            else "正常"
        )
        detailed_context.update({
            "report_id": task_state.get("report_task_id", started_at.strftime('%Y%m%d%H%M%S%f')),
            "task_name": Path(script_name).stem,
            "started_at": started_at.strftime("%Y-%m-%d %H:%M:%S"),
            "ended_at": ended_at.strftime("%Y-%m-%d %H:%M:%S"),
            "duration_seconds": max(0, int((ended_at - started_at).total_seconds())),
            "inspection_mode": "全自动" if total_points else "半自动",
            "route_name": Path(script_name).stem,
            "statistics": {
                "total": total_points,
                "normal": len(completed) - len(abnormal),
                "abnormal": len(abnormal),
                "water_abnormal": water_abnormal,
                "completed": len(completed),
                "completion_rate": completion_rate,
                "conclusion": severity,
            },
        })
        route_image = await asyncio.to_thread(
            render_route_trace_png,
            script_name,
            {point["label"]: point.get("status", "未完成") for point in point_details},
        )
        detailed_context["route_image"] = route_image
        task_state["report_context"] = detailed_context
        save_latest_report(detailed_context, fallback_report_summary(detailed_context))
        await ws.send_json({
            "type": "report_ready",
            "url": "/api/report/latest.pdf",
            "message": "详细PDF报告已生成",
            "detailed": True,
        })
    except Exception as exc:
        print(f"[REPORT] 详细报告整理失败，已保留基础报告: {exc}", flush=True)
        try:
            await ws.send_json({
                "type": "status",
                "message": "详细报告生成失败，当前可下载基础报告",
            })
        except (WebSocketDisconnect, RuntimeError):
            task_state["client_disconnected"] = True

    await ws.send_json({"type": "status", "message": "任务报告已生成"})
    if ACCESS.settings.protected and not ACCESS.is_admin(ws.scope.get("access_user")):
        await ws.send_json({"type": "summary", "text": fallback_report_summary(task_state["report_context"])})
        await ws.send_json({
            "type": "done", "exit_code": exit_code, "output_lines": output_lines,
            "message": "任务已停止" if stopped else ("任务结束" if exit_code == 0 else f"进程退出码 {exit_code}"),
        })
        task_state.pop("summary_mode", None)
        task_state.pop("report_announced", None)
        return
    # 读日志文件内容
    log_content = script_output[-6000:]
    live_log = LOG_DIR / "patrol_live.log"
    if not log_content and live_log.exists():
        log_content = live_log.read_text("utf-8", errors="ignore")[-3000:]  # 最后3000字

    prompt = (
        f"刚才执行了水务智能巡检机器人任务脚本 {script_name}，退出码为 {exit_code}，实时输出共 {output_lines} 行。"
        f"{'该任务由用户中途停止，未完整执行。' if stopped else ''}\n"
        f"请基于日志生成一份面向展示页面和PDF报告的任务总结，不要逐行照抄日志。\n"
        f"必须包含：1) 关键进度节点；2) 已执行的检测点结论；3) 机器人状态或连接状态；4) 可视化结果说明（例如积水叠加图和地图进度）。\n"
        f"如果日志显示失败、超时、无法连接或 IP 不可达，请明确指出原因或可能原因；不要编造日志里没有的信息。\n"
        f"不要输出 JSON、绝对路径、脚本命令、Markdown 标题或加粗星号；用客户能看懂的中文短句。\n"
        f"点位只允许使用 T1积水检测、T2停留观察 这种格式，不得输出巡检脚本中的原始 Name 名称。\n"
        f"控制在6到10条，适合直接放进任务报告。\n\n---日志---\n{log_content or '脚本没有输出日志。'}"
    )
    await run_claude_stream(
        prompt,
        ws,
        task_state,
        final_exit_code=exit_code,
        final_message="任务已停止" if stopped else ("任务结束" if exit_code == 0 else f"进程退出码 {exit_code}"),
        final_output_lines=output_lines,
    )


# ==================== 摄像头实时推流 ====================
def broadcast_camera_message(message: dict):
    """将同一条摄像头消息分发给所有页面，慢客户端只保留最新消息。"""
    global _camera_last_status

    if message.get("type") in {"camera_status", "camera_error"}:
        _camera_last_status = message

    for queue in tuple(_camera_subscribers):
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(message)
        except asyncio.QueueFull:
            pass


def camera_device_candidates():
    """优先使用配置设备，同时兼容 Linux/WSL 与 Windows 的自动枚举。"""
    candidates = []
    configured = str(CAMERA_DEVICE).strip()
    if configured and configured.lower() != "auto":
        candidates.append(int(configured) if configured.isdigit() else configured)

    if os.name == "nt":
        candidates.extend(range(10))
    else:
        def video_device_order(path: Path):
            match = re.search(r"(\d+)$", path.name)
            return int(match.group(1)) if match else 9999

        candidates.extend(
            str(path)
            for path in sorted(Path("/dev").glob("video*"), key=video_device_order)
        )

    unique = []
    seen = set()
    for device in candidates:
        key = (type(device).__name__, str(device))
        if key not in seen:
            seen.add(key)
            unique.append(device)
    return unique


async def camera_stream_loop():
    """只打开一次 Orbbec RGB 摄像头，并将画面共享给所有局域网页面。"""
    import base64

    try:
        import cv2
    except Exception:
        broadcast_camera_message({"type": "camera_error", "message": "OpenCV 不可用，请安装 opencv-python"})
        return

    cap = None
    selected_device = None
    first_frame = None
    try:
        candidates = camera_device_candidates()
        if not candidates:
            broadcast_camera_message({
                "type": "camera_error",
                "message": "未发现摄像头设备，请检查 USB 连接或设备映射",
            })
            return

        for attempt in range(3):
            if not _camera_subscribers:
                return
            print(
                f"[BACKEND] 正在自动探测摄像头（第{attempt + 1}次），候选设备: {candidates}",
                flush=True,
            )
            for device in candidates:
                backend = cv2.CAP_DSHOW if os.name == "nt" else cv2.CAP_V4L2
                # OpenCV 4.5.x 不接受 pathlib.Path，这里统一传字符串或数字索引。
                device_arg = str(device) if isinstance(device, Path) else device
                candidate_cap = await asyncio.to_thread(cv2.VideoCapture, device_arg, backend)
                if candidate_cap is None or not candidate_cap.isOpened():
                    if candidate_cap is not None:
                        candidate_cap.release()
                    continue

                candidate_cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                candidate_cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
                candidate_cap.set(cv2.CAP_PROP_FPS, 15)
                for _ in range(3):
                    ok, probe_frame = await asyncio.to_thread(candidate_cap.read)
                    if ok and probe_frame is not None:
                        cap = candidate_cap
                        selected_device = device
                        first_frame = probe_frame
                        break
                    await asyncio.sleep(0.10)
                if cap is not None:
                    break
                candidate_cap.release()

            if cap is not None:
                break
            if attempt < 2:
                await asyncio.sleep(1.0)

        if cap is None or not cap.isOpened():
            broadcast_camera_message({
                "type": "camera_error",
                "message": f"无法读取摄像头（已尝试 {candidates}），请检查连接、权限或设备映射",
            })
            return

        print(f"[BACKEND] 摄像头已连接: {selected_device}", flush=True)
        broadcast_camera_message({
            "type": "camera_status",
            "message": "系统摄像头实时画面",
            "status": "online",
        })

        frame_count = 0
        while True:
            if not _camera_subscribers:
                break

            if first_frame is not None:
                ok, frame_bgr = True, first_frame
                first_frame = None
            else:
                ok, frame_bgr = await asyncio.to_thread(cap.read)
            if not ok:
                await asyncio.sleep(0.05)
                continue

            frame_count += 1
            encode_ok, jpeg_bytes = await asyncio.to_thread(
                cv2.imencode, ".jpg", frame_bgr, [cv2.IMWRITE_JPEG_QUALITY, 70]
            )
            if not encode_ok:
                await asyncio.sleep(0.1)
                continue

            global _latest_camera_jpeg, _camera_frame_at, _camera_frame_source
            _latest_camera_jpeg = jpeg_bytes.tobytes()
            _camera_frame_at, _camera_frame_source = time.monotonic(), "robot"
            b64 = base64.b64encode(jpeg_bytes).decode("ascii")
            broadcast_camera_message({
                "type": "camera_frame",
                "image": f"data:image/jpeg;base64,{b64}",
                "frame_id": frame_count,
            })

            await asyncio.sleep(0.10)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"[BACKEND] 摄像头推流异常: {e}", flush=True)
        broadcast_camera_message({"type": "camera_error", "message": f"摄像头异常: {e}"})
    finally:
        if cap is not None:
            cap.release()
        print("[BACKEND] 摄像头资源已释放", flush=True)


def _preview_source(stream: str):
    if stream == "primary":
        return camera_source
    if stream != "thermal":
        raise ValueError("未知视频流，请使用 primary 或 thermal")
    if camera_source.mode != "rtsp":
        raise ValueError("红外预览需要以云台 RTSP 模式启动")
    if camera_source.channel == thermal_camera_source.channel:
        raise ValueError("主通道已是红外通道，无需重复预览")
    return thermal_camera_source


def _encode_preview_jpeg(source, after_sequence, binary):
    import cv2

    sequence, received, stamp, frame = source.latest(after_sequence=after_sequence)
    height, width = frame.shape[:2]
    scale = min(1, 1280 / max(width, height)) if binary else 1
    if scale < 1:
        frame = cv2.resize(frame, (round(width * scale), round(height * scale)), interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
    return sequence, received, stamp, frame.shape[:2], encoded.tobytes() if ok else None


async def rtsp_camera_stream_loop(ws: WebSocket, task_state: dict, source=None, stream="primary", binary=False):
    """预览订阅共享采集源，按需检测也可独立使用同一个采集源。"""
    import base64
    source = source if source is not None else camera_source

    last_sequence = 0
    try:
        while not task_state.get("stopping"):
            if task_state.get("client_disconnected"):
                break

            sequence, received, stamp, (height, width), jpeg = await asyncio.to_thread(
                _encode_preview_jpeg, source, last_sequence, binary
            )
            last_sequence = sequence
            if not jpeg:
                continue

            global _latest_camera_jpeg, _camera_frame_at, _camera_frame_source
            # 兼容旧脚本的缓存仅接收主通道，红外不能覆盖检测输入。
            if stream == "primary":
                _latest_camera_jpeg = jpeg
                _camera_frame_at, _camera_frame_source = received, "rtsp"
            try:
                if binary:
                    received_ms = int((time.time() - max(0, time.monotonic() - received)) * 1000)
                    await ws.send_bytes(struct.pack(">Q", received_ms) + jpeg)
                    # A slow viewer consumes just one frame, then requests the newest one.
                    if await asyncio.wait_for(ws.receive_text(), timeout=8) != '{"type":"camera_frame_ready"}':
                        break
                    continue
                b64 = base64.b64encode(jpeg).decode("ascii")
                await ws.send_json({
                    "type": "camera_frame",
                    "image": f"data:image/jpeg;base64,{b64}",
                    "frame_id": sequence,
                    "stream": stream,
                    "channel": source.public_config()["channel"],
                    "received_utc": stamp,
                    "width": width,
                    "height": height,
                })
            except (WebSocketDisconnect, RuntimeError, TimeoutError):
                task_state["client_disconnected"] = True
                break

            await asyncio.sleep(0.10)
    except WebSocketDisconnect:
        task_state["client_disconnected"] = True
    except Exception as e:
        print(f"[BACKEND] 摄像头推流异常: {e}", flush=True)
        try:
            await ws.send_json({"type": "camera_error", "message": f"摄像头异常: {e}",
                                "stream": stream,
                                "allow_browser_fallback": source.mode == "usb" and stream == "primary"})
        except Exception:
            pass


@app.get("/api/camera/config")
async def get_camera_config():
    primary = camera_source.public_config()
    thermal = thermal_camera_source.public_config()
    return {**primary, "detection_channel": primary["channel"], "streams": {
        "primary": {**primary, "enabled": True},
        "thermal": {**thermal, "enabled": camera_source.mode == "rtsp"
                    and camera_source.channel != thermal_camera_source.channel},
    }}


def _camera_jpeg(stable=False, source=None):
    import cv2
    source = source if source is not None else camera_source
    image, metadata = source.snapshot(stable=stable)
    ok, encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 95])
    if not ok:
        raise RuntimeError('摄像头图像编码失败')
    return encoded.tobytes(), metadata


@app.get("/api/camera/snapshot")
async def get_camera_snapshot(stable: bool = False, stream: str = "primary"):
    """返回摄像头最新帧，供积水检测脚本按需截取。"""
    try:
        source = _preview_source(stream)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if source.mode == "rtsp":
        try:
            data, metadata = await asyncio.to_thread(_camera_jpeg, stable, source)
            return Response(content=data, media_type="image/jpeg", headers={
                "X-Camera-Channel": str(metadata["channel"]), "Cache-Control": "no-store"})
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
    if not camera_frame_is_fresh():
        return JSONResponse({"error": "摄像头尚未就绪"}, status_code=503)
    return Response(content=_latest_camera_jpeg, media_type="image/jpeg")


class PTZCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["up", "down", "left", "right", "up_left", "up_right",
                    "down_left", "down_right", "zoom_in", "zoom_out", "stop"]
    channel: int = Field(default=1, ge=1, le=2, strict=True)
    speed: int = Field(default=20, ge=1, le=60, strict=True)


@app.get("/api/camera/ptz")
async def get_camera_ptz(request: Request):
    if ACCESS.settings.protected and not ACCESS.is_admin(request.scope.get("access_user", {})):
        return {"enabled": False, "channels": [], "message": "当前账号可查看画面，云台控制需要管理员权限"}
    if camera_source.mode != "rtsp":
        return {"enabled": False, "channels": [], "message": "云台控制需要以云台模式启动平台"}
    try:
        return await asyncio.to_thread(ptz_controller.describe)
    except PTZError as exc:
        return JSONResponse({"enabled": False, "error": str(exc)}, status_code=exc.status_code)


@app.post("/api/camera/ptz")
async def control_camera_ptz(command: PTZCommand, request: Request):
    if camera_source.mode != "rtsp":
        return JSONResponse({"ok": False, "error": "当前图像源不是云台"}, status_code=409)
    if command.action != "stop" and _camera_operation.locked():
        return JSONResponse({"ok": False, "error": "正在选取稳定帧，请稍后调整视角"}, 409)
    if ACCESS.settings.protected:
        ACCESS.store.audit(request.scope["access_user"]["username"], "camera_ptz", str(command.channel), command.action)
    try:
        if command.action == "stop":
            return await asyncio.to_thread(ptz_controller.control, command.action, command.channel, command.speed)
        async with _camera_operation:
            return await asyncio.to_thread(ptz_controller.control, command.action, command.channel, command.speed)
    except PTZError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=exc.status_code)


@app.post("/api/camera/upload")
async def upload_camera_frame(request: Request):
    """接收浏览器摄像头帧，并同步转发给局域网中的其他页面。"""
    import base64

    global _browser_camera_frame_id, _latest_camera_jpeg, _camera_frame_at, _camera_frame_source
    if camera_source.mode == "rtsp":
        return JSONResponse({"error": "云台模式不接受浏览器相机覆盖"}, 409)
    if not browser_camera_allowed():
        return JSONResponse({"error": "浏览器测试相机仅在本机调试模式可用"}, 403)
    data = await request.body()
    if not data:
        return JSONResponse({"error": "empty frame"}, status_code=400)
    if len(data) > 5 * 1024 * 1024:
        return JSONResponse({"error": "frame too large"}, status_code=413)
    is_jpeg = data.startswith(b"\xff\xd8\xff")
    is_png = data.startswith(b"\x89PNG\r\n\x1a\n")
    if not (is_jpeg or is_png):
        return JSONResponse({"error": "unsupported image"}, status_code=400)
    _latest_camera_jpeg = data
    _camera_frame_at, _camera_frame_source = time.monotonic(), "browser-test"
    _browser_camera_frame_id += 1
    mime_type = "image/jpeg" if is_jpeg else "image/png"
    encoded = base64.b64encode(data).decode("ascii")
    broadcast_camera_message({
        "type": "camera_frame",
        "image": f"data:{mime_type};base64,{encoded}",
        "frame_id": f"browser-{_browser_camera_frame_id}",
        "source": "browser",
    })
    return {"ok": True, "bytes": len(data)}


def _create_water_predictor(device: str, threshold: float):
    if not WATER_SDK_SRC.exists():
        raise FileNotFoundError(f"积水检测 SDK 不存在: {WATER_SDK_SRC}")
    sdk_src = str(WATER_SDK_SRC)
    if sdk_src not in sys.path:
        sys.path.insert(0, sdk_src)
    from puddleseg import PuddleSegPredictor

    return PuddleSegPredictor(device=device, threshold=threshold)


async def _get_water_predictor(device: str, threshold: float):
    global _water_predictor, _water_predictor_key
    key = (str(device), float(threshold))
    if _water_predictor is not None and _water_predictor_key == key:
        return _water_predictor
    async with _water_predictor_lock:
        if _water_predictor is None or _water_predictor_key != key:
            _water_predictor = await asyncio.to_thread(
                _create_water_predictor,
                str(device),
                float(threshold),
            )
            _water_predictor_key = key
        return _water_predictor


async def _preload_water_predictor():
    if not WATER_PRELOAD:
        return
    try:
        predictor = await _get_water_predictor(WATER_DEVICE, WATER_THRESHOLD)
        warmup_iters = max(0, WATER_WARMUP_ITERS)
        if warmup_iters:
            await asyncio.to_thread(predictor.warmup, warmup_iters)
        info = predictor.model_info()
        print(
            f"[BACKEND] 积水检测模型已预热 | device={info.get('device')} | "
            f"input={info.get('input_size')} | warmup={warmup_iters}",
            flush=True,
        )
    except Exception as exc:
        print(f"[BACKEND] 积水检测模型预热失败，首次检测时再回退加载: {exc}", flush=True)


def _water_overlay_url(path: Path) -> str:
    if ACCESS.settings.protected:
        return "/api/files/" + ACCESS.store.register_file(path, ACCESS.settings.device)
    try:
        return "/" + str(path.resolve().relative_to(PROJECT_ROOT.resolve()))
    except ValueError:
        return ""


def _save_water_overlay(result, output_dir: Path, stem: str) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    if WATER_OVERLAY_FORMAT in {"jpg", "jpeg"}:
        from PIL import Image

        path = output_dir / f"{stem}_overlay.jpg"
        Image.fromarray(result.overlay(alpha=0.5)).save(path, format="JPEG", quality=85)
        return path
    return result.save(output_dir, stem=stem, alpha=0.5)


def _predict_water_image(
    predictor,
    image_bytes: bytes,
    output_dir: Path,
    stem: str,
    alarm_ratio: float,
) -> dict:
    result = predictor.predict(image_bytes)
    overlay_path = _save_water_overlay(result, output_dir, stem)
    puddle_ratio = float(result.puddle_ratio)
    has_puddle = bool(getattr(result, "has_puddle", puddle_ratio >= alarm_ratio))
    is_normal = not has_puddle
    message = (
        "无积水"
        if is_normal
        else "有积水"
    )
    return {
        "ok": True,
        "module": "standing_water_detection",
        "water_result_version": 3,
        "status": "abnormal" if has_puddle else "normal",
        "is_normal": is_normal,
        "score": puddle_ratio,
        "message": message,
        "data": {
            "overlay_path": str(overlay_path),
            "overlay_url": _water_overlay_url(overlay_path),
            "has_puddle": has_puddle,
            "puddle_ratio": puddle_ratio,
            "threshold": float(result.threshold),
            "alarm_ratio": float(alarm_ratio),
            "device": str(result.device),
            "latency_ms": float(result.latency_ms),
            "input_size": list(result.input_size),
            "postprocess": getattr(result, "postprocess", None),
        },
        "error": None,
    }


@app.post("/api/water/detect")
async def api_water_detect(request: Request):
    """常驻积水检测接口：复用后端内存中的模型，降低重复调用延迟。"""
    image_bytes = await request.body()
    capture_metadata = None
    if not image_bytes and camera_source.mode == "rtsp":
        if _camera_operation.locked():
            return JSONResponse({"ok": False, "error": "云台正在调整或采图，请稍后检测"}, 409)
        try:
            async with _camera_operation:
                await asyncio.to_thread(ptz_controller.control, "stop", 1, 20)
                image_bytes, capture_metadata = await asyncio.to_thread(_camera_jpeg, True)
        except (RuntimeError, PTZError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, 503)
    if not image_bytes:
        if camera_frame_is_fresh():
            image_bytes = _latest_camera_jpeg
        if not image_bytes:
            return JSONResponse({"ok": False, "error": "没有新鲜的相机图像，请检查相机连接"}, status_code=503)
    if len(image_bytes) > 8 * 1024 * 1024:
        return JSONResponse({"ok": False, "error": "image too large"}, status_code=413)

    params = request.query_params
    location = params.get("location") or "T1"
    device = params.get("device") or WATER_DEVICE
    try:
        threshold = float(params.get("threshold") or WATER_THRESHOLD)
        alarm_ratio = float(params.get("alarm_ratio") or WATER_ALARM_RATIO)
        if not all(math.isfinite(v) and 0 <= v <= 1 for v in (threshold, alarm_ratio)):
            raise ValueError()
        if device not in {WATER_DEVICE, "auto", "cpu", "cuda", "cuda:0"}:
            raise ValueError()
    except ValueError:
        return JSONResponse({"ok": False, "error": "检测阈值应为 0～1 的有限数值，device 应为已配置的计算设备"}, 400)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    output_dir = OUTPUTS_DIR / "water_detection" / f"{safe_report_filename(location)}_{stamp}"
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        source_path = output_dir / f"server_{stamp}_source.jpg"
        await asyncio.to_thread(source_path.write_bytes, image_bytes)
        predictor = await _get_water_predictor(device, threshold)
        payload = await asyncio.to_thread(
            _predict_water_image,
            predictor,
            image_bytes,
            output_dir,
            f"server_{stamp}",
            alarm_ratio,
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    payload["location"] = location
    payload["served_by"] = "backend_cached_puddleseg"
    payload["model_cached"] = True
    payload["data"].update(input_path=str(source_path), source_url=_water_overlay_url(source_path), capture=capture_metadata)
    return payload


async def _usb_ws_camera(ws: WebSocket):
    """订阅共享摄像头画面，支持多个本机或局域网客户端同时观看。"""
    global _camera_task

    await ws.accept()
    queue: asyncio.Queue = asyncio.Queue(maxsize=2)
    _camera_subscribers.add(queue)

    if _camera_task is None or _camera_task.done():
        _camera_last_status.update({
            "type": "camera_status",
            "message": "正在连接系统摄像头...",
            "status": "connecting",
        })
        _camera_task = asyncio.create_task(camera_stream_loop())

    queue.put_nowait(_camera_last_status.copy())
    try:
        while True:
            message = await queue.get()
            await ws.send_json(message)
            if message.get("type") == "camera_error":
                # 保持订阅连接；浏览器兜底画面仍可经 upload 接口转发给该客户端。
                # 同时定时重试系统摄像头，设备恢复后无需刷新页面。
                await asyncio.sleep(3.0)
                if _camera_subscribers and (_camera_task is None or _camera_task.done()):
                    _camera_task = asyncio.create_task(camera_stream_loop())
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[BACKEND] /ws/camera 异常: {e}", flush=True)
    finally:
        _camera_subscribers.discard(queue)


@app.websocket("/ws/camera")
async def ws_camera(ws: WebSocket):
    """摄像头实时推流 WebSocket 端点。"""
    if camera_source.mode != "rtsp" and ws.query_params.get("stream", "primary") == "primary":
        return await _usb_ws_camera(ws)
    await ws.accept()

    stream = ws.query_params.get("stream", "primary")
    try:
        source = _preview_source(stream)
    except ValueError as exc:
        await ws.send_json({"type": "camera_error", "message": str(exc),
                            "allow_browser_fallback": False})
        await ws.close()
        return

    # 每个订阅只读取所属采集源的缓存，多路/多个页面无需独占摄像头锁。
    task_state = {"stopping": False, "client_disconnected": False}
    try:
        await rtsp_camera_stream_loop(ws, task_state, source, stream, binary=ws.query_params.get("format") == "jpeg")
    except WebSocketDisconnect:
        task_state["client_disconnected"] = True
    except Exception as e:
        print(f"[BACKEND] /ws/camera 异常: {e}", flush=True)
    finally:
        try:
            await ws.close()
        except (WebSocketDisconnect, RuntimeError):
            pass


# ==================== WebSocket 端点 ====================
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    await ws.send_json({"type": "connected", "message": "已连接到巡检编排服务"})
    # 共享状态：保存当前 claude 子进程引用，供停止用
    task_state = {"proc": None, "owner": (ws.scope.get("access_user") or {}).get("username", "local")}

    async def cleanup_current_task():
        """前端断开时清理仍在运行的子进程，避免脚本留在后台继续跑。"""
        task_state["client_disconnected"] = True
        task_state["stopping"] = True
        proc = task_state.get("proc")
        await terminate_task_process(proc)
        current_task = task_state.get("current_task")
        if current_task and not current_task.done():
            current_task.cancel()
            try:
                await current_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    try:
        while True:
            data = await ws.receive_text()
            msg = json.loads(data)
            if msg.get("type") == "task":
                prompt = msg.get("text", "").strip()
                if not prompt:
                    await ws.send_json({"type": "error", "message": "空指令"})
                    continue
                current_task = task_state.get("current_task")
                if current_task and not current_task.done():
                    await ws.send_json({"type": "error", "message": "已有任务执行中，请先停止或等待完成"})
                    continue
                await ws.send_json({"type": "status", "message": f"收到任务: {prompt}"})
                if job_is_busy() or _robot_action or (_motion.owner is not None and _motion.owner.moving):
                    await ws.send_json({"type": "error", "message": "机器人正在执行任务或遥控，请结束后再提交"})
                    continue

                if any(keyword in prompt for keyword in ("声觉检测", "声音检测", "放电检测", "局放检测", "局部放电", "异响检测")):
                    await ws.send_json({"type": "error", "message": "放电结果请在「声纹相机」查看。"})
                    continue

                # 检查是否匹配直接执行的脚本
                script = match_direct_script(prompt)
                # 创建任务但不 await，让主循环继续监听 stop 消息
                if script:
                    task_state["current_task"] = asyncio.create_task(
                        run_script_direct(script, ws, task_state)
                    )
                else:
                    task_state["current_task"] = asyncio.create_task(
                        run_claude_stream(prompt, ws, task_state)
                    )
                register_job(task_state["current_task"],task_state)
            elif msg.get("type") == "stop":
                # 停止当前任务：杀掉子进程及其子孙进程
                target_state = task_state
                if ACCESS.is_admin(ws.scope.get("access_user")) and job_is_busy():
                    target_state = _active_job["state"]
                target_state["stopping"] = True
                proc = target_state.get("proc")
                if proc and proc.returncode is None:
                    await ws.send_json({"type": "status", "message": "正在终止任务脚本；机器人运动状态需另行确认"})
                    target_state["stopping"] = True
                    await terminate_task_process(proc)
                elif target_state.get("current_task") and not target_state["current_task"].done():
                    target_state["current_task"].cancel()
                    await ws.send_json({"type": "done", "exit_code": -1, "message": "任务已停止"})
                else:
                    await ws.send_json({"type": "status", "message": "当前没有运行中的任务"})
            elif msg.get("type") == "ping":
                await ws.send_json({"type": "pong"})
    except WebSocketDisconnect:
        print("[BACKEND] 前端断开连接", flush=True)
        await cleanup_current_task()
    except Exception as e:
        print(f"[BACKEND] 异常: {e}", flush=True)
        try:
            await ws.send_json({"type": "error", "message": str(e)})
        except Exception:
            pass
        await cleanup_current_task()
    finally:
        await cleanup_current_task()


# ==================== 语音识别接口（科大讯飞）====================
@app.post("/api/recognize")
async def recognize_audio(request: Request):
    """接收前端上传的音频，调用讯飞流式听写返回文本。
    前端用 AudioWorklet 录制的是 16k16bit 单声道裸 PCM，无需转码直接送讯飞。"""
    raw = await request.body()
    if not raw:
        return JSONResponse({"text": "", "error": "空音频"}, status_code=400)

    # 前端 AudioWorklet 发的就是裸 PCM(16k/16bit/单声道)，直接用。
    # 不走 ffmpeg，避免服务器没装 ffmpeg 时崩溃。
    # 若以后前端改发 webm/wav 等格式，才需要 ffmpeg 转码。
    content_type = request.headers.get("content-type", "")
    if content_type == "application/octet-stream":
        # 裸 PCM，直接识别
        pcm = raw
    else:
        # 其它格式尝试 ffmpeg 转码
        pcm, err = await _audio_to_pcm(raw)
        if err:
            return JSONResponse({"text": "", "error": err}, status_code=500)

    try:
        text = await xfyun_iat.recognize(pcm, xfyun_iat.SAMPLE_RATE)
    except Exception as e:
        return JSONResponse({"text": "", "error": f"识别失败: {e}"}, status_code=500)

    return {"text": text, "error": ""}


@app.get("/api/report/latest.pdf")
async def latest_report_pdf(request: Request):
    """下载最近一次 Claude 总结生成的 PDF 任务报告。"""
    if ACCESS.settings.protected:
        with ACCESS.store.db() as db:
            rows = db.execute("SELECT id,device FROM reports WHERE created>=? ORDER BY created DESC LIMIT 1000",
                              (time.time() - ACCESS.settings.retention_days * 86400,)).fetchall()
        for row in rows:
            if ACCESS.device_allowed(request.scope["access_user"], row["device"]):
                return await archived_report_pdf(row["id"], request)
        return JSONResponse({"error": "暂无可下载的任务报告"}, status_code=404)
    if not LATEST_REPORT:
        return JSONResponse({"error": "暂无可下载的任务报告"}, status_code=404)
    try:
        build_task_report_pdf(LATEST_REPORT, LATEST_REPORT_PDF)
    except ImportError:
        return JSONResponse({"error": "缺少 reportlab，请先安装依赖: pip install -r requirements.txt"}, status_code=500)
    except Exception as e:
        return JSONResponse({"error": f"生成PDF失败: {e}"}, status_code=500)
    filename = f"水务智能巡检机器人任务报告_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
    return FileResponse(
        LATEST_REPORT_PDF,
        media_type="application/pdf",
        filename=filename,
    )


@app.get("/api/reports/{report_id}")
async def archived_report_detail(report_id: str, request: Request):
    import time
    with ACCESS.store.db() as db:
        row = db.execute("SELECT * FROM reports WHERE id=? AND created>=?",
                         (report_id, time.time() - ACCESS.settings.retention_days * 86400)).fetchone()
        files = db.execute("SELECT id,device FROM files WHERE task=? AND created>=?",
                           (report_id, time.time() - ACCESS.settings.retention_days * 86400)).fetchall()
    if not row or not ACCESS.device_allowed(request.scope["access_user"], row["device"]):
        return JSONResponse({"error": "报告不存在或无权访问"}, 404)
    report = json.loads(row["metadata"])
    return {"id": row["id"], "device": row["device"], "created": row["created"],
            "summary": report.get("summary", ""), "task_name": report.get("task_name", "巡检任务"),
            "pdf": f"/api/reports/{row['id']}/pdf",
            "files": [f"/api/files/{item['id']}" for item in files
                      if item["device"] == row["device"]]}


@app.get("/api/reports/{report_id}/pdf")
async def archived_report_pdf(report_id: str, request: Request):
    import hashlib
    import time
    with ACCESS.store.db() as db:
        row = db.execute("SELECT * FROM reports WHERE id=? AND created>=?",
                         (report_id, time.time() - ACCESS.settings.retention_days * 86400)).fetchone()
    if not row or not ACCESS.device_allowed(request.scope["access_user"], row["device"]):
        return JSONResponse({"error": "报告不存在或无权访问"}, 404)
    cache = LOG_DIR / "public_reports"
    cache.mkdir(exist_ok=True)
    target = cache / (hashlib.sha256(row["metadata"].encode()).hexdigest() + ".pdf")
    async with _public_report_lock:
        if not target.exists():
            def prepare_cache():
                # Only our hash-named PDF cache is subject to retention/size cleanup.
                entries = sorted((p for p in cache.glob("*.pdf") if re.fullmatch(r"[0-9a-f]{64}\.pdf", p.name)
                                  and not p.is_symlink()), key=lambda p: p.stat().st_mtime)
                total = sum(p.stat().st_size for p in entries)
                for entry in entries:
                    if time.time() - entry.stat().st_mtime > ACCESS.settings.retention_days * 86400 or total > 224 * 1024 * 1024:
                        total -= entry.stat().st_size
                        entry.unlink()
            process = None
            try:
                await asyncio.to_thread(prepare_cache)
                process = await asyncio.create_subprocess_exec(
                    sys.executable, str(PROJECT_ROOT / "tools/render_public_report.py"), str(target),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL, cwd=str(PROJECT_ROOT))
                await asyncio.wait_for(process.communicate(row["metadata"].encode()), timeout=30)
                if process.returncode or not target.is_file() or target.stat().st_size > 32 * 1024 * 1024:
                    raise ValueError("报告生成失败或超过大小限制")
            except Exception:
                if process is not None and process.returncode is None:
                    process.kill()
                    await process.wait()
                target.unlink(missing_ok=True)
                return JSONResponse({"error": "报告暂时无法生成，请联系管理员查看日志"}, 503)
            except asyncio.CancelledError:
                if process is not None and process.returncode is None:
                    process.kill()
                    await process.wait()
                target.unlink(missing_ok=True)
                raise
    ACCESS.store.audit(request.scope["access_user"]["username"], "report_download", report_id)
    return FileResponse(target, media_type="application/pdf", filename="inspection_report.pdf")


async def _audio_to_pcm(raw: bytes) -> tuple:
    """用 ffmpeg 把任意音频格式转成 16k16bit 单声道 PCM。
    返回 (pcm_bytes, error_msg)。"""
    import tempfile, subprocess
    tmp_in = None
    tmp_out = None
    proc = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
            f.write(raw)
            tmp_in = f.name
        tmp_out = tmp_in + ".pcm"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-y", "-protocol_whitelist", "file,pipe", "-i", tmp_in,
            "-f", "s16le", "-acodec", "pcm_s16le",
            "-ar", "16000", "-ac", "1", "-t", "60", "-fs", "2097152", tmp_out,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), 15)
        except asyncio.TimeoutError:
            return b"", "音频转码超时，请使用较短的录音"
        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="ignore")[-300:] if stderr else "ffmpeg失败"
            # ffmpeg 没装的情况
            if "not found" in err.lower() or proc.returncode == 127:
                return b"", "服务器未安装ffmpeg，无法转码音频。请装ffmpeg: sudo apt install ffmpeg"
            return b"", f"音频转码失败: {err}"
        with open(tmp_out, "rb") as f:
            pcm = f.read(2 * 1024 * 1024 + 1)
        if len(pcm) > 2 * 1024 * 1024:
            return b"", "音频过长"
        return pcm, None
    finally:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        for p in (tmp_in, tmp_out):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


# ==================== 流式语音识别 WebSocket ====================
@app.websocket("/ws/recognize")
async def ws_recognize(ws: WebSocket):
    """流式语音识别：前端边录边发音频帧，后端维持一条到讯飞的长连接，
    把讯飞返回的增量文字实时推回前端，实现"边说边出字"。
    协议(前端->后端)：
      文本 {type:"start"}    开始会话
      二进制 <PCM bytes>      音频帧
      文本 {type:"finish"}   结束录音
    协议(后端->前端)：
      {type:"result", text, final}  增量/最终文字
      {type:"status", message}
      {type:"error", message}
      {type:"done"}
    """
    await ws.accept()
    session = None
    finished = False

    async def on_result(text, is_final):
        try:
            await ws.send_json({"type": "result", "text": text, "final": is_final})
        except Exception:
            pass

    try:
        # 单循环接收：receive() 一次返回一条消息(text或bytes)，按类型分发
        while True:
            msg = await ws.receive()
            mtype = msg.get("type")
            if mtype == "websocket.disconnect":
                break
            # 二进制消息：音频帧
            if "bytes" in msg and msg["bytes"] is not None:
                pcm = msg["bytes"]
                if session and pcm:
                    try:
                        await session.send_audio(pcm)
                    except Exception as e:
                        print(f"[BACKEND] 发送音频帧异常: {e}", flush=True)
                continue
            # 文本消息：控制指令
            text = msg.get("text")
            if text is None:
                continue
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            cmd = data.get("type")
            if cmd == "start":
                session = xfyun_iat.StreamingSession(on_result=on_result)
                await session.start()
                await ws.send_json({"type": "status", "message": "识别会话已启动"})
            elif cmd == "finish":
                if session:
                    final = await session.finish()
                    await ws.send_json({"type": "result", "text": final, "final": True})
                await ws.send_json({"type": "done"})
                finished = True
                break
    except WebSocketDisconnect:
        pass
    except Exception as e:
        import traceback
        print(f"[BACKEND] 流式识别异常: {e}\n{traceback.format_exc()}", flush=True)
        try:
            await ws.send_json({"type": "error", "message": str(e)})
        except Exception:
            pass
    finally:
        if session:
            await session.close()


# ==================== 静态页面 ====================
@app.get("/")
async def index(request: Request):
    if ACCESS.settings.protected:
        page = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
        user = request.scope.get("access_user")
        mode = "local-auth" if ACCESS.settings.local_auth else "public-auth"
        body_class = (mode + " admin-full" if ACCESS.is_admin(user) else
                      mode + " operator-view" if ACCESS.can_operate(user) else "public-view " + mode)
        resp = HTMLResponse(page.replace("<body>", f'<body class="{body_class}">', 1))
    else:
        resp = FileResponse(FRONTEND_DIR / "index.html")
    # 禁止缓存，确保每次刷新都拿到最新前端代码(开发期反复改 HTML 必需)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


# 注意：精确路由必须在 mount("/static") 之前注册，否则被 mount 拦截。
@app.get("/static/pcm-recorder.js")
async def get_pcm_recorder():
    """AudioWorklet 脚本单独路由，强制禁止缓存(避免304拿到旧代码)。"""
    resp = FileResponse(FRONTEND_DIR / "pcm-recorder.js")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


# ==================== 地图与实时定位 ====================
def _load_floors_config():
    """读取 outputs/map/floors.json 楼层地图配置。"""
    cfg_path = MAP_DIR / "floors.json"
    if not cfg_path.exists():
        return {"floors": []}
    try:
        return json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"floors": []}


app.include_router(map_waypoints.create_router(_load_floors_config, LOG_DIR / "map_waypoints.sqlite3", MAP_DIR))


@app.get("/api/map/floors")
async def api_map_floors():
    """返回楼层列表及地图参数，供前端坐标换算。"""
    cfg = _load_floors_config()
    floors = []
    for floor in cfg.get("floors", []):
        try:
            floors.append({
                "floorId": floor["floorId"],
                "displayName": floor["displayName"],
                "mapId": floor.get("mapId", floor["floorId"]),
                "localOnly": bool(floor.get("localOnly")),
                "navigationMapId": floor.get("navigationMapId", floor.get("mapId")),
                "requireGrid": bool(floor.get("requireGrid")),
                "resolution": floor["resolution"],
                "origin": floor["origin"],
                "width": floor["width"],
                "height": floor["height"],
                "image": f"/api/map/{floor['floorId']}/image",
                "zMin": floor.get("zMin", -1e9),
                "zMax": floor.get("zMax", 1e9),
            })
        except KeyError:
            continue
    return {"floors": floors, "defaultFloorId": cfg.get("defaultFloorId")}


@app.get("/api/map/{floor_id}/image")
async def api_map_image(floor_id: str):
    """返回楼层栅格地图 PNG。"""
    cfg = _load_floors_config()
    for floor in cfg.get("floors", []):
        if floor.get("floorId") == floor_id:
            image_name = floor.get("image")
            if not image_name:
                return JSONResponse({"error": "地图配置缺少 image 字段"}, status_code=404)
            path = (MAP_DIR / image_name).resolve()
            if not path.is_relative_to(MAP_DIR.resolve()) or path.suffix.lower() != ".png":
                return JSONResponse({"error": "地图文件路径无效"}, status_code=400)
            if not path.exists():
                return JSONResponse({"error": "地图文件不存在"}, status_code=404)
            return FileResponse(str(path), media_type="image/png")
    return JSONResponse({"error": "楼层不存在"}, status_code=404)


@app.websocket("/ws/robot")
async def ws_robot(ws: WebSocket):
    """按需推送机器狗实时位姿；只有前端打开定位开关时才会建立连接。"""
    await ws.accept()
    loop = asyncio.get_event_loop()
    try:
        while True:
            pose = await loop.run_in_executor(
                None,
                lambda: robot_link.query_pose(ROBOT_HOST, ROBOT_PORT, ROBOT_QUERY_TIMEOUT),
            )
            current = _nav_monitor
            await ws.send_json({**pose.to_json(), "navigationMinBattery": NAV_MIN_BATTERY,
                                "preflightVersion": NAV_PREFLIGHT_VERSION,
                                "navHandoff": _nav_handoff, "navTimeout": ROBOT_NAV_TIMEOUT,
                                "navWarning": current.report()["reason"] if current else ""})
            await asyncio.sleep(ROBOT_QUERY_INTERVAL)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        print(f"[ws/robot] 连接结束: {exc}", flush=True)


# ==================== 迁移新增：开机定位 + 远程遥控（逻辑与系统B逐行一致，纯追加，不涉及原有功能） ====================
def _payload_value(payload: dict, *names: str):
    for name in names:
        if name in payload:
            return payload[name]
    return None


def _require_int(payload: dict, *names: str) -> int:
    value = _payload_value(payload, *names)
    if value is None:
        raise ValueError(f"missing {names[0]}")
    try:
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError()
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{names[0]} must be an integer") from exc


def _require_float(payload: dict, *names: str) -> float:
    value = _payload_value(payload, *names)
    if isinstance(value, bool):
        raise ValueError(f"{names[0]} must be a number")
    if value is None:
        raise ValueError(f"missing {names[0]}")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{names[0]} must be a float") from exc
    if not math.isfinite(number):
        raise ValueError(f"{names[0]} must be finite")
    return number


def _optional_bool(payload: dict, default: bool, *names: str) -> bool:
    value = _payload_value(payload, *names)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y", "on"}:
            return True
        if normalized in {"false", "0", "no", "n", "off"}:
            return False
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{names[0]} must be true or false")


def _optional_int(payload: dict, default: int, *names: str) -> int:
    value = _payload_value(payload, *names)
    if value is None:
        return default
    return _require_int(payload, *names)


def _validate_teleop(command: int, value) -> tuple[dict, float | int]:
    config = TELEOP_COMMANDS.get(command)
    if not config:
        raise ValueError("unsupported teleop command")
    if value is None or value == "":
        value = config.get("default", -1)
    if command == 20:
        gait = int(value)
        if gait not in config["allowed"]:
            raise ValueError("unsupported gait value")
        return config, gait
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Value must be finite")
    if number == -1:
        return config, -1
    if "min" in config and "max" in config and not (config["min"] <= number <= config["max"]):
        raise ValueError(f"{config['label']} value must be in [{config['min']}, {config['max']}] or -1")
    return config, number


def _check_teleop_safety(summary: dict, command: int, *, min_battery: int = 20) -> str | None:
    config = TELEOP_COMMANDS.get(command, {})
    if config.get("always_allow"):
        return None
    if summary.get("electricity") is None or any(summary.get(k) is None for k in ("chargeState", "onDockState")):
        return "Robot safety status is incomplete; control is blocked."
    if not 0 <= summary["electricity"] <= 100:
        return "电量数据无效，暂不能操作"
    if summary["electricity"] < min_battery:
        return f"当前电量 {summary['electricity']}%，低于 {min_battery}%，请充电后再操作"
    if summary.get("chargeState") not in (None, 0):
        return "机器狗正在充电或充电状态异常，请结束充电并核对现场后再检查"
    if summary.get("onDockState") not in (None, 0):
        return "机器狗上报在充电座上，请先核对真机状态"
    return None


def _nav_error(message: str, status: dict | None = None, summary: dict | None = None, target: dict | None = None):
    response = {"ok": False, "dryRun": False, "sent": False, "error": message}
    if target is not None:
        response["target"] = target
    if status is not None:
        response["statusBefore"] = status
    if summary is not None:
        response["statusSummary"] = summary
    return JSONResponse(response, status_code=200)


def _check_nav_safety(status: dict, summary: dict) -> str | None:
    incomplete = _check_teleop_safety(summary, 1, min_battery=NAV_MIN_BATTERY)
    if incomplete:
        return incomplete
    if summary.get("location") != 0:
        return "Robot localization is not normal; navigation is blocked."
    if summary.get("controlMode") != 1:
        return "X30 未确认处于非手动控制模式，请现场核实控制状态"
    xyz = [summary.get(k) for k in ("posX", "posY", "posZ")]
    if (None in xyz or not any(xyz) or summary.get("yaw") is None
            or x30_nav_client._to_float(status.get("Speed")) is None):
        return "位置、朝向或速度信息不完整，暂不能导航"
    if summary.get("motionState") not in (0, 2, 3, 4, 16):
        return "机器狗运动状态异常、正在切换或状态未上报，暂停导航"
    if summary.get("motorState") != 0:
        return "Robot motor state is abnormal; navigation is blocked."
    if summary.get("chargeState") not in (None, 0):
        return "Robot is charging or charge state is abnormal; navigation is blocked."
    if summary.get("onDockState") not in (None, 0):
        return "Robot appears to be on the dock; navigation is blocked."
    return None


async def _query_status_for_api(timeout: float | None = None) -> dict:
    result = await asyncio.to_thread(
        x30_nav_client.query_robot_status,
        ROBOT_HOST,
        ROBOT_PORT,
        timeout or min(max(float(ROBOT_QUERY_TIMEOUT), 5.0), 10.0),
    )
    items = result.get("items") or {}
    return {
        "items": items,
        "summary": x30_nav_client.summarize_robot_status(items),
        "rawXml": result.get("rawXml", ""),
    }


def _validate_control_floor(payload):
    # 客户端传入的 floorId 区分本地预览图与已核对的导航图。
    if "floorId" not in payload:
        if not _optional_bool(payload, True, "dryRun", "dry_run"):
            raise ValueError("真机操作必须指定楼层地图，请刷新界面")
        return
    floor = next((item for item in _load_floors_config().get("floors", [])
                  if item.get("floorId") == payload["floorId"]), None)
    if not floor or floor.get("localOnly"):
        raise ValueError("地图尚未绑定机器狗，暂时只能在本地保存点位")
    if str(floor.get("navigationMapId", floor.get("mapId"))) != str(_require_int(payload, "MapID", "mapId")):
        raise ValueError("地图与导航 MapID 不匹配，请刷新地图后重试")
    return floor


async def _nav_idle(*, explain=False, timeout=4.):
    info = await asyncio.to_thread(x30_nav_client.query_nav_task, ROBOT_HOST, ROBOT_PORT, timeout)
    if explain and not info["idle"]:
        print(f"[NAV_CHECK] Type=1007 {info['items']}", flush=True)
        if info["state"] == 1:
            raise ValueError("真机仍在执行导航任务，请等待结束后再检查状态")
        raise ValueError("无法识别真机导航状态，请检查连接和任务回包")
    return info["idle"]


async def _nav_stationary(attempts):
    """Require two consecutive idle and near-zero speed readings, never dispatch a goal."""
    count = 0
    reason = "尚未连续两次确认空闲且停稳"
    for index in range(attempts):
        if index:
            await asyncio.sleep(NAV_SAMPLE_INTERVAL)
        try:
            await _nav_idle(explain=True, timeout=1.2)
            status = await _query_status_for_api(timeout=1.2)
        except Exception as exc:
            count, reason = 0, str(exc) or type(exc).__name__
            print(f"[NAV_STILL] sample={index+1} {type(exc).__name__} {reason}", flush=True)
            continue
        speed = x30_nav_client._to_float(status["items"].get("Speed"))
        if speed is None or abs(speed) >= NAV_STOP_SPEED:
            count = 0
            reason = "无法读取机器狗速度" if speed is None else "机器狗尚未停稳"
            continue
        count += 1
        reason = "尚未连续两次确认空闲且停稳"
        if count >= 2:
            return True, "已连续两次确认导航空闲、速度接近零"
    return False, reason


def _inspection_points(floor_id, map_id, route_id, x, y, status):
    floor = _validate_control_floor({"floorId": floor_id, "MapID": map_id})
    map_waypoints.validate_live_grid(floor, status["items"])
    pose = status["summary"]
    if pose.get("location") != 0 or not any(pose.get(k) for k in ("posX", "posY", "posZ")):
        raise ValueError("请先核实机器狗定位，再检查目标")
    if route_id is not None:
        if x is not None or y is not None or not 0 < route_id < 2**63:
            raise ValueError("路线参数无效")
        return map_waypoints.route_points(LOG_DIR / "map_waypoints.sqlite3", floor, route_id)
    if x is None or y is None or not math.isfinite(x) or not math.isfinite(y):
        raise ValueError("请先选择目标点")
    x0, y0 = floor["origin"][:2]
    if not (x0 <= x < x0 + floor["resolution"] * floor["width"]
            and y0 <= y < y0 + floor["resolution"] * floor["height"]):
        raise ValueError("目标超出地图范围")
    return [dict(posX=x, posY=y)]


def _inspection_state_issue(status, meta):
    summary = status["summary"]
    meta.update({k: summary.get(k) for k in ("chargeState", "onDockState", "electricity", "motionState")})
    if _robot_action or _nav_cancelling or _motion.owner or job_is_busy():
        return {**meta, "stopped": False, "message": "本机仍在处理控制任务，请稍后再检查状态"}
    speed = x30_nav_client._to_float(status["items"].get("Speed"))
    if speed is None or abs(speed) >= .05:
        return {**meta, "stopped": False, "message": "未能确认真机停稳，请重新检查"}
    power_issue = _check_teleop_safety(summary, 1, min_battery=NAV_MIN_BATTERY)
    if power_issue:
        return {**meta, "stopped": True, "message": power_issue, "reason": power_issue,
                "powerIssue": True, "perceptionReady": False, "obstacle": None}
    problem = _check_nav_safety(status["items"], summary)
    if problem:
        return {**meta, "stopped": True, "message": problem, "reason": problem,
                "perceptionReady": False, "obstacle": None}


@app.get("/api/nav/status")
async def nav_status(floorId: str | None = None, mapId: int | None = None,
                     routeId: int | None = None, posX: float | None = None, posY: float | None = None):
    """Operator's read-only check. This never cancels, acknowledges or resumes a task."""
    meta = {"navigationMinBattery": NAV_MIN_BATTERY, "preflightVersion": NAV_PREFLIGHT_VERSION,
            "continuousCheck": True, "safetySource": "x30", "perceptionReady": False,
            "obstacle": None, "pathObstacle": None}
    try:
        stopped, message = await _nav_stationary(2)
        if not stopped:
            return {**meta, "stopped": False, "message": message}
        status = await _query_status_for_api(timeout=2)
    except Exception as exc:
        return {**meta, "stopped": False, "message": f"无法确认导航状态，请核对现场和连接。{exc}"}
    issue = _inspection_state_issue(status, meta)
    if issue:
        return issue
    try:
        if not ROBOT_PERCEPTION_HOST:
            raise ValueError("未配置与当前 X30 配对的感知主机")
        points = None
        if any(value is not None for value in (floorId, mapId, routeId, posX, posY)):
            points = _inspection_points(floorId, mapId, routeId, posX, posY, status)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "未能读取路线或实时位置，请重新检查"
        return {**meta, "stopped": True, "message": reason, "reason": reason}
    with x30_navigation_guard.Monitor(ROBOT_HOST, ROBOT_PORT, ROBOT_PERCEPTION_HOST) as monitor:
        await monitor.prepare()
        # The operator may have connected a charger or taken control while sampling.
        # Keep the streams open until the final status and speed have been read.
        try:
            await _nav_idle(explain=True)
            latest = await _query_status_for_api(timeout=2)
        except Exception:
            return {**meta, "stopped": False, "message": "采样结束时未能确认导航空闲和真机状态，请重新检查"}
        issue = _inspection_state_issue(latest, meta)
        if issue:
            return issue
        if points is not None:
            try:
                if _inspection_points(floorId, mapId, routeId, posX, posY, latest) != points:
                    raise ValueError("采样期间点位有更改")
            except Exception:
                reason = "地图或点位已变化或无法核实，请重新检查"
                return {**meta, "stopped": True, "message": reason, "reason": reason}
        info = monitor.report()
    if info["reason"]:
        message += "。" + info["reason"]
    else:
        mode = "停障" if info["brakeMode"] == 1 else "避障"
        message += f"。X30 原厂{mode}模式，速度来源为导航模块。当前无路径报警，请现场核对全程"
    return {**meta, "stopped": stopped, "message": message, **info}


def _validate_map_position(floor, status, target, *, navigation):
    if floor is None:
        return
    map_waypoints.validate_live_grid(floor, status["items"])
    map_waypoints.validate_free_point(floor, target, MAP_DIR)
    if navigation and floor.get("requireGrid"):
        z = status["summary"].get("posZ")
        if z is None or abs(z - target["PosZ"]) > 0.4:
            raise ValueError("目标高度与机器狗当前高度相差超过 0.4 米，请重新核对本层点位")
        x0, y0 = floor["origin"][:2]
        x, y = status["summary"].get("posX"), status["summary"].get("posY")
        if (x is None or y is None or not x0 <= x < x0 + floor["resolution"] * floor["width"]
                or not y0 <= y < y0 + floor["resolution"] * floor["height"]):
            raise ValueError("机器狗当前坐标不在所选地图内")


@app.post("/api/robot/initialpose")
@exclusive_robot_action
async def api_robot_initialpose(request: Request):
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "request body must be valid JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "request body must be an object"}, status_code=400)
    try:
        floor = _validate_control_floor(payload)
        pose = {
            "PosX": _require_float(payload, "PosX", "posX"),
            "PosY": _require_float(payload, "PosY", "posY"),
            "PosZ": _require_float(payload, "PosZ", "posZ"),
            "Yaw": _require_float(payload, "Yaw", "yaw"),
        }
        dry_run = _optional_bool(payload, True, "dryRun", "dry_run")
        confirmed = _optional_bool(payload, False, "confirmed")
        if pose["Yaw"] < -3.1416 or pose["Yaw"] > 3.1416:
            raise ValueError("Yaw must be in [-3.1416, 3.1416]")
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if dry_run:
        print(f"[INIT_POSE_DRY_RUN] PosX={pose['PosX']} PosY={pose['PosY']} PosZ={pose['PosZ']} Yaw={pose['Yaw']}", flush=True)
        return {"ok": True, "dryRun": True, "sent": False, "message": "Initial pose validated; Type=2101 was not sent.", "target": pose}
    if not confirmed:
        return JSONResponse({"ok": False, "confirmationRequired": True, "sent": False, "error": "confirmed=true is required before sending Type=2101", "target": pose}, status_code=409)
    print(f"[INIT_POSE_SEND] PosX={pose['PosX']} PosY={pose['PosY']} PosZ={pose['PosZ']} Yaw={pose['Yaw']}", flush=True)
    try:
        status_before = await _query_status_for_api()
        _validate_map_position(floor, status_before, pose, navigation=False)
        if floor and floor.get("requireGrid"):
            await _nav_idle(explain=True)
        summary = status_before["summary"]
        speed = x30_nav_client._to_float(status_before["items"].get("Speed")) if hasattr(x30_nav_client, "_to_float") else None
        if _check_teleop_safety(summary, 1) or speed is None:
            raise ValueError("Robot safety status or speed is incomplete/abnormal; initial pose is blocked.")
        if summary.get("motorState") != 0 or summary.get("motionState") not in (0, 2, 3, 4, 16):
            raise ValueError("MotorState is not 0; initial pose is blocked.")
        if summary.get("chargeState") not in (None, 0):
            raise ValueError("ChargeState is not 0; initial pose is blocked.")
        if summary.get("onDockState") not in (None, 0):
            raise ValueError("OnDockState is not 0; initial pose is blocked.")
        if speed is not None and abs(speed) > 0.05:
            raise ValueError("Robot speed is not close to 0; initial pose is blocked.")
        if robot_action_superseded(request):
            return cancelled_robot_action()
        init_result = await asyncio.to_thread(
            x30_nav_client.initialize_localization,
            pose,
            ROBOT_HOST,
            ROBOT_PORT,
            ROBOT_INIT_TIMEOUT,
        )
        status_after = {}
        try:
            status_after = (await _query_status_for_api())["items"]
        except Exception:
            status_after = {}
        return {
            "ok": bool(init_result.get("ok")),
            "dryRun": False,
            "sent": True,
            "message": "Initial localization command sent" if init_result.get("ok") else "Robot returned initial localization error",
            "target": pose,
            "errorCode": init_result.get("errorCode"),
            "initResult": init_result,
            "statusAfter": status_after,
        }
    except Exception as exc:
        return JSONResponse({"ok": False, "dryRun": False, "sent": False, "error": str(exc), "target": pose}, status_code=200)


@app.post("/api/robot/teleop")
@exclusive_robot_action
async def api_robot_teleop(request: Request):
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "request body must be valid JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "request body must be an object"}, status_code=400)
    try:
        command = _require_int(payload, "Command", "command")
        dry_run = _optional_bool(payload, True, "dryRun", "dry_run")
        config, normalized_value = _validate_teleop(command, _payload_value(payload, "Value", "value"))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    command_info = {"Type": 2, "Command": command, "label": config["label"], "Value": normalized_value}
    if dry_run:
        print(f"[TELEOP_DRY_RUN] Command={command} Value={normalized_value}", flush=True)
        return {"ok": True, "dryRun": True, "sent": False, "message": "Teleop validated; command was not sent.", "command": command_info}
    try:
        if ACCESS.settings.protected and job_is_busy() and command not in {6,13,14}:
            return JSONResponse({"ok":False,"sent":False,"error":"任务执行中，请先停止当前任务"},409)
        before_state = None
        if not config.get("always_allow"):
            status_before = await _query_status_for_api()
            safety_error = _check_teleop_safety(status_before["summary"], command)
            if safety_error:
                return JSONResponse({"ok": False, "dryRun": False, "sent": False, "error": safety_error, "command": command_info, "statusBefore": status_before["items"], "statusSummary": status_before["summary"]}, status_code=200)
            before_state = status_before["summary"].get("motionState")
            if config["continuous"] and before_state not in (4, 16):
                return {"ok": False, "sent": False, "command": command_info,
                        "error": "真机未上报踏步或 RL 状态，无法执行方向指令，请核对真机状态"}

        def check_before_send():
            # A release can arrive while we await status or open the TCP connection.
            if robot_action_superseded(request):
                raise ControlError(409, "操作已被后续停止指令取消")
            print(f"[TELEOP_SEND] {datetime.now().isoformat()} Command={command} "
                  f"Value={normalized_value} MotionState={before_state}", flush=True)

        async def send_command():
            if robot_action_superseded(request):
                raise ControlError(409, "操作已被后续停止指令取消")
            return await asyncio.to_thread(x30_nav_client.send_motion_control, command, normalized_value,
                                            ROBOT_HOST, ROBOT_PORT, ROBOT_TELEOP_TIMEOUT,
                                            before_send=check_before_send)
        if ACCESS.settings.protected:
            client = request.headers.get("x-control-client", "local-client")
            sequence = request.headers.get("x-control-sequence")
            if ACCESS.settings.public and sequence is None:
                return JSONResponse({"ok":False,"sent":False,"error":"请刷新页面后重新发送控制指令"},400)
            if sequence is not None:
                try:
                    sequence = int(sequence)
                    if not 0 < sequence < 2**53: raise ValueError()
                except ValueError:
                    return JSONResponse({"ok":False,"sent":False,"error":"控制指令序号无效"},400)
            result = await _motion.execute(request.cookies.get(ACCESS.settings.cookie_name,""),client,
                command in {1,2,3,4,11,12}, command in {6,13,14}, send_command, sequence=sequence)
        else:
            result = await send_command()
        print(f"[TELEOP_RETURN] {datetime.now().isoformat()} Command={command} "
              f"ErrorCode={result.get('errorCode')} ok={result.get('ok')}", flush=True)
        return {"ok": bool(result.get("ok")), "dryRun": False, "sent": True, "command": command_info, "teleopResult": result}
    except ControlError as exc:
        return JSONResponse({"ok":False,"sent":False,"error":str(exc)},exc.status)
    except Exception as exc:
        return JSONResponse({"ok": False, "dryRun": False, "sent": False, "error": str(exc), "command": command_info}, status_code=200)


@app.post("/api/nav/cancel")
async def cancel_nav_point(request: Request):
    """Cancel only the current map-picker action. A 1004 reply alone cannot establish rest."""
    global _robot_stop_epoch
    try:
        payload = await request.json()
        if not isinstance(payload, dict) or payload.get("confirmed") is not True or payload.get("dryRun") is not False:
            raise ValueError()
    except ValueError:
        return JSONResponse({"ok": False, "sent": False, "error": "需要明确确认取消导航"}, 400)
    if not _robot_action and not _nav_cancelling and _sequence.has_continuation():
        _robot_stop_epoch += 1
        _sequence.clear()
        return {"ok": True, "sent": False, "stopped": False, "pending": False,
                "continuationCancelled": True, "checkRequired": True,
                "message": "已取消后续路线，未发送下一点"}
    if _robot_action != "nav_point" or _nav_cancelling:
        return JSONResponse({"ok": False, "sent": False, "error": "当前没有可取消的地图导航，请核对现场状态"}, 409)
    return await _cancel_active_nav()


async def _cancel_active_nav():
    global _robot_stop_epoch, _nav_cancelling
    # An automatic interruption and the operator's button can race between
    # scheduling shield() and starting this coroutine. Only the first owns 1004.
    if _nav_cancelling:
        return {"ok": False, "pending": True, "sent": None, "stopped": False,
                "checkRequired": True, "error": "正在复核取消结果，请核实现场"}
    _robot_stop_epoch += 1
    _sequence.clear()
    if not _nav_sending:
        after_result = _nav_handoff and _nav_handoff["phase"] == "arrival"
        return {"ok": True, "sent": False, "stopped": False, "pending": False,
                "continuationCancelled": bool(after_result), "dispatchPrevented": not after_result,
                "checkRequired": True, "message": "已阻止后续下发，未取消其他导航任务"}
    _nav_cancelling = True
    acknowledged = False
    try:
        try:
            await asyncio.wait_for(asyncio.to_thread(x30_nav_client.cancel_navigation, ROBOT_HOST, ROBOT_PORT, 4), 4.2)
            acknowledged = True
        except Exception as exc:
            # A lost reply is not proof of failure. Check status without repeating the command.
            print(f"[NAV_CANCEL] 未收到有效的取消回复 {type(exc).__name__} {exc}", flush=True)
        try:
            stopped, message = await asyncio.wait_for(_nav_stationary(6), timeout=8)
        except asyncio.TimeoutError:
            stopped, message = False, "取消后复查导航空闲和速度超时"
        if not acknowledged:
            message = "取消回包未确认。" + message
        return {"ok": stopped, "sent": True if acknowledged else None, "stopped": stopped,
                "message": message, "pending": _nav_sending, "checkRequired": not stopped or not acknowledged,
                **({} if stopped else {"error": message + "，尚未确认停稳，请立即核实现场"})}
    finally:
        _nav_cancelling = False


async def _require_navigation_owner(request):
    if await request.is_disconnected():
        raise ValueError("操作页面已断开，未继续路线")
    if robot_action_superseded(request):
        raise ValueError("操作已取消，未继续路线")


async def _wait_for_native_clear(request, monitor, task, deadline, initial):
    """Observe an already dispatched 1003. Never send a resume, retry or new goal."""
    global _nav_handoff
    _nav_handoff = {"phase": "obstacle", "step": request.scope.get("nav_step")}
    started = time.monotonic()
    alarm = initial["pathAlarmSeq"]
    print(f"[NAV_OBSTACLE] {datetime.now().isoformat()} step={_nav_handoff['step']} {initial}", flush=True)
    try:
        while not task.done():
            await _require_navigation_owner(request)
            info = monitor.report()
            if not info["perceptionReady"] or info["pathBlockedNow"] is None:
                raise ValueError(info["reason"] or "停障期间原厂反馈无效")
            if info["pathAlarmSeq"] != alarm:
                alarm = info["pathAlarmSeq"]
            if (info["pathObstacle"] is False and info["pathBlockedNow"] is False
                    and info["pathClearCount"] >= x30_navigation_guard.PATH_CLEAR_REQUIRED):
                print(f"[NAV_CLEAR] {datetime.now().isoformat()} alarm={alarm} "
                      f"elapsed={time.monotonic()-started:.2f}s 继续等待原任务回包", flush=True)
                return
            # A healthy path alarm is not a failed command. Keep the same goal
            # only with independent, fresh evidence of a stationary robot.
            budget = min(.25, deadline - time.monotonic())
            if budget <= 0:
                raise ValueError("等待原厂解除停障时导航任务超时")
            try:
                status = await asyncio.wait_for(_query_status_for_api(timeout=budget), budget)
            except Exception as exc:
                if task.done():
                    return  # Check the final 1003 result before considering a 1004.
                raise ValueError(f"停障期间未能核实真机速度（{type(exc).__name__}）") from exc
            if task.done():
                return
            issue = _check_nav_safety(status["items"], status["summary"])
            if issue:
                raise ValueError(f"停障期间真机状态异常，{issue}")
            floor = request.scope.get("nav_floor")
            if floor:
                map_waypoints.validate_live_grid(floor, status["items"])
            speed = abs(float(status["items"]["Speed"]))
            if speed >= NAV_STOP_SPEED:
                raise ValueError(f"X30 报障后未确认停稳，速度 {speed:.3f} 米/秒")
            await asyncio.wait({task}, timeout=.10)
    finally:
        _nav_handoff = None


async def _watch_goal(target, request, monitor):
    """Only one writer per goal. The HTTP request owns it until the terminal reply."""
    global _nav_sending
    loop = asyncio.get_running_loop()
    started = time.monotonic()
    deadline = started + ROBOT_NAV_TIMEOUT
    send_by = min(deadline, started + x30_nav_client.GOAL_CONNECT_TIMEOUT)

    async def authorize():
        # ASGI receive and the stop epoch are owned by the event loop. Recheck
        # both after TCP connect, not just when we submit the background job.
        global _nav_sending
        await _require_navigation_owner(request)
        if monitor.stop.is_set() or time.monotonic() >= send_by:
            raise ValueError("导航已取消或连接超时，未发送目标")
        monitor.arm()
        request.scope["nav_dispatch_started"] = True
        _nav_sending = True

    def check_before_send():
        if monitor.stop.is_set() or time.monotonic() >= send_by:
            raise ValueError("发送窗口已过期，未发送目标")
        approval = asyncio.run_coroutine_threadsafe(authorize(), loop)
        try:
            approval.result(timeout=max(0., send_by - time.monotonic()))
        except TimeoutError as exc:
            approval.cancel()
            raise ValueError("连接后复核超时，未发送目标") from exc
        if monitor.stop.is_set() or robot_action_superseded(request):
            raise ValueError("操作已取消，未继续路线")

    await _require_navigation_owner(request)
    task = asyncio.create_task(asyncio.to_thread(
        x30_nav_client.send_nav_goal, target, ROBOT_HOST, ROBOT_PORT, ROBOT_NAV_TIMEOUT,
        before_send=check_before_send))
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=.05)
            if task.done():
                break
            if robot_action_superseded(request):
                raise ValueError("操作被中止，未继续路线")
            if time.monotonic() >= (deadline if _nav_sending else send_by):
                raise ValueError("导航任务超时" if _nav_sending else "连接超时，未发送目标")
            if not _nav_sending:
                continue
            await _require_navigation_owner(request)
            if task.done():
                break
            info = monitor.report()
            if not info["perceptionReady"]:
                raise ValueError(info["reason"] or "原厂停避障反馈无效")
            if info["pathObstacle"] is True:
                await _wait_for_native_clear(request, monitor, task, deadline, info)
            elif info["reason"] or info["pathObstacle"] is not False:
                raise ValueError(info["reason"] or "无法核实原厂路径反馈")
        try:
            result = await task
        except TimeoutError as exc:
            raise ValueError("等待 X30 导航结果超时") from exc
        if robot_action_superseded(request):
            raise ValueError("导航已中止，未继续路线")
        if result.get("outcome") not in ("success", "failed", "cancelled"):
            raise ValueError("X30 导航回包无法判定任务结果")
        _nav_sending = False
        request.scope["nav_result_received"] = True
        print(f"[NAV_RETURN] {datetime.now().isoformat()} {result.get('items')} {monitor.report()}", flush=True)
        if result.get("ok"):
            # A success racing with an unresolved alarm must not unlock the next point.
            await monitor.verify_motion()
        return result
    except (Exception, asyncio.CancelledError) as exc:
        if _nav_sending and not robot_action_superseded(request) and not _nav_cancelling:
            feedback = monitor.report()
            monitor.stop.set()
            print(f"[NAV_INTERRUPT] {datetime.now().isoformat()} {exc} {feedback}", flush=True)
            outcome = await asyncio.shield(_cancel_active_nav())
            print(f"[NAV_STOP] {datetime.now().isoformat()} {outcome}", flush=True)
            if isinstance(exc, asyncio.CancelledError):
                raise
            stopped = outcome.get("stopped") is True
            request.scope["nav_stop_confirmed"] = stopped
            state = "导航空闲且速度接近零，请现场复核" if stopped else "未确认停稳，请立即核对现场"
            ack = "已请求取消导航" if outcome.get("sent") else "已请求取消导航，取消回包未确认"
            raise ValueError(f"{exc}，{ack}。{state}") from exc
        raise
    finally:
        if not task.done():
            monitor.stop.set()
            task.cancel()
        _nav_sending = False


async def _wait_route_stop(floor, target, request, step, *, monitor=None):
    """One bounded, read-only settling window. A single good or bad speed is inconclusive."""
    global _nav_handoff
    continuing = monitor is not None
    if continuing:
        _, x, y, *_ = step.points[step.index - 1]
        phase, window = "settling", NAV_SETTLE_TIMEOUT
    else:
        x, y = target["PosX"], target["PosY"]
        phase, window = "arrival", NAV_ARRIVAL_TIMEOUT
    number = step.index + 1 if step else None
    _nav_handoff = {"phase": phase, "step": number}
    start = time.monotonic()
    deadline = start + window
    streak = samples = 0
    last = "未收到完整状态"

    async def check():
        await _require_navigation_owner(request)
        if monitor:
            monitor.require_clear()
        if time.monotonic() >= deadline:
            raise asyncio.TimeoutError()

    async def wait():
        nonlocal samples, streak, last
        while True:
            await check()
            # Never wait for someone else's active task to finish before dispatching.
            idle = await _nav_idle(explain=continuing, timeout=min(1., deadline-time.monotonic()))
            await check()
            status = await _query_status_for_api(timeout=min(1., deadline-time.monotonic()))
            pose = status["summary"]
            issue = _check_nav_safety(status["items"], pose)
            if issue:
                raise ValueError(issue)
            _validate_map_position(floor, status, target, navigation=True)
            await check()
            distance = math.hypot(pose["posX"] - x, pose["posY"] - y)
            speed = abs(float(status["items"]["Speed"]))
            samples += 1
            last = f"速度 {speed:.3f} 米/秒，距核对点 {distance:.3f} 米，" + ("导航空闲" if idle else "未确认空闲")
            if continuing and distance > NAV_ARRIVAL_RADIUS:
                raise ValueError(f"已偏离上一到达点，{last}，未发送下一点")
            near = distance <= NAV_ARRIVAL_RADIUS
            if not continuing and step and step.index and near:
                # Two close goals can share a 35 cm tolerance circle. Do not
                # count the same position twice when still nearer the old point.
                _, prev_x, prev_y, *_ = step.points[step.index - 1]
                if (prev_x, prev_y) != (x, y):
                    near = distance < math.hypot(pose["posX"] - prev_x, pose["posY"] - prev_y)
                    if not near:
                        last += "，尚未离开上一点的重叠区域"
            stable = idle and near and speed < NAV_STOP_SPEED
            streak = streak + 1 if stable else 0
            if streak == 2:
                return
            await asyncio.sleep(NAV_SAMPLE_INTERVAL)

    try:
        await asyncio.wait_for(wait(), timeout=window)
        await check()
    except asyncio.TimeoutError as exc:
        raise ValueError(f"未能连续确认到点并停稳，{last}") from exc
    finally:
        print(f"[NAV_HANDOFF] {datetime.now().isoformat()} phase={phase} step={number} "
              f"samples={samples} stable={streak} elapsed={time.monotonic()-start:.3f}s {last}", flush=True)
        _nav_handoff = None


def _precheck_rejection(info):
    return {"ok": False, "sent": False, "error": info["reason"], "checkRequired": True}


@app.post("/api/nav/point")
@exclusive_robot_action
async def nav_point(request: Request):
    global _nav_sending, _nav_monitor
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "request body must be valid JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "request body must be an object"}, status_code=400)
    try:
        floor = _validate_control_floor(payload)
        verify = (_optional_bool(payload, False, "verifyArrival") or bool(floor) or "routeId" in payload)
        if verify and not floor:
            raise ValueError("请指定目标地图")
        target = {
            "Value": _optional_int(payload, 100, "Value", "value"),
            "MapID": _require_int(payload, "MapID", "mapId"),
            "PosX": _require_float(payload, "PosX", "posX"),
            "PosY": _require_float(payload, "PosY", "posY"),
            "PosZ": _require_float(payload, "PosZ", "posZ"),
            "AngleYaw": _require_float(payload, "AngleYaw", "angleYaw"),
            "PointInfo": _optional_int(payload, 0, "PointInfo", "pointInfo"),
            "Gait": _optional_int(payload, 0, "Gait", "gait"),
            "Speed": _optional_int(payload, 1, "Speed", "speed"),
            "Manner": _optional_int(payload, 0, "Manner", "manner"),
            "ObsMode": _optional_int(payload, 0, "ObsMode", "obsMode"),
            "NavMode": _optional_int(payload, 1, "NavMode", "navMode"),
            "Terrain": _optional_int(payload, 0, "Terrain", "terrain"),
            "Posture": _optional_int(payload, 0, "Posture", "posture"),
        }
        dry_run = _optional_bool(payload, True, "dryRun", "dry_run")
        confirmed = _optional_bool(payload, False, "confirmed")
        if verify and (target["NavMode"], target["ObsMode"], target["Speed"]) != (1, 0, 1):
            raise ValueError("地图路线请使用低速自主导航并开启避障")
        if target["AngleYaw"] < -3.1416 or target["AngleYaw"] > 3.1416:
            raise ValueError("AngleYaw must be in [-3.1416, 3.1416]")
        step = route_control.read_step(payload, floor, target, LOG_DIR / "map_waypoints.sqlite3")
        if verify and (target["PointInfo"], target["Gait"], target["Manner"], target["Terrain"], target["Posture"]) != (0, 0, 0, 0, 0):
            raise ValueError("路线只支持普通平地自主导航")
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if dry_run:
        print(f"[NAV_POINT_DRY_RUN] {target}", flush=True)
        return {"ok": True, "dryRun": True, "sent": False, "message": "Navigation target validated; Type=1003 was not sent.", "target": target}
    if not confirmed:
        return JSONResponse({"ok": False, "confirmationRequired": True, "sent": False, "error": "confirmed=true is required before sending Type=1003", "target": target}, status_code=409)
    try:
        _sequence.begin(step, payload.get("routeToken"))
        continuing = step is not None and step.index > 0
        request.scope["nav_step"] = step.index + 1 if step else None
        request.scope["nav_floor"] = floor
        map_clearance.check_targets(floor, target, step, MAP_DIR)
        if verify:
            await _nav_idle(explain=True)
        status_before = await _query_status_for_api()
        _validate_map_position(floor, status_before, target, navigation=True)
        safety_error = _check_nav_safety(status_before["items"], status_before["summary"])
        if safety_error:
            return _nav_error(safety_error, status=status_before["items"], summary=status_before["summary"], target=target)
        if verify and not continuing and abs(float(status_before["items"]["Speed"])) >= NAV_STOP_SPEED:
            return _nav_error("机器狗尚未停稳，未启动本次导航")
        if step:
            current = route_control.read_step(payload, floor, target, LOG_DIR / "map_waypoints.sqlite3")
            if current != step:
                return _nav_error("路线已经修改，已停止发送")
            route_control.check_route(step, floor, status_before["summary"]["posZ"], MAP_DIR)
        if robot_action_superseded(request):
            return cancelled_robot_action()
        with x30_navigation_guard.Monitor(ROBOT_HOST, ROBOT_PORT, ROBOT_PERCEPTION_HOST) as monitor:
            _nav_monitor = monitor

            async def verify_stopped():
                if continuing:
                    await _wait_route_stop(floor, target, request, step, monitor=monitor)
                    return
                await _nav_idle(explain=True)
                current_status = await _query_status_for_api(timeout=2)
                _validate_map_position(floor, current_status, target, navigation=True)
                issue = _check_nav_safety(current_status["items"], current_status["summary"])
                if issue or abs(float(current_status["items"]["Speed"])) >= NAV_STOP_SPEED:
                    raise ValueError(issue or "机器狗尚未停稳，暂不发送目标")
                if await request.is_disconnected():
                    raise ValueError("操作页面已断开，未发送目标")

            info = await monitor.prepare_for_dispatch(verify_stopped, lambda: robot_action_superseded(request))
            print(f"[NAV_PRECHECK] {datetime.now().isoformat()} floor={floor['floorId']} "
                  f"route={payload.get('routeId')} step={payload.get('routeIndex')} {target} {info}", flush=True)
            if info["reason"]:
                return _precheck_rejection(info)
            if robot_action_superseded(request):
                return cancelled_robot_action()
            if step and route_control.read_step(payload, floor, target, LOG_DIR / "map_waypoints.sqlite3") != step:
                return _nav_error("路线已修改，未发送目标")
            nav_result = await _watch_goal(target, request, monitor)
        _nav_monitor = None
        if not nav_result.get("ok"):
            error_code = nav_result.get("errorCode")
            error_status = nav_result.get("errorStatus")
            state = "已取消" if nav_result.get("outcome") == "cancelled" else "执行失败"
            return JSONResponse(
                {
                    "ok": False,
                    "dryRun": False,
                    "sent": True,
                    "arrived": False, "checkRequired": True,
                    "error": f"X30 回报导航{state}，未确认到达（ErrorCode={error_code}, ErrorStatus={error_status}）",
                    "target": target,
                    "statusBefore": status_before["items"],
                    "statusSummary": status_before["summary"],
                    "navResult": nav_result,
                },
                status_code=200,
            )
        if verify:
            await _wait_route_stop(floor, target, request, step)
            await _require_navigation_owner(request)
        arrived = True if verify else None
        next_token = _sequence.arrived(step) if arrived else None
        return {"ok": True, "dryRun": False, "sent": True, "arrived": arrived,
                "nextRouteToken": next_token,
                "message": "真机已确认到达" if arrived else "未核实到达，请核对实际位置和运动状态",
                "target": target, "statusBefore": status_before["items"], "statusSummary": status_before["summary"], "navResult": nav_result}
    except Exception as exc:
        print(f"[NAV_FAILURE] {datetime.now().isoformat()} step={request.scope.get('nav_step')} "
              f"dispatched={bool(request.scope.get('nav_dispatch_started'))} {type(exc).__name__} {exc}", flush=True)
        if request.scope.get("nav_result_received"):
            return JSONResponse({"ok": False, "sent": True, "arrived": False, "checkRequired": True,
                                 "nextRouteToken": None, "error": f"X30 已返回结果，未确认到达。{exc}"})
        if request.scope.get("nav_dispatch_started"):
            stopped = request.scope.get("nav_stop_confirmed", False)
            return JSONResponse({"ok": False, "sent": None, "arrived": False, "checkRequired": True,
                                 "stopped": stopped,
                                 "error": str(exc) if stopped else f"导航结果未确认，请核对现场。{exc}"}, 502)
        return _precheck_rejection({"reason": str(exc) or "导航复核超时，请检查连接"})
    finally:
        _nav_monitor = None
        _nav_sending = False
# ==================== 迁移新增代码结束 ====================

app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")
app.mount("/outputs", StaticFiles(directory=str(OUTPUTS_DIR)), name="outputs")


@app.get("/admin")
async def account_admin():
    page = (FRONTEND_DIR / "admin.html").read_text(encoding="utf-8")
    mode = "local-auth" if ACCESS.settings.local_auth else "public-auth"
    return HTMLResponse(page.replace('class="public-view"', f'class="{mode} admin-full"', 1))


if __name__ == "__main__":
    import uvicorn
    print("=" * 50)
    print("水务智能巡检机器人系统后端启动")
    print(f"项目根: {PROJECT_ROOT}")
    print(f"脚本目录: {SCRIPTS_DIR}")
    print(f"前端目录: {FRONTEND_DIR}")
    port = 8001 if ACCESS.settings.local_auth else 8000
    print(f"打开浏览器访问: http://127.0.0.1:{port}")
    print("=" * 50)
    uvicorn.run(app, host="127.0.0.1" if ACCESS.settings.protected else os.environ.get("MYAPP_BIND_HOST", "127.0.0.1"), port=port,
                proxy_headers=False, ws_max_size=16384)
