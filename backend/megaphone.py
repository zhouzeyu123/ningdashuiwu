"""YA-4C adapter. The browser never accesses the local bridge directly."""
import asyncio
from dataclasses import asdict, dataclass
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from control_guard import ReplayCache, ControlError


@dataclass
class Config:
    enabled: bool = False
    device_ip: str = "192.168.144.27"
    device_port: int = 8519
    bridge_port: int = 18090
    file_port: int = 8222
    pitch_port: int = 12345

    @classmethod
    def load(cls, root):
        path = root / "megaphone.config.json"
        values = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        if not isinstance(values, dict) or set(values) - {"enabled", "device_ip", "device_port", "bridge_port", "file_port", "pitch_port"}:
            raise ValueError("喊话器配置字段无效")
        if "MYAPP_MEGAPHONE_ENABLED" in os.environ:
            flag = os.environ["MYAPP_MEGAPHONE_ENABLED"]
            if flag not in {"0", "1"}: raise ValueError("MYAPP_MEGAPHONE_ENABLED 应为 0 或 1")
            values["enabled"] = flag == "1"
        config = cls(**values)
        return cls.validate(config)

    @classmethod
    def validate(cls, config):
        if not isinstance(config.enabled, bool): raise ValueError("enabled 应为布尔值")
        ip = ipaddress.IPv4Address(config.device_ip)
        if not ip.is_private or ip.is_loopback or ip.is_multicast or ip.is_unspecified or str(ip).endswith('.255'):
            raise ValueError("喊话器 IP 应为内网设备的 IPv4 单播地址")
        for port in (config.device_port, config.bridge_port, config.file_port, config.pitch_port):
            if type(port) is not int or not 1024 <= port <= 65535:
                raise ValueError("端口应为 1024～65535 的整数")
        return config


class BridgeError(Exception):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


