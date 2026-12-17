"""导入已下载的 X30 地图。示例：py -3.12 tools/import_x30_map.py D:/maps/110-20261214-160518"""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile

try:
    import yaml
    from PIL import Image
except ImportError:
    sys.exit("导入工具需要 PyYAML 和 Pillow。请在本机使用 py -3.12 运行。")


ROOT = Path(__file__).resolve().parents[1]
MAP_DIR = ROOT / "outputs" / "map"
ARCHIVE = ROOT / "map_sources"


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def checksums(folder):
    lines = []
    # X30 的 .sessions、.optimizers 等隐藏目录也属于原始建图数据。
    for file in sorted(folder.rglob("*")):
        attrs = getattr(file.lstat(), "st_file_attributes", 0)
        if file.is_symlink() or attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"无法备份链接 {file}")
        if file.is_dir():
            continue
        if not file.is_file():
            raise ValueError(f"无法备份特殊文件 {file}")
        relative = file.relative_to(folder).as_posix()
        if relative != "SHA256SUMS":
            lines.append(f"{sha256(file)}  {relative}\n")
    return "".join(lines)


def archive_source(source):
    """先备份并复核原件。相同目录名只接受内容完全一致的副本。"""
    if ARCHIVE.resolve() != ARCHIVE:
        raise ValueError("备份目录不能重定向到其他位置")
    dest = ARCHIVE / source.name
    manifest = checksums(source)
    if (source / "SHA256SUMS").exists() and (source / "SHA256SUMS").read_text("utf-8") != manifest:
        raise ValueError("原件与 SHA256SUMS 不一致，请检查下载是否完整")
    if dest.exists():
        if dest.is_symlink() or checksums(dest) != manifest or (dest / "SHA256SUMS").read_text("utf-8") != manifest:
            raise ValueError(f"已有同名备份且校验不一致，已保留原件 {dest}")
        return dest
    ARCHIVE.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ARCHIVE) as tmp:
        staged = Path(tmp) / source.name
        shutil.copytree(source, staged, symlinks=True)
        if checksums(staged) != manifest:
            raise ValueError("备份校验失败，请确认文件已经传完")
        (staged / "SHA256SUMS").write_text(manifest, encoding="utf-8", newline="\n")
        staged.rename(dest)
    return dest


def read_metadata(folder, pgm, metadata):
    data = yaml.safe_load((folder / metadata).read_text("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("未读取到地图 YAML 参数")
    if data.get("image") and Path(str(data["image"])).name != pgm:
        raise ValueError("YAML 指向的栅格与下载的 PGM 文件名不一致")
    origin = data.get("origin")
    if not isinstance(origin, list) or len(origin) != 3:
        raise ValueError("地图 origin 需要包含 X、Y 和偏航角")
    values = [*origin, data.get("resolution")]
    if any(isinstance(v, bool) for v in values):
        raise ValueError("地图原点和分辨率不能是布尔值")
    try:
        x, y, yaw, resolution = map(float, values)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("地图原点和分辨率必须是数字") from None
    if not all(map(math.isfinite, [x, y, yaw, resolution])) or resolution <= 0:
        raise ValueError("地图原点或分辨率无效")
    if yaw != 0:
        raise ValueError(f"原件已备份到 {folder}。当前页面不支持偏航角 {yaw}，未注册地图")
    return [x, y], resolution


def import_map(source):
    name = source.name
    if not re.fullmatch(r"[\w-]+", name):
        raise ValueError("地图目录名只能含文字、数字、下划线和连字符")
    files = {}
    for file in source.iterdir():
        ext = file.suffix.lower()
        if ext in {".pgm", ".yaml", ".pcd", ".toml"}:
            if not file.is_file() or not file.stat().st_size:
                raise ValueError(f"地图文件不完整 {file.name}")
            files.setdefault(ext, []).append(file.name)
    if len(files.get(".pgm", [])) != 1 or len(files.get(".yaml", [])) != 1 or len(files) != 4:
        raise ValueError("请提供一份 PGM、一份 YAML 及配套的 PCD 和 TOML")
    pgm = files[".pgm"][0]
    backup = archive_source(source)
    origin, resolution = read_metadata(backup, pgm, files[".yaml"][0])
    config = MAP_DIR / "floors.json"
    original = config.read_bytes()
    settings = json.loads(original)
    floors = settings.get("floors") if isinstance(settings, dict) else None
    if not isinstance(floors, list) or not all(isinstance(f, dict) for f in floors):
        raise ValueError("现有 floors.json 格式错误，未修改")

    png = MAP_DIR / f"{name}.png"
    if png.is_symlink():
        raise ValueError("已有同名图片链接，未覆盖")
    with Image.open(backup / pgm) as image, tempfile.TemporaryDirectory(dir=MAP_DIR) as tmp:
        if image.format != "PPM" or image.mode != "L":
            raise ValueError("当前仅支持 8 位灰度 PGM 栅格")
        label = re.sub(r"^(.*)-\d{4}(\d{2})(\d{2})-(\d{2})(\d{2})\d{2}$", r"\1 · \2/\3 \4:\5", name)
        floor = {
            "floorId": name, "displayName": label,
            "mapId": name, "localOnly": True,
            "resolution": resolution, "origin": origin,
            "width": image.width, "height": image.height, "image": png.name,
        }
        existing = [f for f in floors if f.get("floorId") == name or
                    str(f.get("mapId")) == name or str(f.get("image")).casefold() == png.name.casefold()]
        # 重复校验同一组原件时保留已核对的设备编号和现场绑定状态。
        identity = ("floorId", "mapId", "resolution", "origin", "width", "height", "image")
        if existing and (len(existing) != 1 or any(existing[0].get(k) != floor[k] for k in identity)):
            raise ValueError("地图编号或图片名已被其他配置占用，未覆盖")

        # 不缩放、不翻转。先核对灰度像素，再发布图片和地图配置。
        staged = Path(tmp) / png.name
        image.save(staged)
        with Image.open(png if png.exists() else staged) as check:
            if (check.format != "PNG" or check.mode != "L" or check.size != image.size
                    or check.tobytes() != image.tobytes()):
                raise ValueError("PNG 像素校验失败或存在同名图片，未覆盖")
        if not png.exists():
            os.link(staged, png)
        if not existing:
            floors.append(floor)
            settings["defaultFloorId"] = name
            pending = Path(tmp) / "floors.json"
            pending.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if config.read_bytes() != original:
                raise ValueError("地图配置已被其他程序修改，请重新导入")
            pending.replace(config)
    print(f"已校验原件 {backup}")
    state = "保留已有的地图配置及点位。" if existing else "新地图仅供本地打点，尚未绑定真机 MapID。"
    print(f"本地图 {name}，{floor['width']} × {floor['height']}，每像素 {resolution} 米。{state}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="将 X30 原始地图导入本地巡检系统")
    parser.add_argument("folder", type=Path, help="从机器狗下载的完整地图目录")
    try:
        import_map(parser.parse_args().folder.resolve(strict=True))
    except (OSError, ValueError, yaml.YAMLError, Image.DecompressionBombError) as exc:
        sys.exit(f"导入未完成。{exc}")
