"""Persistent waypoints and ordered routes for the site's configured maps."""

import math
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

if __package__:
    from .robot_link import parse_grid
    from . import map_clearance
else:
    from robot_link import parse_grid
    import map_clearance


def validate_live_grid(floor, items):
    """对照现场状态核验地图。不同建图目录可以共用同一个导航编号。"""
    items = items or {}
    for key, value in items.items():
        if key.lower() not in ("mapid", "map_id") or value is None or not str(value).strip():
            continue
        try:
            reported = float(value)
            expected = float(floor.get("navigationMapId", floor.get("mapId")))
        except (TypeError, ValueError, OverflowError):
            raise ValueError("机器狗或所选地图的导航编号无效") from None
        if not reported.is_integer() or reported != expected:
            raise ValueError("机器狗上报的地图编号与所选地图不一致，请核对导航地图")

    grid = parse_grid(items)
    if grid is None:
        if floor.get("requireGrid"):
            raise ValueError("机器狗未上报完整有效的地图参数（Res、X0、Y0、H），无法核对地图")
        return
    actual = (grid["resolution"], *grid["origin"], grid["height"])
    expected = (floor["resolution"], *floor["origin"][:2], floor["height"])
    if len(expected) != 4 or not all(math.isclose(a, b, abs_tol=1e-5, rel_tol=0)
                                     for a, b in zip(actual, expected)):
        raise ValueError("机器狗当前地图的分辨率、原点或高度与所选地图不一致，请核对导航地图")


def validate_free_point(floor, target, map_dir):
    """仅对要求栅格校验的地图检查目标所在像素，保留已有地图的行为。"""
    if not floor.get("requireGrid"):
        return
    from PIL import Image

    x0, y0 = floor["origin"][:2]
    width, height = floor["width"], floor["height"]
    u = (target["PosX"] - x0) / floor["resolution"]
    v = (target["PosY"] - y0) / floor["resolution"]
    if not (0 <= u < width and 0 <= v < height):
        raise ValueError("目标点超出所选地图范围")
    # 地图原点位于左下角，PNG 的第 0 行位于顶部。
    pixel = (math.floor(u), height - 1 - math.floor(v))
    root = Path(map_dir).resolve()
    path = (root / floor["image"]).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != ".png":
        raise ValueError("地图图片路径无效")
    try:
        with Image.open(path) as image:
            if image.size != (width, height):
                raise ValueError("地图图片尺寸与配置不一致，无法核验目标点")
            if image.convert("RGB").getpixel(pixel) != (255, 255, 255):
                raise ValueError("目标点位于障碍物或未知区域，请在白色可通行区域重新选点")
    except OSError as exc:
        raise ValueError("无法读取地图图片，请核对地图文件") from exc


class WaypointInput(BaseModel):
    mapId: int | str
    posX: float
    posY: float
    posZ: float
    angleYaw: float


class WaypointHeight(BaseModel, strict=True, extra="forbid"):
    mapId: int | str
    posZ: float


class RouteInput(BaseModel, strict=True, extra="forbid"):
    mapId: int | str
    name: str
    waypointIds: list[int]


def _valid_id(value):
    return type(value) is int and 0 < value <= 2**63 - 1


def _map_key(floor):
    return floor["floorId"], str(floor.get("mapId", floor["floorId"]))


