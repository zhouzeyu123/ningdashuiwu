"""Read-only proximity checks for the X30 map picker. No motion or mode changes here."""
import asyncio
import math
import threading
import time
from xml.etree.ElementTree import ParseError

if __package__:
    from . import map_clearance, x30_nav_client
    from .obstacle_stream import CloudStream
else:
    import map_clearance, x30_nav_client
    from obstacle_stream import CloudStream


# The turn disk is retained only for the static map and read-only stop markers.
TURN_RADIUS = map_clearance.TURN_RADIUS
WARNING_RADIUS = map_clearance.WARNING_RADIUS
MAX_AGE = 0.55
MAX_SKEW = 0.40
MIN_CLOUD_FRAMES = 9
START_WINDOW = 4.8
# 实时机身防护框：去除侧向额外外扩并收窄至机身/腿侧核心区域，避免 4 cm 体素在边缘紧贴误拦，
# 为 X30 自身的 ObsMode=0 避障预留空间。
BODY_FRONT = 0.42
BODY_REAR = 0.56
BODY_HALF_WIDTH = 0.25
FLANK_IMMEDIATE_Y = BODY_HALF_WIDTH
LOW_POINT_Z = -0.25
BODY_CONFIRM_FRAMES = 3
LOW_CONFIRM_FRAMES = 5
TARGET_CONFIRM_FRAMES = 3
LABELS = {"body": "机身周围障碍点云", "map": "局部障碍地图", "path": "规划路径障碍反馈"}


def check_targets(floor, target, step, map_dir):
    """Check every saved stop before the first goal and each active target thereafter."""
    points = [target]
    if step is not None and step.index == 0:
        points = [{"id": ident, "posX": x, "posY": y} for ident, x, y, _, _ in step.points]
    results = map_clearance.clearance(floor, points, map_dir)
    risks = []
    for order, row in enumerate(results, 1):
        if row["blocked"]:
            label = f"第 {order} 步" if len(points) > 1 else "目标点"
            risks.append(f"{label} {row['distance']:.3f} 米")
    if risks:
        raise ValueError("机身转向范围与静态障碍、未知区域或边界重叠，请重新选点。" +
                         "、".join(risks[:8]))


def nearest(points, x, y):
    return math.sqrt(min((px - x) ** 2 + (py - y) ** 2 for px, py in points))


class StopSamples:
    """Read-only snapshots for the operator, never used to authorize a dispatch."""
    def __init__(self, stops):
        self.stops = stops
        self._sample_lock = threading.Lock()
        self.frames = 0
        self.cells = {}
        self.results = {}
        # Index only the destination disks. Count a repeat visit once per frame.
        for stop in stops:
            x, y = stop["posX"], stop["posY"]
            if (x, y) in self.results:
                continue
            self.results[x, y] = dict(hits=0, nearestM=None, obstacleX=None, obstacleY=None)
            col, row = math.floor(x / TURN_RADIUS), math.floor(y / TURN_RADIUS)
            for i in range(col - 1, col + 2):
                for j in range(row - 1, row + 2):
                    self.cells.setdefault((i, j), []).append((x, y))

    def observe(self, points):
        with self._sample_lock:
            self._observe_frame(points)

    def _observe_frame(self, points):
        seen = set()
        for px, py in points:
            cell = math.floor(px / TURN_RADIUS), math.floor(py / TURN_RADIUS)
            for x, y in self.cells.get(cell, ()):
                d = math.hypot(px - x, py - y)
                if d > TURN_RADIUS:
                    continue
                seen.add((x, y))
                item = self.results[x, y]
                if item["nearestM"] is None or d < item["nearestM"]:
                    item.update(nearestM=d, obstacleX=px, obstacleY=py)
        for key in seen:
            self.results[key]["hits"] += 1
        self.frames += 1

    def snapshot(self):
        with self._sample_lock:
            if self.frames < MIN_CLOUD_FRAMES:
                return {"error": "局部障碍地图采样不完整，请重新检查"}
            return {"frames": self.frames, "points": [
                dict(id=p.get("id"), posX=p["posX"], posY=p["posY"],
                     **self.results[p["posX"], p["posY"]]) for p in self.stops
            ]}


