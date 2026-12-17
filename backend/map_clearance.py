"""静态栅格上的原地转向净距估算。只核对点位周围，不判定沿途或实时避障能力。"""

import math
from pathlib import Path

from PIL import Image


# 现场导航轮廓前 0.45 m、后 0.60 m、半宽 0.27 m，外扩 0.01 m。
# 对角线用于静态底图和只读标注，不能据此判定实时测点与机身重叠。
PADDED_FRONT = 0.45 + 0.01
PADDED_REAR = 0.60 + 0.01
PADDED_HALF_WIDTH = 0.27 + 0.01
TURN_RADIUS = math.hypot(PADDED_REAR, PADDED_HALF_WIDTH)
WARNING_RADIUS = 0.80
MAX_DISTANCE = 1.50
_WHITE = (255, 255, 255, 255)


def _number(value):
    if type(value) not in (float, int):
        raise ValueError("坐标和分辨率必须是有限数字")
    try:
        value = float(value)
    except OverflowError:
        raise ValueError("坐标或分辨率超出有效范围") from None
    if not math.isfinite(value):
        raise ValueError("坐标和分辨率必须是有限数字")
    return value


def _distance(pixels, width, height, x, y, resolution):
    # x、y 以左下角为原点，单位为像素。边界本身就是净距的上限。
    best = min(x, y, width - x, height - y, MAX_DISTANCE / resolution)
    columns = range(max(0, math.floor(x - best)), min(width, math.ceil(x + best)))
    rows = range(max(0, math.floor(y - best)), min(height, math.ceil(y + best)))
    for row in rows:
        dy = max(row - y, y - (row + 1), 0.0)
        if dy >= best:
            continue
        for col in columns:
            if pixels[col, height - 1 - row] == _WHITE:
                continue
            # 每个非白格占据闭合方块 [col, col+1] × [row, row+1]。
            dx = max(col - x, x - (col + 1), 0.0)
            best = min(best, math.hypot(dx, dy))
            if best == 0:
                return 0.0
    return min(best * resolution, MAX_DISTANCE)


def clearance_on_image(floor, points, image):
    """在一张已对齐的 PIL 栅格上批量计算，原图不变。净距以米计，封顶 1.50 米。"""
    if not isinstance(floor, dict) or not isinstance(points, (list, tuple)):
        raise ValueError("地图或点位列表格式错误")
    origin = floor.get("origin")
    if not isinstance(origin, (list, tuple)) or len(origin) < 2:
        raise ValueError("地图缺少有效原点")
    x0, y0 = _number(origin[0]), _number(origin[1])
    resolution = _number(floor.get("resolution"))
    if resolution <= 0:
        raise ValueError("地图分辨率必须为正")
    width, height = image.size
    if (type(floor.get("width")) is not int or type(floor.get("height")) is not int
            or (floor["width"], floor["height"]) != image.size):
        raise ValueError("地图图片尺寸与配置不一致，无法核验净距")
    results = []
    with image.convert("RGBA") as rgba:
        pixels = rgba.load()
        for index, point in enumerate(points, 1):
            if not isinstance(point, dict):
                raise ValueError(f"第 {index} 个点位格式错误")
            x = (_number(point.get("posX", point.get("PosX"))) - x0) / resolution
            y = (_number(point.get("posY", point.get("PosY"))) - y0) / resolution
            # 例如 0.3 / 0.1 可能比 3 略小。上、右边界不属于图内像素。
            if not (0 <= x < width - 1e-12 and 0 <= y < height - 1e-12):
                raise ValueError(f"第 {index} 个点位超出所选地图范围")
            distance = _distance(pixels, width, height, x, y, resolution)
            if abs(distance - WARNING_RADIUS) < 1e-12:
                distance = WARNING_RADIUS
            results.append({"id": point.get("id"), "distance": distance,
                            "blocked": distance <= TURN_RADIUS,
                            "caution": TURN_RADIUS < distance < WARNING_RADIUS})
    return results


def clearance(floor, points, map_dir):
    """读取当前地图 PNG，按传入顺序返回各点净距。无效地图或坐标会中止整批检查。"""
    if not isinstance(floor, dict) or not isinstance(floor.get("image"), str):
        raise ValueError("地图图片路径无效")
    root = Path(map_dir).resolve()
    path = (root / floor["image"]).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != ".png":
        raise ValueError("地图图片路径无效")
    try:
        with Image.open(path) as image:
            if image.format != "PNG":
                raise ValueError("地图图片必须为 PNG")
            return clearance_on_image(floor, points, image)
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("无法读取地图图片，未能核验净距") from exc


def check_targets(floor, target, step, map_dir):
    """Check every saved stop before the first goal and each active target thereafter."""
    points = [target]
    if step is not None and step.index == 0:
        points = [{"id": ident, "posX": x, "posY": y} for ident, x, y, _, _ in step.points]
    results = clearance(floor, points, map_dir)
    risks = []
    for order, row in enumerate(results, 1):
        if row["blocked"]:
            label = f"第 {order} 步" if len(points) > 1 else "目标点"
            risks.append(f"{label} {row['distance']:.3f} 米")
    if risks:
        raise ValueError("机身转向范围与静态障碍、未知区域或边界重叠，请重新选点。" +
                         "、".join(risks[:8]))
