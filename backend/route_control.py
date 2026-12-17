"""Validate saved routes on the server, including the handoff between two goals."""
from dataclasses import dataclass
from pathlib import Path
import math
import secrets
import time

if __package__:
    from . import map_waypoints
else:
    import map_waypoints


@dataclass(frozen=True)
class Step:
    key: tuple
    index: int
    points: tuple


def read_step(payload, floor, target, database_path):
    keys = ("routeId", "routeIndex", "waypointId")
    if not any(k in payload for k in ("routeId", "routeIndex", "routeToken")):
        return None
    if not floor or any(type(payload.get(k)) is not int for k in keys):
        raise ValueError("请重新选取本地图已保存的路线")
    route, index, point_id = (payload[k] for k in keys)
    records = map_waypoints.route_points(database_path, floor, route)
    if not 0 <= index < len(records) or records[index]["id"] != point_id:
        raise ValueError("点位与已保存的路线顺序不符，请刷新后重新选择")
    fields = ("posX", "posY", "posZ", "angleYaw")
    points = tuple(tuple(record[k] for k in ("id", *fields)) for record in records)
    for field in fields:
        if not math.isclose(records[index][field], target[field[0].upper()+field[1:]],
                            rel_tol=0, abs_tol=1e-7):
            raise ValueError("已保存的点位已更改，请重新核对路线")
    return Step((floor["floorId"], floor["mapId"], route, target["MapID"]), index, points)


def check_route(step, floor, current_z, map_dir: Path):
    """Check the complete itinerary before sending even the first goal."""
    if not step or step.index:
        return
    from PIL import Image
    x0, y0 = floor["origin"][:2]
    resolution = floor["resolution"]
    root = Path(map_dir).resolve()
    path = (root / floor["image"]).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != ".png":
        raise ValueError("未能检查路线底图")
    with Image.open(path) as image:
        if image.size != (floor["width"], floor["height"]):
            raise ValueError("路线底图尺寸不符，请重新核对地图")
        rgb = image.convert("RGB")
        previous_z = current_z
        for order, (_, x, y, z, yaw) in enumerate(step.points, 1):
            if not all(map(math.isfinite, (x, y, z, yaw))) or abs(yaw) > math.pi:
                raise ValueError(f"路线第 {order} 点的位置或朝向无效")
            u, v = math.floor((x-x0) / resolution), image.height - 1 - math.floor((y-y0) / resolution)
            if (not 0 <= u < image.width or not 0 <= v < image.height
                    or rgb.getpixel((u, v)) != (255, 255, 255)):
                raise ValueError(f"路线第 {order} 点不在白色可通行区域，未启动路线")
            if floor.get("requireGrid") and (current_z is None or abs(z - current_z) > 0.4
                                             or abs(z - previous_z) > 0.4):
                raise ValueError(f"路线第 {order} 点的高度差超过 0.4 米，未启动路线")
            previous_z = z


class Sequence:
    """A continuation is valid only once and for the exact route just verified."""
    def __init__(self):
        self.clear()

    def clear(self):
        self.pending = None

    def has_continuation(self):
        return self.pending is not None and self.pending[0] >= time.monotonic()

    def begin(self, step, token):
        pending = self.pending
        self.clear()
        if step is None or step.index == 0:
            return
        if (not pending or pending[0] < time.monotonic() or pending[2] != step
                or not isinstance(token, str) or not token.isascii()
                or not secrets.compare_digest(token, pending[1])):
            raise ValueError("路线已变更、过期或上一个点尚未确认到达，已停止后续导航")

    def arrived(self, step):
        if step is None or step.index + 1 == len(step.points):
            self.clear()
            return None
        token = secrets.token_urlsafe(24)
        self.pending = (time.monotonic() + 30, token, Step(step.key, step.index + 1, step.points))
        return token

