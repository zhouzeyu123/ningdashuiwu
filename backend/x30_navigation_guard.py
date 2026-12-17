"""Supervise X30 native stop/avoidance and the health of its sensor feeds.

Only the robot classifies obstacles. The two cloud streams are heartbeats:
their coordinates are never used to decide whether to send or cancel.
"""
import asyncio
import math
import threading
import time
from dataclasses import dataclass
from xml.etree.ElementTree import ParseError

if __package__:
    from . import x30_nav_client
    from .obstacle_stream import CloudStream
    from .x30_safety_feedback import SafetyFeedbackStream
else:
    import x30_nav_client
    from obstacle_stream import CloudStream
    from x30_safety_feedback import SafetyFeedbackStream


MAX_AGE = .55
MAX_SKEW = .40
START_WINDOW = 4.8
PATH_PERIOD = .15
PATH_TIMEOUT = .50
PATH_CLEAR_REQUIRED = 2
_RETRY_RESERVE = .10
# Independent status checks can overlap a route in the same process. Only
# serialize Type 2002 reads, never delay a stop or a control command.
_PATH_IO = threading.Lock()
CLOUDS = ("body", "map")
LABELS = {"brake": "原厂停避障模式", "velocity": "速度指令来源", "stop_time": "原厂停障时间",
          "path": "原厂路径障碍反馈", "body": "机身感知数据流", "map": "局部地图数据流"}


@dataclass(frozen=True)
class Reading:
    when: float
    value: float | int | bool
    count: int