class Megaphone:
    def __init__(self, root):
        self.root = Path(root)
        self.config = Config()
        self.process = None
        self.token = secrets.token_urlsafe(32)
        self.issue = "未启动"
        self._log = None
        self._watcher = None
        self._stopping = False
        self._commands = asyncio.Lock()
        self._audio_session = asyncio.Lock()
        self._requests = asyncio.Semaphore(3)
        self.replays = ReplayCache(ttl=120, capacity=256)
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _call(self, route, data=None):
        url = f"http://127.0.0.1:{self.config.bridge_port}{route}"
        payload = None if data is None else json.dumps(data, ensure_ascii=False).encode()
        req = urllib.request.Request(url, data=payload, headers={
            "X-Bridge-Token": self.token, "Content-Type": "application/json"})
        try:
            with self.http.open(req, timeout=5 if route == '/api/files' else 2) as response:
                raw = response.read(16385)
                if len(raw) > 16384: raise BridgeError("喊话器驱动返回内容过大", 502)
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            detail = "喊话器驱动拒绝请求"
            if exc.code in (400, 404, 409, 503):
                try:
                    detail = json.loads(exc.read(1024)).get('error', detail)
                except (ValueError, UnicodeError, OSError): pass
            raise BridgeError(detail, exc.code if exc.code in (400, 404, 409, 503) else 502) from exc
        except (OSError, ValueError) as exc:
            raise BridgeError("喊话器驱动暂不可用，指令未确认，请查看设备状态") from exc

    async def _request(self, route, data=None):
        async with self._requests:
            return await asyncio.to_thread(self._call, route, data)

    def _call_upload(self, name, raw):
        url = f"http://127.0.0.1:{self.config.bridge_port}/api/files/upload"
        req = urllib.request.Request(url, data=raw, headers={
            "X-Bridge-Token": self.token, "X-File-Name": urllib.parse.quote(name),
            "Content-Type": "application/octet-stream"})
        try:
            with self.http.open(req, timeout=35) as response:
                return json.loads(response.read(16385))
        except urllib.error.HTTPError as exc:
            try: detail = json.loads(exc.read(1024)).get('error', '设备上传失败')
            except (ValueError, UnicodeError, OSError): detail = '设备上传失败'
            raise BridgeError(detail, exc.code if exc.code in (400, 404, 409, 503) else 502) from exc
        except (OSError, ValueError) as exc:
            raise BridgeError('设备文件上传未确认') from exc

    async def upload(self, name, raw, key):
        if not self.config.enabled or self.process is None or self.process.returncode is not None:
            raise BridgeError(self.issue or '喊话器未就绪')
        from hashlib import sha256
        async def execute():
            async with self._requests:
                return await asyncio.to_thread(self._call_upload, name, raw)
        return await self.replays.run(key, name.encode()+sha256(raw).digest(), execute)

    async def configure(self, ip, port, key):
        if self._audio_session.locked(): raise BridgeError('请先停止实时喊话或收音',409)
        try:
            desired=Config.validate(Config(True,ip,port,self.config.bridge_port,self.config.file_port,self.config.pitch_port))
        except (ValueError,TypeError) as exc: raise BridgeError('设备地址或端口无效',400) from exc
        async def execute():
            async with self._commands:
                path=self.root/'megaphone.config.json'
                temporary=path.with_suffix('.json.tmp')
                temporary.write_text(json.dumps(asdict(desired),ensure_ascii=False,indent=2),encoding='utf-8')
                os.replace(temporary,path)
                await self.close()
                await self.start()
                return {'accepted':True,'execution_confirmed':False,'device':{'ip':ip,'port':port}}
        return await self.replays.run(key,json.dumps({'ip':ip,'port':port}).encode(),execute)

    async def _launch(self):
        node = shutil.which("node")
        if not node: raise BridgeError("未找到 Node.js，请安装 18 或更高版本后重启系统")
        log_path = self.root / "logs/megaphone_bridge.log"
        log_path.parent.mkdir(exist_ok=True)
        if self._log is None: self._log = log_path.open("ab")
        if os.fstat(self._log.fileno()).st_size > 4 * 1024 * 1024:
            self._log.seek(0); self._log.truncate()
        environment = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "LANG", "LOCALAPPDATA"}}
        environment.update({"MEGAPHONE_BRIDGE_TOKEN": self.token,
                            "MEGAPHONE_PARENT_MANAGED": "1",
                            "MEGAPHONE_DEVICE_IP": self.config.device_ip,
                            "MEGAPHONE_DEVICE_PORT": str(self.config.device_port),
                            "MEGAPHONE_BRIDGE_PORT": str(self.config.bridge_port),
                            "MEGAPHONE_FILE_PORT": str(self.config.file_port),
                            "MEGAPHONE_PITCH_PORT": str(self.config.pitch_port)})
        pending = asyncio.create_task(asyncio.create_subprocess_exec(
            node, str(self.root / "modules/megaphone/bridge.js"), env=environment,
            stdin=asyncio.subprocess.PIPE, stdout=self._log, stderr=self._log,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True})))
        try:
            self.process = await asyncio.shield(pending)
        except asyncio.CancelledError:
            self.process = await pending
            await self._stop_process()
            raise
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.process.returncode is not None:
                raise BridgeError("喊话器驱动启动失败，检查端口占用和 logs/megaphone_bridge.log")
            try:
                status = await self._request('/api/status')
                if status.get('service') == 'inspection-megaphone' and status.get('version') == 1:
                    self.issue = None
                    return
            except BridgeError:
                pass
            await asyncio.sleep(.15)
        await self._stop_process()
        raise BridgeError("喊话器驱动启动超时")

    async def start(self):
        self._stopping = False
        try:
            self.config = Config.load(self.root)
            if not self.config.enabled:
                self.issue = "未启用，按接入说明配置后重启系统"
                return
            await self._launch()
            self._watcher = asyncio.create_task(self._supervise())
        except (OSError, ValueError, TypeError, BridgeError) as exc:
            self.issue = str(exc)
            # Keep the inspection system usable if this optional device fails.
            await self._stop_process()
            if self.config.enabled:
                self._watcher = asyncio.create_task(self._supervise())

    async def _supervise(self):
        while not self._stopping:
            await asyncio.sleep(3)
            if self.process is None or self.process.returncode is not None:
                self.issue = "喊话器驱动已退出，正在重启"
                try:
                    await self._launch()
                except (OSError, BridgeError) as exc:
                    self.issue = str(exc)

    async def _stop_process(self):
        process = self.process
        if process and process.returncode is None:
            if process.stdin:
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 1)
            except asyncio.TimeoutError:
                process.terminate()
                try: await asyncio.wait_for(process.wait(), 3)
                except asyncio.TimeoutError:
                    process.kill(); await process.wait()
        self.process = None

    async def close(self):
        self._stopping = True
        if self._watcher:
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
            self._watcher = None
        if self.process and self.process.returncode is None:
            try: await self._request('/api/tts/stop', {})
            except BridgeError: pass
        await self._stop_process()
        if self._log: self._log.close(); self._log = None

    async def status(self):
        device = {"ip": self.config.device_ip, "port": self.config.device_port}
        if not self.config.enabled or self.process is None or self.process.returncode is not None:
            return {"enabled": self.config.enabled, "driver_ready": False, "online": False,
                    "stale": True, "state": {}, "device": device, "message": self.issue or "驱动未运行"}
        try:
            value = await self._request('/api/status')
            return {**value, "enabled": True, "driver_ready": True,
                    "device": device,
                    "message": "设备在线" if value.get('online') else "设备离线或尚未收到有效状态"}
        except BridgeError as exc:
            return {"enabled": True, "driver_ready": False, "online": False,
                    "stale": True, "state": {}, "device": device, "message": str(exc)}

    async def files(self):
        if not self.config.enabled or self.process is None or self.process.returncode is not None:
            raise BridgeError(self.issue or "喊话器未就绪")
        return await self._request('/api/files')

    async def events(self, since):
        if not self.config.enabled or self.process is None or self.process.returncode is not None:
            return {'events':[]}
        return await self._request(f'/api/events?since={since}')

    async def audio(self, route, data=None):
        if not self.config.enabled or self.process is None or self.process.returncode is not None:
            raise BridgeError(self.issue or "喊话器未就绪")
        return await self._request('/api/' + route, data)

    async def command(self, route, data, key):
        if not self.config.enabled or self.process is None or self.process.returncode is not None:
            raise BridgeError(self.issue or "喊话器未就绪")
        async def execute():
            async with self._commands:
                response = await self._request(route, data)
                if response.get('accepted') is not True: raise BridgeError("驱动未确认指令发送")
                return {"accepted": True, "execution_confirmed": False, "message": "指令已发送，设备执行结果尚未回传"}
        return await self.replays.run(key, (route + json.dumps(data, sort_keys=True, ensure_ascii=False)).encode(), execute)


