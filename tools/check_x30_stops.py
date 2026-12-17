"""One-shot, read-only comparison of live body returns and saved stops."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import math
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend import map_waypoints, navigation_monitor as nm, x30_nav_client as nav
from backend.obstacle_stream import CloudStream


def current_floor():
    raw = nav.query_robot_status(timeout=2)["items"]
    position = nav.summarize_robot_status(raw)
    if not nav.query_nav_task(timeout=2)["idle"] or not abs(float(raw["Speed"])) < .05:
        raise ValueError("机器狗未确认停稳或有任务，请暂停现场操作后再检查")
    if position["location"] != 0:
        raise ValueError("真机定位丢失，请核对所在地图和朝向")
    config = json.loads((ROOT / "outputs/map/floors.json").read_text(encoding="utf-8-sig"))
    matches = []
    for floor in config["floors"]:
        if floor.get("localOnly") or not floor.get("requireGrid"):
            continue
        try:
            map_waypoints.validate_live_grid(floor, raw)
        except ValueError:
            continue
        matches.append(floor)
    if len(matches) != 1:
        raise ValueError("无法根据实机栅格唯一匹配地图，未分析路线")
    return matches[0], position


def sample(source, points):
    results = []
    last = None
    with CloudStream(nav.DEFAULT_HOST, source, timeout=1.5) as stream:
        for _ in range(nm.MIN_CLOUD_FRAMES):
            stamp, cloud = stream.read(include_z=source == "body")
            if last is not None and not 0 < stamp - last <= nm.MAX_AGE:
                raise ValueError("障碍点时间异常，请重新检查")
            last = stamp
            if source == "map":
                points.observe(cloud)
            else:
                # This diagnostic displays the closest raw point, including low returns.
                xyz = min(cloud, key=lambda p: p[0]**2 + p[1]**2)
                distance = math.hypot(*xyz[:2])
                if distance <= nm.TURN_RADIUS:
                    results.append((distance, xyz))
    return last, results


def main():
    print("只读采样机身和停车点周围的障碍，不发送导航或定位指令。", flush=True)
    floor, start = current_floor()
    db = ROOT / "logs/map_waypoints.sqlite3"
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2) as cx:
        cx.row_factory = sqlite3.Row
        cx.execute("BEGIN")
        key = (floor["floorId"], str(floor.get("mapId", floor["floorId"])))
        stops = map_waypoints._points(cx, key)
        routes = map_waypoints._routes(cx, key)
    if not routes:
        raise ValueError("当前地图没有已保存路线")
    analysis = nm.StopSamples(stops)
    with ThreadPoolExecutor(max_workers=2) as pool:
        body = pool.submit(sample, "body", analysis)
        local = pool.submit(sample, "map", analysis)
        bt, hits = body.result()
        mt, _ = local.result()
    latest, end = current_floor()
    if (latest != floor or abs(bt-mt) > nm.MAX_SKEW or
            math.hypot(end["posX"]-start["posX"], end["posY"]-start["posY"]) > .15):
        raise ValueError("采样期间地图、位置或两路时间不一致，请重新检查")
    snapshot = analysis.snapshot()
    n = snapshot["frames"]
    print(f"\n{datetime.now():%H:%M:%S}  {floor['displayName']}  X {end['posX']:.2f}  Y {end['posY']:.2f}")
    print(f"机身周围有近距离回波的帧数  {len(hits)}/{n}")
    if hits:
        d, (x,y,z) = min(hits)
        print(f"最近回波距机身中心 {d:.3f} 米，机身坐标 X {x:.2f}  Y {y:.2f}  Z {z:.2f} 米")
    labels = {}
    for i, p in enumerate(snapshot["points"], 1):
        info = f"P{i}  {p['hits']}/{n} 帧"
        if p["hits"]:
            info += f"  最近 {p['nearestM']:.3f} 米，障碍图坐标 ({p['obstacleX']:.2f}, {p['obstacleY']:.2f})"
        labels[p["id"]] = info
    print("\n各停车点附近有近距离回波的帧数")
    for route in routes:
        print(f"\n  {route['name']}")
        for ident in dict.fromkeys(route["waypointIds"]):
            print("    " + labels[ident])
    print("\n0 帧仅表示本次局部图未见近障，不能确认沿途或感知范围外的净空。")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"本次检查未完成，请核对连接和状态。{exc}")
        sys.exit(1)
