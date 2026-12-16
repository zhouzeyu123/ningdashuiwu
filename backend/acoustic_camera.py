"""CRY8302 device adapter. Login and vendor addresses stay at the server."""

import asyncio
import ipaddress
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import uuid
import zipfile
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

import requests
import websockets
from fastapi import APIRouter, HTTPException, Request, WebSocket
from fastapi.responses import StreamingResponse


ACTIONS = json.loads(Path(__file__).with_name('acoustic_actions.json').read_text(encoding='utf-8'))
STREAMS = {'waveform': ('waveform', 3), 'spectrum': ('spectrum', 4), 'prpd': ('prpd', 5),
           'survey': ('surveyData', 7), 'alarm': ('alarm', 6)}
LIVE_READS = {'device-sysInfo', 'image-imrData', 'alarm-records', 'alarm-record', 'alarm-statistics'}
MEDIA_EXTENSIONS = {'.wav', '.mp4', '.jpg', '.jpeg', '.png', '.cdat', '.zip', '.csv', '.txt', '.json', '.log', '.gz', '.dmp'}
MEDIA_ROOTS = {'alarm', 'audio', 'video', 'cdat', 'image', 'micCheck', 'record', 'records', 'log', 'logs', 'crash'}
FIRMWARE_LIMIT = 128 * 1024 * 1024
DOWNLOAD_LIMIT = 256 * 1024 * 1024
STREAM_FRAME_TIMEOUT = 4.0
RECONNECT_MIN_DELAY = 0.5
RECONNECT_MAX_DELAY = 8.0


def media_path(value, directory=False):
    try:
        path = unquote(urlsplit(value).path)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, '设备文件路径无效') from exc
    if path.startswith('/workdir/'):
        path = '/media/' + path.removeprefix('/workdir/')
    if directory and path == '/media/':
        return path
    parts = path.removeprefix('/media/').rstrip('/').split('/')
    is_sd = parts[0] == 'sdCard'
    if (not path.startswith('/media/') or parts[0] not in MEDIA_ROOTS | {'sdCard'}
            or (is_sd and len(parts) > 1 and parts[1] not in MEDIA_ROOTS)
            or any(not re.fullmatch(r'[\w .()+-]{1,150}', part) or part in {'.', '..'} for part in parts)
            or (not directory and (len(parts) < (3 if is_sd else 2) or PurePosixPath(path).suffix.lower() not in MEDIA_EXTENSIONS))):
        raise HTTPException(400, '请选择相机返回的录像、录音、图片或记录文件')
    return '/media/' + '/'.join(parts) + ('/' if directory else '')


class DirectoryIndex(HTMLParser):
    """Read the camera's Nginx directory index without forwarding any HTML."""

    def __init__(self):
        super().__init__()
        self.in_listing = False
        self.entry = None
        self.items = []

    def handle_starttag(self, tag, attrs):
        if tag == 'pre':
            self.in_listing = True
        if self.in_listing and tag == 'a':
            href = dict(attrs).get('href', '')
            self.entry = href if href and href != '../' else None

    def handle_endtag(self, tag):
        if tag == 'pre':
            self.in_listing = False

    def handle_data(self, data):
        if self.entry and self.in_listing:
            info = re.search(r'(\d{2}-[A-Za-z]{3}-\d{4}\s+\d{2}:\d{2})\s+([\d.KMG]+|-)', data)
            if info:
                self.items.append((self.entry, *info.groups()))
                self.entry = None


def unpack_packet(frame, expected):
    if not isinstance(frame, bytes) or len(frame) < 16 or frame[0] & 31 != expected:
        raise ValueError('invalid packet type or header')
    total, size, samples = struct.unpack_from('>HxHH', frame, 1)
    if total != len(frame) or size > total - 16:
        raise ValueError('invalid packet length')
    sequence, timestamp = struct.unpack_from('>HI', frame, 10)
    body, metadata = frame[16:16 + size], frame[16 + size:]
    if expected in (6, 7):
        return {'sequence': sequence, 'timestamp': timestamp, 'data': json.loads(metadata or body)}
    if size != samples * 4 or not samples:
        raise ValueError('unsupported acoustic sample layout')
    values = struct.unpack(f'>{samples}f', body)
    return {'sequence': sequence, 'timestamp': timestamp,
            'values': [v if math.isfinite(v) else None for v in values],
            'meta': json.loads(metadata) if metadata else {}}