def router(manager, access):
    import re
    result = APIRouter(prefix="/api/megaphone")

    @result.get('/status')
    async def status():
        return await manager.status()

    @result.get('/files')
    async def files(request: Request):
        user = request.scope.get('access_user')
        if access.settings.protected and not access.is_admin(user):
            return JSONResponse({"error":"文件列表需要管理员权限"},403)
        try: return await manager.files()
        except BridgeError as exc: return JSONResponse({"error":str(exc)},exc.status)

    @result.get('/events')
    async def events(request: Request, since: int = 0):
        user=request.scope.get('access_user')
        if access.settings.protected and not access.is_admin(user):
            return JSONResponse({'error':'运行记录需要管理员权限'},403)
        if since<0:return JSONResponse({'error':'记录位置无效'},400)
        try:return await manager.events(since)
        except BridgeError as exc:return JSONResponse({'error':str(exc)},exc.status)

    @result.post('/files/upload')
    async def upload(request: Request):
        user=request.scope.get('access_user')
        if access.settings.protected and not access.is_admin(user):
            return JSONResponse({'error':'上传需要管理员权限'},403)
        name=urllib.parse.unquote(request.headers.get('x-file-name',''))
        if not name or len(name.encode())>240 or not re.fullmatch(r'[^/\\\x00-\x1f\x7f]+\.(?:mp3|wav|flac|aac|m4a)',name,re.I):
            return JSONResponse({'error':'文件名或格式无效'},400)
        raw=await request.body()
        if not raw or len(raw)>10*1024*1024:
            return JSONResponse({'error':'文件须在 10 MB 以内'},413)
        request_id=request.headers.get('x-request-id','')
        if not re.fullmatch(r'[A-Za-z0-9_-]{16,128}',request_id):
            return JSONResponse({'error':'请刷新页面后再上传'},400)
        from access_control import digest
        actor=user['username'] if user else 'local'
        key=(actor,digest(request.cookies.get(access.settings.cookie_name,'')),request_id)
        try:
            response=await manager.upload(name,raw,key)
            access.store.audit(actor,'megaphone_file_upload',access.settings.device,'accepted')
            return response
        except (BridgeError,ControlError) as exc:
            access.store.audit(actor,'megaphone_file_upload',access.settings.device,'failed')
            return JSONResponse({'accepted':False,'error':str(exc)},exc.status)

    @result.post('/config')
    async def configure(request: Request):
        user=request.scope.get('access_user')
        if access.settings.protected and not access.is_admin(user):
            return JSONResponse({'error':'配置需要管理员权限'},403)
        try:
            body=await request.json()
            if set(body)!={'ip','port'} or not isinstance(body['ip'],str) or type(body['port']) is not int: raise ValueError()
            request_id=request.headers.get('x-request-id','')
            if not re.fullmatch(r'[A-Za-z0-9_-]{16,128}',request_id): raise ValueError()
        except (ValueError,TypeError,KeyError):
            return JSONResponse({'error':'设备地址或请求编号无效'},400)
        from access_control import digest
        actor=user['username'] if user else 'local'
        key=(actor,digest(request.cookies.get(access.settings.cookie_name,'')),request_id)
        try:
            response=await manager.configure(body['ip'],body['port'],key)
            access.store.audit(actor,'megaphone_config',access.settings.device,'accepted')
            return response
        except (BridgeError,ControlError,OSError) as exc:
            access.store.audit(actor,'megaphone_config',access.settings.device,'failed')
            return JSONResponse({'accepted':False,'error':str(exc)},getattr(exc,'status',503))

    async def control(request, action):
        user = request.scope.get('access_user')
        if access.settings.protected and not access.is_admin(user):
            return JSONResponse({"error": "喊话器控制需要管理员权限"}, 403)
        raw = await request.body()
        if len(raw) > 4096: return JSONResponse({"error": "请求过大"}, 413)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict): raise ValueError()
            if action == 'volume':
                if set(body) != {'value'} or type(body['value']) is not int or not 0 <= body['value'] <= 100: raise ValueError()
            elif action == 'tts':
                if set(body) - {'text', 'voice', 'loop'}: raise ValueError()
                text = body.get('text')
                if not isinstance(text, str) or not text.strip() or len(text) > 200 or len(text.encode()) > 800: raise ValueError()
                if re.search(r'[\x00-\x1f\x7f]|\[\d{1,3}\]', text): raise ValueError()
                if type(body.get('voice', 0)) is not int or body.get('voice', 0) not in (0, 1): raise ValueError()
                if type(body.get('loop', False)) is not bool: raise ValueError()
                body = {'text': text.strip(), 'voice': body.get('voice', 0), 'loop': body.get('loop', False)}
            elif action == 'files/play':
                name = body.get('name')
                if set(body) != {'name','loop'} or not isinstance(name,str) or not name or len(name.encode()) > 240 or \
                        re.search(r'[\x00-\x1f\x7f]|\[\d{1,3}\]|[/\\]',name) or type(body['loop']) is not bool: raise ValueError()
            elif action == 'files/delete':
                name=body.get('name')
                if set(body)!={'name'} or not isinstance(name,str) or not name or len(name.encode())>240 or \
                        re.search(r'[\x00-\x1f\x7f]|\[\d{1,3}\]|[/\\]',name): raise ValueError()
            elif action == 'alarm':
                if set(body) != {'on'} or type(body['on']) is not bool: raise ValueError()
            elif action == 'light':
                if set(body) != {'kind','value'}: raise ValueError()
                kind,value=body['kind'],body['value']
                if kind in ('on','flash'):
                    if type(value) is not bool: raise ValueError()
                elif kind == 'brightness':
                    if type(value) is not int or not 0 <= value <= 100: raise ValueError()
                elif kind == 'redblue':
                    if type(value) is not int or not 0 <= value <= 16: raise ValueError()
                else: raise ValueError()
            elif action == 'light/tilt':
                if set(body)!={'angle'} or type(body['angle']) is not int or not -30 <= body['angle'] <= 70: raise ValueError()
            elif action == 'pitch':
                if set(body) != {'current','target'} or any(type(body[key]) is not int or not 0 <= body[key] <= 140 for key in ('current','target')) or abs(body['target']-body['current']) > 10: raise ValueError()
            elif action == 'pitch/target':
                if set(body) != {'target'} or type(body['target']) is not int or not 0 <= body['target'] <= 140: raise ValueError()
            elif action in ('pitch/run','pitch/recover'):
                if set(body)!={'current','target','speed_ms'} or any(type(body[k]) is not int for k in body) or \
                        not 0<=body['current']<=140 or not 0<=body['target']<=140 or body['speed_ms'] not in (45,80,120): raise ValueError()
            elif action == 'pitch/speed':
                if set(body)!={'ms'} or type(body['ms']) is not int or body['ms'] not in (45,80,120): raise ValueError()
            elif action == 'connection':
                if set(body)!={'on'} or type(body['on']) is not bool: raise ValueError()
            elif action == 'raw':
                if set(body)!={'hex','value'} or type(body['hex']) is not bool or not isinstance(body['value'],str): raise ValueError()
                if body['hex']:
                    if not re.fullmatch(r'(?:[0-9A-Fa-f]{2}){1,64}',re.sub(r'\s+','',body['value'])): raise ValueError()
                elif not re.fullmatch(r'\[\d{1,3}\][^\x00-\x1f\x7f]{0,200}',body['value']): raise ValueError()
            elif body: raise ValueError()
        except (ValueError, UnicodeError):
            return JSONResponse({"error": "喊话器参数无效，请检查输入范围"}, 400)
        request_id = request.headers.get('x-request-id', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', request_id):
            return JSONResponse({"error": "缺少有效的控制请求编号，请刷新页面"}, 400)
        actor = user['username'] if user else 'local'
        # Use the session as well as username, so re-login never reuses an old command.
        from access_control import digest
        key = (actor, digest(request.cookies.get(access.settings.cookie_name, '')), request_id)
        try:
            response = await manager.command('/api/' + action, body, key)
            access.store.audit(actor, 'megaphone_' + action.replace('/', '_'), access.settings.device, 'accepted')
            return response
        except (BridgeError, ControlError) as exc:
            access.store.audit(actor, 'megaphone_' + action.replace('/', '_'), access.settings.device, 'failed')
            return JSONResponse({"accepted": False, "error": str(exc)}, exc.status)

    @result.post('/volume')
    async def volume(request: Request): return await control(request, 'volume')

    @result.post('/tts')
    async def tts(request: Request): return await control(request, 'tts')

    @result.post('/tts/stop')
    async def stop(request: Request): return await control(request, 'tts/stop')
    @result.post('/files/play')
    async def play(request: Request): return await control(request, 'files/play')
    @result.post('/files/stop')
    async def stop_file(request: Request): return await control(request, 'files/stop')
    @result.post('/files/delete')
    async def delete_file(request: Request): return await control(request, 'files/delete')
    @result.post('/alarm')
    async def alarm(request: Request): return await control(request, 'alarm')
    @result.post('/light')
    async def light(request: Request): return await control(request, 'light')
    @result.post('/light/alloff')
    async def alloff(request: Request): return await control(request, 'light/alloff')
    @result.post('/light/hardoff')
    async def hardoff(request: Request): return await control(request, 'light/hardoff')
    @result.post('/light/recover')
    async def light_recover(request: Request): return await control(request, 'light/recover')
    @result.post('/light/tilt')
    async def light_tilt(request: Request): return await control(request, 'light/tilt')
    @result.post('/pitch')
    async def pitch(request: Request): return await control(request, 'pitch')
    @result.post('/pitch/home')
    async def pitch_home(request: Request): return await control(request, 'pitch/home')
    @result.post('/pitch/target')
    async def pitch_target(request: Request): return await control(request, 'pitch/target')
    @result.post('/pitch/run')
    async def pitch_run(request: Request): return await control(request, 'pitch/run')
    @result.post('/pitch/stop')
    async def pitch_stop(request: Request): return await control(request, 'pitch/stop')
    @result.post('/pitch/recover')
    async def pitch_recover(request: Request): return await control(request, 'pitch/recover')
    @result.post('/pitch/speed')
    async def pitch_speed(request: Request): return await control(request, 'pitch/speed')
    @result.post('/connection')
    async def connection(request: Request): return await control(request, 'connection')
    @result.post('/raw')
    async def raw_command(request: Request): return await control(request, 'raw')
    return result


async def audio_socket(websocket: WebSocket, manager: Megaphone):
    """Authenticated websocket is gated by PublicBoundary before this handler."""
    import base64
    await websocket.accept()
    mode = None
    radio_task = None
    frames = 0
    owned = False
    async def listen():
        while True:
            response = await manager.audio('radio/next')
            for encoded in response.get('frames', []):
                try: await websocket.send_bytes(base64.b64decode(encoded,validate=True))
                except (ValueError, TypeError): pass
    try:
        first = await asyncio.wait_for(websocket.receive_json(),5)
        if not isinstance(first,dict) or first.get('mode') not in ('shout','radio'):
            await websocket.close(code=4400); return
        mode = first['mode']
        if manager._audio_session.locked():
            await websocket.close(code=4429); return
        await manager._audio_session.acquire()
        owned = True
        await manager.audio('shout/start' if mode == 'shout' else 'radio', {} if mode == 'shout' else {'on':True})
        await websocket.send_json({'ready':True,'mode':mode})
        if mode == 'radio':
            radio_task=asyncio.create_task(listen())
            client_task=asyncio.create_task(websocket.receive_text())
            done,pending=await asyncio.wait({client_task,radio_task},return_when=asyncio.FIRST_COMPLETED)
            for task in pending: task.cancel()
            await asyncio.gather(*pending,return_exceptions=True)
            for task in done: task.result()
        else:
            started=time.monotonic()
            while time.monotonic()-started<120:
                message=await asyncio.wait_for(websocket.receive(),4)
                if message['type']=='websocket.disconnect': break
                if message.get('text'):
                    if message['text']=='stop': break
                    continue
                raw=message.get('bytes')
                if raw is None or not 0<len(raw)<=8192: break
                packet=[]; pos=0
                while pos<len(raw):
                    if pos+2>len(raw): raise ValueError('invalid frame')
                    size=int.from_bytes(raw[pos:pos+2],'big');pos+=2
                    if not 0<size<=2000 or pos+size>len(raw) or len(packet)>=4: raise ValueError('invalid frame')
                    packet.append(base64.b64encode(raw[pos:pos+size]).decode());pos+=size
                if packet:
                    await manager.audio('shout/chunk',{'frames':packet});frames+=len(packet)
                    if frames>6000: break
    except (WebSocketDisconnect, asyncio.TimeoutError, BridgeError, ValueError):
        pass
    finally:
        if radio_task:
            radio_task.cancel();await asyncio.gather(radio_task,return_exceptions=True)
        if mode and owned:
            try: await manager.audio('shout/stop' if mode=='shout' else 'radio',{} if mode=='shout' else {'on':False})
            except BridgeError: pass
        if owned: manager._audio_session.release()
        try: await websocket.close()
        except (RuntimeError, WebSocketDisconnect): pass
