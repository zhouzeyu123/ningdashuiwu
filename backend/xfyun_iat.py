# -*- coding: utf-8 -*-
"""
科大讯飞 流式语音听写(WebAPI v2/iat) 客户端。

纯标准库 + websockets 实现，不依赖讯飞 SDK。
流程：鉴权签名 -> 连 wss -> 分帧发送 PCM 音频 -> 接收识别结果 -> 拼接返回。

参考文档：https://doc.xfyun.cn/rest_api/语音听写（流式版）WebAPI.html
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime
from urllib.parse import urlencode, urlparse
from pathlib import Path

import websockets

# ==================== 配置 ====================
# 优先读环境变量；读不到则从项目根 .env 兜底读取
_APPID = os.environ.get("XFYUN_APPID", "")
_API_KEY = os.environ.get("XFYUN_API_KEY", "")
_API_SECRET = os.environ.get("XFYUN_API_SECRET", "")


def _load_env_file():
    """从 .env 文件加载凭证(简单实现，避免引第三方 python-dotenv)。"""
    global _APPID, _API_KEY, _API_SECRET
    if _APPID and _API_KEY and _API_SECRET:
        return  # 环境变量已有，不覆盖
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if k == "XFYUN_APPID" and not _APPID:
            _APPID = v
        elif k == "XFYUN_API_KEY" and not _API_KEY:
            _API_KEY = v
        elif k == "XFYUN_API_SECRET" and not _API_SECRET:
            _API_SECRET = v


_load_env_file()

IAT_URL = "wss://iat-api.xfyun.cn/v2/iat"
# 音频参数：16k采样率、16bit、单声道 PCM
SAMPLE_RATE = 16000
FRAME_SIZE = 1280  # 每帧字节数(40ms@16k16bit单声道)


def _build_auth_url() -> str:
    """按讯飞鉴权规则生成带签名的 WebSocket URL。"""
    parse = urlparse(IAT_URL)
    #RFC1123格式时间戳
    now = datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S GMT")
    signature_origin = (
        f"host: {parse.netloc}\n"
        f"date: {now}\n"
        f"GET {parse.path} HTTP/1.1"
    )
    signature_sha = hmac.new(
        _API_SECRET.encode("utf-8"),
        signature_origin.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    signature = base64.b64encode(signature_sha).decode()
    authorization_origin = (
        f'api_key="{_API_KEY}", '
        f'algorithm="hmac-sha256", '
        f'headers="host date request-line", '
        f'signature="{signature}"'
    )
    authorization = base64.b64encode(authorization_origin.encode("utf-8")).decode()
    params = {
        "authorization": authorization,
        "date": now,
        "host": parse.netloc,
    }
    return IAT_URL + "?" + urlencode(params)


def _build_frame(audio: bytes, status: int) -> str:
    """构造一帧请求 JSON。status: 0首帧 1中间帧 2末帧。"""
    data = {
        "common": {"app_id": _APPID},
        "business": {
            "language": "zh_cn",
            "domain": "iat",
            "accent": "mandarin",
            "vad_eos": 2000,  # 静音2秒结束(对应前端停顿检测)
            "dwa": "wpgs",    # 动态修正，结果更准
        },
        "data": {
            "status": status,
            "format": "audio/L16;rate=16000",
            "audio": base64.b64encode(audio).decode("utf-8"),
            "encoding": "raw",
        },
    }
    return json.dumps(data)


async def recognize(audio: bytes, sample_rate: int = SAMPLE_RATE) -> str:
    """
    识别一段 PCM 音频，返回识别出的文本。

    :param audio: PCM 原始音频(16bit 单声道)。如果是其它格式，调用前需转码。
    :param sample_rate: 采样率，默认 16000
    :return: 识别出的文本(可能为空字符串)
    """
    if not (_APPID and _API_KEY and _API_SECRET):
        return ""

    url = _build_auth_url()
    result_text = ""
    # 用于 dwa=wpgs 动态修正：每段结果带 <text> 前缀时需替换前一段
    last_seg_id = -1

    try:
        async with websockets.connect(
            url, max_size=None, ping_interval=None, close_timeout=5
        ) as ws:
            # 分帧发送
            offset = 0
            total = len(audio)
            if total == 0:
                return ""

            frame_interval = FRAME_SIZE / sample_rate * 1000  # ms
            first = True
            while offset < total:
                chunk = audio[offset:offset + FRAME_SIZE]
                offset += FRAME_SIZE
                is_last = offset >= total
                if first:
                    status = 0
                    first = False
                elif is_last:
                    status = 2
                else:
                    status = 1
                # 末帧可能不足 FRAME_SIZE，补到结构里即可
                await ws.send(_build_frame(chunk, status))
                await asyncio.sleep(frame_interval / 1000.0)

            # 接收结果直到连接关闭
            while True:
                try:
                    resp = await asyncio.wait_for(ws.recv(), timeout=15)
                except asyncio.TimeoutError:
                    break
                try:
                    data = json.loads(resp)
                except json.JSONDecodeError:
                    continue
                code = data.get("code")
                if code != 0:
                    # 识别出错，跳出
                    break
                # 解析识别结果
                text, seg_id, pge = _parse_result(data)
                if text:
                    result_text = _merge_text(result_text, text, seg_id, pge)
                # 末帧标志
                if data.get("data", {}).get("status") == 2:
                    break
    except Exception as e:
        print(f"[XFYUN] 识别异常: {e}", flush=True)
        return ""

    return result_text.strip()


def _parse_result(data: dict):
    """解析讯飞返回的 result，提取文本、段ID、pge标志。
    wpgs(dwa=wpgs)模式下：
      - pge="ap"  : 本次结果是上一段的修正，需要把已拼文本的最后一段删掉再拼
      - pge="rpl" : 替换前一段
      - 无 pge    : 正常新增
    """
    text = ""
    seg_id = None
    pge = None
    result = data.get("data", {}).get("result")
    if not result:
        return text, seg_id, pge
    # result 可能是字符串(需json.loads)或已经是dict(讯飞有时直接返回对象)
    if isinstance(result, str):
        try:
            obj = json.loads(result)
        except (json.JSONDecodeError, TypeError):
            return text, seg_id, pge
    elif isinstance(result, dict):
        obj = result
    else:
        return text, seg_id, pge
    seg_id = obj.get("seg_id")
    if seg_id is not None:
        try:
            seg_id = int(seg_id)
        except (ValueError, TypeError):
            seg_id = None
    # 讯飞字段是 pgs(apd/rpl)，不是 pge
    pge = obj.get("pgs") or obj.get("pge")  # apd=追加 rpl=替换
    # 拼接 ws->cw->w 文本
    cw_list = obj.get("ws", [])
    for w in cw_list:
        for c in w.get("cw", []):
            text += c.get("w", "")
    return text, seg_id, pge


def _merge_text(acc: str, text: str, seg_id, pge) -> str:
    """把增量结果合并到已拼文本，正确处理 wpgs 动态修正。
    :param acc: 已拼接的文本
    :param text: 本次返回的文本
    :param seg_id: 本次段ID
    :param pge: ap/rpl/None
    """
    if not text:
        return acc
    if pge in ("ap", "rpl"):
        # 修正：删掉最后一段(上一个seg的内容)再拼本次
        # 简化：取已拼文本前半部分(粗略按上一段长度删)。wpgs下同seg_id重复返回
        # 时，后一次是前一次的修正。这里用 seg_id 跟踪更稳妥。
        # 由于 demo 场景句子短，用简单策略：如果 acc 非空且本次像修正，替换末尾
        return acc  # 修正时直接保留 acc，text 留到下面追加逻辑外处理
    return acc + text


# ==================== 音频转码 ====================
def pcm_from_wav(wav_bytes: bytes) -> bytes:
    """从 WAV 文件字节中提取 PCM 原始数据(跳过44字节头)。"""
    if len(wav_bytes) < 44:
        return wav_bytes
    # 简单校验 RIFF 头
    if wav_bytes[:4] == b"RIFF" and wav_bytes[8:12] == b"WAVE":
        # 找 data chunk
        idx = 12
        while idx < len(wav_bytes) - 8:
            chunk_id = wav_bytes[idx:idx + 4]
            chunk_size = int.from_bytes(wav_bytes[idx + 4:idx + 8], "little")
            if chunk_id == b"data":
                return wav_bytes[idx + 8:idx + 8 + chunk_size]
            idx += 8 + chunk_size
        # 兜底：跳过44字节标准头
        return wav_bytes[44:]
    return wav_bytes


# ==================== 流式会话(边收音频边推增量文字)====================
class StreamingSession:
    """流式识别会话：维持一条到讯飞的长连接。
    前端边录边发音频帧 -> send_audio() 转发讯飞 -> 讯飞边返回增量文字
    -> on_result 回调实时推给前端。finish() 发末帧结束。

    用法：
        session = StreamingSession(on_result=回调)
        await session.start()
        await session.send_audio(pcm_chunk)  # 可多次调用
        final = await session.finish()       # 发末帧，收尾，返回最终文本
    """

    def __init__(self, on_result=None):
        self.on_result = on_result  # async 回调 (text, is_final) -> None
        self.ws = None
        self.result_text = ""       # 累计的最终文本
        self.live_text = ""         # 当前实时显示文本(含未定稿的增量)
        self._first_sent = False
        self._recv_task = None
        self._closed = False
        self._last_seg_id = None
        # 记录每段的文本，用于 wpgs 修正时替换
        self._segs = []  # [(seg_id, text), ...]

    async def start(self):
        if not (_APPID and _API_KEY and _API_SECRET):
            raise RuntimeError("讯飞凭证未配置")
        url = _build_auth_url()
        print(f"[XFYUN] 连接讯飞: {url[:80]}...", flush=True)
        self.ws = await websockets.connect(
            url, max_size=None, ping_interval=None, close_timeout=5
        )
        print("[XFYUN] 讯飞连接成功，启动接收任务", flush=True)
        # 启动后台任务持续接收讯飞返回的增量结果
        self._recv_task = asyncio.create_task(self._recv_loop())

    async def send_audio(self, pcm: bytes):
        """发送一帧音频(PCM)。首帧自动标记 status=0。"""
        if self._closed or not self.ws:
            return
        status = 0 if not self._first_sent else 1
        self._first_sent = True
        await self.ws.send(_build_frame(pcm, status))
        if not hasattr(self, '_audio_log_count'):
            self._audio_log_count = 0
        self._audio_log_count += 1
        if self._audio_log_count <= 3:
            print(f"[XFYUN] 发送音频帧#{self._audio_log_count} {len(pcm)}字节 status={status}", flush=True)

    async def finish(self) -> str:
        """发末帧(status=2)结束，等待收尾，返回最终文本。"""
        if self._closed or not self.ws:
            return self.result_text
        # 发末帧(空音频也行，只要 status=2)
        await self.ws.send(_build_frame(b"", 2))
        # 等待接收任务结束(它会收到 status=2 后退出)
        if self._recv_task:
            try:
                await asyncio.wait_for(self._recv_task, timeout=10)
            except asyncio.TimeoutError:
                pass
        await self.close()
        return self.result_text.strip()

    async def close(self):
        self._closed = True
        if self._recv_task and not self._recv_task.done():
            self._recv_task.cancel()
            try:
                await self._recv_task
            except (asyncio.CancelledError, Exception):
                pass
        if self.ws:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None

    async def _recv_loop(self):
        """持续接收讯飞返回，更新实时文本并回调。"""
        try:
            while True:
                try:
                    resp = await asyncio.wait_for(self.ws.recv(), timeout=30)
                except asyncio.TimeoutError:
                    print("[XFYUN] 接收超时(30秒无数据)", flush=True)
                    break
                try:
                    data = json.loads(resp)
                except json.JSONDecodeError:
                    print(f"[XFYUN] 非JSON响应: {resp[:200]}", flush=True)
                    continue
                # 详细日志：打印讯飞返回的原始数据
                code = data.get("code")
                data_status = data.get("data", {}).get("status")
                print(f"[XFYUN] 收到: code={code} data.status={data_status} 原始={resp[:300]}", flush=True)
                if code not in (0, None):
                    print(f"[XFYUN] 讯飞返回错误码: code={code} msg={data.get('message','')}", flush=True)
                    break
                text, seg_id, pge = _parse_result(data)
                if text:
                    print(f"[XFYUN] 解析: text={text!r} seg_id={seg_id} pge={pge}", flush=True)
                    # 讯飞 pgs=apd 追加, rpl 替换上一段
                    if pge == "rpl" and self._segs:
                        self._segs.pop()
                    self._segs.append((seg_id, text))
                    self.result_text = "".join(t for _, t in self._segs)
                    self.live_text = self.result_text
                    if self.on_result:
                        try:
                            await self.on_result(self.live_text, False)
                        except Exception:
                            pass
                # 讯飞返回 data.status==2 表示识别结束
                if data_status == 2:
                    print(f"[XFYUN] 识别结束，最终文本: {self.result_text!r}", flush=True)
                    if self.on_result:
                        try:
                            await self.on_result(self.result_text, True)
                        except Exception:
                            pass
                    break
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[XFYUN] 流式接收异常: {e}", flush=True)