def spectrum_peak(previous, packet):
    """Merge frequency bins by their peak within a display interval."""
    if (previous is None or len(previous['values']) != len(packet['values'])
            or previous['meta'].get('sampleRate') != packet['meta'].get('sampleRate')):
        return packet
    values = [b if a is None else a if b is None else max(a, b)
              for a, b in zip(previous['values'], packet['values'])]
    return {**packet, 'values': values, 'sourceFrames': previous['sourceFrames'] + packet['sourceFrames']}


class AcousticCamera:
    def __init__(self, root):
        self.path = root / 'acoustic_camera.local.json'
        self.lock = threading.RLock()
        self.preview_slots = threading.BoundedSemaphore(2)
        self.firmware_lock = asyncio.Lock()
        self.cookie = None
        self.settings = self.load()

    def load(self):
        defaults = {'host': '10.21.31.88', 'user': 'admin', 'password': ''}
        try:
            data = json.loads(self.path.read_text(encoding='utf-8-sig')) if self.path.is_file() else {}
            return self.validate({**defaults, **data})
        except (OSError, ValueError, TypeError, HTTPException):
            return defaults

    @staticmethod
    def validate(data):
        try:
            host = ipaddress.IPv4Address(data['host'])
        except (KeyError, ValueError) as exc:
            raise HTTPException(422, '请输入相机的 IPv4 地址') from exc
        private = ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')
        if not any(host in ipaddress.IPv4Network(net) for net in private):
            raise HTTPException(422, '请输入局域网中的相机地址')
        if any(not isinstance(data.get(field), str) or len(data[field]) > 256 for field in ('user', 'password')):
            raise HTTPException(422, '相机账号或密码格式无效')
        return {'host': str(host), 'user': data['user'], 'password': data['password']}

    def configure(self, data):
        with self.lock:
            values = self.validate(data)
            if values['host'] == self.settings['host'] and values['user'] == self.settings['user'] and not values['password']:
                values['password'] = self.settings['password']
            if not values['user'] or not values['password']:
                raise HTTPException(422, '请输入相机账号和密码')
            previous = self.settings, self.cookie
            self.settings, self.cookie = values, None
            try:
                self.login()
                tmp = self.path.with_suffix('.tmp')
                tmp.write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding='utf-8')
                os.replace(tmp, self.path)
            except Exception:
                self.settings, self.cookie = previous
                raise

    def transport(self, method, path, *, web=False, **kwargs):
        return self.send(self.settings['host'], method, path, web=web, **kwargs)

    @staticmethod
    def send(host, method, path, *, web=False, **kwargs):
        port = 80 if web else 9999
        try:
            with requests.Session() as session:
                session.trust_env = False
                result = session.request(method, f'http://{host}:{port}{path}',
                                         timeout=kwargs.pop('timeout', (3, 8)), allow_redirects=False, **kwargs)
            return result
        except requests.RequestException as exc:
            raise HTTPException(503, '相机连接中断或响应超时，请检查有线网络') from exc

    @staticmethod
    def decode(response):
        try:
            payload = response.json()
        except ValueError as exc:
            raise HTTPException(502, '相机返回了无法读取的数据') from exc
        if not isinstance(payload, dict) or not response.ok or payload.get('result', 0) != 0:
            info = payload.get('info', '') if isinstance(payload, dict) else ''
            raise HTTPException(502, f'相机拒绝请求（{response.status_code}）{str(info)[:240]}')
        return payload

    def login(self):
        if not self.settings['password']:
            raise HTTPException(409, '请在设备连接中配置相机账号和密码')
        payload = self.decode(self.transport('POST', '/api/register/v1/login', data={
            'user': self.settings['user'], 'password': self.settings['password']}))
        cookie = str((payload.get('data') or {}).get('cookie', '')).split(';', 1)[0]
        if not re.fullmatch(r'Session=[\x21-\x3a\x3c-\x7e]{1,512}', cookie):
            raise HTTPException(502, '相机未返回有效会话')
        self.cookie = cookie

    def auth(self):
        with self.lock:
            if not self.cookie:
                self.login()
            return self.settings['host'], self.cookie, dict(self.settings)

    def request(self, method, path, *, params=None, data=None, use_form=False):
        for attempt in range(2):
            host, cookie, settings = self.auth()
            form = dict(data or {}) if use_form else None
            if form is not None and path.startswith('/api/register/'):
                form.update(admin=settings['user'], adminPasswd=settings['password'])
            response = self.send(host, method, path, params=params, data=form,
                                 json=None if use_form else data, headers={'CRY-Cookie': cookie})
            if response.status_code not in (401, 403) or attempt:
                return response
            with self.lock:
                if self.cookie == cookie:
                    self.cookie = None

    def perform(self, name, data):
        action = ACTIONS[name]
        params = {field['name']: field for field in action['params']}
        if action.get('editor') not in {'strategy', 'settings'}:
            if set(data) - params.keys() or any(field['required'] and key not in data for key, field in params.items()):
                raise HTTPException(422, '请检查必填参数')
            types = {'number': (int, float), 'boolean': (bool,), 'string': (str,), 'json': (dict, list)}
            if any(type(value) not in types[params[key]['type']] for key, value in data.items()):
                raise HTTPException(422, '参数类型无效')
        if name == 'file-delete':
            data['path'] = media_path(data['path']).replace('/media/', '/workdir/', 1)
        method = action['method']
        query = {key: str(value).lower() if isinstance(value, bool) else value for key, value in data.items()}
        in_body = method == 'POST' or name == 'image-imrData'
        response = self.request(method, action['path'], params=query if not in_body else None,
                                data=data if in_body and data else ({} if method == 'POST' else None),
                                use_form=action['form'])
        if name in {'alarm-strategyExport', 'device-settingsExport'} and response.ok:
            try:
                value = response.json()
            except ValueError as exc:
                raise HTTPException(502, '设备未返回可导出的报警策略') from exc
            if isinstance(value, dict) and 'result' not in value:
                return {'data': value}
        return self.decode(response)