@contextmanager
def _database(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS waypoints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                floor_id TEXT NOT NULL,
                map_id TEXT NOT NULL,
                posX REAL NOT NULL,
                posY REAL NOT NULL,
                posZ REAL NOT NULL,
                angleYaw REAL NOT NULL,
                UNIQUE(floor_id, map_id, posX, posY, posZ, angleYaw)
            );
            CREATE TABLE IF NOT EXISTS map_routes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                floor_id TEXT NOT NULL,
                map_id TEXT NOT NULL,
                name TEXT NOT NULL,
                UNIQUE(floor_id, map_id, name)
            );
            CREATE TABLE IF NOT EXISTS map_route_steps (
                route_id INTEGER NOT NULL REFERENCES map_routes(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                waypoint_id INTEGER NOT NULL REFERENCES waypoints(id) ON DELETE RESTRICT,
                PRIMARY KEY(route_id, position)
            );
            CREATE INDEX IF NOT EXISTS map_route_waypoint ON map_route_steps(waypoint_id);
        """)
        yield db


def _points(db, key):
    rows = db.execute(
        "SELECT id, posX, posY, posZ, angleYaw FROM waypoints "
        "WHERE floor_id = ? AND map_id = ? ORDER BY id",
        key,
    )
    return [dict(row) for row in rows]


def _routes(db, key):
    rows = db.execute("""
        SELECT r.id, r.name, s.waypoint_id
        FROM map_routes r JOIN map_route_steps s ON s.route_id = r.id
        WHERE r.floor_id = ? AND r.map_id = ?
        ORDER BY r.id, s.position
    """, key)
    routes = []
    for row in rows:
        if not routes or routes[-1]["id"] != row["id"]:
            routes.append({"id": row["id"], "name": row["name"], "waypointIds": []})
        routes[-1]["waypointIds"].append(row["waypoint_id"])
    return routes


def route_points(database_path, floor, route_id):
    """Resolve the current coordinates in one snapshot. Never skip a missing or foreign step."""
    if not _valid_id(route_id):
        raise ValueError("路线编号无效")
    with _database(database_path) as db:
        rows = db.execute("""
            SELECT s.position, w.id, w.posX, w.posY, w.posZ, w.angleYaw
            FROM map_routes r JOIN map_route_steps s ON s.route_id = r.id
            LEFT JOIN waypoints w ON w.id = s.waypoint_id
                AND w.floor_id = r.floor_id AND w.map_id = r.map_id
            WHERE r.floor_id = ? AND r.map_id = ? AND r.id = ?
            ORDER BY s.position
        """, (*_map_key(floor), route_id)).fetchall()
    if len(rows) < 2:
        raise ValueError("当前地图没有此路线或路线点位不足")
    points = []
    for index, row in enumerate(rows):
        point = dict(row)
        if (point.pop("position") != index or point["id"] is None
                or (points and points[-1]["id"] == point["id"])):
            raise ValueError("路线点位缺失或顺序无效，请重新编辑路线")
        coords = (point["posX"], point["posY"], point["posZ"], point["angleYaw"])
        if not all(isinstance(c, (int, float)) and math.isfinite(c) for c in coords) or abs(point["angleYaw"]) > math.pi:
            raise ValueError("路线点位的坐标或朝向无效，请重新核对点位")
        points.append(point)
    return points


def create_router(load_floors, database_path, map_dir=None):
    router = APIRouter(prefix="/api/map")

    def point_list(floor, points, **extra):
        response = {"waypoints": points, **extra}
        if map_dir is not None:
            response["minClearanceM"] = map_clearance.TURN_RADIUS
            response["warningClearanceM"] = map_clearance.WARNING_RADIUS
            try:
                checks = map_clearance.clearance(floor, points, map_dir)
            except ValueError as exc:
                # Keep the point list editable even when the map cannot be verified.
                response["clearanceError"] = str(exc)
                checks = [{"distance": None, "blocked": True} for _ in points]
            for point, check in zip(points, checks):
                point.update(clearanceM=check["distance"], blocked=check["blocked"],
                             caution=check.get("caution", False))
        return response

    def configured_floor(floor_id):
        for floor in load_floors().get("floors", []):
            if floor.get("floorId") == floor_id:
                return floor, _map_key(floor)
        raise HTTPException(404, "地图不存在")

    @router.get("/{floor_id}/waypoints")
    def list_waypoints(floor_id: str):
        floor, key = configured_floor(floor_id)
        with _database(database_path) as db:
            points = _points(db, key)
        return point_list(floor, points)

    @router.post("/{floor_id}/waypoints")
    def add_waypoint(floor_id: str, point: WaypointInput):
        floor, key = configured_floor(floor_id)
        if str(point.mapId) != key[1]:
            raise HTTPException(409, "地图编号已更新，请刷新后重新取点")
        coords = (point.posX, point.posY, point.posZ, point.angleYaw)
        if not all(map(math.isfinite, coords)) or abs(point.angleYaw) > math.pi:
            raise HTTPException(422, "请输入有效坐标和朝向")
        origin_x, origin_y = floor["origin"][:2]
        u = (point.posX - origin_x) / floor["resolution"]
        v = (point.posY - origin_y) / floor["resolution"]
        if not (-1e-8 <= u <= floor["width"] + 1e-8 and -1e-8 <= v <= floor["height"] + 1e-8):
            raise HTTPException(422, "点位超出地图范围")
        with _database(database_path) as db:
            db.execute(
                "INSERT INTO waypoints (floor_id, map_id, posX, posY, posZ, angleYaw) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (*key, *coords),
            )
            points = _points(db, key)
        saved_point = next(p for p in points if (p["posX"], p["posY"], p["posZ"], p["angleYaw"]) == coords)
        return point_list(floor, points, id=saved_point["id"])

    @router.patch("/{floor_id}/waypoints/{point_id}")
    def update_waypoint_height(floor_id: str, point_id: int, point: WaypointHeight):
        floor, key = configured_floor(floor_id)
        if str(point.mapId) != key[1]:
            raise HTTPException(409, "地图编号已更新，请刷新后重新选择点位")
        if not math.isfinite(point.posZ):
            raise HTTPException(422, "请输入有效的点位高度")
        if not _valid_id(point_id):
            raise HTTPException(404, "当前地图没有此点位")
        with _database(database_path) as db:
            try:
                changed = db.execute(
                    "UPDATE waypoints SET posZ = ? WHERE floor_id = ? AND map_id = ? AND id = ?",
                    (point.posZ, *key, point_id),
                )
            except sqlite3.IntegrityError:
                raise HTTPException(409, "更改高度后将与已有点位重复") from None
            if changed.rowcount != 1:
                raise HTTPException(404, "当前地图没有此点位")
            points = _points(db, key)
        return point_list(floor, points, id=point_id)

    @router.delete("/{floor_id}/waypoints/{point_id}")
    def delete_waypoint(floor_id: str, point_id: int):
        floor, key = configured_floor(floor_id)
        if not _valid_id(point_id):
            raise HTTPException(404, "当前地图没有此点位")
        with _database(database_path) as db:
            try:
                db.execute("DELETE FROM waypoints WHERE floor_id = ? AND map_id = ? AND id = ?", (*key, point_id))
            except sqlite3.IntegrityError:
                raise HTTPException(409, "此点位已被路线引用，请先编辑或删除关联路线") from None
            points = _points(db, key)
        return point_list(floor, points)

    @router.get("/{floor_id}/routes")
    def list_routes(floor_id: str):
        _, key = configured_floor(floor_id)
        with _database(database_path) as db:
            return {"routes": _routes(db, key)}

    def save_route(floor_id, route, route_id=None):
        _, key = configured_floor(floor_id)
        if str(route.mapId) != key[1]:
            raise HTTPException(409, "地图编号已更新，请刷新后重新编辑路线")
        name, ids = route.name.strip(), route.waypointIds
        if not name:
            raise HTTPException(422, "请输入路线名称")
        if len(ids) < 2 or not all(map(_valid_id, ids)):
            raise HTTPException(422, "路线至少需要两个有效点位")
        if any(a == b for a, b in zip(ids, ids[1:])):
            raise HTTPException(422, "相邻点位不能重复")
        with _database(database_path) as db:
            # First write locks the transaction until the entire ordered list is replaced.
            try:
                if route_id is None:
                    route_id = db.execute(
                        "INSERT INTO map_routes(floor_id, map_id, name) VALUES (?, ?, ?)", (*key, name)
                    ).lastrowid
                else:
                    if not _valid_id(route_id) or db.execute(
                        "UPDATE map_routes SET name = ? WHERE floor_id = ? AND map_id = ? AND id = ?",
                        (name, *key, route_id),
                    ).rowcount != 1:
                        raise HTTPException(404, "当前地图没有此路线")
                    db.execute("DELETE FROM map_route_steps WHERE route_id = ?", (route_id,))
            except sqlite3.IntegrityError:
                raise HTTPException(409, "当前地图已存在同名路线，请更换名称") from None
            inserted = db.executemany("""
                INSERT INTO map_route_steps(route_id, position, waypoint_id)
                SELECT ?, ?, id FROM waypoints WHERE floor_id = ? AND map_id = ? AND id = ?
            """, ((route_id, index, *key, point_id) for index, point_id in enumerate(ids)))
            if inserted.rowcount != len(ids):
                raise HTTPException(409, "部分点位已删除或不属于当前地图，请刷新后重新选择")
            return {"id": route_id, "routes": _routes(db, key)}

    @router.post("/{floor_id}/routes")
    def add_route(floor_id: str, route: RouteInput):
        return save_route(floor_id, route)

    @router.put("/{floor_id}/routes/{route_id}")
    def update_route(floor_id: str, route_id: int, route: RouteInput):
        return save_route(floor_id, route, route_id)

    @router.delete("/{floor_id}/routes/{route_id}")
    def delete_route(floor_id: str, route_id: int):
        _, key = configured_floor(floor_id)
        with _database(database_path) as db:
            if not _valid_id(route_id) or db.execute(
                "DELETE FROM map_routes WHERE floor_id = ? AND map_id = ? AND id = ?", (*key, route_id)
            ).rowcount != 1:
                raise HTTPException(404, "当前地图没有此路线")
            return {"id": route_id, "routes": _routes(db, key)}

    return router
