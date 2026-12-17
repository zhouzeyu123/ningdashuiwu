"""Read-only link test for the configured X30 networks."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request
import logging

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from x30_nav_client import query_nav_task, query_robot_status, query_obstacle, _to_float
from x30_safety_feedback import SafetyFeedbackStream

log = logging.getLogger('wifi')
WIFI = tuple(n.strip() for n in os.getenv("X30_WIFI_SSIDS", "").split(",") if n.strip())
NAV = '192.168.1.106'
SENSOR = '192.168.1.105'


def wifi_route():
    if not WIFI:
        raise RuntimeError("请先通过 X30_WIFI_SSIDS 设置机器狗热点名称，多个名称用英文逗号分隔。")
    # Do not mistake a working cable, tunnel or unrelated WLAN for robot Wi-Fi.
    wlan = subprocess.check_output(['netsh.exe', 'wlan', 'show', 'interfaces'], timeout=8)
    ssids = re.findall(rb'^\s*SSID\s*:\s*([^\r\n]+)', wlan, re.M)
    ssid = next((n for n in WIFI if n.encode() in [s.strip() for s in ssids]), None)
    if ssid is None:
        raise RuntimeError('尚未检测到 X30 无线连接。请按 Win+A 选对应的机器狗热点，连接后重试。')
    script = r"""
    $ErrorActionPreference = 'Stop'
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $result = foreach ($address in @('192.168.1.106','192.168.1.105')) {
        Find-NetRoute -RemoteIPAddress $address | Where-Object { $_.IPAddress } |
            Select-Object InterfaceAlias, IPAddress
    }
    $ethernet = Get-NetAdapter -Name '以太网' -ErrorAction SilentlyContinue
    @{wired=($ethernet.Status -eq 'Up'); routes=@($result)} | ConvertTo-Json -Compress
    """
    res = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
                         timeout=15, capture_output=True)
    if res.returncode:
        raise RuntimeError('未能核对 Windows 路由。请检查无线网卡和自动获取的 IPv4 地址。')
    state = json.loads(res.stdout.decode('utf-8-sig'))
    if state['wired']:
        raise RuntimeError('电脑以太网仍连接。请先确认停机、防止误动，再断开电脑端网线并重测。')
    rows = state['routes']
    if len(rows) != 2 or not all(r['InterfaceAlias'] == 'WLAN' and
                                r['IPAddress'].startswith('192.168.1.') for r in rows):
        raise RuntimeError('两个主机未同时走 WLAN 的 192.168.1 网段，请检查无线地址与路由。')
    return ssid, rows[0]['IPAddress']


def check():
    before = wifi_route()
    log.info('已连接 %s，电脑无线地址 %s。两台主机均走 WLAN。' % before)
    log.info('正在读取 X30 任务、位置和路径反馈。')
    for i in range(2):
        if i:
            time.sleep(.35)
        result = query_nav_task(NAV, 30000, timeout=1.5)
        if not result['idle']:
            raise RuntimeError('未确认导航任务空闲，请现场核对。')
        items = query_robot_status(NAV, 30000, timeout=1.5)['items']
        speed = _to_float(items.get('Speed'))
        if speed is None or abs(speed) >= .05:
            raise RuntimeError('未确认速度接近零，请现场核对。')
        alarm = query_obstacle(NAV, 30000, timeout=1.5)
        log.info(f"第 {i+1} 次：导航空闲，速度 {speed:.4f} 米/秒，控制模式 {items.get('ControlMode')}，路径报警 {alarm}")
    log.info('正在读取感知主机的原厂停避障状态。')
    with SafetyFeedbackStream(SENSOR, 'brake', timeout=2) as source:
        mode = source.read()
    if mode not in (1, 2):
        raise RuntimeError('未能识别原厂停避障状态。')
    log.info('原厂模式：' + ('停障' if mode == 1 else '避障'))
    if wifi_route() != before:
        raise RuntimeError('检查过程中无线连接已变化，请重新检查。')
    log.info('无线通信抽查通过。请在巡检页面点「检查状态」，核对完整导航条件。')
    log.info('正在读取本机 8000 后台检查结果。')
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with client.open('http://127.0.0.1:8000/api/nav/status', timeout=16) as reply:
            data = json.load(reply)
    except (OSError, ValueError):
        log.info('未能读取电脑巡检后台，请检查服务是否已启动。')
        return
    log.info(data.get('reason') or data.get('message') or '未取得完整后台状态。')


if __name__ == '__main__':
    out = Path(__file__).resolve().parents[1] / 'logs' / time.strftime('wifi-%Y%m%d-%H%M%S.txt')
    out.parent.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format='%(message)s',
                        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(out, encoding='utf-8-sig')])
    log.info('只读检查，不切换网络、不发送运动指令。请保持设备静止。')
    try:
        check()
    except Exception as exc:
        log.info('检查未完成：%s', str(exc) or type(exc).__name__)
    log.info('记录：%s', out)