def router(device, access):
    api = APIRouter(prefix='/api/acoustic-camera')

    def admin(request):
        if access.settings.protected:
            return access.is_admin(request.scope.get('access_user'))
        return request.client is not None and request.client.host in {'127.0.0.1', '::1'}

    def require_admin(request):
        if not admin(request):
            raise HTTPException(403, '需要巡检平台管理员权限')

    @api.get('/connection')
    def connection(request: Request):
        if not admin(request):
            return {'configured': bool(device.settings['password'])}
        return {'configured': bool(device.settings['password']),
                'host': device.settings['host'], 'user': device.settings['user']}

    @api.post('/connection')
    def configure(request: Request, data: dict):
        require_admin(request)
        device.configure(data)
        return {'configured': True}

    @api.get('/catalog')
    def catalog(request: Request):
        allowed = ACTIONS if admin(request) else {k: v for k, v in ACTIONS.items() if k in LIVE_READS}
        return {k: {field: value for field, value in spec.items() if field not in {'path', 'form'}}
                for k, spec in allowed.items()}

    @api.get('/overview')
    def overview():
        image = device.perform('image-imrData', {}).get('data') or {}
        spl = (image.get('result') or {}).get('maxSpl')
        camera = (image.get('prpdData') or {})
        return {'spl': spl, 'prpd': camera.get('typeString')}

    @api.post('/run/{name}')
    def run(request: Request, name: str, body: dict):
        if name not in ACTIONS:
            raise HTTPException(404, '相机没有此操作')
        if name not in LIVE_READS:
            require_admin(request)
        action = ACTIONS[name]
        if action.get('confirm') and body.get('confirmed') is not True:
            raise HTTPException(422, '请确认相机操作')
        data = body.get('data', {})
        if not isinstance(data, dict):
            raise HTTPException(422, '参数必须为对象')
        if name == 'image-imrData' and any(data.values()):
            require_admin(request)
        result = device.perform(name, data)
        if action['method'] != 'GET' and not action.get('readpost') and access.settings.protected:
            access.store.audit(request.scope['access_user']['username'], 'acoustic_camera_' + name, access.settings.device)
        return result

    @api.post('/rtc')
    def rtc(body: dict):
        offer = body.get('sdp')
        if not isinstance(offer, str) or not offer.startswith('v=0') or len(offer) > 32000:
            raise HTTPException(422, '无效的视频会话')
        result = device.transport('POST', '/api/video/v1/webRTCAnswerSdp', params={'type': 'play'},
                                  data=offer.encode(), headers={'Content-Type': 'text/plain'})
        payload = device.decode(result)
        sdp = payload.get('sdp') or (payload.get('data') or {}).get('sdp')
        if not isinstance(sdp, str) or not sdp.startswith('v=0'):
            raise HTTPException(502, '相机没有返回视频会话')
        return {'sdp': sdp}

    def open_media(path):
        path = media_path(path)
        host, cookie, _ = device.auth()
        response = device.send(host, 'GET', quote(path, safe='/'), web=True, stream=True, headers={'Cookie': cookie})
        if response.status_code != 200:
            response.close()
            raise HTTPException(404, '该文件在相机上不可下载')
        return path, response

    @api.get('/download')
    def download(request: Request, path: str):
        require_admin(request)
        path, response = open_media(path)
        def content():
            with response:
                yield from response.iter_content(65536)
        return StreamingResponse(content(), media_type='application/octet-stream',
                                 headers={'Content-Disposition': "attachment; filename*=UTF-8''" + quote(PurePosixPath(path).name)})

    @api.get('/media')
    def directory(request: Request, path: str = '/media/'):
        require_admin(request)
        path = media_path(path, directory=True)
        host, cookie, _ = device.auth()
        response = device.send(host, 'GET', quote(path, safe='/'), web=True, headers={'Cookie': cookie, 'Accept': 'text/html'})
        if not response.ok:
            raise HTTPException(404, '找不到此相机目录')
        parser = DirectoryIndex()
        parser.feed(response.text[:2_000_000])
        files = []
        for relative, modified, size in parser.items:
            folder = relative.endswith('/')
            try:
                child = media_path(path + relative, directory=folder)
            except HTTPException:
                continue
            files.append({'path': child, 'name': PurePosixPath(child).name, 'directory': folder, 'modified': modified, 'size': size})
        return {'path': path, 'files': files}

    @api.post('/media/batch')
    def batch_download(request: Request, data: dict):
        require_admin(request)
        paths = data.get('paths')
        if not isinstance(paths, list) or not 1 <= len(paths) <= 20 or not all(isinstance(path, str) for path in paths):
            raise HTTPException(422, '每次请选择 1 至 20 个相机文件')
        files = list(dict.fromkeys(media_path(path) for path in paths))
        spool = tempfile.TemporaryFile()
        try:
            total = 0
            with zipfile.ZipFile(spool, 'w', compression=zipfile.ZIP_STORED) as archive:
                for path in files:
                    _, response = open_media(path)
                    with response, archive.open(path.removeprefix('/media/'), 'w') as entry:
                        for chunk in response.iter_content(65536):
                            total += len(chunk)
                            if total > DOWNLOAD_LIMIT:
                                raise HTTPException(413, '批量导出超过 256 MiB，请分批下载')
                            entry.write(chunk)
            spool.seek(0)
        except BaseException:
            spool.close()
            raise

        def content():
            with spool:
                while chunk := spool.read(65536):
                    yield chunk
        return StreamingResponse(content(), media_type='application/zip',
                                 headers={'Content-Disposition': 'attachment; filename=acoustic-camera.zip'})

    @api.post('/firmware')
    async def upload(request: Request):
        require_admin(request)
        if request.headers.get('x-acoustic-confirm') != 'upload':
            raise HTTPException(422, '请确认上传相机固件')
        filename = request.headers.get('x-firmware-name', '')
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,110}\.tar\.gz', filename):
            raise HTTPException(422, '请选择厂家提供的 .tar.gz 固件包')
        if device.firmware_lock.locked():
            raise HTTPException(409, '已有固件正在上传')
        async with device.firmware_lock:
            host, cookie, _ = await asyncio.to_thread(device.auth)
            boundary = uuid.uuid4().hex
            with tempfile.TemporaryFile() as spool:
                spool.write(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: application/gzip\r\n\r\n'.encode())
                async def read_upload():
                    total, magic = 0, b''
                    async for chunk in request.stream():
                        total += len(chunk)
                        if total > FIRMWARE_LIMIT:
                            raise HTTPException(413, '固件包超过 128 MiB')
                        magic = (magic + chunk[:2])[:2]
                        spool.write(chunk)
                    return magic

                try:
                    magic = await asyncio.wait_for(read_upload(), timeout=120)
                except asyncio.TimeoutError as exc:
                    raise HTTPException(408, '固件上传超时') from exc
                if magic != b'\x1f\x8b':
                    raise HTTPException(422, '固件包格式无效')
                spool.write(f'\r\n--{boundary}--\r\n'.encode())
                length = spool.tell()
                spool.seek(0)
                response = await asyncio.to_thread(device.send, host, 'POST', '/api/update/v1/update', data=spool,
                    timeout=(3, 120), headers={'CRY-Cookie': cookie, 'Content-Length': str(length),
                                               'Content-Type': f'multipart/form-data; boundary={boundary}'})
            return device.decode(response)

    return api


async def live_socket(socket: WebSocket, device: AcousticCamera):
    await socket.accept()
    host = device.settings['host']
    audio_only = socket.query_params.get('audio') == '1'
    overview_only = socket.query_params.get('overview') == '1'
    outgoing = asyncio.Queue(maxsize=20)
    latest = {}
    spectrum_pending = None

    async def publish_latest(channel, payload):
        queued = channel in latest
        if queued and channel == 'spectrum' and 'values' in latest[channel] and 'values' in payload:
            payload = spectrum_peak(latest[channel], payload)
        latest[channel] = payload
        if not queued:
            await outgoing.put(channel)

    async def read_preview(on_frame):
        if not device.preview_slots.acquire(blocking=False):
            return 'busy'
        process = None
        args = (sys.executable, '-u', str(Path(__file__).with_name('acoustic_preview_worker.py')), host)
        launch = asyncio.create_task(asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0))
        try:
            process = await asyncio.shield(launch)
            while True:
                header = await asyncio.wait_for(process.stdout.readexactly(4), timeout=8)
                size = int.from_bytes(header, 'big')
                if not 0 < size <= 2 * 1024 * 1024:
                    raise ValueError('invalid preview frame size')
                frame = await asyncio.wait_for(process.stdout.readexactly(size), timeout=3)
                on_frame()
                await publish_latest('preview', frame)
        finally:
            try:
                if process is None:
                    result, = await asyncio.gather(launch, return_exceptions=True)
                    if isinstance(result, asyncio.subprocess.Process):
                        process = result
                if process is not None and process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.communicate()
            finally:
                device.preview_slots.release()

    async def flush_spectrum():
        nonlocal spectrum_pending
        while True:
            await asyncio.sleep(1 / 30)
            if spectrum_pending is not None:
                packet, spectrum_pending = spectrum_pending, None
                await publish_latest('spectrum', packet)

    async def reconnecting(name, read):
        nonlocal spectrum_pending
        delay = RECONNECT_MIN_DELAY

        def received():
            nonlocal delay
            delay = RECONNECT_MIN_DELAY

        while True:
            try:
                state = await read(received)
            except (OSError, TimeoutError, asyncio.IncompleteReadError, ValueError, websockets.WebSocketException):
                state = 'offline'
            if name == 'spectrum':
                spectrum_pending = None
            await publish_latest(name, {'channel': name, 'state': state})
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX_DELAY)

    async def read_upstream(name, channel, expected, on_frame):
        nonlocal spectrum_pending
        loop = asyncio.get_running_loop()
        async with websockets.connect(f'ws://{host}:9988/api/{channel}/v1', open_timeout=4,
                                      close_timeout=1, max_size=65535, max_queue=4) as upstream:
            if name == 'alarm':
                on_frame()
                await publish_latest(name, {'channel': name, 'state': 'connected'})
            deadline = loop.time() + STREAM_FRAME_TIMEOUT
            while True:
                # A quiet event feed is normal. Only continuous streams have a sample deadline.
                timeout = None if name == 'alarm' else deadline - loop.time()
                if timeout is not None and timeout <= 0:
                    return 'no_frames'
                try:
                    frame = await asyncio.wait_for(upstream.recv(), timeout)
                except asyncio.TimeoutError:
                    return 'no_frames'
                try:
                    packet = unpack_packet(frame, expected)
                except (ValueError, UnicodeError, struct.error):
                    continue
                if name == 'audio':
                    rate, values = packet['meta'].get('sampleRate'), packet['values']
                    if type(rate) is not int or not 8000 <= rate <= 384000:
                        continue
                    step = math.ceil(rate / 48000)
                    for divisor in range(step, 13):
                        if rate % divisor == 0 and len(values) % divisor == 0:
                            step = divisor
                            break
                    pcm = [sum(v or 0 for v in values[i:i+step]) / step
                           for i in range(0, len(values) - step + 1, step)]
                    if not pcm:
                        continue
                    on_frame()
                    deadline = loop.time() + STREAM_FRAME_TIMEOUT
                    if not outgoing.full():
                        outgoing.put_nowait(struct.pack(f'>I{len(pcm)}f', round(rate / step), *pcm))
                    continue
                on_frame()
                deadline = loop.time() + STREAM_FRAME_TIMEOUT
                packet = {'channel': name, **packet}
                if name == 'spectrum':
                    packet['sourceFrames'] = 1
                    spectrum_pending = spectrum_peak(spectrum_pending, packet)
                elif name in {'prpd', 'survey'}:
                    if overview_only and name == 'survey':
                        data = packet['data']
                        packet['data'] = {'result': {'maxSpl': (data.get('result') or {}).get('maxSpl')},
                                          'prpdData': data.get('prpdData')}
                    await publish_latest(name, packet)
                elif name == 'alarm':
                    await outgoing.put(packet)
                elif not outgoing.full():
                    outgoing.put_nowait(packet)

    async def watch(name, channel, expected):
        await reconnecting(name, lambda on_frame: read_upstream(name, channel, expected, on_frame))

    async def relay():
        while True:
            payload = await outgoing.get()
            if isinstance(payload, str):
                payload = latest.pop(payload)
            if isinstance(payload, bytes):
                await socket.send_bytes(payload)
            else:
                await socket.send_json(payload)

    async def disconnect():
        while (await socket.receive())['type'] != 'websocket.disconnect':
            pass

    preview_only = socket.query_params.get('preview') == '1'
    streams = STREAMS
    if overview_only:
        streams = {name: STREAMS[name] for name in ('prpd', 'spectrum', 'survey')}
    if audio_only:
        streams = {'audio': ('audio', 1)}
    if preview_only:
        streams = {}
    tasks = [asyncio.create_task(watch(name, *spec)) for name, spec in streams.items()]
    if 'spectrum' in streams:
        tasks.append(asyncio.create_task(flush_spectrum()))
    if preview_only:
        tasks.append(asyncio.create_task(reconnecting('preview', read_preview)))
    tasks.extend(asyncio.create_task(coro()) for coro in (relay, disconnect))
    try:
        await asyncio.wait(tasks[-2:], return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