def _is_low_point(point):
    return len(point) >= 3 and point[2] <= LOW_POINT_Z


def footprint_reading(points, pose=None):
    """Return nearest distance, nearest point and any overlapping point.

    Body clouds are already in base_link and use the tightened core footprint.
    Rotate map voxels into the requested final pose. Never infer an overlap from
    range, or allow a closer low ground point to mask a non-low obstacle.
    """
    if pose is None:
        x = y = s = 0.
        c = 1.
        front, rear, half_width = BODY_FRONT, BODY_REAR, BODY_HALF_WIDTH
    else:
        x, y, yaw = pose
        c, s = math.cos(yaw), math.sin(yaw)
        front = map_clearance.PADDED_FRONT
        rear = map_clearance.PADDED_REAR
        half_width = map_clearance.PADDED_HALF_WIDTH
    closest = non_low_overlap = low_overlap = None
    best = non_low_d2 = low_d2 = math.inf
    for p in points:
        dx, dy = p[0] - x, p[1] - y
        d2 = dx*dx + dy*dy
        if d2 < best:
            best, closest = d2, p
        forward = c*dx + s*dy
        lateral = -s*dx + c*dy
        if -rear <= forward <= front and abs(lateral) <= half_width:
            if pose is None and _is_low_point(p):
                if d2 < low_d2:
                    low_d2, low_overlap = d2, p
            elif d2 < non_low_d2:
                non_low_d2, non_low_overlap = d2, p
    if closest is None:
        raise ValueError("点云无有效坐标")
    overlap = non_low_overlap if non_low_overlap is not None else low_overlap
    return math.sqrt(best), closest, overlap


def body_place(xyz):
    if not xyz or len(xyz) < 2:
        return "机身附近"
    sector = round(math.atan2(xyz[1], xyz[0]) * 4 / math.pi) % 8
    return "机身" + ("前方", "左前方", "左侧", "左后方", "后方", "右后方", "右侧", "右前方")[sector]