class Monitor:
    """One fresh set of read-only subscriptions per inspection or goal."""

    def __init__(self, host, port, perception_host):
        self.host, self.port = host, port
        self.perception_host = perception_host
        self.stop = threading.Event()
        # arm() reuses report() under the same lock as the transition.
        self.lock = threading.RLock()
        self.samples: dict[str, Reading] = {}
        self.fault = ""
        self.fault_source = self.fault_kind = None
        self.path_alarm = False
        self._armed = False
        self._path_clear_count = 0
        self._path_alarm_seq = 0
        self._path_started = self._path_deadline = None
        self._path_info = {"attempts": 0, "retries": 0, "errorType": None,
                           "elapsedMs": None, "intervalMs": None}

    def _fail(self, source, kind, reason):
        """Keep the first fault and its provenance. Caller holds self.lock."""
        if not self.fault:
            self.fault_source, self.fault_kind, self.fault = source, kind, reason

    def __enter__(self):
        if not self.perception_host:
            raise ValueError("请配置与这台 X30 配对的感知主机地址 ROBOT_PERCEPTION_HOST")
        try:
            for source in LABELS:
                threading.Thread(target=self._reader, args=(source,),
                                 name="x30-" + source, daemon=True).start()
        except Exception:
            self.stop.set()
            raise
        return self

    def __exit__(self, *_):
        self.stop.set()

    def _reader(self, source):
        try:
            if source == "path":
                while not self.stop.is_set():
                    started = time.monotonic()
                    if not self._poll_path(started):
                        break
                    self.stop.wait(max(0., PATH_PERIOD - (time.monotonic() - started)))
            elif source in CLOUDS:
                with CloudStream(self.host, source, timeout=.9) as stream:
                    while not self.stop.is_set():
                        # CloudStream validates the frame, decoding and nonempty data.
                        stamp, _ = stream.read()
                        self.record(source, stamp)
            else:
                with SafetyFeedbackStream(self.perception_host, source) as stream:
                    while not self.stop.is_set():
                        self.record(source, stream.read())
        except Exception as exc:
            if not self.stop.is_set():
                with self.lock:
                    kind = "timeout" if isinstance(exc, TimeoutError) else "read_error"
                    self._fail(source, kind, f"X30 {LABELS[source]}不可用，请核实设备和连接")
                print(f"[X30_FEEDBACK] {source}: {type(exc).__name__} {str(exc)[:150]}", flush=True)

    def _path_expired(self, now):
        """An in-flight request cannot renew either deadline. Caller holds self.lock."""
        prev = self.samples.get("path")
        if prev and now >= prev.when + MAX_AGE:
            self._fail("path", "feedback_gap", "X30 路径反馈已超时，2002 上报间隔过长")
        elif self._path_deadline is not None and now >= self._path_deadline:
            self._fail("path", "deadline", "本机等待 X30 路径反馈 2002 超时")
        return bool(self.fault or (self.path_alarm and not self._armed) or self.stop.is_set())

    def _poll_path(self, started):
        """One bounded, serial query cycle. A retry is only for read-only Type 2002."""
        with self.lock:
            prev = self.samples.get("path")
            deadline = started + PATH_TIMEOUT
            if prev:
                deadline = min(deadline, prev.when + MAX_AGE)
            self._path_started, self._path_deadline = started, deadline
            self._path_info.update(attempts=0, errorType=None, elapsedMs=None)
        try:
            if not _PATH_IO.acquire(timeout=max(0., deadline - time.monotonic())):
                with self.lock:
                    self._fail("path", "local_busy", "本机 2002 查询排队超时")
                return False
            try:
                return self._read_path(deadline)
            finally:
                _PATH_IO.release()
        finally:
            with self.lock:
                self._path_info["elapsedMs"] = round((time.monotonic() - started) * 1000, 1)
                self._path_started = self._path_deadline = None

    def _read_path(self, deadline):
        for attempt in (1, 2):
            with self.lock:
                now = time.monotonic()
                if self._path_expired(now):
                    return False
                self._path_info["attempts"] = attempt
                if attempt == 2:
                    self._path_info["retries"] += 1
            timeout = min(PATH_TIMEOUT, deadline - now)
            if attempt == 1 and timeout > 2 * _RETRY_RESERVE:
                timeout -= _RETRY_RESERVE
            try:
                blocked = x30_nav_client.query_obstacle(self.host, self.port, timeout=timeout)
            except Exception as exc:
                with self.lock:
                    self._path_info["errorType"] = type(exc).__name__
                    if self._path_expired(time.monotonic()):
                        return False
                    # recv_exact raises plain ConnectionError for a truncated
                    # response. Never retry a malformed or incomplete packet.
                    if attempt == 1 and isinstance(exc, (TimeoutError, ConnectionResetError, ConnectionAbortedError)):
                        continue
                    if isinstance(exc, TimeoutError):
                        self._fail("path", "timeout", "X30 路径反馈 2002 请求超时")
                    elif isinstance(exc, (ValueError, ParseError)):
                        self._fail("path", "invalid", "X30 路径反馈 2002 回包无效")
                    else:
                        self._fail("path", "read_error", "X30 路径反馈 2002 读取异常")
                return False
            with self.lock:
                # Socket timeouts apply to individual reads. Reject any late
                # 'clear' even if all reads individually succeeded.
                now = time.monotonic()
                if self._path_expired(now):
                    if blocked is True:
                        self.path_alarm = True
                    return False
                self._record_path(now, blocked)
                self._path_deadline = None
                return not self.fault and (self._armed or not self.path_alarm)

    def _record_path(self, now, value):
        """Latch preflight alarms. In flight, track both edges and confirmed clears.

        No motion is commanded here. Whether a goal may be held at rest while
        an alarm is active is decided separately by the goal supervisor.
        """
        if value is True:
            self.path_alarm = True
            self._path_clear_count = 0
        if type(value) is not bool:
            self._fail("path", "invalid", "未收到有效的 X30 路径障碍反馈")
            return
        prev = self.samples.get("path")
        if prev:
            self._path_info["intervalMs"] = round((now - prev.when) * 1000, 1)
        if not self.fault and not self.stop.is_set():
            if value:
                if prev is None or not prev.value:
                    self._path_alarm_seq += 1
            else:
                self._path_clear_count += 1
                if self._armed and self._path_clear_count >= PATH_CLEAR_REQUIRED:
                    self.path_alarm = False
            self.samples["path"] = Reading(now, value, 1 + prev.count if prev else 1)

    def record(self, source, value):
        """Keep bad mode, telemetry loss and pre-dispatch alarms latched."""
        with self.lock:
            now = time.monotonic()
            prev = self.samples.get(source)
            if prev and now >= prev.when + MAX_AGE:
                self._fail(source, "feedback_gap", f"X30 {LABELS[source]}已中断")
            if source == "path":
                self._record_path(now, value)
                return
            elif source == "brake":
                if type(value) is not int or value not in (1, 2):
                    self._fail(source, "invalid", "无法确认 X30 原厂停避障模式")
            elif source == "velocity":
                if type(value) is not int or value != 2:
                    self._fail(source, "mode", "X30 速度指令来源未确认为导航模块")
            elif source == "stop_time":
                if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                    self._fail(source, "invalid", "X30 原厂停障时间无效")
            elif source in CLOUDS:
                if (type(value) not in (int, float) or not math.isfinite(value) or value < 0
                        or (prev and not 0 < value - prev.value <= MAX_AGE)):
                    self._fail(source, "timestamp", f"{LABELS[source]}时间戳异常")
            else:
                raise ValueError("未知的原厂反馈来源")
            if not self.fault:
                self.samples[source] = Reading(now, value, 1 + prev.count if prev else 1)

    def report(self):
        with self.lock:
            now = time.monotonic()
            self._path_expired(now)
            for name, row in self.samples.items():
                if now - row.when > MAX_AGE:
                    self._fail(name, "stale", f"X30 {LABELS[name]}已超时")
            complete = all(k in self.samples and self.samples[k].count >= (9 if k in CLOUDS else 3)
                           for k in LABELS)
            values = {k: r.value for k, r in self.samples.items()}
            if complete and abs(values["map"] - values["body"]) > MAX_SKEW:
                self._fail("body/map", "skew", "两路感知数据时间不一致")
            ready = complete and not self.fault and not self.stop.is_set()
            alarm = True if self.path_alarm else (False if ready else None)
            reason = self.fault
            if self.path_alarm:
                reason = "X30 报告规划路径近段有障碍" + (f"，{reason}" if reason else "")
            if not ready and not reason:
                reason = "尚未连续确认 X30 停避障和感知状态"
            path = self.samples.get("path")
            detail = dict(self._path_info, source="X30/2002", pending=self._path_started is not None,
                          ageMs=round((now - path.when) * 1000, 1) if path else None)
            if self._path_started is not None:
                detail["elapsedMs"] = round((now - self._path_started) * 1000, 1)
            return dict(safetySource="x30", brakeMode=values.get("brake"),
                        faultSource=self.fault_source, faultKind=self.fault_kind, pathFeedback=detail,
                        velocitySource=values.get("velocity"), stopTime=values.get("stop_time"),
                        pathBlockedNow=values.get("path") if ready else None,
                        pathClearCount=self._path_clear_count if ready else 0,
                        pathAlarmSeq=self._path_alarm_seq, pathSampleSeq=path.count if path else 0,
                        perceptionReady=ready, obstacle=alarm, pathObstacle=alarm, reason=reason)

    async def _wait(self, deadline, cancelled):
        while True:
            if self.stop.is_set() or cancelled():
                raise ValueError("复核已取消，未发送目标")
            info = self.report()
            if info["perceptionReady"] or self.fault or info["obstacle"] is True or time.monotonic() >= deadline:
                return info
            await asyncio.sleep(.025)

    async def prepare(self):
        return await self._wait(time.monotonic() + START_WINDOW, lambda: False)

    async def prepare_for_dispatch(self, verify_stopped, cancelled):
        deadline = time.monotonic() + START_WINDOW
        info = await self._wait(deadline, cancelled)
        if info["reason"]:
            return info
        try:
            await asyncio.wait_for(verify_stopped(), timeout=deadline - time.monotonic())
        except asyncio.TimeoutError as exc:
            raise ValueError("启动复核超时，请重新确认现场") from exc
        if cancelled() or self.stop.is_set():
            raise ValueError("复核已取消，未发送目标")
        if time.monotonic() >= deadline:
            raise ValueError("启动复核超时，请重新确认现场")
        return self.report()

    def require_clear(self):
        reason = self.report()["reason"]
        if reason:
            raise ValueError(reason)

    def arm(self):
        # Run in the sending thread immediately before the socket write.
        with self.lock:
            self.require_clear()
            self._armed = True

    async def verify_motion(self):
        self.require_clear()
