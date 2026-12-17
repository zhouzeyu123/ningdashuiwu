"""Offline frame comparison for the 110 map test route. No robot or database access."""

import argparse
import math
from pathlib import Path
import sys

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend import navigation_monitor


# Snapshot the route at capture time so later edits to the live route do not change the replay.
CAPTURE = ROOT / "logs/x30-field-20261215-223718.npz"
TEST_STOPS = {
    "P1": (-0.4773083365139641, 0.0315596431425158, 0.0),
    "P2": (0.42292075876643054, 0.05071345368039637, 0.0),
}
OLD_RADIUS = math.hypot(0.61, 0.28)


def frames(data, channel, frame_id):
    if str(data[channel + "Frame"]).lstrip("/") != frame_id:
        raise ValueError(f"{channel} 点云坐标系应为 {frame_id}")
    sizes = data[channel + "Sizes"]
    xyz = data[channel]
    if (xyz.ndim != 2 or xyz.shape[1] != 3 or sizes.ndim != 1 or not sizes.size
            or sizes.dtype.kind not in "iu" or (sizes <= 0).any() or sizes.sum() != len(xyz)):
        raise ValueError(f"{channel} 点云帧长度无效")
    for rows in np.split(xyz, sizes.cumsum()[:-1]):
        valid = rows[np.isfinite(rows).all(axis=1)]
        if not len(valid):
            raise ValueError(f"{channel} 点云存在无有效测点的帧")
        yield valid


def compare(label, clouds, pose=None):
    xy = (0.0, 0.0) if pose is None else pose[:2]
    nearest = math.inf
    old_hits = new_hits = 0
    for count, cloud in enumerate(clouds, 1):
        distances = np.hypot(cloud[:, 0].astype(float) - xy[0], cloud[:, 1].astype(float) - xy[1])
        index = distances.argmin()
        if distances[index] < nearest:
            nearest = distances[index]
            closest = cloud[index]
        old_hits += int(distances[index] <= OLD_RADIUS)
        points = cloud if pose is None else cloud[:, :2]
        _, _, conflict = navigation_monitor.footprint_reading(tuple(map(tuple, points.tolist())), pose=pose)
        new_hits += int(conflict is not None)
    xyz = ", ".join(f"{v:.3f}" for v in closest)
    print(f"{label}  共 {count} 帧  旧规则最近点 XYZ ({xyz}) 米  平面距离 {nearest:.3f} 米  "
          f"旧半径命中 {old_hits} 帧  新轮廓拦截 {new_hits} 帧")


def main():
    parser = argparse.ArgumentParser(description="离线回放 110 图 test 路线的机身和目标点几何检查")
    parser.add_argument("capture", type=Path, nargs="?", default=CAPTURE, help="110 图静止采样 NPZ")
    args = parser.parse_args()
    print(f"离线采样 {args.capture.name}  原转向半径 {OLD_RADIUS:.3f} 米")
    with np.load(args.capture, allow_pickle=False) as data:
        compare("机身 base_link", frames(data, "body", "base_link"))
        grid = list(frames(data, "grid", "map"))
        for name, pose in TEST_STOPS.items():
            compare(f"目标 {name} map", grid, pose)
    print("仅统计逐帧几何命中，连续帧可能保留同一回波。未模拟行走、转弯或定位偏差，不能据此判定可通行。")


if __name__ == "__main__":
    main()