class Monitor:
    """Read live feedback without issuing motion. Latch faults, footprint
    conflicts and X30 path alarms for the current goal only.
    """
    def __init__(self, host, port, target=None, *, inspect_points=None):
        self.host, self.port = host, port
        self.target_pose = None
        if target is not None:
            self.target_pose = (target["PosX"], target["PosY"], target["AngleYaw"])
            if not all(map(math.isfinite, self.target_pose)):
                raise ValueError("目标点位置或朝向无效")
        self.inspection = StopSamples(inspect_points) if inspect_points else None
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.samples = {}
        self.closest = self.closest_xyz = self.target_closest = None
        self.body_conflict = self.target_conflict = None
        self.body_streak = 0
        self.body_low_only = False
        self.target_streak = 0
        self.armed = False
        self.pose = None
        self.local_clearance = None
        self.fault = ""
        self.hazard = ""

    def __enter__(self):
        threading.Thread(target=self._position_reader, name="x30-map-position", daemon=True).start()
        for name in LABELS:
            threading.Thread(target=self._reader, args=(name,), name="x30-" + name, daemon=True).start()
        return self

    def __exit__(self, *_):
        self.stop.set()

    def _position_reader(self):
        # For the diagnostic localMapNearestM only. No motion decisions use it.
        while not self.stop.is_set():
            started = time.monotonic()
            position = None
            try:
                data = x30_nav_client.query_robot_status(self.host, self.port, timeout=.3)
                pose = x30_nav_client.summarize_robot_status(data["items"])
                x, y = pose["posX"], pose["posY"]
                if (pose["location"] == 0 and x is not None and y is not None
                        and math.isfinite(x) and math.isfinite(y) and (x or y or pose["posZ"])):
                    position = (started, x, y)
            except (OSError, ValueError, KeyError, TypeError, ParseError):
                pass
            with self.lock:
                self.pose = position
            self.stop.wait(max(.02, .25 - (time.monotonic() - started)))

    def _reader(self, source):
        try:
            if source == "path":
                while not self.stop.is_set():
                    started = time.monotonic()
                    blocked = x30_nav_client.query_obstacle(self.host, self.port, timeout=0.5)
                    self._record(source, None, None, "规划路径 2 米内报告障碍" if blocked else "")
                    self.stop.wait(max(0., .2 - (time.monotonic() - started)))
                return
            with CloudStream(self.host, source, timeout=0.9) as stream:
                while not self.stop.is_set():
                    stamp, points = stream.read(include_z=source == "body")
                    if source == "body":
                        self.record_body(stamp, points)
                    else:
                        self.record_map(stamp, points)
        except Exception as exc:
            if not self.stop.is_set():
                with self.lock:
                    self.fault = self.fault or f"{LABELS[source]}不可用，请检查感知和连接"
                print(f"[NAV_MONITOR] {source}: {type(exc).__name__} {str(exc)[:150]}", flush=True)

    def record_body(self, stamp, points):
        distance, xyz, conflict = footprint_reading(points)
        self._record("body", stamp, distance, "", xyz=xyz, conflict=conflict)

    def record_map(self, stamp, points):
        if self.inspection is not None:
            self.inspection.observe(points)
        distance = conflict = None
        if self.target_pose is not None:
            distance, _, conflict = footprint_reading(points, self.target_pose)
        with self.lock:
            pose = self.pose
        local = (pose[0], nearest(points, pose[1], pose[2])) if pose else None
        self._record("map", stamp, distance, "", local=local, conflict=conflict)

    def _record(self, source, stamp, distance, reason, *, xyz=None, local=None, conflict=None):
        with self.lock:
            now = time.monotonic()
            prev = self.samples.get(source)
            if prev and (now - prev[0] > MAX_AGE or (source != "path" and
                    (stamp <= prev[1] or stamp - prev[1] > MAX_AGE))):
                self.fault = self.fault or f"{LABELS[source]}中断或时间戳异常"
            if source == "map":
                self.local_clearance = local
                if distance is not None and (self.target_closest is None or distance < self.target_closest):
                    self.target_closest = distance
                if conflict is None:
                    self.target_streak = 0
                    if not self.hazard:
                        self.target_conflict = None
                else:
                    self.target_streak += 1
                    if not self.hazard:
                        self.target_conflict = conflict
                    if self.target_streak >= TARGET_CONFIRM_FRAMES:
                        reason = f"按目标朝向停车时，连续 {self.target_streak} 帧机身轮廓与局部地图障碍重叠，请核实停车位置"
            elif source == "body":
                if distance is not None and (self.closest is None or distance < self.closest):
                    self.closest, self.closest_xyz = distance, xyz
                if conflict is None:
                    self.body_streak = 0
                    self.body_low_only = False
                    if not self.hazard:
                        self.body_conflict = None
                else:
                    is_low = _is_low_point(conflict)
                    self.body_low_only = is_low if self.body_streak == 0 else (self.body_low_only and is_low)
                    self.body_streak += 1
                    if not self.hazard:
                        self.body_conflict = conflict
                    required = LOW_CONFIRM_FRAMES if self.body_low_only else BODY_CONFIRM_FRAMES
                    if self.body_streak >= required:
                        kind = "贴地低位" if self.body_low_only else ""
                        reason = f"{body_place(conflict)}连续 {self.body_streak} 帧检测到{kind}测点与机身防护轮廓重叠，请核实现场"
            if reason and not self.hazard:
                self.hazard = reason
            self.samples[source] = (now, stamp, distance, prev[3] + 1 if prev else 1)

    def _report_locked(self):
        now = time.monotonic()
        samples = self.samples
        for name, row in samples.items():
            if now - row[0] > MAX_AGE:
                self.fault = self.fault or f"{LABELS[name]}已超时"
        complete = all(name in samples and samples[name][3] >= (3 if name == "path" else MIN_CLOUD_FRAMES)
                       for name in LABELS)
        if complete and abs(samples["map"][1] - samples["body"][1]) > MAX_SKEW:
            self.fault = self.fault or "两路障碍点云时间不一致"
        pending_body = self.body_streak > 0 and not self.hazard
        pending_target = self.target_streak > 0 and not self.hazard
        checking = (not self.armed) and (pending_body or pending_target) and not self.fault
        ready = complete and not self.fault and not checking
        # Never convert a range warning or an unconfirmed transient glitch during
        # armed motion into an immediate cancellation.
        body, target = self.closest, self.target_closest
        if self.armed and complete:
            body, target = samples["body"][2], samples["map"][2]
        warnings = [f"{label}附近 {value:.3f} 米有测点"
                    for label, value in (("目标", target), ("机身", body))
                    if value is not None and value < WARNING_RADIUS]
        if self.armed and not self.hazard:
            if pending_body:
                required = LOW_CONFIRM_FRAMES if self.body_low_only else BODY_CONFIRM_FRAMES
                kind = "贴地低位" if self.body_low_only else "偶发"
                warnings.append(f"{body_place(self.body_conflict)}{kind}测点复核中（{self.body_streak}/{required}帧）")
            if pending_target:
                warnings.append(f"目标轮廓偶发测点复核中（{self.target_streak}/{TARGET_CONFIRM_FRAMES}帧）")
        pending_reason = ""
        if checking:
            if pending_target:
                pending_reason = "目标防护轮廓内出现偶发测点，正在连续帧确认"
            elif self.body_low_only:
                pending_reason = f"{body_place(self.body_conflict)}出现贴地低位测点，正在连续帧确认"
            else:
                pending_reason = f"{body_place(self.body_conflict)}出现偶发测点，正在连续帧确认"
        return dict(perceptionReady=ready, obstacle=True if self.hazard else (False if ready else None),
                    rechecking=checking,
                    bodyFrames=samples["body"][3] if "body" in samples else 0,
                    nearestTargetM=round(self.target_closest, 3) if self.target_closest is not None else None,
                    localMapNearestM=round(self.local_clearance[1], 3) if self.local_clearance else None,
                    nearestM=round(self.closest, 3) if self.closest is not None else None,
                    nearestBodyXYZ=self.closest_xyz, bodyConflictXYZ=self.body_conflict,
                    targetConflictXY=self.target_conflict,
                    warning="，".join(warnings) if ready and not self.hazard else "",
                    reason=self.fault or self.hazard or pending_reason or ("" if ready else "未取得连续有效的障碍反馈"))

    def report(self):
        with self.lock:
            return self._report_locked()

    async def prepare(self):
        end = time.monotonic() + START_WINDOW
        while True:
            info = self.report()
            if info["perceptionReady"] or self.fault or self.hazard or time.monotonic() >= end:
                return info
            await asyncio.sleep(0.025)

    async def prepare_for_dispatch(self, verify_stopped, cancelled):
        """Keep the same readers through the last status check and socket write."""
        deadline = time.monotonic() + START_WINDOW
        while True:
            if cancelled() or self.stop.is_set():
                raise ValueError("复核已取消，未发送目标")
            info = self.report()
            if info["obstacle"] is True or self.fault:
                return info
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if info["reason"]:
                    return info
                raise ValueError("启动复核超时，请重新确认现场")
            if info["perceptionReady"]:
                try:
                    await asyncio.wait_for(verify_stopped(), timeout=remaining)
                except asyncio.TimeoutError as exc:
                    raise ValueError("启动复核超时，请重新确认现场") from exc
                if cancelled() or self.stop.is_set():
                    raise ValueError("复核已取消，未发送目标")
                latest = self.report()
                if latest["obstacle"] is True or self.fault:
                    return latest
                if time.monotonic() >= deadline:
                    raise ValueError("启动复核超时，请重新确认现场")
                if latest["perceptionReady"]:
                    return latest
            await asyncio.sleep(.025)

    def require_clear(self):
        reason = self.report()["reason"]
        if reason:
            raise ValueError(reason)

    async def verify_motion(self):
        if self.stop.is_set():
            raise ValueError("导航监测已停止")
        self.require_clear()

    def arm(self):
        with self.lock:
            info = self._report_locked()
            if info["reason"]:
                raise ValueError(info["reason"])
            self.armed = True
