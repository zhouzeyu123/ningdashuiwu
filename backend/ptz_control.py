"""通过设备 ISAPI 控制双光谱云台；每次移动都是有停止指令的短动作。"""
import os
import threading
import xml.etree.ElementTree as ET

import requests
from requests.auth import HTTPDigestAuth


class PTZError(RuntimeError):
    def __init__(self, message, status_code=502):
        super().__init__(message)
        self.status_code = status_code


class PTZController:
    DIRECTIONS = {
        'up': (0, 1, 0), 'down': (0, -1, 0),
        'left': (-1, 0, 0), 'right': (1, 0, 0),
        'up_left': (-1, 1, 0), 'up_right': (1, 1, 0),
        'down_left': (-1, -1, 0), 'down_right': (1, -1, 0),
        'zoom_in': (0, 0, 1), 'zoom_out': (0, 0, -1),
    }

    def __init__(self):
        self.lock = threading.Lock()
        self.interrupt = threading.Event()
        self.closed = threading.Event()
        self.pulse_seconds = 0.25

    @staticmethod
    def _values(document):
        return {node.tag.split('}')[-1]: (node.text or '').strip()
                for node in document.iter()}

    def _request(self, method, path, data=None):
        password = os.environ.get('MYAPP_CAMERA_PASSWORD', '')
        if not password:
            raise PTZError('云台密码尚未配置，请重新启动平台', 503)
        host = os.environ.get('MYAPP_CAMERA_HOST', '192.168.1.64')
        port = int(os.environ.get('MYAPP_CAMERA_HTTP_PORT', '80'))
        user = os.environ.get('MYAPP_CAMERA_USER', 'admin')
        try:
            # 云台是局域网设备，不经过电脑代理；凭据只用于后端认证。
            with requests.Session() as session:
                session.trust_env = False
                response = session.request(
                    method, f'http://{host}:{port}{path}',
                    auth=HTTPDigestAuth(user, password), data=data,
                    headers={'Content-Type': 'application/xml; charset=UTF-8'},
                    timeout=(2, 3), allow_redirects=False)
        except requests.RequestException:
            raise PTZError('无法连接云台控制接口，请检查设备网络', 503) from None
        if response.status_code in (401, 403):
            raise PTZError('云台控制认证失败，请检查密码和账号控制权限')
        if response.status_code in (404, 405, 501):
            raise PTZError('设备不支持此控制接口或控制通道')
        if not response.ok or response.is_redirect:
            raise PTZError('设备未接受控制指令，请稍后重试')
        try:
            document = ET.fromstring(response.content)
        except ET.ParseError:
            raise PTZError('云台控制接口返回了无法识别的数据') from None
        if document.tag.split('}')[-1] == 'ResponseStatus':
            if self._values(document).get('statusCode') not in ('0', '1'):
                raise PTZError('设备拒绝控制指令，请检查通道支持情况和控制优先级')
        return document

    def describe(self):
        document = self._request('GET', '/ISAPI/PTZCtrl/channels')
        channels = []
        for node in document.iter():
            if node.tag.split('}')[-1] != 'PTZChannel':
                continue
            values = self._values(node)
            if values.get('id') not in ('1', '2'):
                continue
            channel = int(values['id'])
            # enabled 是 PTZChannel 的直接子节点，不能误用嵌套的串口 enabled。
            enabled = next((child.text for child in node
                            if child.tag.split('}')[-1] == 'enabled'), 'true')
            channels.append({
                'id': channel, 'label': '可见光' if channel == 1 else '红外',
                'enabled': str(enabled).strip().lower() == 'true',
                'pan': values.get('panSupport', 'false') == 'true',
                'tilt': values.get('tiltSupport', 'false') == 'true',
                'zoom': values.get('zoomSupport', 'false') == 'true',
            })
        if not any(channel['enabled'] for channel in channels):
            raise PTZError('设备没有可用的云台控制通道')
        return {'enabled': True, 'channels': channels, 'pulse_ms': 250,
                'message': '控制已连接，点按微调，按住连续调整'}

    def _send(self, channel, pan=0, tilt=0, zoom=0):
        data = (f'<PTZData xmlns="http://www.hikvision.com/ver20/XMLSchema" version="2.0">'
                f'<pan>{pan}</pan><tilt>{tilt}</tilt><zoom>{zoom}</zoom></PTZData>')
        self._request('PUT', f'/ISAPI/PTZCtrl/channels/{channel}/continuous', data.encode('utf-8'))

    def control(self, action, channel=1, speed=20):
        if channel not in (1, 2) or type(speed) is not int or not 1 <= speed <= 60:
            raise PTZError('控制通道或速度不正确', 400)
        if action == 'stop':
            # 提前唤醒当前短动作；拿到锁前，该动作会先发出自己的停止指令。
            self.interrupt.set()
            with self.lock:
                self._send(channel)
            return {'ok': True, 'message': '已发送停止指令'}
        if action not in self.DIRECTIONS:
            raise PTZError('不支持的云台控制动作', 400)
        # 不排队积压动作，避免用户松手以后仍执行之前积压的转动。
        if not self.lock.acquire(blocking=False):
            raise PTZError('云台正在执行指令，请稍后重试', 409)
        try:
            if self.closed.is_set():
                raise PTZError('云台控制服务已停止', 503)
            self.interrupt.clear()
            pan, tilt, zoom = (value * speed for value in self.DIRECTIONS[action])
            try:
                self._send(channel, pan, tilt, zoom)
                self.interrupt.wait(self.pulse_seconds)
            finally:
                # 即使网页离开或请求中断，后端仍在本线程发送停止，不能依赖浏览器松手事件。
                try:
                    self._send(channel)
                except PTZError:
                    raise PTZError('停止指令未确认，请检查网络并点击停止') from None
            return {'ok': True, 'message': '视角已调整'}
        finally:
            self.lock.release()

    def close(self):
        self.closed.set()
        self.interrupt.set()
        # 等待正在执行的动作完成停止；空闲时无需干涉设备自身的控制。
        with self.lock:
            pass
