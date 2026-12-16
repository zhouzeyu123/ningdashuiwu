"""共享相机采集源，供预览、单张快照和积水检测复用。"""
import os
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

import cv2

os.environ.setdefault('OPENCV_FFMPEG_CAPTURE_OPTIONS', 'rtsp_transport;tcp')


class CameraSource:
    def __init__(self, channel=None):
        self.mode = os.environ.get('MYAPP_CAMERA_SOURCE', 'usb').lower()
        if self.mode not in ('usb', 'rtsp'):
            raise ValueError('MYAPP_CAMERA_SOURCE must be usb or rtsp')
        # 双光谱预览使用两个独立实例，分别缓存可见光和红外帧。
        self.channel = channel or os.environ.get('MYAPP_CAMERA_CHANNEL', '101')
        self.condition = threading.Condition()
        self.stop = threading.Event()
        self.thread = None
        self.frame = None
        self.sequence = 0
        self.error = None

    def public_config(self):
        return {'source': self.mode, 'channel': self.channel if self.mode == 'rtsp' else None,
                'browser_fallback': self.mode == 'usb'}

    def _ensure_started(self):
        with self.condition:
            if self.stop.is_set():
                raise RuntimeError('摄像头服务已停止')
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._read, daemon=True)
                self.thread.start()

    def _open(self):
        if self.mode == 'usb':
            capture = cv2.VideoCapture(int(os.environ.get('MYAPP_CAMERA_INDEX', '0')))
            capture.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            capture.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            return capture
        password = os.environ.get('MYAPP_CAMERA_PASSWORD', '')
        if not password:
            raise RuntimeError('请在启动时输入云台密码')
        host = os.environ.get('MYAPP_CAMERA_HOST', '192.168.1.64')
        port = int(os.environ.get('MYAPP_CAMERA_PORT', '554'))
        user = quote(os.environ.get('MYAPP_CAMERA_USER', 'admin'), safe='')
        url = (f'rtsp://{user}:{quote(password, safe="")}@{host}:{port}'
               f'/Streaming/Channels/{self.channel}')
        params = [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000,
            cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000,
        ]
        # FFmpeg's automatic frame threading queues many future frames on high-core-count hosts.
        thread_count = getattr(cv2, 'CAP_PROP_N_THREADS', None)
        if thread_count is not None:
            params.extend((thread_count, 1))
        return cv2.VideoCapture(url, cv2.CAP_FFMPEG, params)

    def _invalidate(self, message):
        with self.condition:
            self.frame = None
            self.error = message
            self.condition.notify_all()

    def _read(self):
        failures = 0
        while not self.stop.is_set() and failures < 3:
            capture = None
            try:
                capture = self._open()
                if not capture.isOpened():
                    raise RuntimeError('无法打开摄像头，请检查供电、网络、账号和通道')
                while not self.stop.is_set():
                    ok, image = capture.read()
                    if not ok:
                        raise RuntimeError('视频读取中断，正在重新连接')
                    with self.condition:
                        self.sequence += 1
                        self.frame = (self.sequence, time.monotonic(),
                                      datetime.now(timezone.utc).isoformat(), image)
                        self.error = None
                        self.condition.notify_all()
                    failures = 0
            except Exception:
                # 错误信息使用固定文本，避免包含带账号密码的 RTSP URL。
                failures += 1
                self._invalidate('摄像头连接中断，请检查网络、密码和通道后重试')
            finally:
                if capture is not None:
                    capture.release()
            self.stop.wait(1)

    def latest(self, timeout=6, after_sequence=0):
        self._ensure_started()
        deadline = time.monotonic() + timeout
        with self.condition:
            while time.monotonic() < deadline:
                if self.stop.is_set():
                    raise RuntimeError('摄像头服务已停止')
                if self.frame and self.frame[0] > after_sequence and time.monotonic() - self.frame[1] < 2:
                    sequence, received, stamp, image = self.frame
                    return sequence, received, stamp, image.copy()
                self.condition.wait(min(0.2, max(0, deadline - time.monotonic())))
        raise RuntimeError(self.error or '等待摄像头新画面超时')

    def snapshot(self, stable=False, timeout=25):
        started = time.monotonic()
        last_sequence = 0
        previous = None
        stable_count = 0
        first_received = None
        while time.monotonic() - started < timeout:
            item = self.latest(timeout=min(6, timeout - (time.monotonic() - started)),
                               after_sequence=last_sequence)
            last_sequence, received, stamp, image = item
            metadata = {**self.public_config(), 'frame_id': last_sequence,
                        'received_utc': stamp, 'width': image.shape[1], 'height': image.shape[0]}
            if not stable:
                return image, metadata
            if first_received is None:
                first_received = time.monotonic()
            gray = cv2.cvtColor(cv2.resize(image, (320, 180)), cv2.COLOR_BGR2GRAY)
            gray = cv2.GaussianBlur(gray, (5, 5), 0)
            if previous is not None:
                difference = float(cv2.absdiff(gray, previous).mean())
                stable_count = stable_count + 1 if difference <= 3.0 else 0
                if stable_count >= 5 and time.monotonic() - first_received >= 2:
                    metadata['stability'] = {'mean_gray_difference': difference,
                                             'consecutive_samples': stable_count}
                    return image, metadata
            previous = gray
            self.stop.wait(0.2)
        raise RuntimeError('画面尚未稳定，请停止云台转动并等待对焦后重试')

    def close(self):
        self.stop.set()
        with self.condition:
            self.frame = None
            self.condition.notify_all()
        if self.thread:
            self.thread.join(timeout=12)
